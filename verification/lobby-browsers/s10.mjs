// Scenario 10 (next-Match acceptance): two browser profiles join in a recorded order, the
// first is Host, and both play a Match to Game Over. Twice, both finish seeing their result,
// mark Ready, and a different catalogue map is selected: first by the Host during the
// ballot, then through the next ballot. Both pages show the map and keep places, Host and Ready
// while it is prepared; the supervisor publishes that map for the new selection on a new run
// before anyone enters; the Countdown and Join line let both in, in order, without another
// Play action or a Lobby rejoin; and in the game each player's own engine lists the other
// player, runs the selected map and applies the player's input (shots fired and reloaded
// lower the reserve ammunition the server reports).
// Two game starts (the two preparations). Reads the supervisor's published files and the
// players' own consoles only: no game status queries.
import { Client, keepRunningMap, log, readiness, sleep, startBudget, waitEmpty, OUT, t } from './lib.mjs';
import { people, recordedFacts, keptFacts, resultSeenFirst, evidenceBeforeEntry, inOrder, automaticEntry, playerEvidence } from './acceptance.mjs';
import fs from 'node:fs';

const results = [];
const check = (name, ok, detail) => { results.push({ name, ok: Boolean(ok), detail }); log(ok ? 'PASS' : 'FAIL', name, detail ? JSON.stringify(detail) : ''); };
const judge = (name, { ok, detail }) => check(name, ok, detail);
const lineTime = (c, re, after = -Infinity) => {
  const l = c.lines.find((x) => Number(x.split(' ')[0]) > after && re.test(x));
  return l ? Number(l.split(' ')[0]) : null;
};
const count = (c, re, after) => c.lines.filter((x) => Number(x.split(' ')[0]) > after && re.test(x)).length;
const GO = /\[INFO\]: (Game over|Escaped) at round/;
const BACK = /\[launcher\] back to the lobby/;
const FRESH = /\[launcher\] fresh page for the next match/;
const NAVIGATED = / NAVIGATED /;
const CONNECTED = /Connected to wss?:\/\//;   // the engine writes "<url>: \rConnected to <url>"
const playing = (x) => x.inGame && /In the game/.test(x.game);

const NA = process.env.NA || 'Alice', NB = process.env.NB || 'Bob';
// The Host's map must end in Game Over for the ballot cycle to follow; not every catalogue map
// has zombies (weapon_test has none). The ballot comes last, so its winner can be any map.
const HOST_MAP = process.env.S10_HOST_MAP || 'nzp_warehouse';
const a = await new Client('A').open();
const b = await new Client('B').open();
const pages = [[a, 'A', NA, NB], [b, 'B', NB, NA]];

// The supervisor's published evidence over time: [start, end] of each read, in scenario seconds.
const samples = [];
let sampling = true;
const sampler = (async () => {
  while (sampling) {
    const start = Number(t());
    const r = readiness();
    samples.push({ start, end: Number(t()), run: r?.invocation_id ?? null, state: r?.state ?? null, map: r?.map ?? null,
      selection: r?.selection ?? null, players: r?.players ?? null, preparation: r?.preparation ?? null });
    await sleep(300);
  }
})();

// The engine's console, typed as text input: a key-down for each letter reaches the engine
// twice (as a key and as a character), text input once.
const sessions = new Map();
async function engineConsole(c, commands) {
  if (!sessions.has(c)) sessions.set(c, await c.ctx.newCDPSession(c.page));
  const cdp = sessions.get(c);
  const enter = { key: 'Enter', code: 'Enter', windowsVirtualKeyCode: 13 };
  await c.page.focus('#game-canvas');
  await c.page.keyboard.press('Backquote');
  await sleep(400);
  for (const command of commands) {
    for (const ch of command) await cdp.send('Input.dispatchKeyEvent', { type: 'char', text: ch, key: ch });
    await cdp.send('Input.dispatchKeyEvent', { type: 'rawKeyDown', ...enter });
    await cdp.send('Input.dispatchKeyEvent', { type: 'keyUp', ...enter });
    await sleep(500);
  }
  await c.page.keyboard.press('Backquote');
  await sleep(300);
}

// The player at the controls, as soon as the player is in (an idle player is downed within
// about a minute): the map, then three shots and a reload, read back as the reserve
// ammunition. Shots come from a key the player binds to +attack: a click on the canvas
// takes the pointer lock and full-window view, after which this host answered the console
// 15-34 s late. `first` runs before that (Bob's "users", Alice already being in).
async function control(c, first = []) {
  const ammo = () => c.lines.map((l) => /s10-ammo:(\d+)$/.exec(l)?.[1]).filter(Boolean).map(Number);
  await engineConsole(c, [...first, 'bind f +attack', 'mapname', 'echo s10-ammo:$ammo']);
  const before = ammo().at(-1);
  for (let attempt = 0; attempt < 2 && !(ammo().at(-1) < before); attempt++) {
    await c.page.focus('#game-canvas');
    for (let i = 0; i < 3; i++) { await c.page.keyboard.down('f'); await sleep(120); await c.page.keyboard.up('f'); await sleep(450); }
    await c.page.keyboard.press('r');
    await sleep(3000);
    await engineConsole(c, ['echo s10-ammo:$ammo']);
  }
  log(`${c.label}: control checked`, ammo().slice(-3));
}

// Both pages after a Match ends: the result shown, the Lobby, Ready, then a different map
// selected (`how`: ballot or host), prepared, and both admitted on it. `since`: when the
// Match being played began, on the run now running (scenario seconds).
async function nextMatch(how, cycle, since) {
  const old = readiness();
  const oldPreparation = old?.preparation ?? null;
  log(`${cycle}: both playing on ${old?.map}; waiting for Game Over (idle)`);
  const end = Date.now() + 360000;
  while (Date.now() < end && (lineTime(a, BACK, since) === null || lineTime(b, BACK, since) === null)) await sleep(250);
  const seen = { A: lineTime(a, GO, since), B: lineTime(b, GO, since) };
  const back = { A: lineTime(a, BACK, since), B: lineTime(b, BACK, since) };
  if (back.A === null || back.B === null) throw new Error(`${cycle}: Game Over not finished on both pages: ${JSON.stringify({ seen, back })}`);

  // Ready for the next Match; places, Host and Ready recorded.
  await a.waitFor((x) => !x.inGame && x.actions.includes('Ready'), 'A gathering', 20000);
  await b.waitFor((x) => !x.inGame && x.actions.includes('Ready'), 'B gathering', 20000);
  await startBudget(1);
  await a.click('Ready');
  await b.click('Ready');
  const s = await a.waitFor((x) => x.roster.length === 2 && x.roster.every((r) => /✓ Ready/.test(r)), 'both Ready', 10000);
  const facts = people(s.roster);
  judge(`${cycle}: places, Host and Ready recorded before preparation`, recordedFacts(facts, [NA, NB]));

  // A different catalogue map: everyone Ready opens the ballot; it is settled by votes or by the Host.
  for (const [c, label] of pages) await c.waitFor((x) => x.title === 'Voting for the next map', `${label} sees the ballot`, 10000);
  const openedAt = Number(t());
  let target;
  if (how === 'ballot') {
    const offered = await a.page.$$eval('#ballot:not([hidden]) .ballot-option', (list) => list.map((n) => ({ name: n.dataset.map, title: n.querySelector('.ballot-name')?.textContent || '' })));
    target = offered.find((o) => o.name !== old?.map);
    check(`${cycle}: the ballot offers a map other than the one just played`, Boolean(target), { running: old?.map, offered });
    if (!target) throw new Error('no other map on the ballot');
    for (const [c] of pages) {
      await c.page.focus(`.ballot-option[data-map="${target.name}"]`);
      await c.page.keyboard.press('Enter');
    }
  } else {
    const options = await a.page.$$eval('#map-select option', (list) => list.map((o) => ({ name: o.value, title: o.textContent })));
    target = options.find((o) => o.name === HOST_MAP && o.name !== old?.map) || options.find((o) => o.name !== old?.map);
    check(`${cycle}: the Host's picker offers a catalogue map other than the one just played`, Boolean(target), { running: old?.map, options });
    if (!target) throw new Error('no other map in this release');
    await a.page.selectOption('#map-select', target.name);
    await a.page.focus('#map-set');
    await a.page.keyboard.press('Enter');
  }
  const chosenAt = Number(t());
  log(`${cycle}: ${target.name} chosen (${how})`);

  // While it is prepared and then counted down: what both pages show. Each player takes the
  // controls as soon as it is in; once both are in, each engine lists the players.
  const views = [];
  const titles = { A: [], B: [] };
  const mark = { A: a.lines.length, B: b.lines.length };
  const entered = pages.map(([c, label]) => c.waitFor((x) => {
    if (titles[label].at(-1) !== x.title) titles[label].push(x.title);
    if (!x.inGame) views.push({ label, t: Number(t()), title: x.title, map: x.map, form: x.form, roster: people(x.roster) });
    return playing(x);
  }, `${label} in the next Match`, 240000));
  const firstIn = entered[0].then(() => control(a));
  const secondIn = entered[1].then(() => control(b, ['users']));
  await Promise.all([secondIn, Promise.all([firstIn, entered[1]]).then(() => engineConsole(a, ['users']))]);
  for (const [c, label, self, other] of pages) {
    await c.shot(`s10-${cycle}-playing-${label}`, 'acceptance');
    judge(`${cycle}: ${self} controls a character on ${target.name} and ${other} is in the same game`,
      playerEvidence(c.lines.slice(mark[label]), { self, other, map: target.name }));
  }
  if (how === 'host') {
    const closed = views.find((v) => v.t >= chosenAt && v.title !== 'Voting for the next map');
    check(`${cycle}: the Host's choice ends the ballot at once`, closed && closed.t - openedAt < 6, { openedAt, closedAt: closed?.t });
  }

  const preparing = views.filter((v) => /^(Preparing|Waiting for) /.test(v.title));
  const named = (title) => title === `Preparing ${target.title}` || title === `Waiting for ${target.title}`;
  // Sub-second preparation can finish before the non-Host's next poll, jumping straight
  // from the ballot to Countdown; any Preparing/Waiting view must still name target.title,
  // and both pages must show target.title before entry.
  const sawSelected = (label) => views.some(
    (v) => v.label === label && (named(v.title) || (/^Starting in /.test(v.title) && (v.map || '').includes(target.title))),
  );
  check(`${cycle}: both pages show ${target.title} while it is prepared`,
    ['A', 'B'].every(sawSelected) && preparing.every((v) => named(v.title)),
    { titles, preparing: preparing.length });
  judge(`${cycle}: both pages keep places, Host and Ready while it is prepared and counted down`,
    keptFacts(views.filter((v) => /^(Preparing|Waiting for|Starting in) /.test(v.title)), facts));

  // Entry: the release, the connections and the evidence the supervisor published before it.
  const fresh = { A: lineTime(a, FRESH, chosenAt), B: lineTime(b, FRESH, chosenAt) };
  const entry = Math.min(...Object.values(fresh).map((x) => (x === null ? Infinity : x)));
  judge(`${cycle}: the supervisor published ${target.name} for the new selection on a new run before entry`,
    evidenceBeforeEntry(samples, { map: target.name, run: old?.invocation_id, selection: old?.selection, entry, from: chosenAt }));
  const connected = { [NA]: lineTime(a, CONNECTED, chosenAt), [NB]: lineTime(b, CONNECTED, chosenAt) };
  judge(`${cycle}: the Join line admits both in the recorded order`, inOrder(connected, [NA, NB]));
  judge(`${cycle}: both entered automatically, without another Play action or a Lobby rejoin`,
    automaticEntry(views, fresh, { A: count(a, FRESH, chosenAt), B: count(b, FRESH, chosenAt) },
      { navigated: { A: lineTime(a, NAVIGATED, fresh.A ?? Infinity), B: lineTime(b, NAVIGATED, fresh.B ?? Infinity) } }));

  // The old server untouched until both had finished seeing the result.
  judge(`${cycle}: both finished seeing Game Over before preparation disturbed the old server`,
    resultSeenFirst(samples, { run: old?.invocation_id, preparation: oldPreparation, seen, back, from: since }));

  // The supervisor's own record of the Match: the selected map with both players. Its player
  // list refreshes every 15 s while ready.
  const both = (x) => x.start >= entry && x.state === 'ready' && x.map === target.name && [NA, NB].every((n) => x.players?.includes(n));
  for (const until = Date.now() + 20000; Date.now() < until && !samples.some(both);) await sleep(500);
  const listed = samples.find(both);
  check(`${cycle}: the supervisor publishes ${target.name} with both players in the Match`, Boolean(listed), listed ?? samples.at(-1));
  return entry;   // the next Match's lines and evidence start here
}

try {
  await waitEmpty(30000).catch(() => log('server not empty at start', readiness()?.player_count));
  await a.waitFor((x) => /· 0 HERE/.test(x.label), 'an empty lobby', 120000);
  await a.join(NA);
  await a.waitFor((x) => !x.form, `${NA} joined`);
  await b.join(NB);
  const s = await b.waitFor((x) => !x.form && x.roster.length === 2, `${NB} joined`);
  check('two profiles join in a recorded order; the first is Host',
    people(s.roster)[0].startsWith(`${NA}HOST`) && people(s.roster)[1].startsWith(NB), { roster: s.roster });
  await a.waitFor((x) => !x.files && x.actions.includes('Ready'), 'A files', 240000);
  await b.waitFor((x) => !x.files && x.actions.includes('Ready'), 'B files', 240000);

  // The first Match, on the map already running (no game start).
  await keepRunningMap(a);
  await a.click('Ready');
  await b.click('Ready');
  await a.waitFor(playing, `${NA} playing`, 120000);
  await b.waitFor(playing, `${NB} playing`, 120000);
  const second = await nextMatch('host', 'host', Number(t()));
  await nextMatch('ballot', 'ballot', second);
} catch (error) {
  check('scenario finished', false, String(error.message || error));
  await a.shot('s10-error-a', 'failure').catch(() => {});
  await b.shot('s10-error-b', 'failure').catch(() => {});
} finally {
  sampling = false;
  await sampler.catch(() => {});
  await a.back().catch(() => {});
  await b.back().catch(() => {});
  const kept = /INFO|STATS|launcher|NAVIGATED|LOADED|Connected|joined|s10-ammo|mapname|total users/;
  fs.writeFileSync(`${OUT}/s10.json`, JSON.stringify({ results, elapsed_s: Number(t()), samples: samples.slice(-2000),
    A: a.lines.filter((l) => kept.test(l)).slice(-150), B: b.lines.filter((l) => kept.test(l)).slice(-150) }, null, 1));
  for (const cdp of sessions.values()) await cdp.detach().catch(() => {});
  await a.close(); await b.close();
  log(`${results.filter((r) => r.ok).length}/${results.length} passed`);
  if (!results.length || results.some((r) => !r.ok)) process.exitCode = 1;
}
