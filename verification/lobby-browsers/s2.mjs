// Scenario 2: 4 players + a 5th. Start now with a not-Ready player, a 3-player join line,
// a Drop in queued behind the release, Match full at 4 (or Drop in at higher cap), a closed tab.
import { Client, keepRunningMap, log, sleep, readiness, sockets, waitEmpty, deltaSeconds, withinBounds, OUT, t } from './lib.mjs';
import fs from 'node:fs';

const results = [];
const check = (name, ok, detail) => { results.push({ name, ok: Boolean(ok), detail }); log(ok ? 'PASS' : 'FAIL', name, detail ? JSON.stringify(detail).slice(0, 600) : ''); };
const names = { A: 'Alice', B: 'Bob', C: 'Cara', D: 'Dana', E: 'Eve' };
const c = {};
for (const k of Object.keys(names)) c[k] = await new Client(k).open();
const timeline = [];
try {
  await waitEmpty(60000);
  await c.A.waitFor((x) => /· 0 HERE/.test(x.label), 'an empty lobby', 120000);
  const joinOrder = ['A', 'B', 'C', 'D'];
  for (let i = 0; i < joinOrder.length; i++) {
    const k = joinOrder[i];
    await c[k].join(names[k]);
    await c[k].waitFor(
      (x) => !x.form && x.roster.length >= i + 1 && x.roster.some((r) => r.startsWith(names[k])),
      `${k} joined in order`,
      15000
    );
  }
  // Idle players are downed by zombies; the closed-tab steps at the end need the match to
  // last about a minute after everyone spawns. That holds on the default map, Nacht der
  // Untoten, but not on Warehouse (Game Over 8 s after the close in one run).
  let s = await c.A.waitFor((x) => /NEXT MATCH/.test(x.map), 'the next map', 30000);
  check('precondition: the next match is on Nacht der Untoten', /Nacht der Untoten/.test(s.map), s.map);
  if (!/Nacht der Untoten/.test(s.map)) throw new Error('choose Nacht der Untoten in the owner panel and run again');
  for (const k of ['A', 'B', 'C', 'D']) await c[k].waitFor((x) => !x.form && !x.files && x.actions.length && !/Retry/.test(x.actions[0]), `${k} files`, 240000);
  log('all four downloaded');
  await keepRunningMap(c.A);   // Nacht der Untoten stays; the map ballot has its own scenario (s8)
  await c.B.click('Ready'); await c.C.click('Ready');
  await c.A.waitFor((x) => x.roster.filter((r) => /✓ Ready/.test(r)).length === 2, 'two ready');
  s = await c.A.state();
  check('no countdown while Alice and Dana are not Ready', !s.countbar, s.title);
  await c.A.click('Start now');
  s = await c.D.waitFor((x) => /Starting in/.test(x.title), 'Dana sees Start now countdown', 5000);
  check('Start now starts the countdown for everyone, Dana still not Ready', s.actions.includes('Ready'), s);
  await c.D.shot('s2-01-start-now-countdown');
  const t0 = Date.now();
  // Dana: match view, then Drop in during the release
  s = await c.D.waitFor((x) => x.title === 'Match in progress', 'Dana sees match running', 10000);
  check('a not-Ready player stays in the lobby with Drop in', s.actions.includes('Drop in →'), s);
  await c.D.click('Drop in');
  s = await c.D.waitFor((x) => /Joining after|in line/.test(x.title), 'Dana queued', 5000);
  check('Drop in during a release queues behind it', /Joining after|4th in line/.test(s.title), s);
  await c.D.shot('s2-02-dropin-queued');
  // Cara's page learns of the release on its next status poll; wait for it rather than reading once.
  s = await c.C.waitFor((x) => /3rd in line/.test(x.title), 'Cara 3rd in line', 5000).catch(() => c.C.state());
  check('Cara is 3rd in line', /3rd in line/.test(s.title), s);
  await c.C.shot('s2-03-third-in-line');
  // Wait for all four to spawn, then read the timeline from each browser's own console.
  for (const k of ['A', 'B', 'C', 'D']) await c[k].waitFor((x) => /In the game/.test(x.game), `${k} playing`, 150000);
  const first = (k, re) => { const l = c[k].lines.find((x) => re.test(x)); return l ? Number(l.split(' ')[0]) : null; };
  for (const k of ['A', 'B', 'C', 'D']) {
    timeline.push([k, 'engine start', first(k, /Starting Nazi Zombies/), 'connected', first(k, /Connected to wss?:/),
      'ach.dat', first(k, /COM_WriteFile: ach\.dat/), 'restart', first(k, /Issuing server restart/),
      'own join', first(k, new RegExp(`${names[k]} has joined the game`)),
      'spawned', first(k, new RegExp(`\\[INFO\\]: ${names[k]} spawned\\.`))]);
  }
  log('timeline', JSON.stringify(timeline));
  const starts = timeline.map((x) => x[2]);
  const connects = timeline.map((x) => x[4]);
  const ordered = starts.every((v, i) => i === 0 || v > starts[i - 1]);
  const gaps = connects.slice(1).map((v, i) => +deltaSeconds(v, connects[i]).toFixed(1));
  const aliceIn = Math.min(...[timeline[0][12], timeline[0][8], timeline[0][6] + 3].filter((v) => v !== null && !Number.isNaN(v)));
  const bobWait = +deltaSeconds(starts[1], aliceIn).toFixed(1);
  check('release order Alice, Bob, Cara, Dana; Bob only after Alice spawned; handshakes >= 1 s apart',
    ordered && withinBounds(bobWait, { min: -0.5, max: 4.999999 }) && gaps.every((g) => withinBounds(g, { min: 1 })), { bobWait, gaps, timeline });
  await c.A.shot('s2-04-alice-four-players');
  // A 5th player sees Match full when the cap is 4, or Drop in when the cap is higher (default 8).
  const cap = readiness()?.max_players || 8;
  await c.E.join('Eve');
  if (cap <= 4) {
    s = await c.E.waitFor((x) => x.title === 'Match in progress' && x.actions.some((a) => /Match full/.test(a)), 'Eve sees Match full', 30000);
    check('5th player sees Match full', new RegExp(`4/${cap}`).test(s.panel), s);
  } else {
    s = await c.E.waitFor((x) => x.title === 'Match in progress' && x.actions.some((a) => /Drop in/.test(a)), 'Eve sees Drop in on 8-player server', 30000);
    check(`5th player sees 4/${cap} playing and can Drop in`, new RegExp(`4/${cap}`).test(s.panel), s);
  }
  const fullShot = c.E.shot(cap <= 4 ? 's2-05-match-full' : 's2-05-fifth-player-open').catch(() => {});   // runs alongside the timed part
  // Readiness refreshes every 15 s; poll rather than sleep (idle players are downed within about a minute).
  let r = readiness();
  for (const end = Date.now() + 25000; Date.now() < end && !(r && r.player_count === 4); r = readiness()) await sleep(1000);
  check('server lists four players', r && r.player_count === 4, r && r.players);
  // Dana closes her tab
  const tClose = Date.now();
  await c.D.close();
  s = await c.E.waitFor((x) => !x.roster.some((row) => /^Dana/.test(row) && !/not in lobby/.test(row)), 'Dana dropped from lobby', 40000);
  check('closed tab leaves the lobby after its check-ins stop', true, { seconds: (Date.now() - tClose) / 1000, roster: s.roster });
  // Stop waiting as soon as the match ends: a Game Over before the slot frees means this
  // step could not be observed, which is reported as a failure, not a pass.
  if (cap <= 4) {
    s = await c.E.waitFor((x) => x.actions.includes('Drop in →') || x.title === 'Gathering', 'Eve can drop in, or the match ended', 90000);
    check('a slot frees once the server drops the closed tab', s.actions.includes('Drop in →'),
      { seconds: (Date.now() - tClose) / 1000, panel: s.panel, title: s.title,
        ...(s.actions.includes('Drop in →') ? {} : { note: 'the match ended (Game Over) before the slot was seen free; not observed' }) });
  } else {
    s = await c.E.waitFor((x) => new RegExp(`3/${cap}`).test(x.panel) || x.title === 'Gathering', 'server drops Dana (3 playing), or match ended', 90000);
    check('a slot frees once the server drops the closed tab', new RegExp(`3/${cap}`).test(s.panel),
      { seconds: (Date.now() - tClose) / 1000, panel: s.panel, title: s.title,
        ...(new RegExp(`3/${cap}`).test(s.panel) ? {} : { note: 'the match ended (Game Over) before the slot was seen free; not observed' }) });
  }
  await fullShot;
} catch (error) {
  check('scenario error', false, String(error.message || error));
  for (const k of Object.keys(c)) await c[k].shot(`s2-error-${k}`, 'failure').catch(() => {});
} finally {
  const lines = {};
  for (const k of Object.keys(c)) { lines[k] = c[k].gameLines(); fs.writeFileSync(`${OUT}/s2-console-${k}.txt`, c[k].lines.join('\n')); }
  fs.writeFileSync(`${OUT}/s2.json`, JSON.stringify({ results, elapsed_s: Number(t()), timeline, lines }, null, 1));
  for (const k of Object.keys(c)) await c[k].close();
  log(`${results.filter((r) => r.ok).length}/${results.length} passed`);
  if (!results.length || results.some((r) => !r.ok)) process.exitCode = 1;
}
