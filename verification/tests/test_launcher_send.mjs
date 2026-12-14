import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';
import test from 'node:test';

// The launcher's one-request-at-a-time sending (send() in launcher/launcher.js),
// run against stubbed page elements and a fetch whose answers the test releases.

const script = fs.readFileSync(new URL('../../launcher/launcher.js', import.meta.url), 'utf8');

// A page element (or anything else the launcher reaches for) that accepts every
// call and property, and keeps its event listeners.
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

function page() {
  const elements = {};
  const sent = [];        // the bodies POSTed to /api/lobby, in order
  const answers = [];     // one release function per request still in flight
  const timers = [];      // every timer callback the launcher set (its polls among them)
  const session = new Map([['nzp-lobby', JSON.stringify({ token: 'synthetic-token', name: 'Alice' })]]);
  const area = (map) => ({ getItem: (k) => (map.has(k) ? map.get(k) : null), setItem: (k, v) => map.set(k, String(v)), removeItem: (k) => map.delete(k) });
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
    setTimeout: (callback) => timers.push(callback), clearTimeout() {}, setInterval: () => 0, clearInterval() {},
    requestAnimationFrame() {},
    Event: class { constructor(type) { this.type = type; } },
    fetch: (url, options) => {
      if (url !== '/api/lobby') return new Promise(() => {});
      sent.push(JSON.parse(options.body));
      // The lobby does not answer usefully: the launcher shows a connection problem and
      // goes on with what is queued, without rendering a view.
      return new Promise((resolve) => answers.push(() => resolve({ status: 500, ok: false, json: async () => null })));
    },
  };
  vm.runInNewContext(script, context);
  const settle = () => new Promise((resolve) => setImmediate(resolve));
  return {
    sent,
    ops: () => sent.map((body) => body.op),
    async answer() {
      answers.shift()();
      for (let i = 0; i < 5; i += 1) await settle();
    },
    choose(map) {
      elements['map-select'].value = map;
      elements['map-choice'].listeners.submit[0]({ preventDefault() {} });
    },
    retry() { elements['map-retry'].listeners.click[0](); },
    poll() { timers.at(-1)(); },          // the next scheduled check-in comes due
    inFlight: () => answers.length,
  };
}

test('actions pressed while a request is in flight are all sent, in order', async () => {
  const p = page();
  assert.deepEqual(p.ops(), ['checkin']);          // the first check-in, still unanswered
  p.choose('4all');
  p.retry();
  p.choose('fake');
  await p.answer();
  assert.deepEqual(p.ops(), ['checkin', 'choose']);
  assert.equal(p.sent[1].map, '4all');
  await p.answer();
  assert.deepEqual(p.ops(), ['checkin', 'choose', 'retry']);
  await p.answer();
  assert.deepEqual(p.ops(), ['checkin', 'choose', 'retry', 'choose']);
  assert.equal(p.sent[3].map, 'fake');
  await p.answer();
  assert.equal(p.sent.length, 4);
  assert.equal(p.inFlight(), 0);
});

test('check-ins meanwhile are coalesced into one, and give way to a queued action', async () => {
  const p = page();
  await p.answer();
  p.poll();                                        // a check-in in flight
  p.poll(); p.poll(); p.poll();
  await p.answer();
  assert.deepEqual(p.ops(), ['checkin', 'checkin', 'checkin']);
  p.poll(); p.poll();                              // queued behind the third
  p.choose('4all');                                // every request checks in: the action goes instead
  p.poll();
  await p.answer();
  await p.answer();
  assert.deepEqual(p.ops(), ['checkin', 'checkin', 'checkin', 'choose']);
  assert.equal(p.inFlight(), 0);
});
