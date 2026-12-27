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

function startEnginePage(name = 'Alice', { lobbyAnswer = null, wasmResponse = null, resume = false, fileGate = null } = {}) {
  const reports = [];
  const requests = [];
  let now = 0;
  const timers = new Map();
  const logs = [];
  const wasmRequests = [];
  let reloads = 0;
  let nextTimer = 1;
  const session = new Map([['nzp-lobby', JSON.stringify({ token: 'synthetic-token', name })]]);
  if (resume) session.set('nzp-resume', 'synthetic-token');
  const area = (map) => ({ getItem: (k) => (map.has(k) ? map.get(k) : null), setItem: (k, v) => map.set(k, String(v)), removeItem: (k) => map.delete(k) });
  const elements = {};
  const document = new Proxy(stub(), {
    get(target, key) {
      if (key === 'getElementById') return (id) => (elements[id] ||= stub());
      if (key === 'createTextNode') return (text) => String(text);
      return target[key];
    },
  });
  const win = { WebSocket: class extends EventTarget {
    constructor(url) { super(); this.url = url; }
    close() { this.dispatchEvent(Object.assign(new Event("close"), { code: 1000 })); }
  }, addEventListener() {}, sessionStorage: area(session), localStorage: area(new Map()), caches: null };
  const consoleObj = { log() {}, warn() {}, error() {}, info(...a) { logs.push(a.join(' ')); } };
  const pendingWasm = new Set();
  const trackWasm = (promise) => {
    pendingWasm.add(promise);
    promise.finally(() => pendingWasm.delete(promise)).catch(() => {});
    return promise;
  };
  const trackedWebAssembly = {
    compile: (...args) => trackWasm(WebAssembly.compile(...args)),
    compileStreaming: WebAssembly.compileStreaming
      ? (...args) => trackWasm(WebAssembly.compileStreaming(...args))
      : undefined,
    instantiate: (...args) => trackWasm(WebAssembly.instantiate(...args)),
    Module: WebAssembly.Module,
    Instance: WebAssembly.Instance,
  };
  const context = {
    document,
    window: win,
    WebAssembly: trackedWebAssembly,
    location: { protocol: 'https:', host: 'example.com', reload() { reloads += 1; } },
    // Keep the promise contract and use real WASM, without depending on when
    // Node's background compiler is scheduled relative to the virtual timers.
    WebAssembly: {
      compile: async (bytes) => new WebAssembly.Module(bytes),
      instantiate: async (module, imports) => new WebAssembly.Instance(module, imports),
    },
    AbortSignal: { timeout: () => undefined },
    performance: { now: () => now },
    setTimeout: (fn, ms) => { const id = nextTimer++; timers.set(id, { fn, ms }); return id; },
    clearTimeout: (id) => { timers.delete(id); },
    setInterval: () => 0, clearInterval() {},
    requestAnimationFrame() {},
    Event: class { constructor(type) { this.type = type; } },
    console: consoleObj,
    fetch: async (url, options) => {
      if (url === '/api/lobby') {
        const body = JSON.parse(options.body);
        requests.push(body);
        reports.push(body.report);
        const done = body.report?.files === 'done';
        const payload = lobbyAnswer ? await lobbyAnswer(body, done) : {
          status: { state: 'ready', release_id: RELEASE, release_tag: '0123456789ab', map: 'ndu', map_title: 'Nacht der Untoten', players: [] },
          map: { name: 'ndu', title: 'Nacht der Untoten', author: 'NZ:P Team', image: false },
          lobby: {
            members: [], outside: [], match_running: true, playing: 0, full: false, max_players: 4,
            countdown: null, countdown_total: 3, waiting_for_server: false, selection: null, ballot: null,
            notice: null, poll: 2, last_match: null,
            you: { name, phase: done ? 'connecting' : 'gathering', ready: true, autojoin: false, host: true,
                   go: done, run: 'run-1', via: 'countdown', ended: null, release: "1111111111111111", match: "2222222222222222", vote: null },
          },
          error: null,
        };
        return { status: payload.error === 'unknown_member' ? 409 : 200, ok: payload.error !== 'unknown_member', json: async () => payload };
      }
      if (url === `${ROOT}client.json`) {
        return { status: 200, ok: true, headers: new Map([['content-type', 'application/json']]), json: async () => ({ files: FILES, maps: {} }) };
      }
      const file = FILES.find((f) => `${ROOT}${f.path}` === url);
      if (file) { await fileGate; return binary(file.bytes); }
      if (url.endsWith('ftewebgl.wasm')) {
        wasmRequests.push(url);
        return wasmResponse ? wasmResponse(wasmRequests.length) : binary(1);
      }
      if (url.endsWith('ftewebgl.js')) return binary(1);
      return { status: 404, ok: false, headers: new Map(), arrayBuffer: async () => new ArrayBuffer(0) };
    },
  };
  vm.runInNewContext(script, context);
  return {
    win, consoleObj, reports, timers, elements, logs, session, wasmRequests, requests,
    setTime(seconds) { now = seconds * 1000; },
    get reloads() { return reloads; },
    async settle() {
      for (let round = 0; round < 5; round += 1) {
        for (let i = 0; i < 20; i += 1) await new Promise((resolve) => setImmediate(resolve));
        if (pendingWasm.size === 0) break;
        await Promise.allSettled([...pendingWasm]);
      }
      for (let i = 0; i < 20; i += 1) await new Promise((resolve) => setImmediate(resolve));
    },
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

test('spent Ready page keeps its files through the countdown and reloads once it is in the Join line', async () => {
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

  // Ready during the Countdown: a reload now would report the files as downloading at the
  // release, and a slot would go to a player further down the lobby.
  for (const countdown of [2.8, 1.9, 0.1]) {
    state = { go: false, phase: 'gathering', ready: true, countdown, selection: { map: 'ndu', title: 'Nacht der Untoten', state: 'ready' }, ended: false };
    p.fireTimers(400);
    await p.settle();
    assert.equal(p.reloads, 0, `must not reload with ${countdown} s left`);
    assert.equal(p.reports.at(-1).files, 'done');
  }

  state = { go: false, phase: 'line', ready: true, countdown: null, selection: null, ended: false };
  p.fireTimers(400);
  await p.settle();
  assert.equal(p.reloads, 1, 'a place in the Join line reloads the spent page');
  assert.equal(p.session.get('nzp-resume'), 'synthetic-token');
  assert.ok(p.logs.some((l) => /fresh page for the next match/.test(l)));
});

test('a page reloaded in the Join line keeps resuming until its game starts, and stops if it loses its place', async () => {
  const answer = (you) => ({
    status: { state: 'ready', release_id: RELEASE, release_tag: '0123456789ab', map: 'ndu', map_title: 'Nacht der Untoten', players: [] },
    map: { name: 'ndu', title: 'Nacht der Untoten', author: 'NZ:P Team', image: false },
    lobby: {
      members: [], outside: [], match_running: true, playing: 1, full: false, max_players: 4,
      countdown: null, countdown_total: 3, waiting_for_server: false, selection: null,
      ballot: null, notice: null, poll: 0.4, last_match: null,
      you: { name: 'Bob', ready: true, autojoin: false, host: false, run: 'run-1', via: 'release', ended: false,
             release: '1111111111111111', match: '2222222222222222', vote: null, ...you },
    },
    error: null,
  });
  let you = { phase: 'line', go: false };
  let load;
  const p = startEnginePage('Bob', { resume: true, lobbyAnswer: () => answer(you), fileGate: new Promise((resolve) => { load = resolve; }) });
  await p.settle();
  const poll = async () => { p.fireTimers(400); await p.settle(); };
  await poll();
  assert.deepEqual([p.reports.at(-1).state, p.reports.at(-1).files], ['resuming', 'downloading']);
  you = { phase: 'connecting', go: true };
  await poll();
  await poll();
  assert.deepEqual([p.reports.at(-1).state, p.reports.at(-1).files], ['resuming', 'downloading'], 'released, still loading');
  load();
  await p.settle();
  assert.equal(p.reports.at(-1).state, 'connecting');
  assert.ok(p.win.Module, 'the game starts once its files are there');

  you = { phase: 'line', go: false };
  const cancelled = startEnginePage('Bob', { resume: true, lobbyAnswer: () => answer(you) });
  await cancelled.settle();
  you = { phase: 'gathering', go: false };
  cancelled.fireTimers(400);
  await cancelled.settle();
  cancelled.fireTimers(400);
  await cancelled.settle();
  assert.equal(cancelled.reports.at(-1).state, 'gathering');
});

const EMPTY_WASM = new Uint8Array([0x00, 0x61, 0x73, 0x6d, 0x01, 0x00, 0x00, 0x00]);
function wasmOk() {
  return {
    status: 200,
    ok: true,
    headers: new Map([['content-length', String(EMPTY_WASM.byteLength)], ['content-type', 'application/wasm']]),
    body: null,
    arrayBuffer: async () => EMPTY_WASM.slice().buffer,
  };
}

test('WASM pre-compiles without spending the engine during Join Line cancellation, then passes Module.instantiateWasm on go', async () => {
  let phase = 'gathering';
  let go = false;
  const p = startEnginePage('Bob', {
    wasmResponse: () => wasmOk(),
    lobbyAnswer: () => ({
      status: { state: 'ready', release_id: RELEASE, release_tag: '0123456789ab', map: 'ndu', map_title: 'Nacht der Untoten', players: [] },
      map: { name: 'ndu', title: 'Nacht der Untoten', author: 'NZ:P Team', image: false },
      lobby: {
        members: [], outside: [], match_running: phase !== 'gathering', playing: 0, full: false, max_players: 4,
        countdown: null, countdown_total: 3, waiting_for_server: false, selection: null, ballot: null,
        notice: null, poll: 0.4, last_match: null,
        you: { name: 'Bob', phase, ready: true, autojoin: false, host: false,
               go, run: 'run-1', via: 'release', ended: false, release: '1111111111111111', match: '2222222222222222', vote: null },
      },
      error: null,
    }),
  });
  await p.settle();
  assert.equal(p.reports.at(-1).files, 'done');
  assert.equal(p.wasmRequests.length, 1);

  // Enter Join Line: engine must NOT start yet (no Module, no spent engine).
  phase = 'line';
  p.fireTimers(400);
  await p.settle();
  assert.equal(p.win.Module, undefined, 'must not boot engine while waiting in Join Line');
  assert.equal(p.reloads, 0);

  // Cancel out of Join Line (Don't join / server restart -> gathering): still clean, no reload, no re-fetch.
  phase = 'gathering';
  p.fireTimers(400);
  await p.settle();
  assert.equal(p.win.Module, undefined);
  assert.equal(p.reloads, 0);
  assert.equal(p.wasmRequests.length, 1);

  // Re-enter Join Line, then release (you.go = true): instantiateWasm uses the pre-compiled module directly.
  phase = 'line';
  p.fireTimers(400);
  await p.settle();
  phase = 'connecting';
  go = true;
  p.fireTimers(400);
  await p.settle();
  assert.equal(p.wasmRequests.length, 1, 'must reuse pre-compiled WASM without re-fetching');
  assert.equal(typeof p.win.Module?.instantiateWasm, 'function', 'Module.instantiateWasm must be provided');

  let received = null;
  const syncRet = p.win.Module.instantiateWasm({}, (instance, mod) => { received = { instance, mod }; });
  assert.equal(typeof syncRet, 'object');
  assert.deepEqual(Object.keys(syncRet), []);
  await p.settle();
  assert.ok(received && received.instance && received.instance.exports, 'receiveInstance must get a live WebAssembly.Instance');
  assert.ok(received.mod, 'receiveInstance must also receive the compiled module');
});

test('Join Line retries WASM pre-compilation if initial download warmup failed transiently', async () => {
  let phase = 'gathering';
  let go = false;
  const p = startEnginePage('Bob', {
    wasmResponse: (attempt) => (attempt === 1
      ? { status: 503, ok: false, headers: new Map(), arrayBuffer: async () => new ArrayBuffer(0) }
      : wasmOk()),
    lobbyAnswer: () => ({
      status: { state: 'ready', release_id: RELEASE, release_tag: '0123456789ab', map: 'ndu', map_title: 'Nacht der Untoten', players: [] },
      map: { name: 'ndu', title: 'Nacht der Untoten', author: 'NZ:P Team', image: false },
      lobby: {
        members: [], outside: [], match_running: phase !== 'gathering', playing: 0, full: false, max_players: 4,
        countdown: null, countdown_total: 3, waiting_for_server: false, selection: null, ballot: null,
        notice: null, poll: 0.4, last_match: null,
        you: { name: 'Bob', phase, ready: true, autojoin: false, host: false,
               go, run: 'run-1', via: 'release', ended: false, release: '1111111111111111', match: '2222222222222222', vote: null },
      },
      error: null,
    }),
  });
  await p.settle();
  assert.equal(p.reports.at(-1).files, 'done', 'transient wasm warmup failure must not fail asset download');
  assert.equal(p.wasmRequests.length, 1);

  // Entering Join Line retries pre-compilation cleanly before you.go.
  phase = 'line';
  p.fireTimers(400);
  await p.settle();
  assert.equal(p.wasmRequests.length, 2, 'entering Join Line should retry WASM pre-compilation');
  assert.equal(p.win.Module, undefined);

  phase = 'connecting';
  go = true;
  p.fireTimers(400);
  await p.settle();
  assert.equal(typeof p.win.Module?.instantiateWasm, 'function');
});

test('startGame falls back to ftewebgl default loader when WASM pre-compilation fails', async () => {
  const p = startEnginePage('Alice'); // default wasmResponse returns invalid 1-byte buffer
  await p.settle();
  assert.ok(p.win.Module, 'engine must still start');
  assert.equal(p.win.Module.instantiateWasm, undefined, 'failed pre-compile must omit instantiateWasm so ftewebgl falls back');
});

test('in-game lobby polls skip rebuilding hidden lobby DOM and resume rendering after leaveToLobby', async () => {
  let inGame = true;
  let pollCount = 0;
  const p = startEnginePage('Alice', {
    lobbyAnswer: (_body, done) => {
      pollCount += 1;
      return {
        status: { state: 'ready', release_id: RELEASE, release_tag: '0123456789ab', map: 'ndu', map_title: 'Nacht der Untoten', players: ['Alice'] },
        map: { name: 'ndu', title: 'Nacht der Untoten', author: 'NZ:P Team', image: false },
        lobby: {
          members: [{ name: 'Alice', host: true, you: true, ready: false, files: 'done', progress: 100, phase: inGame ? 'playing' : 'gathering', autojoin: false }],
          outside: [], match_running: inGame, playing: inGame ? 1 : 0, full: false, max_players: 4,
          countdown: null, countdown_total: 3, waiting_for_server: false, selection: null, ballot: null,
          notice: null, poll: 2, last_match: null,
          you: { name: 'Alice', phase: inGame ? 'playing' : 'gathering', ready: false, autojoin: false, host: true,
                 go: inGame && done, run: 'run-1', via: 'release', ended: false, release: '1111111111111111', match: '2222222222222222', vote: null },
        },
        game_over_ack: true,
        error: null,
      };
    },
  });
  await p.settle();
  p.consoleObj.log('Connected to wss://example.com/socket?r=0123456789ab');
  p.consoleObj.log('[INFO]: Alice spawned.');
  await p.settle();
  assert.equal(p.elements['game-view'].hidden, false, 'game view must be visible while playing');

  let rosterRebuilds = 0;
  let actionRebuilds = 0;
  p.elements.roster.replaceChildren = () => { rosterRebuilds += 1; };
  p.elements.actions.replaceChildren = () => { actionRebuilds += 1; };

  const beforePolls = pollCount;
  for (let i = 0; i < 4; i += 1) {
    p.fireTimers(2000);
    await p.settle();
  }
  assert.equal(pollCount, beforePolls + 4, 'polls must still execute while in-game');
  assert.equal(rosterRebuilds, 0, 'hidden lobby roster must not be rebuilt during in-game polls');
  assert.equal(actionRebuilds, 0, 'hidden lobby actions must not be rebuilt during in-game polls');

  // After Game Over -> leaveToLobby(), lobby rendering resumes immediately and on subsequent polls.
  p.consoleObj.log('[STATS] 3 25 0 1 4200 Alice');
  p.consoleObj.log('[STATS COUNT] 1');
  p.consoleObj.log('[INFO]: Game over at round 3.');
  inGame = false;
  await p.settle();
  assert.equal(p.reports.at(-1).game_over?.round, 3, 'Game Over stats must still be parsed');
  assert.equal(p.reports.at(-1).game_over?.stats?.length, 1);
  p.fireTimers(4000);
  await p.settle();
  assert.equal(p.elements['game-view'].hidden, true, 'game view must hide on leaveToLobby');
  assert.ok(rosterRebuilds >= 1, 'lobby roster must render on leaveToLobby');
  const afterLeave = rosterRebuilds;
  p.fireTimers(2000);
  await p.settle();
  assert.ok(rosterRebuilds > afterLeave, 'lobby roster must resume rendering on lobby polls');
});

test('startGame requests high-performance WebGL context with safe fallback', async () => {
  const nativeCtx = { ok: 'webgl2-hp' };
  const calls = [];
  let go = false;
  let rejectHighPerf = false;
  let throwHighPerf = false;
  const p = startEnginePage('Alice', {
    lobbyAnswer: (_body, done) => ({
      status: { state: 'ready', release_id: RELEASE, release_tag: '0123456789ab', map: 'ndu', map_title: 'Nacht der Untoten', players: [] },
      map: { name: 'ndu', title: 'Nacht der Untoten', author: 'NZ:P Team', image: false },
      lobby: {
        members: [], outside: [], match_running: go, playing: 0, full: false, max_players: 4,
        countdown: go ? null : 5, countdown_total: 5, waiting_for_server: false, selection: null, ballot: null,
        notice: null, poll: 2, last_match: null,
        you: { name: 'Alice', phase: go ? 'connecting' : 'gathering', ready: true, autojoin: false, host: true,
               go: go && done, run: 'run-1', via: 'release', ended: false, release: '1111111111111111', match: '2222222222222222', vote: null },
      },
      error: null,
    }),
  });
  await p.settle();
  // Active lobby countdown interval must be cleared when startGame() launches the engine.
  assert.ok(p.elements['launch-title'].textContent.includes('Starting'), 'countdown should be active before startGame');
  p.elements['game-canvas'].getContext = function (type, attrs) {
    calls.push({ type, attrs });
    if (throwHighPerf && attrs && attrs.powerPreference === 'high-performance') throw new Error('unsupported attr');
    if (rejectHighPerf && attrs && attrs.powerPreference === 'high-performance') return null;
    return nativeCtx;
  };
  go = true;
  p.fireTimers(2000);
  await p.settle();
  const titleAtLaunch = p.elements['launch-title'].textContent;
  p.fireTimers(1000);
  await p.settle();
  assert.equal(p.elements['launch-title'].textContent, titleAtLaunch, 'countdown interval must not tick after startGame');
  const canvas = p.win.Module.canvas;
  const clone = (v) => JSON.parse(JSON.stringify(v));
  const gl = canvas.getContext('webgl2', { antialias: false, alpha: false });
  assert.equal(gl, nativeCtx);
  assert.deepEqual(clone(calls[0]), { type: 'webgl2', attrs: { antialias: false, alpha: false, powerPreference: 'high-performance' } });

  // Caller-provided powerPreference must be preserved untouched.
  canvas.getContext('webgl2', { powerPreference: 'low-power' });
  assert.deepEqual(clone(calls[1]), { type: 'webgl2', attrs: { powerPreference: 'low-power' } });

  // Non-WebGL contexts pass through untouched.
  canvas.getContext('2d', { alpha: true });
  assert.deepEqual(clone(calls[2]), { type: '2d', attrs: { alpha: true } });

  // If high-performance returns null, it falls back seamlessly to the original attributes.
  rejectHighPerf = true;
  const fallback = canvas.getContext('webgl', { antialias: false });
  assert.equal(fallback, nativeCtx);
  assert.deepEqual(clone(calls[3]), { type: 'webgl', attrs: { antialias: false, powerPreference: 'high-performance' } });
  assert.deepEqual(clone(calls[4]), { type: 'webgl', attrs: { antialias: false } });

  // If high-performance throws, it falls back seamlessly to the original attributes.
  rejectHighPerf = false;
  throwHighPerf = true;
  const fallbackThrow = canvas.getContext('webgl2', { antialias: true });
  assert.equal(fallbackThrow, nativeCtx);
  assert.deepEqual(clone(calls[5]), { type: 'webgl2', attrs: { antialias: true, powerPreference: 'high-performance' } });
  assert.deepEqual(clone(calls[6]), { type: 'webgl2', attrs: { antialias: true } });
});

test('match_full message uses the configured max_players capacity and Game Over stats accept up to 16 entries', async () => {
  for (const cap of [2, 4, 8]) {
    let shown = null;
    const p = startEnginePage('Ninth', {
      lobbyAnswer: () => ({
        status: { state: 'ready', release_id: RELEASE, release_tag: '0123456789ab', map: 'ndu', map_title: 'Nacht der Untoten', players: [] },
        map: { name: 'ndu', title: 'Nacht der Untoten', author: 'NZ:P Team', image: false },
        lobby: {
          members: [], outside: [], match_running: true, playing: cap, full: true, max_players: cap,
          countdown: null, countdown_total: 3, waiting_for_server: false, selection: null, ballot: null,
          notice: null, poll: 2, last_match: null,
          you: { name: 'Ninth', phase: 'gathering', ready: false, autojoin: false, host: false,
                 go: false, run: null, via: null, ended: false, release: null, match: null, vote: null },
        },
        error: 'match_full',
      }),
    });
    p.elements['launch-message'].replaceChildren = (...nodes) => { shown = nodes.join(''); };
    await p.settle();
    assert.equal(shown, `The match is full (${cap} of ${cap}).`, `cap=${cap}`);
  }

  const p8 = startEnginePage('Player1', {
    lobbyAnswer: (_body, done) => ({
      status: { state: 'ready', release_id: RELEASE, release_tag: '0123456789ab', map: 'ndu', map_title: 'Nacht der Untoten', players: [] },
      map: { name: 'ndu', title: 'Nacht der Untoten', author: 'NZ:P Team', image: false },
      lobby: {
        members: [], outside: [], match_running: true, playing: 8, full: true, max_players: 8,
        countdown: null, countdown_total: 3, waiting_for_server: false, selection: null, ballot: null,
        notice: null, poll: 2, last_match: null,
        you: { name: 'Player1', phase: 'playing', ready: false, autojoin: false, host: true,
               go: done, run: 'run-1', via: 'release', ended: false, release: '1111111111111111', match: '2222222222222222', vote: null },
      },
      error: null,
    }),
  });
  await p8.settle();
  p8.consoleObj.log('Connected to wss://example.com/socket?r=0123456789ab');
  p8.consoleObj.log('[INFO]: Player1 spawned.');
  for (let i = 1; i <= 10; i += 1) {
    p8.consoleObj.log(`[STATS] 4 ${i * 5} 0 1 ${i * 500} Player${i}`);
  }
  p8.consoleObj.log('[STATS COUNT] 10');
  p8.consoleObj.log('[INFO]: Game over at round 4.');
  await p8.settle();
  assert.equal(p8.reports.at(-1).game_over?.expected, 10);
  assert.equal(p8.reports.at(-1).game_over?.stats?.length, 10);
});

test('stale snapshots warn even while messages and applied server timestamps advance', async () => {
  const p = startEnginePage();
  await p.settle();
  const socket = new p.win.WebSocket('wss://example.com/socket?r=0123456789ab');
  const sample = (elapsed, serverTime) => {
    p.setTime(elapsed);
    socket.dispatchEvent(new Event('message'));
    p.consoleObj.log(`[NZP WORLD] ${serverTime}`);
    p.fireTimers(1000);
  };
  // Slow map startup should never show the warning.
  sample(0, 1);
  sample(20, 1);
  assert.equal(p.elements['reconnect-button'].hidden, true);
  p.consoleObj.log('[INFO]: Alice spawned.');
  sample(21, 2);
  for (let t = 22; t <= 25; t++) sample(t, t - 19);
  assert.equal(p.elements['reconnect-button'].hidden, true);

  for (let t = 26; t <= 39; t++) sample(t, 6 + (t - 25) * 0.25);
  assert.match(p.elements['game-status'].textContent, /behind/i);
  assert.equal(p.elements['reconnect-button'].hidden, false);
  const stale = p.win.nzpConnectionTrace().current.at(-1);
  assert.ok(stale.lagMs >= 8000);
  assert.equal(stale.lastMessageMs, 39000);
  assert.equal(stale.lastProgressMs, 39000);

  sample(40, 21);
  assert.equal(p.elements['reconnect-button'].hidden, true);
  assert.match(p.elements['game-status'].textContent, /In the game/);

  for (let t = 41; t <= 50; t++) sample(t, 21);
  assert.match(p.elements['game-status'].textContent, /stopped/i);
  assert.equal(p.win.nzpConnectionTrace().current.at(-1).lastProgressMs, 40000);

  p.setTime(51);
  p.consoleObj.log('[NZP WORLD] reset 1.5');
  p.fireTimers(1000);
  assert.equal(p.elements['reconnect-button'].hidden, true);
  for (let t = 52; t <= 130; t++) sample(t, t - 49.5);
  const trace = p.win.nzpConnectionTrace().current;
  assert.ok(trace.length <= 60);
  assert.equal(p.elements['reconnect-button'].hidden, true);
});

test('only the game socket close immediately warns and Reconnect uses the same-match Drop in', async () => {
  const p = startEnginePage();
  await p.settle();
  const socket = new p.win.WebSocket('wss://example.com/socket?r=0123456789ab');
  new p.win.WebSocket('wss://example.com/other').close();
  assert.equal(p.elements['reconnect-button'].hidden, true);
  socket.dispatchEvent(Object.assign(new Event('close'), { code: 1006, reason: 'private reason' }));
  await p.settle();

  assert.match(p.elements['game-status'].textContent, /connection closed/i);
  assert.equal(p.elements['reconnect-button'].hidden, false);
  assert.equal(p.reports.at(-1).state, 'gathering');
  assert.equal(p.reports.at(-1).left, true);
  assert.equal(p.requests.some((r) => r.op === 'dropin'), false);
  const trace = p.win.nzpConnectionTrace().current;
  assert.equal(trace.at(-1).closeCode, 1006);
  assert.doesNotMatch(JSON.stringify(trace), /private reason|example.com|synthetic-token/);

  p.elements['reconnect-button'].listeners.click[0]();
  await p.settle();
  const dropin = p.requests.find((r) => r.op === 'dropin');
  assert.equal(dropin.token, 'synthetic-token');
  assert.equal(dropin.match, '2222222222222222');
  assert.equal(dropin.report.state, 'gathering');
});

test('Reconnect during a stall waits for its Drop in when an old poll is in flight', async () => {
  let oldAnswer, reconnectAnswer;
  let hold = false;
  const p = startEnginePage('Alice', {
    lobbyAnswer: async (body, done) => {
      if (body.op === 'dropin') await new Promise((resolve) => { reconnectAnswer = resolve; });
      else if (hold) await new Promise((resolve) => { oldAnswer = resolve; });
      return {
        status: { state: 'ready', release_id: RELEASE, release_tag: '0123456789ab', map: 'ndu', players: [] },
        lobby: {
          members: [], outside: [], match_running: true, poll: 2,
          you: { name: 'Alice', phase: done ? 'playing' : 'gathering', go: done,
            run: 'run-1', match: '2222222222222222', release: '1111111111111111' }
        },
      };
    },
  });
  await p.settle();
  new p.win.WebSocket('wss://example.com/socket?r=0123456789ab');
  p.consoleObj.log('[INFO]: Alice spawned.');
  await p.settle();
  p.consoleObj.log('[NZP WORLD] reset 1');
  p.setTime(4);
  p.fireTimers(1000);
  p.setTime(8);
  p.fireTimers(1000);
  assert.equal(p.elements['reconnect-button'].hidden, false);

  hold = true;
  p.fireTimers(2000);
  assert.ok(oldAnswer);
  p.elements['reconnect-button'].listeners.click[0]();
  hold = false;
  oldAnswer();
  await p.settle();
  assert.ok(reconnectAnswer, 'the targeted Drop in was sent');
  assert.equal(p.reloads, 0, 'the old release cannot reload the game');
  reconnectAnswer();
  await p.settle();
  assert.equal(p.reloads, 1, 'the targeted Drop in can reload the game');
});

for (const failure of ['token expiry', 'failed identity renewal', 'lost identity renewal response']) {
  const tokenLostBeforeClick = failure !== 'token expiry';
  test(`manual Reconnect uses the same match after ${failure}`, async () => {
    let finishReplay;
    let loseToken = false;
    let recovery;
    const p = startEnginePage('Alice', {
      lobbyAnswer: async (body, done) => {
        if (loseToken && body.op === 'checkin') return { error: 'unknown_member' };
        if (loseToken && body.op === 'join') {
          if (failure === 'lost identity renewal response') {
            recovery = [body.report.run, body.report.game_release];
          }
          throw new Error('Temporary lobby outage');
        }
        if (body.op === 'join' && recovery &&
            (body.report.run !== recovery[0] || body.report.game_release !== recovery[1])) {
          return {
            error: 'name_taken', status: { state: 'ready' }, lobby: { members: [], outside: [], poll: 2 }
          };
        }
        if (body.op === 'dropin') {
          if (body.token === 'synthetic-token') return { error: 'unknown_member' };
          await new Promise((resolve) => { finishReplay = resolve; });
        }
        const joining = body.op === 'join';
        return {
          ...(joining ? { token: 'renewed-token' } : {}),
          status: { state: 'ready', release_id: RELEASE, release_tag: '0123456789ab', map: 'ndu', players: [] },
          lobby: {
            members: [], outside: [], match_running: true, poll: 2,
            you: { name: 'Alice', phase: done ? 'playing' : 'gathering', go: done,
              run: 'run-1', match: '2222222222222222', release: '1111111111111111' }
          },
        };
      },
    });
    await p.settle();
    loseToken = tokenLostBeforeClick;
    new p.win.WebSocket('wss://example.com/socket?r=0123456789ab').close();
    await p.settle();
    loseToken = false;
    p.elements['reconnect-button'].listeners.click[0]();
    await p.settle();
    const expected = tokenLostBeforeClick ? [] : [['synthetic-token', '2222222222222222']];
    expected.push(['renewed-token', '2222222222222222']);
    assert.deepEqual(p.requests.filter((r) => r.op === 'dropin').map((r) => [r.token, r.match]), expected);
    assert.equal(p.reloads, 0, 'an identity renewal cannot grant the old game release');
    finishReplay();
    await p.settle();
    assert.equal(p.reloads, 1, 'resume only after the targeted Drop in succeeds');
  });
}
