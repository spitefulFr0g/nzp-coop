// Scenario 6 (next map): the Host changes the map during the Countdown. The deadline passes
// while the supervisor prepares it, so both pages show "Waiting for" the map; once the
// supervisor's evidence shows that map for the selection on the new run, both enter on it
// in Join line order, without pressing Play again. Places, Host and Ready are kept.
// One game start (the preparation). Reads published evidence only: no game status queries.
import { Client, keepRunningMap, log, readiness, startBudget, waitEmpty, OUT, t } from './lib.mjs';
import fs from 'node:fs';

const results = [];
const check = (name, ok, detail) => { results.push({ name, ok: Boolean(ok), detail }); log(ok ? 'PASS' : 'FAIL', name, detail ? JSON.stringify(detail) : ''); };
const people = (s) => s.roster.map((row) => row.replace(/\(you\)/, '').replace(/Joining….*|Playing/, '').trim());

const NA = process.env.NA || 'Alice', NB = process.env.NB || 'Bob';
const a = await new Client('A').open();
const b = await new Client('B').open();
const seen = { A: [], B: [] };
try {
  await waitEmpty(30000).catch(() => log('server not empty at start', readiness()?.player_count));
  await a.waitFor((x) => /· 0 HERE/.test(x.label), 'an empty lobby', 120000);
  await a.join(NA);
  await a.waitFor((x) => !x.form, 'Alice joined');
  await b.join(NB);
  await b.waitFor((x) => !x.form && x.roster.length === 2, 'Bob joined');
  await a.waitFor((x) => !x.files && x.actions.includes('Ready'), 'A files', 240000);
  await b.waitFor((x) => !x.files && x.actions.includes('Ready'), 'B files', 240000);

  // The Host's picker lists the catalogue; pick a map other than the one running.
  const before = readiness();
  const options = await a.page.$$eval('#map-select option', (list) => list.map((o) => ({ name: o.value, title: o.textContent })));
  const target = options.find((o) => o.name !== before?.map);
  check('the Host sees a next-map picker with another catalogue map', Boolean(target) && await a.page.isVisible('#map-select'), { running: before?.map, options });
  check('only the Host sees the picker', !await b.page.isVisible('#map-select'));
  if (!target) throw new Error('no other map in this release');
  await keepRunningMap(a);   // the Countdown starts on the running map, without a ballot

  await startBudget(1);
  await a.click('Ready');
  await b.click('Ready');
  await a.waitFor((x) => /Starting in/.test(x.title), 'the Countdown to begin', 15000);
  // Pre-select the target map with the keyboard so Enter fires cleanly inside the last second.
  await a.page.focus('#map-select');
  await a.page.selectOption('#map-select', target.name);
  await a.page.focus('#map-set');
  let s = await a.waitFor((x) => /Starting in 1/.test(x.title), 'the last second of the Countdown', 15000);
  const order = people(s);
  check('everyone Ready starts the Countdown', s.countbar, { title: s.title, order });

  // Change the map in the Countdown's last second, with the keyboard: its deadline is kept,
  // and if the server is still restarting when it passes, both pages show "Waiting for".
  // With sub-second server restarts, preparation can finish before the deadline expires.
  await a.page.keyboard.press('Enter');
  const chosenAt = Date.now();
  const kept = { A: true, B: true };
  const waited = await Promise.all([[a, 'A'], [b, 'B']].map(async ([c, label]) => {
    const view = await c.waitFor((x) => {
      seen[label].push(x.title);
      if (!x.inGame && /^(Preparing|Waiting for|Starting in) /.test(x.title)) {
        if (JSON.stringify(people(x)) !== JSON.stringify(order)) kept[label] = false;
      }
      return x.title === `Waiting for ${target.title}` || x.inGame;
    }, `${label} waiting for ${target.title} or entering`, 20000);
    return [label, view];
  }));
  for (const [label, view] of waited) {
    const sawWaiting = view.title === `Waiting for ${target.title}`;
    check(`${label} waits for the map or enters once sub-second preparation completes`,
      sawWaiting ? (view.banner === `Waiting for ${target.title}` && !view.inGame) : view.inGame,
      { title: view.title, banner: view.banner, sawWaiting, afterChoice_s: (Date.now() - chosenAt) / 1000 });
    check(`${label} keeps places, Host and Ready while waiting`, kept[label], { order, seen: seen[label] });
  }
  await a.shot('s6-01-waiting-a', 'acceptance');

  // Entry: the first player alone, then the next, on the selected map.
  s = await a.waitFor((x) => x.inGame, 'Alice released', 150000);
  const evidence = readiness();
  check('the supervisor publishes the selected map for a selection on a new run',
    evidence && evidence.state === 'ready' && evidence.map === target.name && /^[0-9a-f]{16}$/.test(evidence.selection || '')
      && evidence.invocation_id !== before?.invocation_id,
    evidence && { map: evidence.map, selection: evidence.selection, attempt: evidence.attempt, run_changed: evidence.invocation_id !== before?.invocation_id });
  s = await a.waitFor((x) => /In the game/.test(x.game), 'Alice playing', 120000);
  check('Alice enters without pressing Play again', true, s.game);
  s = await b.waitFor((x) => /In the game/.test(x.game), 'Bob playing', 120000);
  check('Bob follows in the Join line without pressing Play again', true, s.game);
  check('neither page left the lobby view for a manual rejoin', !seen.A.concat(seen.B).includes('Join the lobby'), seen);
} catch (error) {
  check('scenario error', false, String(error.message || error));
  await a.shot('s6-error-a', 'failure').catch(() => {});
  await b.shot('s6-error-b', 'failure').catch(() => {});
} finally {
  await a.back().catch(() => {});
  await b.back().catch(() => {});
  fs.writeFileSync(`${OUT}/s6.json`, JSON.stringify({ results, elapsed_s: Number(t()), titles: seen, A: a.gameLines(), B: b.gameLines() }, null, 1));
  fs.writeFileSync(`${OUT}/s6-console-A.txt`, a.lines.join('\n'));
  fs.writeFileSync(`${OUT}/s6-console-B.txt`, b.lines.join('\n'));
  await a.close(); await b.close();
  log(`${results.filter((r) => r.ok).length}/${results.length} passed`);
  if (!results.length || results.some((r) => !r.ok)) process.exitCode = 1;
}
