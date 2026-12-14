// Scenario 3: the owner stops the game mid-countdown and starts it again; the countdown
// starts again by itself; the login/lobby app restarts mid-match and browsers rejoin;
// Back to launcher. Owner actions use nzp-ctl, the same commands as the owner panel.
import { Client, keepRunningMap, log, sleep, readiness, waitEmpty, ctl, OUT, ORIGIN, t, startBudget, waitHttp } from './lib.mjs';
import fs from 'node:fs';

const results = [];
const check = (name, ok, detail) => { results.push({ name, ok: Boolean(ok), detail }); log(ok ? 'PASS' : 'FAIL', name, detail ? JSON.stringify(detail).slice(0, 500) : ''); };

const a = await new Client('A').open();
const b = await new Client('B').open();
try {
  await waitEmpty(60000);
  await startBudget(1);   // the restart below must not be refused; checked before the countdown
  await a.waitFor((x) => /· 0 HERE/.test(x.label), 'an empty lobby', 120000);
  await a.join('Alice'); await b.join('Bob');
  await a.waitFor((x) => x.actions.includes('Ready'), 'A ready button', 120000);
  await b.waitFor((x) => x.actions.includes('Ready'), 'B ready button', 120000);
  await keepRunningMap(a);   // the map ballot has its own scenario (s7)
  await a.click('Ready'); await b.click('Ready');
  await a.waitFor((x) => /Starting in/.test(x.title), 'countdown', 10000);
  log('owner stops the game server mid-countdown');
  ctl('stop');
  let s = await b.waitFor((x) => x.server === 'Offline', 'page shows the game offline', 30000);
  check('game stopped: the lobby stays up and says the game is offline; players keep their place',
    s.roster.length === 2 && !/Starting in/.test(s.title), s);
  await b.shot('s3-01-link-closed');
  await sleep(20000);   // longer than the 15 s drop limit
  log('owner starts the game server');
  ctl('start');
  s = await a.waitFor((x) => x.server === 'Ready to play', 'reachable again', 120000);
  check('after the outage both players are still in the lobby, Ready kept, same names', s.roster.length === 2 && s.roster.every((r) => /✓ Ready/.test(r)), s.roster);
  // The Owner's restart dropped the Lobby's map selection, so everyone still being Ready opens
  // the map ballot by itself; the Host keeps the running map (no further game start).
  s = await a.waitFor((x) => /Starting in|Voting for the next map/.test(x.title) || x.inGame, 'the start signal again by itself', 15000);
  check('everyone still Ready starts again by itself once the server is ready', true, s.title);
  if (/Voting/.test(s.title)) await keepRunningMap(a);
  s = await a.waitFor((x) => /Starting in/.test(x.title) || x.inGame, 'countdown again', 15000);
  check('the countdown follows on the running map', true, s.title);
  await a.waitFor((x) => /In the game/.test(x.game), 'A playing', 90000);
  await b.waitFor((x) => /In the game/.test(x.game), 'B playing', 90000);
  check('both in the match after the restart', true);
  log('restarting the login/lobby app mid-match');
  const restarted = ctl('restart-app', 'auth');   // returns once the new app is listening
  check('the login/lobby app restarted', /"ok": true/.test(restarted), restarted.trim());
  await waitHttp(ORIGIN + '/healthz', 200, 20000);   // through Nginx to the new app; was a fixed 6 s wait
  await b.back();
  // The restarted app rebuilds the lobby from browsers checking in again; whoever checks in
  // first has been in the (new) lobby longest and so is host. Either player may be host.
  s = await b.waitFor((x) => x.title === 'Match in progress' && x.roster.some((r) => /^Alice(HOST)?Playing/.test(r)), 'lobby rebuilt', 20000);
  check('after a login/lobby app restart, browsers rejoin by themselves with the same names; Alice still playing, Bob gathering and not Ready',
    s.roster.some((r) => /^Bob(HOST)?\(you\)Not ready/.test(r)) && s.roster.filter((r) => /HOST/.test(r)).length === 1, s.roster);
  await b.shot('s3-02-after-auth-restart');
  await a.back();
  s = await a.waitFor((x) => x.title === 'Gathering', 'gathering', 60000);
  check('gathering resumes', true, s.roster);
} catch (error) {
  check('scenario error', false, String(error.message || error));
  await a.shot('s3-error-a', 'failure').catch(() => {}); await b.shot('s3-error-b', 'failure').catch(() => {});
} finally {
  fs.writeFileSync(`${OUT}/s3.json`, JSON.stringify({ results, elapsed_s: Number(t()), A: a.gameLines(), B: b.gameLines() }, null, 1));
  fs.writeFileSync(`${OUT}/s3-console-A.txt`, a.lines.join('\n'));
  fs.writeFileSync(`${OUT}/s3-console-B.txt`, b.lines.join('\n'));
  await a.close(); await b.close();
  log(`${results.filter((r) => r.ok).length}/${results.length} passed`);
  if (!results.length || results.some((r) => !r.ok)) process.exitCode = 1;
}
