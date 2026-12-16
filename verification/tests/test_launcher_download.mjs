import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';
import test from 'node:test';

// The launcher's game-file download (download() in launcher/launcher.js): it reads the
// release's client.json and loads every file it lists, the community map pk3s among them.

const script = fs.readFileSync(new URL('../../launcher/launcher.js', import.meta.url), 'utf8');
const RELEASE = 'webgl-cccccccc-fte-eeeeeee-maps-0123abcd.qc-01234567.r7';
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

function view() {
  return {
    status: { state: 'ready', release_id: RELEASE, release_tag: '0123456789ab', map: 'ndu', map_title: 'Nacht der Untoten', players: [] },
    map: { name: 'ndu', title: 'Nacht der Untoten', author: 'NZ:P Team', image: false },
    lobby: {
      members: [], outside: [], match_running: false, playing: 0, full: false, max_players: 4,
      countdown: null, countdown_total: 5, waiting_for_server: false, selection: null, ballot: null,
      notice: null, poll: 2, last_match: null,
      you: { name: 'Alice', phase: 'gathering', ready: false, autojoin: false, host: true, go: false, run: null,
             via: null, ended: null, release: null, match: null, vote: null },
    },
    error: null,
  };
}

function binary(bytes) {
  return { status: 200, ok: true, headers: new Map([['content-length', String(bytes)], ['content-type', 'application/octet-stream']]),
           body: null, arrayBuffer: async () => new ArrayBuffer(bytes) };
}

function page(listing) {
  const requested = [];
  const reports = [];
  const session = new Map([['nzp-lobby', JSON.stringify({ token: 'synthetic-token', name: 'Alice' })]]);
  const area = (map) => ({ getItem: (k) => (map.has(k) ? map.get(k) : null), setItem: (k, v) => map.set(k, String(v)), removeItem: (k) => map.delete(k) });
  const elements = {};
  const document = new Proxy(stub(), {
    get(target, key) {
      if (key === 'getElementById') return (id) => (elements[id] ||= stub());
      return target[key];
    },
  });
  const context = {
    document,
    window: { addEventListener() {}, sessionStorage: area(session), localStorage: area(new Map()), caches: null },
    location: { protocol: 'https:', host: 'example.com', reload() {} },
    AbortSignal: { timeout: () => undefined },
    setTimeout: () => 0, clearTimeout() {}, setInterval: () => 0, clearInterval() {},
    requestAnimationFrame() {},
    Event: class { constructor(type) { this.type = type; } },
    console: { log() {}, warn() {}, error() {} },
    fetch: async (url, options) => {
      if (url === '/api/lobby') {
        reports.push(JSON.parse(options.body).report);
        return { status: 200, ok: true, json: async () => view() };
      }
      requested.push(url);
      if (url === `${ROOT}client.json`) {
        if (listing === null) return { status: 404, ok: false, headers: new Map(), json: async () => null };
        return { status: 200, ok: true, headers: new Map([['content-type', 'application/json']]), json: async () => listing };
      }
      const file = (listing?.files || []).find((f) => `${ROOT}${f.path}` === url);
      if (file) return binary(file.bytes);
      if (url.endsWith('ftewebgl.js') || url.endsWith('ftewebgl.wasm')) return binary(1);
      return { status: 404, ok: false, headers: new Map(), arrayBuffer: async () => new ArrayBuffer(0) };
    },
  };
  vm.runInNewContext(script, context);
  return {
    requested, reports, elements,
    async settle() { for (let i = 0; i < 40; i += 1) await new Promise((resolve) => setImmediate(resolve)); },
  };
}

const FILES = [
  { path: 'default.fmf', bytes: 96 },
  { path: 'nzp/game.pk3', bytes: 9000 },
  { path: 'nzp/progs.pk3', bytes: 400 },
  { path: 'nzp/map-town.pk3', bytes: 300 },
  { path: 'nzp/map-tr2_manor.pk3', bytes: 200 },
];

test('every file the release lists is downloaded, community maps included', async () => {
  const p = page({ files: FILES });
  await p.settle();
  assert.deepEqual(p.requested.filter((u) => !/ftewebgl/.test(u)), [`${ROOT}client.json`, ...FILES.map((f) => ROOT + f.path)]);
  assert.equal(p.reports.at(-1).files, 'done');
  assert.equal(p.reports.at(-1).progress, 100);
});

test('a listing that names anything but the game files is refused before any download', async () => {
  for (const bad of ['nzp/qwprogs.dat', '../manifest.json', 'nzp/map-../x.pk3', 'nzp/map-Town.pk3', 'ftewebgl.js']) {
    const p = page({ files: [...FILES, { path: bad, bytes: 1 }] });
    await p.settle();
    assert.deepEqual(p.requested.filter((u) => !/ftewebgl/.test(u)), [`${ROOT}client.json`], bad);
    assert.equal(p.reports.at(-1).files, 'failed', bad);
  }
  for (const bad of [{}, { files: [] }, { files: [{ path: 'nzp/game.pk3', bytes: -1 }] }, { files: FILES.slice(1) }]) {
    const p = page(bad);
    await p.settle();
    assert.equal(p.reports.at(-1).files, 'failed', JSON.stringify(bad));
  }
});

test('a release without a file listing fails the download with a reason', async () => {
  const p = page(null);
  await p.settle();
  assert.deepEqual(p.requested.filter((u) => !/ftewebgl/.test(u)), [`${ROOT}client.json`]);
  assert.equal(p.reports.at(-1).files, 'failed');
});
