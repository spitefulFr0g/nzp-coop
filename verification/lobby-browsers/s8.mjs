// Scenario 8 (map ballot): two players mark Ready, which opens the seven-second ballot
// between two catalogue maps. Both vote from the keyboard (Bob changes his vote), the
// ballot closes on its deadline, and both enter on the winner in Join line order without
// pressing Play again. At most one game start (preparing the winner, when it isn't the
// running map). Reads published evidence only: no game status queries.
import { Client, log, readiness, startBudget, waitEmpty, waitEvidence, OUT, t } from './lib.mjs';
import fs from 'node:fs';

const results = [];
const check = (name, ok, detail) => { results.push({ name, ok: Boolean(ok), detail }); log(ok ? 'PASS' : 'FAIL', name, detail ? JSON.stringify(detail) : ''); };
const people = (s) => s.roster.map((row) => row.replace(/\(you\)/, '').replace(/Joining….*|Playing/, '').trim());
const ballot = (c) => c.page.$$eval('#ballot:not([hidden]) .ballot-option', (list) => list.map((n) => ({
  map: n.dataset.map, title: n.querySelector('.ballot-name')?.textContent || '', pressed: n.getAttribute('aria-pressed'),
  votes: n.querySelector('.ballot-votes')?.textContent || '', picture: Boolean(n.querySelector('img'))
})));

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
  const before = readiness();

  // Everyone Ready opens the ballot on both pages.
  await startBudget(1);
  await a.click('Ready');
  await b.click('Ready');
  const openedAt = Date.now();
  let s;
  for (const [c, label] of [[a, 'A'], [b, 'B']]) {
    s = await c.waitFor((x) => x.title === 'Voting for the next map', `${label} sees the ballot`, 10000);
  }
  const order = people(s);
  const offered = await ballot(a);
  const offeredB = await ballot(b);
  check('everyone Ready opens a ballot of two distinct catalogue maps on both pages',
    offered.length === 2 && offered[0].map !== offered[1].map && offered.every((c) => c.title)
      && JSON.stringify(offered.map((c) => c.map)) === JSON.stringify(offeredB.map((c) => c.map)),
    { A: offered, B: offeredB, running: before?.map });
  // Prefer a map other than the running one, so the winner really is prepared.
  const target = offered.find((c) => c.map !== before?.map) || offered[0];
  const other = offered.find((c) => c.map !== target.map);

  // Votes from the keyboard: Bob votes the other map with Enter, then changes to target with Space;
  // both pages mark and count his vote before Alice casts the deciding vote (closing the ballot early).
  await b.page.focus(`.ballot-option[data-map="${other.map}"]`);
  await b.page.keyboard.press('Enter');
  await b.page.waitForSelector(`.ballot-option[data-map="${other.map}"][aria-pressed="true"]`, { timeout: 5000 });
  await b.page.focus(`.ballot-option[data-map="${target.map}"]`);
  await b.page.keyboard.press('Space');
  await b.page.waitForSelector(`.ballot-option[data-map="${target.map}"][aria-pressed="true"]`, { timeout: 5000 });
  await a.page.waitForFunction((map) => /1 vote\b/.test(document.querySelector(`.ballot-option[data-map="${map}"] .ballot-votes`)?.textContent || ''),
    target.map, { timeout: 5000 }).catch(() => {});
  const nowB = await ballot(b);
  const mineB = nowB.find((x) => x.map === target.map);
  check("B's vote is marked and counted", mineB?.pressed === 'true' && /Your vote · 1 vote/.test(mineB.votes)
    && nowB.find((x) => x.map === other.map)?.pressed === 'false', nowB);
  const nowA = await ballot(a);
  const seenA = nowA.find((x) => x.map === target.map);
  check("A sees B's changed vote counted", seenA?.pressed === 'false' && /1 vote\b/.test(seenA.votes), nowA);
  await a.shot('s8-01-ballot-a', 'acceptance');

  // Alice votes target with Enter: all gathering members have voted, so the ballot closes early.
  await a.page.focus(`.ballot-option[data-map="${target.map}"]`);
  await a.page.keyboard.press('Enter');

  // The server closes the ballot early once everyone has voted; both pages show the winner.
  let maxClose = 0;
  for (const [c, label] of [[a, 'A'], [b, 'B']]) {
    s = await c.waitFor((x) => { seen[label].push(x.title); return x.title !== 'Voting for the next map'; }, `${label} after the ballot`, 15000);
    const closedAfter = (Date.now() - openedAt) / 1000;
    maxClose = Math.max(maxClose, closedAfter);
    check(`${label} sees the winner once the ballot closes`,
      [`Preparing ${target.title}`, `Waiting for ${target.title}`].includes(s.title) || /Starting in/.test(s.title) || s.inGame,
      { title: s.title, banner: s.banner, closedAfter_s: closedAfter });
    check(`${label} keeps places, Host and Ready through the ballot`, JSON.stringify(people(s)) === JSON.stringify(order), { order, now: people(s) });
  }
  check('the ballot closes early once everyone has voted', maxClose < 6, { seconds: maxClose });

  // Entry on the winner: the supervisor's evidence first, then both players in the game.
  const evidence = await waitEvidence((r) => r.state === 'ready' && r.map === target.map && /^[0-9a-f]{16}$/.test(r.selection || '')
    && r.selection !== before?.selection, `the winner ${target.map} confirmed for a new selection`, 150000);
  check('the supervisor publishes the winning map for the Lobby selection',
    target.map === before?.map || evidence.invocation_id !== before?.invocation_id,
    { map: evidence.map, selection: evidence.selection, run_changed: evidence.invocation_id !== before?.invocation_id });
  s = await a.waitFor((x) => { seen.A.push(x.title); return /In the game/.test(x.game); }, 'Alice playing', 150000);
  check('Alice enters on the winner without pressing Play again', true, s.game);
  s = await b.waitFor((x) => { seen.B.push(x.title); return /In the game/.test(x.game); }, 'Bob playing', 120000);
  check('Bob follows in the Join line without pressing Play again', true, s.game);
  check('the game still runs the winner once both are in', readiness()?.map === target.map, { map: readiness()?.map });
  check('neither page left the lobby view for a manual rejoin', !seen.A.concat(seen.B).includes('Join the lobby'),
    { A: [...new Set(seen.A)], B: [...new Set(seen.B)] });
  await a.shot('s8-02-playing-a', 'acceptance');
} catch (error) {
  check('scenario error', false, String(error.message || error));
  await a.shot('s8-error-a', 'failure').catch(() => {});
  await b.shot('s8-error-b', 'failure').catch(() => {});
} finally {
  await a.back().catch(() => {});
  await b.back().catch(() => {});
  fs.writeFileSync(`${OUT}/s8.json`, JSON.stringify({ results, elapsed_s: Number(t()), titles: seen, A: a.gameLines(), B: b.gameLines() }, null, 1));
  fs.writeFileSync(`${OUT}/s8-console-A.txt`, a.lines.join('\n'));
  fs.writeFileSync(`${OUT}/s8-console-B.txt`, b.lines.join('\n'));
  await a.close(); await b.close();
  log(`${results.filter((r) => r.ok).length}/${results.length} passed`);
  if (!results.length || results.some((r) => !r.ok)) process.exitCode = 1;
}
