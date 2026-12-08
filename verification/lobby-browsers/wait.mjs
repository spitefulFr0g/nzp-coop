// Waiting for an HTTP status with a hard deadline. No imports, no environment: unit-tested
// with fake fetches in verification/tests/test_wait.mjs.

const pauseFor = (ms) => new Promise((r) => setTimeout(r, ms));

// Wait until `url` answers `status` (redirects are not followed), at most `timeout` ms in all.
// Each request gets only the time left: it is aborted at the deadline, and if a fetch ignores
// the abort, the wait stops waiting for it anyway.
export async function waitHttp(url, status = 200, timeout = 20000, { fetch = globalThis.fetch, pause = 200 } = {}) {
  const end = Date.now() + timeout;
  let last = 'no answer';
  for (let left = timeout; left > 0; left = end - Date.now()) {
    let timer;
    const abort = new AbortController();
    const deadline = new Promise((_, reject) => {
      timer = setTimeout(() => {
        const error = new DOMException('request deadline', 'TimeoutError');
        abort.abort(error);
        reject(error);
      }, left);
    });
    try {
      const answer = await Promise.race([fetch(url, { redirect: 'manual', signal: abort.signal }), deadline]);
      last = answer.status;
      if (last === status) return;
    } catch (e) {
      last = String(e?.message || e);
    } finally {
      clearTimeout(timer);
    }
    const rest = end - Date.now();
    if (rest > 0) await pauseFor(Math.min(pause, rest));
  }
  throw new Error(`${url} did not answer ${status} (last: ${last})`);
}
