// Waiting, floating-point timing tolerance, navigation reload, and CDP throttle helpers.
// No imports, no environment: unit-tested in verification/tests/test_wait.mjs and
// verification/tests/test_harness_defects.mjs.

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

// Subtract two timestamps with fixed decimal precision so IEEE-754 artefacts like
// 172.7 - 168.8 === 3.8999999999999773 do not falsely fail boundary checks.
export function deltaSeconds(end, start) {
  if (!Number.isFinite(end) || !Number.isFinite(start)) return NaN;
  return Number((end - start).toFixed(6));
}

export function withinBounds(value, { min = -Infinity, max = Infinity, epsilon = 1e-6 } = {}) {
  if (!Number.isFinite(value)) return false;
  const rounded = Number(value.toFixed(6));
  return rounded >= min - epsilon && rounded <= max + epsilon;
}

// State-based polling helper (replaces blind sleeps).
export async function waitForCondition(read, pred, what, { timeout = 15000, pause = 100 } = {}) {
  const end = Date.now() + timeout;
  let last;
  while (Date.now() < end) {
    last = await read();
    if (await pred(last)) return last;
    const rest = end - Date.now();
    if (rest > 0) await pauseFor(Math.min(pause, rest));
  }
  throw new Error(`timed out waiting for ${what}; last value ${JSON.stringify(last)}`);
}

// Click a control that reloads/navigates the page and wait for the *new* load event.
// Unlike page.waitForLoadState('load'), page.waitForEvent('load') never resolves immediately
// on an already-loaded page before the click triggers navigation.
export async function clickAndWaitForReload(page, selector, { timeout = 30000 } = {}) {
  const loadPromise = page.waitForEvent('load', { timeout });
  await Promise.all([loadPromise, page.click(selector)]);
}

// Manage a CDP Network.emulateNetworkConditions session with guaranteed, idempotent cleanup.
export async function createCdpThrottle(ctx, page, conditions) {
  const cdp = await ctx.newCDPSession(page);
  let released = false;
  const release = async () => {
    if (released) return;
    released = true;
    try {
      await cdp.send('Network.emulateNetworkConditions', {
        offline: false, latency: 0, downloadThroughput: -1, uploadThroughput: -1,
      });
    } catch { /* page or target may already be closing */ }
    try {
      await cdp.detach();
    } catch { /* already detached */ }
  };
  try {
    await cdp.send('Network.enable');
    await cdp.send('Network.emulateNetworkConditions', {
      offline: false, latency: 0, uploadThroughput: -1, ...conditions,
    });
  } catch (error) {
    await release();
    throw error;
  }
  return { cdp, release };
}
