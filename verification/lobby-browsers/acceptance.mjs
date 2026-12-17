// Judgements for the next-Match acceptance scenario (s10), on what it recorded: roster rows,
// the supervisor's published readiness read over time, console lines and timestamps.
// No imports, no environment: unit-tested in verification/tests/test_acceptance.mjs.
// Each returns { ok, detail } so the scenario can record the detail as evidence.

// A roster row without "(you)" or the in-game suffix: the name, HOST, and Ready status.
export const people = (roster) => roster.map((row) => row.replace(/\(you\)/, '').replace(/Joining….*|Playing/, '').trim());

// Places (rows in join order), Host (the first player only) and Ready (everyone).
export function recordedFacts(rows, names) {
  const ok = rows.length === names.length
    && names.every((name, i) => rows[i].startsWith(name))
    && rows.every((row, i) => /HOST/.test(row.slice(names[i].length)) === (i === 0))
    && rows.every((row) => /✓ Ready/.test(row) && !/Not ready/.test(row));
  return { ok, detail: { rows, names } };
}

// views: [{ label, t, roster: people(...) }] taken while preparation ran.
export function keptFacts(views, facts) {
  const changed = views.filter((v) => JSON.stringify(v.roster) !== JSON.stringify(facts));
  return { ok: views.length > 0 && changed.length === 0, detail: { views: views.length, facts, changed: changed.slice(0, 5) } };
}

// One view of the Lobby, { title, roster: people(...) }, from the recorded facts until the
// page is in the game. While the map is prepared and counted down the rows are the facts
// exactly. Once entry starts a row's "✓ Ready" gives way to the entry status (which people()
// strips), so each row is then its fact or the same place and Host without it.
const PREPARING = /^(Preparing|Waiting for|Starting in) /;
export function placesKept(view, facts) {
  const rows = view.roster;
  if (rows.length !== facts.length) return false;
  if (PREPARING.test(view.title)) return rows.every((row, i) => row === facts[i]);
  return rows.every((row, i) => row === facts[i] || row === facts[i].replace(/✓ Ready$/, ''));
}

// samples: [{ start, end, run, state, preparation }] in scenario seconds; seen/back: per page,
// when it logged Game Over and when it left the result for the Lobby. Every read that ended
// before both pages had left (less `margin` for console delivery) must show the old run
// ready with no new preparation, at least three of them during the display, and the first
// disturbed read must start after that. Each page must have shown the result for ~4 s.
export function resultSeenFirst(samples, { run, preparation, seen, back, from = 0, margin = 0.25, shownFor = 3.9 }) {
  const pages = Object.keys(seen);
  const shown = pages.every((p) => Number.isFinite(seen[p]) && Number.isFinite(back[p]) && Number((back[p] - seen[p]).toFixed(6)) >= shownFor);
  const finished = Math.max(...pages.map((p) => (Number.isFinite(back[p]) ? back[p] : Infinity)));
  const lastSeen = Math.max(...pages.map((p) => (Number.isFinite(seen[p]) ? seen[p] : Infinity)));
  const intact = (x) => x.run === run && x.state === 'ready';
  const unrequested = (x) => JSON.stringify(x.preparation ?? null) === JSON.stringify(preparation ?? null);
  const observed = samples.filter((x) => x.start >= from && x.run !== null);
  const before = observed.filter((x) => x.end <= finished - margin);
  const display = before.filter((x) => x.start >= lastSeen);
  const firstOther = observed.find((x) => !intact(x) || !unrequested(x));
  const ok = shown && Number.isFinite(finished) && before.length > 0 && display.length >= 3
    && before.every((x) => intact(x) && unrequested(x)) && Boolean(firstOther) && firstOther.start > finished - margin;
  return { ok, detail: { seen, back, finished, reads: before.length, displayReads: display.length,
    lastIntact: before.at(-1) ?? null, firstDisturbed: firstOther ?? null } };
}

// The first read after the choice (`from`) showing `map` ready for a new selection on a new
// run, published before `entry` and unchanged until then.
export function evidenceBeforeEntry(samples, { map, run, selection, entry, from = -Infinity }) {
  const fresh = (x) => x.start >= from && x.state === 'ready' && x.map === map && /^[0-9a-f]{16}$/.test(x.selection || '')
    && x.selection !== selection && x.run !== run;
  const first = samples.find(fresh);
  const until = first ? samples.filter((x) => x.start >= first.start && Number.isFinite(entry) && x.end <= entry) : [];
  const steady = until.every((x) => x.state === first.state && x.map === first.map && x.selection === first.selection && x.run === first.run);
  const ok = Boolean(first) && Number.isFinite(entry) && first.end <= entry && steady;
  return { ok, detail: first ? { map: first.map, selection: first.selection, run_changed: first.run !== run,
    publishedAt: first.end, entry, readsUntilEntry: until.length, steady } : { map: null, entry } };
}

// times: { name: seconds } of entering the game; strictly in the recorded order.
export function inOrder(times, order) {
  const at = order.map((name) => times[name]);
  const ok = at.every(Number.isFinite) && at.every((x, i) => i === 0 || x > at[i - 1]);
  return { ok, detail: { order, times } };
}

// views: [{ label, t, title, form }] of each page until it played; fresh: when each page
// logged its automatic reload; reloads: how many it logged; navigated: when that reload
// navigated (unloading the old page can take many seconds). Entry is automatic when each
// page reloaded once, and the join form (the new page's first view) showed only between
// the reload and `grace` seconds after it navigated.
export function automaticEntry(views, fresh, reloads, { navigated = {}, grace = 5 } = {}) {
  const labels = Object.keys(fresh);
  const prompts = views.filter((v) => v.form || v.title === 'Join the lobby');
  const until = (label) => (Number.isFinite(navigated[label]) ? navigated[label] : fresh[label]) + grace;
  const stray = prompts.filter((v) => !(Number.isFinite(fresh[v.label]) && v.t >= fresh[v.label] && v.t <= until(v.label)));
  const ok = labels.every((l) => Number.isFinite(fresh[l]) && reloads[l] === 1) && stray.length === 0;
  return { ok, detail: { fresh, navigated, reloads, prompts: prompts.length, stray: stray.slice(0, 5) } };
}

const text = (line) => line.replace(/^\d+(?:\.\d+)? /, '');

// From a player's console: the engine's own scoreboard ("users"), the map it runs
// ("mapname") and its reserve ammunition before and after firing and reloading
// ("echo s10-ammo:$ammo"), which only drops if the server applied the player's input.
export function playerEvidence(lines, { self, other, map }) {
  const body = lines.map(text);
  const users = [];
  const header = body.findLastIndex((l) => /^userid\s+frags\s+name$/.test(l));
  if (header >= 0) {
    for (const l of body.slice(header + 1)) {
      if (/total users$/.test(l)) break;
      const m = /^\s*\d+\s+-?\d+\s+(.+)$/.exec(l);
      if (m) users.push(m[1]);
    }
  }
  const mapname = body.map((l) => /^"mapname" is "(.*)"$/.exec(l)?.[1]).filter((x) => x !== undefined).at(-1) ?? null;
  const ammo = body.map((l) => /^s10-ammo:(\d+)$/.exec(l)?.[1]).filter(Boolean).map(Number);
  const ok = users.includes(self) && users.includes(other) && mapname === map
    && ammo.length >= 2 && ammo.at(-1) < ammo[0];
  return { ok, detail: { users, mapname, ammo } };
}
