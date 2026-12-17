// The acceptance scenario's judgements (verification/lobby-browsers/acceptance.mjs) on
// recorded examples: no browser, no Docker.
// Run: node --test verification/tests/test_acceptance.mjs (test_browser_wait.py runs it with unittest).
import { test } from 'node:test';
import assert from 'node:assert/strict';
import {
  people, recordedFacts, keptFacts, placesKept, resultSeenFirst, evidenceBeforeEntry, inOrder, automaticEntry, playerEvidence
} from '../lobby-browsers/acceptance.mjs';

const OLD = { run: 'run-old', preparation: { map: 'ndu', selection: 'aaaaaaaaaaaaaaaa', attempt: 'x', state: 'ready' } };
const read = (start, extra = {}) => ({ start, end: start + 0.05, run: OLD.run, state: 'ready', map: 'ndu',
  selection: OLD.preparation.selection, preparation: OLD.preparation, ...extra });

test('places, Host and Ready are read from the roster rows', () => {
  assert.deepEqual(people(['AliceHOST(you)✓ Ready', 'BobJoining… 2nd', 'CaraPlaying']), ['AliceHOST✓ Ready', 'Bob', 'Cara']);
  assert.equal(recordedFacts(['AliceHOST✓ Ready', 'Bob✓ Ready'], ['Alice', 'Bob']).ok, true);
  assert.equal(recordedFacts(['Bob✓ Ready', 'AliceHOST✓ Ready'], ['Alice', 'Bob']).ok, false, 'joined in the other order');
  assert.equal(recordedFacts(['Alice✓ Ready', 'BobHOST✓ Ready'], ['Alice', 'Bob']).ok, false, 'the first player is not Host');
  assert.equal(recordedFacts(['AliceHOST✓ Ready', 'BobNot ready'], ['Alice', 'Bob']).ok, false, 'one is not Ready');
  assert.equal(recordedFacts(['AliceHOST✓ Ready'], ['Alice', 'Bob']).ok, false, 'one is missing');
});

test('the recorded facts must hold in every view taken during preparation, and there must be some', () => {
  const facts = ['AliceHOST✓ Ready', 'Bob✓ Ready'];
  const view = (label, roster) => ({ label, t: 1, roster });
  assert.equal(keptFacts([view('A', facts), view('B', facts)], facts).ok, true);
  assert.equal(keptFacts([], facts).ok, false);
  const changed = keptFacts([view('A', facts), view('B', ['BobHOST✓ Ready', 'Alice✓ Ready'])], facts);
  assert.equal(changed.ok, false);
  assert.deepEqual(changed.detail.changed.map((v) => v.label), ['B']);
});

test('while players enter, places and Host must hold; Ready may give way only to the entry status', () => {
  const facts = ['AliceHOST✓ Ready', 'Bob✓ Ready'];
  const view = (title, rows) => ({ title, roster: people(rows) });
  // Preparation and countdown: the recorded rows exactly, Ready included.
  assert.equal(placesKept(view('Starting in 3', ['AliceHOST(you)✓ Ready', 'Bob✓ Ready']), facts), true);
  assert.equal(placesKept(view('Preparing Nacht der Untoten', ['AliceHOST(you)✓ Ready', 'BobJoining… #2']), facts), false,
    'entering before the countdown ends');
  assert.equal(placesKept(view('Waiting for Nacht der Untoten', ['AliceHOST(you)✓ Ready', 'BobNot ready']), facts), false,
    'Ready lost during preparation');
  // Entry: each row is the recorded one, or the same place and Host now joining or playing.
  assert.equal(placesKept(view('Joining the match…', ['AliceHOST(you)Joining…', 'BobJoining… #2']), facts), true);
  assert.equal(placesKept(view('You’re next', ['AliceHOSTPlaying', 'Bob(you)✓ Ready']), facts), true);
  assert.equal(placesKept(view('You’re next', ['BobHOST(you)Joining…', 'AliceJoining… #2']), facts), false, 'Host moved');
  assert.equal(placesKept(view('You’re next', ['BobJoining…', 'AliceHOSTPlaying']), facts), false, 'places swapped');
  assert.equal(placesKept(view('You’re next', ['AliceHOSTPlaying', 'Bob(you)Not ready']), facts), false,
    'Ready lost while waiting to enter');
  assert.equal(placesKept(view('You’re next', ['AliceHOSTPlaying']), facts), false, 'a player is missing');
});

test('the old server must stay untouched until both pages have finished showing Game Over', () => {
  const seen = { A: 10, B: 10.2 }, back = { A: 14.1, B: 14.3 };
  const samples = [];
  for (let s = 5; s < 14; s += 0.3) samples.push(read(+s.toFixed(1)));
  samples.push(read(20, { run: 'run-new', state: 'starting', preparation: { ...OLD.preparation, map: 'nzp_warehouse' } }));
  const ok = resultSeenFirst(samples, { ...OLD, seen, back, from: 5 });
  assert.equal(ok.ok, true, JSON.stringify(ok.detail));
  // A preparation asked for while a page still showed Game Over.
  const early = samples.map((x) => (x.start >= 12 && x.start < 14 ? { ...x, preparation: { ...OLD.preparation, map: 'nzp_warehouse' } } : x));
  assert.equal(resultSeenFirst(early, { ...OLD, seen, back, from: 5 }).ok, false);
  // The old run stopped while a page still showed Game Over.
  const stopped = samples.map((x) => (x.start >= 12 && x.start < 14 ? { ...x, state: 'stopping' } : x));
  assert.equal(resultSeenFirst(stopped, { ...OLD, seen, back, from: 5 }).ok, false);
  // A page that never finished showing Game Over, or showed it too briefly.
  assert.equal(resultSeenFirst(samples, { ...OLD, seen, back: { A: 14.1, B: null }, from: 5 }).ok, false);
  assert.equal(resultSeenFirst(samples, { ...OLD, seen, back: { A: 11, B: 14.3 }, from: 5 }).ok, false);
  // Too few reads during the display to say anything.
  const sparse = samples.filter((x) => x.start < 10 || x.start >= 20);
  assert.equal(resultSeenFirst(sparse, { ...OLD, seen, back, from: 5 }).ok, false);
  // Exact 3.9 s difference on 0.1 s timestamps (172.7 - 168.8 = 3.8999999999999773 in IEEE-754).
  const floatSamples = [];
  for (let s = 165; s < 172.6; s += 0.3) floatSamples.push(read(+s.toFixed(1)));
  floatSamples.push(read(176, { run: 'run-new', state: 'starting', preparation: { ...OLD.preparation, map: 'loop' } }));
  assert.equal(resultSeenFirst(floatSamples, { ...OLD, seen: { A: 168.8, B: 168.8 }, back: { A: 172.8, B: 172.7 }, from: 165 }).ok, true);
});

test('supervisor evidence for the selected map on a new selection and run must precede entry', () => {
  const ready = { run: 'run-new', state: 'ready', map: 'nzp_warehouse', selection: 'bbbbbbbbbbbbbbbb' };
  const samples = [read(1), read(2, { run: 'run-new', state: 'starting', map: 'nzp_warehouse', selection: 'bbbbbbbbbbbbbbbb' }),
    read(3, ready), read(4, ready)];
  const want = { map: 'nzp_warehouse', run: OLD.run, selection: OLD.preparation.selection };
  const ok = evidenceBeforeEntry(samples, { ...want, entry: 3.5 });
  assert.equal(ok.ok, true, JSON.stringify(ok.detail));
  assert.equal(ok.detail.selection, 'bbbbbbbbbbbbbbbb');
  assert.equal(evidenceBeforeEntry(samples, { ...want, entry: 2.5 }).ok, false, 'entry before the evidence');
  assert.equal(evidenceBeforeEntry(samples, { ...want, map: 'ndu', entry: 9 }).ok, false, 'another map');
  // The old run, or the old selection, is not evidence for the new choice.
  assert.equal(evidenceBeforeEntry([read(1), read(3, { ...ready, run: OLD.run })], { ...want, entry: 9 }).ok, false);
  assert.equal(evidenceBeforeEntry([read(1), read(3, { ...ready, selection: OLD.preparation.selection })], { ...want, entry: 9 }).ok, false);
  assert.equal(evidenceBeforeEntry([read(1), read(3, { ...ready, selection: 'not-hex' })], { ...want, entry: 9 }).ok, false);
  // Evidence that changed again before entry does not count.
  const flipped = [read(3, ready), read(3.2, { ...ready, map: 'ndu', selection: 'cccccccccccccccc' })];
  assert.equal(evidenceBeforeEntry(flipped, { ...want, entry: 3.5 }).ok, false);
  assert.equal(evidenceBeforeEntry(samples, { ...want, entry: null }).ok, false, 'nobody entered');
});

test('evidence from before the choice does not count, even for the same map on an earlier run', () => {
  // The Host picks the map of an earlier Match: reads from back then match map, a new
  // selection and a new run, but they were published before the choice.
  const earlier = read(1, { run: 'run-first', map: 'ndu', selection: 'dddddddddddddddd' });
  const now = { run: 'run-third', state: 'ready', map: 'ndu', selection: 'eeeeeeeeeeeeeeee' };
  const want = { map: 'ndu', run: 'run-second', selection: 'ffffffffffffffff' };
  const samples = [earlier, read(5, { run: 'run-second', map: 'nzp_warehouse', selection: 'ffffffffffffffff' }),
    read(12, { ...now, state: 'starting' }), read(14, now)];
  const ok = evidenceBeforeEntry(samples, { ...want, from: 10, entry: 15 });
  assert.equal(ok.ok, true, JSON.stringify(ok.detail));
  assert.equal(ok.detail.publishedAt, 14.05);
  assert.equal(evidenceBeforeEntry(samples.slice(0, 3), { ...want, from: 10, entry: 15 }).ok, false);
});

test('players enter in the recorded order', () => {
  assert.equal(inOrder({ Alice: 3, Bob: 9 }, ['Alice', 'Bob']).ok, true);
  assert.equal(inOrder({ Alice: 9, Bob: 3 }, ['Alice', 'Bob']).ok, false);
  assert.equal(inOrder({ Alice: 3, Bob: 3 }, ['Alice', 'Bob']).ok, false);
  assert.equal(inOrder({ Alice: 3, Bob: null }, ['Alice', 'Bob']).ok, false);
});

test('entry is automatic: one reload per page, and the join form only while that reload resumes', () => {
  const fresh = { A: 100, B: 120 };
  const view = (label, t, title, form = false) => ({ label, t, title, form });
  const views = [view('A', 90, 'Starting in 1'), view('A', 100.6, 'Join the lobby', true), view('A', 101, 'Joining the match…'),
    view('B', 110, 'You’re next'), view('B', 120.4, 'Join the lobby', true)];
  const ok = automaticEntry(views, fresh, { A: 1, B: 1 });
  assert.equal(ok.ok, true, JSON.stringify(ok.detail));
  assert.equal(automaticEntry([...views, view('B', 112, 'Join the lobby', true)], fresh, { A: 1, B: 1 }).ok, false,
    'the join form before the page reloaded');
  assert.equal(automaticEntry([...views, view('A', 130, 'Join the lobby', true)], fresh, { A: 1, B: 1 }).ok, false,
    'the join form long after the reload');
  assert.equal(automaticEntry(views, fresh, { A: 2, B: 1 }).ok, false, 'reloaded twice');
  assert.equal(automaticEntry(views, { A: 100, B: null }, { A: 1, B: 0 }).ok, false, 'never released');
});

test('the grace for the join form starts when the reload navigates, which can be long after it was asked for', () => {
  // Recorded: the old page logged its reload at 229.9 s, unloading it took until 246.4 s,
  // and the new page showed its first view (the join form) as it navigated.
  const views = [{ label: 'A', t: 228, title: 'Starting in 1', form: false }, { label: 'A', t: 246.4, title: 'Join the lobby', form: true }];
  const fresh = { A: 229.9 };
  assert.equal(automaticEntry(views, fresh, { A: 1 }).ok, false, 'without the navigation time');
  const ok = automaticEntry(views, fresh, { A: 1 }, { navigated: { A: 246.4 } });
  assert.equal(ok.ok, true, JSON.stringify(ok.detail));
  assert.equal(automaticEntry([...views, { label: 'A', t: 252, title: 'Join the lobby', form: true }], fresh, { A: 1 },
    { navigated: { A: 246.4 } }).ok, false, 'still on the join form well after the new page loaded');
});

// Console lines as lib.mjs keeps them: "<seconds> <text>".
const consoleLines = (map, before, after, users = ['Alice', 'Bob']) => [
  '40.1 ]users', '40.1 ]', '40.1 userid frags name', '40.1 ------ ----- ----',
  ...users.map((name, i) => `40.1      ${i + 1}    0 ${name}`), `40.1 ${users.length} total users`,
  '40.6 ]mapname', '40.6 ]', `40.6 "mapname" is "${map}"`, '40.6 Default: ""',
  '41.0 ]echo s10-ammo:$ammo', `41.0 s10-ammo:${before}`,
  '46.0 ]echo s10-ammo:$ammo', `46.0 s10-ammo:${after}`
];

test('a player controls a character on the selected map and the other player is there', () => {
  const want = { self: 'Bob', other: 'Alice', map: 'nzp_warehouse' };
  const ok = playerEvidence(consoleLines('nzp_warehouse', 32, 30), want);
  assert.equal(ok.ok, true, JSON.stringify(ok.detail));
  assert.deepEqual(ok.detail, { users: ['Alice', 'Bob'], mapname: 'nzp_warehouse', ammo: [32, 30] });
  assert.equal(playerEvidence(consoleLines('ndu', 32, 30), want).ok, false, 'the old map');
  assert.equal(playerEvidence(consoleLines('nzp_warehouse', 32, 32), want).ok, false, 'the shots never reached the server');
  assert.equal(playerEvidence(consoleLines('nzp_warehouse', 32, 30, ['Bob']), want).ok, false, 'alone on the server');
  assert.equal(playerEvidence(['1.0 ]users', '1.0 ]'], want).ok, false, 'no answer at all');
});
