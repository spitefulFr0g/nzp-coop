import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';
import test from 'node:test';

// The launcher's asset loading and caching (launcher/launcher.js):
// - validates client.json (files + maps) before any download,
// - downloads base files + engine warmup in parallel,
// - downloads and mounts community map pk3s on demand only for the active/selected/voted map,
// - falls back to IndexedDB when window.caches is unavailable (plain HTTP) and prunes old releases.

const script = fs.readFileSync(new URL('../../launcher/launcher.js', import.meta.url), 'utf8');
const RELEASE = 'webgl-cccccccc-fte-eeeeeee-maps-0123abcd.qc-01234567.r7';
const OTHER_RELEASE = 'webgl-dddddddd-fte-eeeeeee-maps-0123abcd.qc-01234567.r7';
const ROOT = `/releases/${RELEASE}/`;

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

function makeView({ map = 'ndu', selection = null, vote = null, go = false, filesDone = false } = {}) {
  return {
    status: { state: 'ready', release_id: RELEASE, release_tag: '0123456789ab', map, map_title: map, players: [] },
    map: { name: map, title: map, author: 'NZ:P Team', image: false },
    lobby: {
      members: [], outside: [], match_running: go, playing: 0, full: false, max_players: 4,
      countdown: null, countdown_total: 3, waiting_for_server: false, selection, ballot: null,
      notice: null, poll: 2, last_match: null,
      you: {
        name: 'Alice', phase: go ? 'connecting' : 'gathering', ready: go, autojoin: false, host: true,
        go, run: go ? 'run-1' : null, via: go ? 'release' : null, ended: false,
        release: go ? '1111111111111111' : null, match: go ? '2222222222222222' : null, vote,
      },
    },
    error: null,
  };
}

function binary(bytes, fill = 7) {
  const buf = new Uint8Array(bytes).fill(fill).buffer;
  return {
    status: 200, ok: true,
    headers: new Map([['content-length', String(bytes)], ['content-type', 'application/octet-stream']]),
    body: null,
    arrayBuffer: async () => buf.slice(0),
  };
}

// Minimal in-memory IndexedDB stub supporting open, objectStore creation, get, put, delete, getAllKeys.
function makeIndexedDB(initialEntries = {}, { failOpen = false } = {}) {
  const stores = new Map([['files', new Map(Object.entries(initialEntries))]]);
  const fire = (req, prop, value) => queueMicrotask(() => {
    req.result = value;
    if (typeof req[prop] === 'function') req[prop]({ target: req });
  });
  const makeStore = (map) => ({
    get(key) {
      const req = {};
      fire(req, 'onsuccess', map.has(key) ? map.get(key) : undefined);
      return req;
    },
    put(value, key) {
      const req = {};
      map.set(key, value);
      fire(req, 'onsuccess', key);
      return req;
    },
    delete(key) {
      const req = {};
      map.delete(key);
      fire(req, 'onsuccess', undefined);
      return req;
    },
    getAllKeys() {
      const req = {};
      fire(req, 'onsuccess', [...map.keys()]);
      return req;
    },
  });
  const db = {
    objectStoreNames: { contains: (name) => stores.has(name) },
    createObjectStore(name) {
      if (!stores.has(name)) stores.set(name, new Map());
      return makeStore(stores.get(name));
    },
    transaction(name) {
      const map = stores.get(name);
      const tx = {
        objectStore: () => makeStore(map),
        oncomplete: null,
        onerror: null,
      };
      queueMicrotask(() => { if (typeof tx.oncomplete === 'function') tx.oncomplete({ target: tx }); });
      return tx;
    },
    close() {},
  };
  const indexedDB = {
    open(_name, _version) {
      const req = {};
      queueMicrotask(() => {
        if (failOpen) {
          req.error = new Error('IDB blocked');
          if (typeof req.onerror === 'function') req.onerror({ target: req });
          return;
        }
        req.result = db;
        if (typeof req.onupgradeneeded === 'function') req.onupgradeneeded({ target: req });
        if (typeof req.onsuccess === 'function') req.onsuccess({ target: req });
      });
      return req;
    },
  };
  return { indexedDB, entries: stores.get('files') };
}

function page(listing, { viewFn = null, indexedDB = undefined, deferFetches = false, releaseId = RELEASE, respond = null } = {}) {
  const root = `/releases/${releaseId}/`;
  const requested = [];
  const reports = [];
  const deferred = new Map();
  const timers = [];
  let now = 0;
  const session = new Map([['nzp-lobby', JSON.stringify({ token: 'synthetic-token', name: 'Alice' })]]);
  const area = (map) => ({ getItem: (k) => (map.has(k) ? map.get(k) : null), setItem: (k, v) => map.set(k, String(v)), removeItem: (k) => map.delete(k) });
  const elements = {};
  const document = new Proxy(stub(), {
    get(target, key) {
      if (key === 'getElementById') return (id) => (elements[id] ||= stub());
      if (key === 'createTextNode') return (text) => String(text);
      return target[key];
    },
  });
  const win = {
    addEventListener() {},
    sessionStorage: area(session),
    localStorage: area(new Map()),
    caches: undefined,
    indexedDB,
  };
  const context = {
    document,
    window: win,
    indexedDB,
    performance: { now: () => now },
    location: { protocol: 'http:', host: '192.168.1.20:8080', reload() {} },
    AbortSignal: { timeout: () => undefined },
    setTimeout: (fn, ms) => { timers.push({ fn, ms }); return timers.length; },
    clearTimeout() {},
    setInterval: () => 0, clearInterval() {},
    requestAnimationFrame() {},
    Event: class { constructor(type) { this.type = type; } },
    console: { log() {}, warn() {}, error() {}, info() {} },
    fetch: async (url, options) => {
      if (url === '/api/lobby') {
        const body = JSON.parse(options.body);
        reports.push(body.report);
        const answer = viewFn ? viewFn(body) : makeView();
        answer.status.release_id = releaseId;
        return { status: 200, ok: true, json: async () => answer };
      }
      requested.push(url);
      if (url === `${root}client.json`) {
        if (listing === null) return { status: 404, ok: false, headers: new Map(), json: async () => null };
        return { status: 200, ok: true, headers: new Map([['content-type', 'application/json']]), json: async () => listing };
      }
      const answer = respond && respond(url);
      if (answer) return answer;
      const makeResp = () => {
        const file = (listing?.files || []).find((f) => `${root}${f.path}` === url);
        if (file) return binary(file.bytes);
        if (url.endsWith('ftewebgl.js') || url.endsWith('ftewebgl.wasm')) return binary(16);
        return { status: 404, ok: false, headers: new Map(), arrayBuffer: async () => new ArrayBuffer(0) };
      };
      if (deferFetches) {
        return new Promise((resolve) => {
          deferred.set(url, () => resolve(makeResp()));
        });
      }
      return makeResp();
    },
  };
  vm.runInNewContext(script, context);
  return {
    win, requested, reports, elements, deferred, timers,
    async settle(n = 50) { for (let i = 0; i < n; i += 1) await new Promise((resolve) => setImmediate(resolve)); },
    async waitFor(pred, timeoutMs = 2000) {
      const deadline = Date.now() + timeoutMs;
      while (!pred()) {
        if (Date.now() >= deadline) throw new Error('timed out waiting for condition');
        await new Promise((resolve) => setTimeout(resolve, 5));
      }
    },
    advance(ms) { now += ms; },
    triggerPoll() { const last = timers.at(-1); if (last) last.fn(); },
  };
}

const FILES = [
  { path: 'default.fmf', bytes: 96 },
  { path: 'nzp/game.pk3', bytes: 9000 },
  { path: 'nzp/progs.pk3', bytes: 400 },
  { path: 'nzp/map-town.pk3', bytes: 300 },
  { path: 'nzp/map-tr2_manor.pk3', bytes: 200 },
];
const MAPS = { town: 'nzp/map-town.pk3', TR2_Manor: 'nzp/map-tr2_manor.pk3' };
const LISTING = { files: FILES, maps: MAPS };

test('base files and engine warmup download in parallel, skipping community maps on stock maps', async () => {
  const p = page(LISTING, { deferFetches: true });
  await p.settle();
  // Before any single asset response resolves, all 3 base files + 2 engine files are already in flight!
  const assetReqs = p.requested.filter((u) => u !== `${ROOT}client.json`).sort();
  assert.deepEqual(assetReqs, [
    `${ROOT}default.fmf`,
    `${ROOT}ftewebgl.js`,
    `${ROOT}ftewebgl.wasm`,
    `${ROOT}nzp/game.pk3`,
    `${ROOT}nzp/progs.pk3`,
  ]);
  for (const resolve of p.deferred.values()) resolve();
  await p.settle();
  assert.equal(p.reports.at(-1).files, 'done');
  assert.equal(p.reports.at(-1).progress, 100);
});

test('stock map start mounts only base files; community map downloads and mounts only its pk3 on demand', async () => {
  let state = { map: 'ndu', selection: null, vote: null, go: false };
  const pStock = page(LISTING, {
    viewFn: (body) => makeView({ ...state, go: body.report?.files === 'done' }),
  });
  await pStock.settle();
  await pStock.waitFor(() => pStock.win.Module);
  assert.deepEqual(Object.keys(pStock.win.Module.files).sort(), ['default.fmf', 'nzp/game.pk3', 'nzp/progs.pk3']);
  assert.equal(pStock.requested.some((u) => u.includes('map-')), false);

  // Now a community map (TR2_Manor) is selected, then launched: only map-tr2_manor.pk3 is downloaded & mounted.
  state = { map: 'ndu', selection: { map: 'TR2_Manor', title: 'Croft Manor', state: 'preparing' }, vote: null, go: false };
  const pComm = page(LISTING, {
    viewFn: (body) => makeView({ ...state }),
  });
  await pComm.settle();
  assert.ok(pComm.requested.includes(`${ROOT}nzp/map-tr2_manor.pk3`), 'selected community map should prefetch');
  assert.equal(pComm.requested.includes(`${ROOT}nzp/map-town.pk3`), false, 'unselected community map must not download');

  // Release into match on TR2_Manor
  state = { map: 'TR2_Manor', selection: null, vote: null, go: true };
  pComm.triggerPoll();
  await pComm.settle();
  await pComm.waitFor(() => pComm.win.Module);
  assert.deepEqual(Object.keys(pComm.win.Module.files).sort(), [
    'default.fmf',
    'nzp/game.pk3',
    'nzp/map-tr2_manor.pk3',
    'nzp/progs.pk3',
  ]);
  assert.equal(pComm.win.Module.files['nzp/map-tr2_manor.pk3'].byteLength, 200);
});

test('voting for a community map in a ballot prefetches only that map pk3', async () => {
  const p = page(LISTING, {
    viewFn: () => makeView({ map: 'ndu', vote: 'town' }),
  });
  await p.settle();
  assert.ok(p.requested.includes(`${ROOT}nzp/map-town.pk3`));
  assert.equal(p.requested.includes(`${ROOT}nzp/map-tr2_manor.pk3`), false);
});

test('IndexedDB cache fallback stores PK3s on plain HTTP, serves warm reload with 0 PK3 fetches, and prunes old releases', async () => {
  const staleKey = '/releases/webgl-old00000-fte-eeeeeee-maps-0123abcd/nzp/game.pk3';
  const idb = makeIndexedDB({ [staleKey]: { buffer: new ArrayBuffer(10), size: 10, type: 'application/octet-stream' } });

  // Cold load: fetches from network, populates IndexedDB, and prunes stale release entry.
  const cold = page(LISTING, { indexedDB: idb.indexedDB });
  await cold.settle();
  assert.equal(cold.reports.at(-1).files, 'done');
  assert.equal(idb.entries.has(staleKey), false, 'older release key must be pruned');
  const gameKey = '/releases/webgl-cccccccc-fte-eeeeeee-maps-0123abcd/nzp/game.pk3';
  assert.ok(idb.entries.has(gameKey), 'game.pk3 must be cached in IndexedDB');

  // Warm reload: 0 network requests for base PK3/fmf files!
  const warm = page(LISTING, { indexedDB: idb.indexedDB });
  await warm.settle();
  assert.equal(warm.reports.at(-1).files, 'done');
  const pk3Fetches = warm.requested.filter((u) => /default\.fmf|\.pk3$/.test(u));
  assert.deepEqual(pk3Fetches, [], `warm reload must serve PK3s from IndexedDB, got: ${JSON.stringify(pk3Fetches)}`);

  // Corrupted/truncated IndexedDB entry is evicted and re-fetched from network.
  idb.entries.set(gameKey, { buffer: new ArrayBuffer(123), size: 123, type: 'application/octet-stream' });
  const repaired = page(LISTING, { indexedDB: idb.indexedDB });
  await repaired.settle();
  assert.equal(repaired.reports.at(-1).files, 'done');
  assert.deepEqual(repaired.requested.filter((u) => /default\.fmf|\.pk3$/.test(u)), [`${ROOT}nzp/game.pk3`]);
  assert.equal(idb.entries.get(gameKey).size, 9000);

  // A new client release prunes the previous client release's keys.
  const newer = page(LISTING, { indexedDB: idb.indexedDB, releaseId: OTHER_RELEASE });
  await newer.settle();
  assert.equal(idb.entries.has(gameKey), false, 'previous client release must be pruned');
});

test('IndexedDB open failure degrades gracefully to network download', async () => {
  const idb = makeIndexedDB({}, { failOpen: true });
  const p = page(LISTING, { indexedDB: idb.indexedDB });
  await p.settle();
  assert.equal(p.reports.at(-1).files, 'done');
  assert.ok(p.requested.includes(`${ROOT}nzp/game.pk3`));
});

test('a listing that names anything but valid game files or invalid map mappings is refused before any download', async () => {
  for (const bad of ['nzp/qwprogs.dat', '../manifest.json', 'nzp/map-../x.pk3', 'nzp/map-Town.pk3', 'ftewebgl.js']) {
    const p = page({ files: [...FILES, { path: bad, bytes: 1 }], maps: MAPS });
    await p.settle();
    assert.deepEqual(p.requested.filter((u) => !/ftewebgl/.test(u)), [`${ROOT}client.json`], bad);
    assert.equal(p.reports.at(-1).files, 'failed', bad);
  }
  for (const bad of [
    {},
    { files: [] },
    { files: [{ path: 'nzp/game.pk3', bytes: -1 }] },
    { files: FILES.slice(1) },
    { files: FILES, maps: ['nzp/map-town.pk3'] },
    { files: FILES, maps: { '../evil': 'nzp/map-town.pk3' } },
    { files: FILES, maps: { town: 'nzp/game.pk3' } },
    { files: FILES, maps: { town: 'nzp/map-missing.pk3' } },
  ]) {
    const p = page(bad);
    await p.settle();
    assert.equal(p.reports.at(-1).files, 'failed', JSON.stringify(bad));
    assert.deepEqual(p.requested, [`${ROOT}client.json`], JSON.stringify(bad));
  }
});

test('a release without a file listing fails the download with a reason', async () => {
  const p = page(null);
  await p.settle();
  assert.deepEqual(p.requested.filter((u) => !/ftewebgl/.test(u)), [`${ROOT}client.json`]);
  assert.equal(p.reports.at(-1).files, 'failed');
});

// ----- the community map of the next Match -----
const TOWN = `${ROOT}nzp/map-town.pk3`;
const MANOR = `${ROOT}nzp/map-tr2_manor.pk3`;
const notFound = { status: 404, ok: false, headers: new Map(), arrayBuffer: async () => new ArrayBuffer(0) };
const chosen = (map, title) => ({ map, title, state: 'ready' });
const count = (p, url) => p.requested.filter((u) => u === url).length;
const poll = async (p) => { p.triggerPoll(); await p.settle(); };

test('a failed download of the chosen map is reported, explained and retried with growing pauses until it succeeds', async () => {
  let townWorks = false;
  let network = true;
  const p = page(LISTING, {
    viewFn: () => makeView({ selection: chosen('town', 'Town') }),
    respond: (url) => {
      if (url !== TOWN || townWorks) return null;
      if (!network) throw new TypeError('Failed to fetch');
      return notFound;
    },
  });
  const messages = [];
  p.elements['launch-message'].replaceChildren = (...nodes) => messages.push(nodes.join(''));
  await p.settle();
  await poll(p);
  assert.equal(p.reports.at(-1).files, 'failed', 'a player without the map must not count as downloaded');
  assert.equal(p.elements['launch-title'].textContent, 'Map download failed');
  assert.match(messages.at(-1), /Download failed for the map Town: .*HTTP 404/);
  assert.equal(count(p, TOWN), 1);
  for (let i = 0; i < 5; i += 1) await poll(p);
  assert.equal(count(p, TOWN), 1, 'polls must not retry at once');

  p.advance(5000);
  network = false;
  await poll(p);
  assert.equal(count(p, TOWN), 2);
  await poll(p);
  assert.equal(p.reports.at(-1).files, 'failed');
  assert.match(messages.at(-1), /Failed to fetch/);
  p.advance(5000);
  await poll(p);
  assert.equal(count(p, TOWN), 2, 'the second pause is longer');
  p.advance(5000);
  townWorks = true;
  await poll(p);
  assert.equal(count(p, TOWN), 3);
  assert.equal(p.reports.at(-1).files, 'done', 'success is reported without waiting for another poll');
  assert.notEqual(p.elements['launch-title'].textContent, 'Map download failed');
  p.advance(600000);
  await poll(p);
  assert.equal(count(p, TOWN), 3);
});

test('only the chosen map counts: changing it drops an old failure, and a late result of the old map changes nothing', async () => {
  let selection = chosen('town', 'Town');
  let failTown;
  const p = page(LISTING, {
    viewFn: () => makeView({ selection }),
    respond: (url) => (url === TOWN ? new Promise((resolve) => { failTown = () => resolve(notFound); }) : null),
  });
  await p.settle();
  assert.equal(p.reports.at(-1).files, 'downloading', 'the chosen map is still on its way');
  selection = chosen('TR2_Manor', 'Croft Manor');
  await poll(p);
  assert.equal(count(p, MANOR), 1);
  assert.equal(p.reports.at(-1).files, 'done');
  failTown();
  await p.settle();
  await poll(p);
  assert.equal(p.reports.at(-1).files, 'done');
  // Back to the map whose download failed meanwhile, then to a stock map.
  selection = chosen('town', 'Town');
  await poll(p);
  await poll(p);
  assert.equal(p.reports.at(-1).files, 'failed');
  selection = chosen('ndu', 'Nacht der Untoten');
  await poll(p);
  await poll(p);
  assert.equal(p.reports.at(-1).files, 'done');
});

test('a released player whose map failed does not start the game', async () => {
  const p = page(LISTING, {
    viewFn: () => makeView({ map: 'town', go: true }),
    respond: (url) => (url === TOWN ? notFound : null),
  });
  await p.settle();
  await poll(p);
  assert.equal(p.win.Module, undefined);
  assert.equal(p.reports.at(-1).files, 'failed');
});

test('a player released while their map is still downloading waits for it, and a late failure leaves them in the lobby', async () => {
  let go = true;
  let finish;
  const p = page(LISTING, {
    viewFn: () => makeView({ map: 'town', go, selection: go ? null : chosen('town', 'Town') }),
    respond: (url) => (url === TOWN ? new Promise((resolve) => { finish = resolve; }) : null),
  });
  await p.settle();
  await poll(p);
  assert.equal(p.win.Module, undefined);
  assert.deepEqual([p.reports.at(-1).state, p.reports.at(-1).files], ['gathering', 'downloading']);
  finish(notFound);
  await p.settle();
  assert.deepEqual([p.reports.at(-1).state, p.reports.at(-1).files], ['gathering', 'failed']);
  go = false;
  await poll(p);
  assert.equal(p.elements['launch-title'].textContent, 'Map download failed');

  const ok = page(LISTING, {
    viewFn: () => makeView({ map: 'town', go: true }),
    respond: (url) => (url === TOWN ? new Promise((resolve) => { finish = resolve; }) : null),
  });
  await ok.settle();
  finish(binary(300));
  await ok.settle();
  assert.equal(ok.win.Module?.files['nzp/map-town.pk3']?.byteLength, 300, 'the game starts as soon as the map is there');
});
