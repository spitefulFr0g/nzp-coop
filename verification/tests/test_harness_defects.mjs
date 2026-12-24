// Deterministic regression tests for browser harness defects and reusable multiplayer
// judgements (no browser, no Docker).
// Run: node --test verification/tests/test_harness_defects.mjs
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { deltaSeconds, withinBounds, waitForCondition, clickAndWaitForReload, createCdpThrottle } from '../lobby-browsers/wait.mjs';
import { clientViewportForCapacity, parseEngineUsers, resolveMaxPlayers, verifyActiveRoster, verifyFullRefusal, verifySlotReuse } from '../lobby-browsers/multiplayer.mjs';

test('floating-point boundary tolerance handles IEEE-754 0.1s timestamp subtraction', () => {
  // Raw JS: 172.7 - 168.8 === 3.8999999999999773 (< 3.9)
  assert.equal(deltaSeconds(172.7, 168.8), 3.9);
  assert.equal(withinBounds(172.7 - 168.8, { min: 3.9, max: 5.5 }), true);

  // Raw JS: 120.7 - 115.2 === 5.500000000000014 (> 5.5)
  assert.equal(deltaSeconds(120.7, 115.2), 5.5);
  assert.equal(withinBounds(120.7 - 115.2, { max: 5.5 }), true);

  // Raw JS: 172.6 - 168.8 === 3.799999999999983 (< 3.8)
  assert.equal(deltaSeconds(172.6, 168.8), 3.8);
  assert.equal(withinBounds(172.6 - 168.8, { min: 3.8 }), true);

  // Genuine out-of-bounds values must still fail.
  assert.equal(withinBounds(3.89, { min: 3.9, max: 5.5 }), false);
  assert.equal(withinBounds(5.51, { min: 3.9, max: 5.5 }), false);
  assert.equal(withinBounds(NaN, { min: 0, max: 10 }), false);
});

test('clickAndWaitForReload waits for a new load event instead of already-loaded state', async () => {
  const events = [];
  let resolveLoad;
  const page = {
    waitForEvent(name) {
      events.push(`wait:${name}`);
      return new Promise((resolve) => { resolveLoad = resolve; });
    },
    async click(sel) {
      events.push(`click:${sel}`);
      setTimeout(() => {
        events.push('fired:load');
        resolveLoad();
      }, 20);
    },
  };
  await clickAndWaitForReload(page, '#back-button', { timeout: 2000 });
  assert.deepEqual(events, ['wait:load', 'click:#back-button', 'fired:load']);
});

test('waitForCondition polls state until predicate holds and rejects on timeout', async () => {
  const states = ['Show', 'Show', 'Hide'];
  const got = await waitForCondition(async () => states.shift(), (s) => s === 'Hide', 'toggle Hide', { timeout: 1000, pause: 5 });
  assert.equal(got, 'Hide');
  await assert.rejects(
    waitForCondition(async () => 'Show', (s) => s === 'Hide', 'toggle Hide', { timeout: 50, pause: 5 }),
    /timed out waiting for toggle Hide/
  );
});

test('createCdpThrottle lifts emulation and detaches idempotently even on failure', async () => {
  const calls = [];
  const fakeCdp = {
    async send(method, params) { calls.push({ method, params }); },
    async detach() { calls.push({ method: 'detach' }); },
  };
  const fakeCtx = { async newCDPSession() { return fakeCdp; } };

  const throttle = await createCdpThrottle(fakeCtx, {}, { downloadThroughput: 1024 });
  await throttle.release();
  await throttle.release(); // idempotent second release

  assert.deepEqual(calls, [
    { method: 'Network.enable', params: undefined },
    { method: 'Network.emulateNetworkConditions', params: { offline: false, latency: 0, uploadThroughput: -1, downloadThroughput: 1024 } },
    { method: 'Network.emulateNetworkConditions', params: { offline: false, latency: 0, downloadThroughput: -1, uploadThroughput: -1 } },
    { method: 'detach' },
  ]);

  // If enabling throttle fails mid-setup, it still cleans up and detaches before rethrowing.
  const failCalls = [];
  const failingCdp = {
    async send(method) {
      failCalls.push(method);
      if (method === 'Network.emulateNetworkConditions' && failCalls.length === 2) {
        throw new Error('cdp boom');
      }
    },
    async detach() { failCalls.push('detach'); },
  };
  await assert.rejects(
    createCdpThrottle({ async newCDPSession() { return failingCdp; } }, {}, { downloadThroughput: 1024 }),
    /cdp boom/
  );
  assert.equal(failCalls.at(-1), 'detach');
});

test('multiplayer helpers parse engine users and judge full capacity, refusal, and slot reuse', () => {
  const lines = [
    '12.0 userid frags name',
    '12.0 ------ ----- ----',
    '12.0      1     0 P1',
    '12.0      2     0 P2',
    '12.0      3     0 P3',
    '12.0      4     0 P4',
    '12.0 4 total users',
    '12.1 "mapname" is "ndu"',
    '12.2 s12-ammo:32',
    '15.4 s12-ammo:29',
    '15.6 P4: s12-active-P4',
  ];
  const parsed = parseEngineUsers(lines);
  assert.deepEqual(parsed.names, ['P1', 'P2', 'P3', 'P4']);
  assert.deepEqual(parsed.users.map((u) => u.userid), [1, 2, 3, 4]);

  const rosterOk = verifyActiveRoster(
    {
      P1: { lines },
      P2: { lines },
      P3: { lines },
      P4: { lines },
    },
    ['P1', 'P2', 'P3', 'P4'],
    'ndu',
    { inputClients: ['P1'] }
  );
  assert.equal(rosterOk.ok, true, JSON.stringify(rosterOk.detail));

  const refusalOk = verifyFullRefusal({
    panel: 'Match full | Nacht der Untoten · 4/4 playing',
    actions: ['Match full [disabled]'],
    apiStatus: 200,
    apiError: 'match_full',
    maxPlayers: 4,
  });
  assert.equal(refusalOk.ok, true, JSON.stringify(refusalOk.detail));

  const refusalEnabledButton = verifyFullRefusal({
    panel: 'Match full | Nacht der Untoten · 4/4 playing',
    actions: ['Match full'],
    apiStatus: 200,
    apiError: 'match_full',
    maxPlayers: 4,
  });
  assert.equal(refusalEnabledButton.ok, false, 'an enabled Match full button must not pass refusal judgement');
  assert.equal(refusalEnabledButton.detail.buttonDisabled, false);

  const afterLines = [
    '39.0 [INFO]: P5 spawned.',
    '40.0 userid frags name',
    '40.0 ------ ----- ----',
    '40.0      1     0 P1',
    '40.0      2     0 P2',
    '40.0      3     0 P3',
    '40.0      5     0 P5',
    '40.0 4 total users',
    '40.1 "mapname" is "ndu"',
  ];
  const reuseOk = verifySlotReuse({
    beforeNames: ['P1', 'P2', 'P3', 'P4'],
    departedName: 'P4',
    replacementName: 'P5',
    replacementLines: afterLines,
    replacementAllLines: afterLines,
    expectedMap: 'ndu',
    departedLobbyState: { title: 'Match in progress', panel: 'Match full | Nacht der Untoten · 4/4 playing' },
    maxPlayers: 4,
  });
  assert.equal(reuseOk.ok, true, JSON.stringify(reuseOk.detail));
});

test('multiplayer capacity helpers default to 8 players on main and validate 8+1 refusal and slot reuse', () => {
  assert.equal(resolveMaxPlayers(null), 8);
  assert.equal(resolveMaxPlayers({}), 8);
  assert.equal(resolveMaxPlayers({ max_players: 0 }), 8);
  assert.equal(resolveMaxPlayers({ max_players: 9 }), 8);
  assert.equal(resolveMaxPlayers({ max_players: 8 }), 8);
  assert.equal(resolveMaxPlayers({ max_players: 4 }), 4);
  assert.equal(resolveMaxPlayers({ max_players: 2 }), 2);

  // Software-rendered 8-player runs scale secondary viewports to 320x200 unless VW/VH is explicit.
  assert.deepEqual(clientViewportForCapacity(0, 4, {}), { width: 640, height: 400 });
  assert.deepEqual(clientViewportForCapacity(3, 4, {}), { width: 640, height: 400 });
  assert.deepEqual(clientViewportForCapacity(0, 8, {}), { width: 640, height: 400 });
  assert.deepEqual(clientViewportForCapacity(1, 8, {}), { width: 320, height: 200 });
  assert.deepEqual(clientViewportForCapacity(8, 8, {}), { width: 320, height: 200 });
  assert.deepEqual(clientViewportForCapacity(3, 8, { VW: '800', VH: '600' }), { width: 800, height: 600 });

  const names8 = ['P1', 'P2', 'P3', 'P4', 'P5', 'P6', 'P7', 'P8'];
  const lines8 = [
    '25.0 userid frags name',
    '25.0 ------ ----- ----',
    ...names8.map((n, i) => `25.0      ${i + 1}     0 ${n}`),
    '25.0 8 total users',
    '25.1 "mapname" is "ndu"',
    '25.2 s12-ammo:32',
    '28.4 s12-ammo:29',
  ];
  const roster8 = verifyActiveRoster(
    Object.fromEntries(names8.map((n) => [n, { lines: lines8 }])),
    names8,
    'ndu',
    { inputClients: ['P1'] }
  );
  assert.equal(roster8.ok, true, JSON.stringify(roster8.detail));
  assert.deepEqual(roster8.detail.uniqueUserIds, [1, 2, 3, 4, 5, 6, 7, 8]);

  const refusal9 = verifyFullRefusal({
    panel: 'Match full | Nacht der Untoten · 8/8 playing',
    actions: ['Match full [disabled]'],
    apiStatus: 200,
    apiError: 'match_full',
    maxPlayers: 8,
  });
  assert.equal(refusal9.ok, true, JSON.stringify(refusal9.detail));

  const after8Names = ['P1', 'P2', 'P3', 'P4', 'P5', 'P6', 'P7', 'P9'];
  const after8Lines = [
    '52.0 [INFO]: P9 spawned.',
    '53.0 userid frags name',
    '53.0 ------ ----- ----',
    ...after8Names.map((n, i) => `53.0      ${i === 7 ? 9 : i + 1}     0 ${n}`),
    '53.0 8 total users',
    '53.1 "mapname" is "ndu"',
  ];
  const reuse8 = verifySlotReuse({
    beforeNames: names8,
    departedName: 'P8',
    replacementName: 'P9',
    replacementLines: after8Lines,
    replacementAllLines: after8Lines,
    expectedMap: 'ndu',
    departedLobbyState: { title: 'Match in progress', panel: 'Match full | Nacht der Untoten · 8/8 playing' },
    maxPlayers: 8,
  });
  assert.equal(reuse8.ok, true, JSON.stringify(reuse8.detail));
});
