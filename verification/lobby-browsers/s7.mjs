// Scenario 7 (staged map): the Host steps out of a live Match to the Lobby, chooses another
// map (staged for the next Match: the running one keeps its map and run) and drops back in.
// Both players reach Game Over. The old server must still be running, untouched, after both
// pages have finished showing Game Over; only then is it prepared on the staged map. Both
// then enter that map in Join line order, keeping their places and Host.
// One game start (the preparation). Reads the supervisor's published files only: no game
// status queries.
import { Client, keepRunningMap, log, readiness, sleep, startBudget, waitEmpty, deltaSeconds, withinBounds, OUT, t } from './lib.mjs';
import fs from 'node:fs';
import { people, placesKept, automaticEntry } from './acceptance.mjs';

const results = [];
const check = (name, ok, detail) => { results.push({ name, ok: Boolean(ok), detail }); log(ok ? 'PASS' : 'FAIL', name, detail ? JSON.stringify(detail) : ''); };
const lineTime = (c, re, after = -Infinity) => {
  const l = c.lines.find((x) => Number(x.split(' ')[0]) > after && re.test(x));
  return l ? Number(l.split(' ')[0]) : null;
};
const count = (c, re, after) => c.lines.filter((x) => Number(x.split(' ')[0]) > after && re.test(x)).length;
const GO = /\[INFO\]: (Game over|Escaped) at round/;
const BACK = /\[launcher\] back to the lobby/;
const FRESH = /\[launcher\] fresh page for the next match/;
const NAVIGATED = / NAVIGATED /;

const NA = process.env.NA || 'Alice', NB = process.env.NB || 'Bob';
const a = await new Client('A').open();
const b = await new Client('B').open();
// The supervisor's published evidence over time: [start, end] of each read, in scenario seconds.
const samples = [];
let sampling = true;
const sampler = (async () => {
  while (sampling) {
    const start = Number(t());
    const r = readiness();
    samples.push({ start, end: Number(t()), run: r?.invocation_id ?? null, state: r?.state ?? null, map: r?.map ?? null,
      players: r?.player_count ?? null, preparation: r?.preparation ?? null });
    await sleep(300);
  }
})();
const titles = { A: [], B: [] };
try {
  await waitEmpty(30000).catch(() => log('server not empty at start', readiness()?.player_count));
  await startBudget(1);
  await a.waitFor((x) => /· 0 HERE/.test(x.label), 'an empty lobby', 120000);
  await a.join(NA);
  await a.waitFor((x) => !x.form, 'Alice joined');
  await b.join(NB);
  await b.waitFor((x) => !x.form && x.roster.length === 2, 'Bob joined');
  await a.waitFor((x) => !x.files && x.actions.includes('Ready'), 'A files', 240000);
  await b.waitFor((x) => !x.files && x.actions.includes('Ready'), 'B files', 240000);
  const options = await a.page.$$eval('#map-select option', (list) => list.map((o) => ({ name: o.value, title: o.textContent })));

  // The first Match, on the map already running.
  await keepRunningMap(a);   // the map ballot has its own scenario (s8)
  await a.click('Ready');
  await b.click('Ready');
  await a.waitFor((x) => x.inGame && /In the game/.test(x.game), 'Alice playing', 120000);
  await b.waitFor((x) => x.inGame && /In the game/.test(x.game), 'Bob playing', 120000);
  const old = readiness();
  const target = options.find((o) => o.name !== old?.map);
  if (!target) throw new Error('no other map in this release');

  // The Host steps out to the Lobby (Bob keeps playing) and stages the next map.
  await a.back();
  let s = await a.waitFor((x) => /Match in progress/.test(x.panel) && x.actions.some((y) => /Drop in/.test(y)), 'Alice back in the Lobby during the Match', 60000);
  check('the Host sees the picker during a live Match', await a.page.isVisible('#map-select'), { panel: s.panel });
  await a.page.selectOption('#map-select', target.name);
  await a.page.focus('#map-set');
  await a.page.keyboard.press('Enter');
  s = await a.waitFor((x) => x.panel.includes(`Next match: ${target.title}`), 'the staged map shown', 15000);
  const stagedAt = Number(t());
  await sleep(4000);   // long enough for a preparation, had one been sent, to show
  const staged = readiness();
  check('a choice during the live Match is staged: the running server keeps its run and map',
    staged?.invocation_id === old?.invocation_id && staged?.map === old?.map && staged?.state === 'ready'
      && JSON.stringify(staged?.preparation ?? null) === JSON.stringify(old?.preparation ?? null),
    { panel: s.panel, running: staged?.map, preparation: staged?.preparation ?? null });
  check('Bob plays on undisturbed', (await b.state()).inGame);

  // The Host drops back in to the running Match while the other map is staged.
  await a.waitFor((x) => x.actions.includes('Drop in →'), 'Drop in available', 240000);
  await a.click('Drop in →');
  s = await a.waitFor((x) => x.inGame && /In the game/.test(x.game), 'Alice dropped back in', 120000);
  check('Drop in joins the running Match while another map is staged', readiness()?.invocation_id === old?.invocation_id, s.game);

  // Game Over for both (idle players are downed by zombies).
  log('both playing; waiting for Game Over (idle)');
  const end = Date.now() + 360000;
  while (Date.now() < end && (lineTime(a, BACK) === null || lineTime(b, BACK) === null)) await sleep(250);
  const seen = { A: lineTime(a, GO), B: lineTime(b, GO) };
  const back = { A: lineTime(a, BACK), B: lineTime(b, BACK) };
  // Log times have 0.1 s resolution, so a 3.9 s display can read as 3.8 s on each side.
  check('both browsers saw Game Over and finished showing it', seen.A !== null && seen.B !== null && back.A !== null && back.B !== null
    && withinBounds(deltaSeconds(back.A, seen.A), { min: 3.8 })
    && withinBounds(deltaSeconds(back.B, seen.B), { min: 3.8 }), { seen, back });
  const finished = Math.max(back.A ?? Infinity, back.B ?? Infinity);

  // Preparation, then entry on the staged map.
  await a.waitFor((x) => x.actions.includes('Ready'), 'A gathering', 20000);
  await b.waitFor((x) => x.actions.includes('Ready'), 'B gathering', 20000);
  const readyAt = Number(t());
  await a.click('Ready');
  await b.click('Ready');
  s = await a.waitFor((x) => x.roster.length === 2 && x.roster.every((r) => !/Not ready/.test(r)), 'both Ready', 10000);
  const order = people(s.roster);
  check('places and Host recorded before entry', order[0].startsWith(NA) && /HOST/.test(s.roster[0]), { order, roster: s.roster });
  const views = [];
  const enter = await Promise.all([[a, 'A'], [b, 'B']].map(([c, label]) => c.waitFor((x) => {
    if (titles[label].at(-1) !== x.title) titles[label].push(x.title);
    if (!x.inGame) views.push({ label, t: Number(t()), title: x.title, form: x.form });
    // Ready shows until entry starts; then the rows' status is the entry's (placesKept).
    if (!x.inGame && x.roster.length === 2 && !placesKept({ title: x.title, roster: people(x.roster) }, order)) {
      titles[label].push(`ORDER ${people(x.roster)}`);
    }
    return x.inGame && /In the game/.test(x.game);
  }, `${label} in the next Match`, 240000)));
  check('both enter the next Match without pressing Play again', enter.every((x) => x.inGame), titles);
  // Each page reloads once by itself for the Match; the reloaded page's first view is the
  // name form until it resumes the player, so the form may show only from the reload until
  // 5 s after it navigates (as in s10). Anywhere else it means the player was dropped.
  const fresh = { A: lineTime(a, FRESH, readyAt), B: lineTime(b, FRESH, readyAt) };
  const entry = automaticEntry(views, fresh, { A: count(a, FRESH, readyAt), B: count(b, FRESH, readyAt) },
    { navigated: { A: lineTime(a, NAVIGATED, fresh.A ?? Infinity), B: lineTime(b, NAVIGATED, fresh.B ?? Infinity) } });
  check('places and Host kept through preparation', !titles.A.concat(titles.B).some((x) => /^ORDER /.test(x)) && entry.ok,
    { titles, entry: entry.detail });
  const now = readiness();
  check('the supervisor runs the staged map on a new run, for a Lobby selection',
    now?.state === 'ready' && now.map === target.name && now.invocation_id !== old?.invocation_id && /^[0-9a-f]{16}$/.test(now.selection || ''),
    { map: now?.map, selection: now?.selection, attempt: now?.attempt });

  sampling = false;
  await sampler;
  // Reads that ended before both pages finished Game Over (less a margin for console
  // delivery) saw the state before then: the old run intact, and no request for the map.
  const intact = (x) => x.run === old?.invocation_id && x.state === 'ready';
  const unrequested = (x) => JSON.stringify(x.preparation) === JSON.stringify(old?.preparation ?? null);
  const before = samples.filter((x) => x.start >= stagedAt && x.end <= finished - 0.25 && x.run !== null);
  const display = before.filter((x) => x.start >= Math.max(seen.A ?? Infinity, seen.B ?? Infinity));
  const firstOther = samples.find((x) => x.start >= stagedAt && x.run !== null && !intact(x));
  const requested = samples.find((x) => x.preparation && x.preparation.map === target.name);
  check('no preparation was asked for while the Match ran or either page showed Game Over',
    Number.isFinite(finished) && before.length > 0 && before.every(unrequested),
    { finished, reads: before.length, firstRequestSeen: requested });
  check('the old server was untouched until both players had finished seeing Game Over',
    Number.isFinite(finished) && display.length >= 3 && before.every(intact) && firstOther && firstOther.start > finished - 0.25,
    { finished, displayReads: display.length, lastIntact: before.at(-1), firstDisrupted: firstOther });
} catch (error) {
  check('scenario finished', false, String(error.message || error));
  await a.shot('s7-error-a', 'failure').catch(() => {});
  await b.shot('s7-error-b', 'failure').catch(() => {});
} finally {
  sampling = false;
  await sampler.catch(() => {});
  await a.back().catch(() => {});
  await b.back().catch(() => {});
  fs.writeFileSync(`${OUT}/s7.json`, JSON.stringify({ results, elapsed_s: Number(t()), titles, samples: samples.slice(-400),
    A: a.lines.filter((l) => /INFO|launcher|NAVIGATED|LOADED|Connected/.test(l)).slice(-60),
    B: b.lines.filter((l) => /INFO|launcher|NAVIGATED|LOADED|Connected/.test(l)).slice(-60) }, null, 1));
  await a.close(); await b.close();
  log(`${results.filter((r) => r.ok).length}/${results.length} passed`);
  if (!results.length || results.some((r) => !r.ok)) process.exitCode = 1;
}
