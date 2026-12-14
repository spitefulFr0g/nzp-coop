// Scenario 1: two browsers, name clash, everyone Ready, join line, Back to launcher, gathering resumes.
import { Client, keepRunningMap, log, sleep, readiness, sockets, waitEmpty, OUT, t } from './lib.mjs';
import fs from 'node:fs';

const results = [];
const check = (name, ok, detail) => { results.push({ name, ok: Boolean(ok), detail }); log(ok ? 'PASS' : 'FAIL', name, detail ? JSON.stringify(detail) : ''); };

const a = await new Client('A').open();
const b = await new Client('B').open();
try {
  await waitEmpty(30000).catch(() => log('server not empty at start', readiness()?.player_count, sockets()));
  // Members of an earlier run leave the lobby by themselves once their tabs are gone.
  let s = await a.waitFor((x) => /· 0 HERE/.test(x.label), 'an empty lobby', 120000);
  check('before joining: name form and empty roster', s.form && s.title === 'Join the lobby', s);
  await a.shot('s1-01-before-join');

  await a.join('Alice');
  s = await a.waitFor((x) => !x.form && x.roster.length === 1, 'Alice joined');
  check('Alice joins, host, map picture shown', /AliceHOST\(you\)/.test(s.roster[0]) && s.map.startsWith('NEXT MATCH'), s);

  await b.join('alice');
  s = await b.waitFor((x) => x.nameError, 'name taken error');
  check('duplicate name refused ignoring case', /That name is taken/.test(s.nameError), s);
  await b.shot('s1-02-name-taken');
  await b.join('Bob');
  s = await b.waitFor((x) => !x.form && x.roster.length === 2, 'Bob joined');
  check('Bob joins, sees Alice as host', /AliceHOST/.test(s.roster[0]) && /Bob\(you\)/.test(s.roster[1]), s);
  await b.shot('s1-03-gathering');

  // Both downloaded (warm or cold cache)
  await a.waitFor((x) => !x.files && x.actions.includes('Ready'), 'A files done', 180000);
  await b.waitFor((x) => !x.files && x.actions.includes('Ready'), 'B files done', 180000);
  s = await a.state();
  check('host sees Ready and Start now', s.actions.includes('Ready') && s.actions.includes('Start now'), s.actions);
  await keepRunningMap(a);   // the map ballot has its own scenario (s7)

  await a.click('Ready');
  s = await b.waitFor((x) => x.roster.some((r) => /Alice.*✓ Ready/.test(r)), 'Bob sees Alice ready');
  check('Ready shows on the other browser', true, s.roster);
  await b.click('Ready');
  s = await a.waitFor((x) => /Starting in/.test(x.title), 'countdown on A', 10000);
  check('everyone Ready starts the countdown', s.countbar, s.title);
  await a.shot('s1-04-countdown');

  // Countdown cancelled by un-Ready, then resumed
  await b.click('✓ Ready');
  s = await a.waitFor((x) => !/Starting in/.test(x.title), 'countdown cancelled', 10000);
  check('un-Ready cancels the countdown', !s.countbar, s.title);
  await b.click('Ready');
  await a.waitFor((x) => /Starting in/.test(x.title), 'countdown again', 10000);

  // Release: Alice goes alone, Bob waits on lobby screen
  const tRelease = Date.now();
  s = await b.waitFor((x) => /You’re next/.test(x.title), 'Bob next in line', 15000);
  check('Bob waits in line while Alice loads', /Alice is loading the map|Alice/.test(s.panel) && s.actions.includes('Don’t join'), s);
  await b.shot('s1-05-line-next');
  s = await a.waitFor((x) => x.inGame, 'Alice in game', 10000);
  check('Alice connects first', true, s.game);
  s = await b.waitFor((x) => x.inGame, 'Bob released', 60000);
  const bobReleased = (Date.now() - tRelease) / 1000;
  const aliceState = await a.state();
  check('Bob released only after Alice spawned', /In the game|Click/.test(aliceState.game), { bobReleased, alice: aliceState.game });
  s = await b.waitFor((x) => /In the game/.test(x.game), 'Bob playing', 60000);
  check('Bob spawns', true, { t: (Date.now() - tRelease) / 1000, game: s.game });
  // Idle players are downed within about a minute, so nothing slow (screenshots) happens
  // here; s5 takes the in-game pictures. Readiness refreshes every 15 s while ready.
  let r = readiness();
  for (const end = Date.now() + 25000; Date.now() < end && !(r && r.player_count === 2); r = readiness()) await sleep(1000);
  check('server lists both players', r && r.player_count === 2, r && r.players);

  // Bob goes back to the launcher mid-match: match-running view with Drop in, Ready cleared
  await b.back();
  s = await b.waitFor((x) => x.title === 'Match in progress', 'Bob sees match running', 15000);
  check('Back to launcher shows match view with Drop in', s.actions.some((x) => /Drop in/.test(x)) && s.groups.length === 2 && s.map.startsWith('NOW PLAYING'), s);
  await b.shot('s1-08-match-in-progress');
  // Drop in
  await b.waitFor((x) => x.actions.includes('Drop in →'), 'drop in enabled', 60000);
  await b.click('Drop in');
  s = await b.waitFor((x) => /In the game/.test(x.game), 'Bob dropped in and spawned', 60000);
  check('Drop in rejoins the running match', true, s.game);

  // Both leave; gathering resumes
  await a.back();
  await b.back();
  s = await a.waitFor((x) => x.title === 'Gathering', 'gathering resumes', 60000);
  check('gathering resumes after the last player leaves', s.actions.includes('Ready'), s);
  await a.shot('s1-09-gathering-again');
} catch (error) {
  check('scenario error', false, String(error.message || error));
  await a.shot('s1-error-a', 'failure').catch(() => {});
  await b.shot('s1-error-b', 'failure').catch(() => {});
} finally {
  fs.writeFileSync(`${OUT}/s1.json`, JSON.stringify({ results, elapsed_s: Number(t()), A: a.gameLines(), B: b.gameLines() }, null, 1));
  fs.writeFileSync(`${OUT}/s1-console-A.txt`, a.lines.join('\n'));
  fs.writeFileSync(`${OUT}/s1-console-B.txt`, b.lines.join('\n'));
  await a.close(); await b.close();
  log(`${results.filter((r) => r.ok).length}/${results.length} passed`);
  if (!results.length || results.some((r) => !r.ok)) process.exitCode = 1;
}
