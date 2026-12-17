import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';
import test from 'node:test';

// The launcher's engine startup arguments and console spawn detection (launcher/launcher.js).

const script = fs.readFileSync(new URL('../../launcher/launcher.js', import.meta.url), 'utf8');
const RELEASE = 'webgl-cccccccc-fte-eeeeeee-maps-0123abcd.qc-01234567.r7';
const ROOT = `/releases/${RELEASE}/`;
const FILES = [
  { path: 'default.fmf', bytes: 96 },
  { path: 'nzp/game.pk3', bytes: 100 },
  { path: 'nzp/progs.pk3', bytes: 50 },
];

function stub() {
  const store = { listeners: {}, dataset: {}, style: {} };
  return new Proxy(function () {}, {
    get(_target, key) {
      if (key in store) return store[key];
      if (key === 'addEventListener') return (type, callback) => { (store.listeners[type] ||= []).push(callback); };
      if (key === Symbol.toPrimitive) return () => '';
      if (key === 'then') return undefined;
      store[key] = stub();
      return store[key];
    },
    set(_target, key, value) { store[key] = value; return true; },
    apply() { return stub(); },
  });
}

function binary(bytes) {
  return { status: 200, ok: true, headers: new Map([['content-length', String(bytes)], ['content-type', 'application/octet-stream']]),
           body: null, arrayBuffer: async () => new ArrayBuffer(bytes) };
}

function startEnginePage(name = 'Alice', { lobbyAnswer = null } = {}) {
  const reports = [];
  const timers = new Map();
  const logs = [];
  let reloads = 0;
  let nextTimer = 1;
  const session = new Map([['nzp-lobby', JSON.stringify({ token: 'synthetic-token', name })]]);
  const area = (map) => ({ getItem: (k) => (map.has(k) ? map.get(k) : null), setItem: (k, v) => map.set(k, String(v)), removeItem: (k) => map.delete(k) });
  const elements = {};
  const document = new Proxy(stub(), {
    get(target, key) {
      if (key === 'getElementById') return (id) => (elements[id] ||= stub());
      return target[key];
    },
  });
  const win = { addEventListener() {}, sessionStorage: area(session), localStorage: area(new Map()), caches: null };
  const consoleObj = { log() {}, warn() {}, error() {}, info(...a) { logs.push(a.join(' ')); } };
  const context = {
    document,
    window: win,
    location: { protocol: 'https:', host: 'example.com', reload() { reloads += 1; } },
    AbortSignal: { timeout: () => undefined },
    performance: { now: () => Date.now() },
    setTimeout: (fn, ms) => { const id = nextTimer++; timers.set(id, { fn, ms }); return id; },
    clearTimeout: (id) => { timers.delete(id); },
    setInterval: () => 0, clearInterval() {},
    requestAnimationFrame() {},
    Event: class { constructor(type) { this.type = type; } },
    console: consoleObj,
    fetch: async (url, options) => {
      if (url === '/api/lobby') {
        const body = JSON.parse(options.body);
        reports.push(body.report);
        const done = body.report?.files === 'done';
        const payload = lobbyAnswer ? lobbyAnswer(body, done) : {
          status: { state: 'ready', release_id: RELEASE, release_tag: '0123456789ab', map: 'ndu', map_title: 'Nacht der Untoten', players: [] },
          map: { name: 'ndu', title: 'Nacht der Untoten', author: 'NZ:P Team', image: false },
          lobby: {
            members: [], outside: [], match_running: true, playing: 0, full: false, max_players: 4,
            countdown: null, countdown_total: 3, waiting_for_server: false, selection: null, ballot: null,
            notice: null, poll: 2, last_match: null,
            you: { name, phase: done ? 'connecting' : 'gathering', ready: true, autojoin: false, host: true,
                   go: done, run: 'run-1', via: 'countdown', ended: null, release: 1, match: 1, vote: null },
          },
          error: null,
        };
        return { status: 200, ok: true, json: async () => payload };
      }
      if (url === `${ROOT}client.json`) {
        return { status: 200, ok: true, headers: new Map([['content-type', 'application/json']]), json: async () => ({ files: FILES, maps: {} }) };
      }
      const file = FILES.find((f) => `${ROOT}${f.path}` === url);
      if (file) return binary(file.bytes);
      if (url.endsWith('ftewebgl.js') || url.endsWith('ftewebgl.wasm')) return binary(1);
      return { status: 404, ok: false, headers: new Map(), arrayBuffer: async () => new ArrayBuffer(0) };
    },
  };
  vm.runInNewContext(script, context);
  return {
    win, consoleObj, reports, timers, elements, logs, session,
    get reloads() { return reloads; },
    async settle() { for (let i = 0; i < 60; i += 1) await new Promise((resolve) => setImmediate(resolve)); },
    fireTimers(ms) { for (const [id, t] of [...timers]) if (t.ms === ms) { timers.delete(id); t.fn(); } },
  };
}

test('Module.arguments disables WS downloads and sets vsync and network cvars before connect', async () => {
  const p = startEnginePage('Alice');
  await p.settle();
  const args = p.win.Module?.arguments;
  assert.ok(Array.isArray(args), 'Module.arguments must be set');
  const connectAt = args.indexOf('+connect');
  assert.ok(connectAt > 0, args);
  assert.equal(args[connectAt + 1], 'wss://example.com/socket?r=0123456789ab');
  const pair = (flag, value) => {
    const idx = args.indexOf(flag);
    assert.ok(idx !== -1 && idx < connectAt, `${flag} missing before +connect in ${JSON.stringify(args)}`);
    assert.equal(args[idx + 1], value, `${flag} value`);
  };
  const setCvar = (name, value) => {
    let found = false;
    for (let i = 0; i + 2 < connectAt; i += 1) {
      if (args[i] === '+set' && args[i + 1] === name && args[i + 2] === value) found = true;
    }
    assert.ok(found, `+set ${name} ${value} missing before +connect in ${JSON.stringify(args)}`);
  };
  pair('+name', 'Alice');
  setCvar('cl_downloads', '0');
  setCvar('vid_vsync', '1');
  setCvar('rate', '60000');
  setCvar('cl_netfps', '60');
});

test('explicit spawn marker marks the player playing immediately and clears ach.dat fallback', async () => {
  const p = startEnginePage('Alice');
  await p.settle();
  p.consoleObj.log('Connected to wss://example.com/socket?r=0123456789ab');
  p.consoleObj.log('COM_WriteFile: ach.dat');
  await p.settle();
  assert.equal(p.reports.at(-1).state, 'connecting');
  const achTimersBefore = [...p.timers.values()].filter((t) => t.ms === 3000);
  assert.equal(achTimersBefore.length, 1);

  // Another player's spawn line must not mark Alice as playing.
  p.consoleObj.log('[INFO]: Bob spawned.');
  p.consoleObj.log('[INFO]: Alice2 spawned.');
  await p.settle();
  assert.equal(p.reports.at(-1).state, 'connecting');

  // Alice's own spawn marker transitions immediately and cancels the 3 s fallback timer.
  p.consoleObj.log('[INFO]: Alice spawned.');
  await p.settle();
  assert.equal(p.reports.at(-1).state, 'playing');
  assert.equal([...p.timers.values()].filter((t) => t.ms === 3000).length, 0);
});

test('ach.dat fallback timer still marks playing if no spawn marker arrives', async () => {
  const p = startEnginePage('Alice');
  await p.settle();
  p.consoleObj.log('Connected to wss://example.com/socket?r=0123456789ab');
  p.consoleObj.log('COM_WriteFile: ach.dat');
  await p.settle();
  assert.equal(p.reports.at(-1).state, 'connecting');
  const fallback = [...p.timers.values()].find((t) => t.ms === 3000);
  assert.ok(fallback, '3000 ms ach.dat fallback timer must be scheduled');
  fallback.fn();
  await p.settle();
  assert.equal(p.reports.at(-1).state, 'playing');
});

test('active poll intervals down to 0.4 s are honored without clamping to 0.5 s', async () => {
  const p = startEnginePage('Alice', {
    lobbyAnswer: () => ({
      status: { state: 'ready', release_id: RELEASE, release_tag: '0123456789ab', map: 'ndu', map_title: 'Nacht der Untoten', players: [] },
      map: { name: 'ndu', title: 'Nacht der Untoten', author: 'NZ:P Team', image: false },
      lobby: {
        members: [], outside: [], match_running: false, playing: 0, full: false, max_players: 4,
        countdown: 2.5, countdown_total: 3, waiting_for_server: false, selection: { map: 'ndu', title: 'Nacht der Untoten', state: 'ready' },
        ballot: null, notice: null, poll: 0.4, last_match: null,
        you: { name: 'Alice', phase: 'gathering', ready: true, autojoin: false, host: true, go: false, run: null, via: null, ended: false, release: null, match: null, vote: null },
      },
      error: null,
    }),
  });
  await p.settle();
  assert.ok([...p.timers.values()].some((t) => t.ms === 400), `expected 400 ms poll timer, got ${JSON.stringify([...p.timers.values()].map((t) => t.ms))}`);
});

test('spent page reloads early during confirmed countdown before Join line release, but not when idle or unready', async () => {
  let state = { go: true, phase: 'connecting', ready: true, countdown: null, selection: null, ended: false };
  const p = startEnginePage('Alice', {
    lobbyAnswer: (_body, done) => ({
      status: { state: 'ready', release_id: RELEASE, release_tag: '0123456789ab', map: 'ndu', map_title: 'Nacht der Untoten', players: [] },
      map: { name: 'ndu', title: 'Nacht der Untoten', author: 'NZ:P Team', image: false },
      lobby: {
        members: [], outside: [], match_running: state.go, playing: 0, full: false, max_players: 4,
        countdown: state.countdown, countdown_total: 3, waiting_for_server: false, selection: state.selection,
        ballot: null, notice: null, poll: 0.4, last_match: null,
        you: { name: 'Alice', phase: state.phase, ready: state.ready, autojoin: false, host: true,
               go: state.go && done, run: 'run-1', via: 'release', ended: state.ended, release: '1111111111111111', match: '2222222222222222', vote: null },
      },
      game_over_ack: true,
      error: null,
    }),
  });
  await p.settle();
  // Trigger Game Over and leaveToLobby() to mark page spent.
  p.consoleObj.log('Connected to wss://example.com/socket?r=0123456789ab');
  p.consoleObj.log('[INFO]: Alice spawned.');
  p.consoleObj.log('[INFO]: Game over at round 1.');
  state = { go: false, phase: 'gathering', ready: false, countdown: null, selection: null, ended: false };
  await p.settle();
  p.fireTimers(4000);
  await p.settle();
  assert.equal(p.reloads, 0, 'must not reload immediately after Game Over');

  // Unready during someone else's Start now countdown: must not reload.
  state = { go: false, phase: 'gathering', ready: false, countdown: 1.5, selection: { map: 'ndu', title: 'Nacht der Untoten', state: 'ready' }, ended: false };
  p.fireTimers(400);
  await p.settle();
  assert.equal(p.reloads, 0, 'must not reload when not Ready');

  // Ready at the start of Countdown (3.0 s remaining): waits 1 s so evidence/UI settle.
  state = { go: false, phase: 'gathering', ready: true, countdown: 2.8, selection: { map: 'ndu', title: 'Nacht der Untoten', state: 'ready' }, ended: false };
  p.fireTimers(400);
  await p.settle();
  assert.equal(p.reloads, 0, 'waits briefly at start of countdown before pre-reloading');

  // Ready with <= countdown_total - 1.0 remaining on confirmed selection: reloads early BEFORE you.go!
  state = { go: false, phase: 'gathering', ready: true, countdown: 1.9, selection: { map: 'ndu', title: 'Nacht der Untoten', state: 'ready' }, ended: false };
  p.fireTimers(400);
  await p.settle();
  assert.equal(p.reloads, 1, 'spent Ready page must reload early during confirmed countdown');
  assert.equal(p.session.get('nzp-resume'), 'synthetic-token');
  assert.ok(p.logs.some((l) => /fresh page for the next match/.test(l)));
});
