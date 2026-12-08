// waitHttp (verification/lobby-browsers/wait.mjs) with fake fetches: no network, no Docker.
// Run: node --test verification/tests/test_wait.mjs (test_browser_wait.py runs it with unittest).
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { waitHttp } from '../lobby-browsers/wait.mjs';

const URL = 'http://localhost:1/healthz';

test('a request that never settles still ends at the deadline', async () => {
  const begin = Date.now();
  await assert.rejects(waitHttp(URL, 200, 300, { fetch: () => new Promise(() => {}) }), /did not answer 200/);
  assert.ok(Date.now() - begin < 1000, `took ${Date.now() - begin} ms`);
});

test('each request is aborted no later than the overall deadline', async () => {
  const signals = [];
  const fetch = (url, init) => { signals.push(init.signal); return new Promise(() => {}); };
  await assert.rejects(waitHttp(URL, 200, 250, { fetch }));
  assert.equal(signals.length, 1);
  assert.equal(signals[0].aborted, true);
  assert.equal(signals[0].reason?.name, 'TimeoutError');
});

test('answers until the wanted status, without following redirects', async () => {
  const seen = [];
  const answers = [503, 302, 200];
  const fetch = async (url, init) => { seen.push(init.redirect); return { status: answers.shift() }; };
  await waitHttp(URL, 200, 5000, { fetch, pause: 1 });
  assert.deepEqual(seen, ['manual', 'manual', 'manual']);
});

test('the last answer or error is reported', async () => {
  await assert.rejects(waitHttp(URL, 200, 150, { fetch: async () => ({ status: 404 }), pause: 10 }), /last: 404/);
  await assert.rejects(waitHttp(URL, 200, 150, { fetch: async () => { throw new Error('refused'); }, pause: 10 }), /last: refused/);
});
