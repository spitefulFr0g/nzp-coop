// Two real engines. Delay only the remote player's downstream WebSocket frames,
// in FIFO order. All lobby HTTP requests and the host's connection stay live.
import fs from 'node:fs';
import { Client, keepRunningMap, log, sleep, waitEmpty, ORIGIN, OUT, t } from './lib.mjs';

const results = [];
function check(name, ok, detail) {
  results.push({ name, ok: Boolean(ok), detail });
  log(ok ? 'PASS' : 'FAIL', name, detail ? JSON.stringify(detail) : '');
  if (!ok) throw new Error(name);
}
const sample = (client) => client.page.evaluate(() => window.nzpConnectionTrace().current.at(-1));
const waitPlaying = (client) => client.waitFor((s) => s.inGame && /In the game/.test(s.game), 'playing', 90000);
const host = new Client('host');
const remote = new Client('remote');
let link;
let throttleStart = null;
let feeder;
const backlog = [];
const matchIds = new Set();
let trace;

async function breakLink() {
  // Playwright's explicit close acts on the selected side of the routed link.
  // Close both the real upstream connection and the page's WebSocket.
  const { server, page } = link;
  await Promise.all([server.close({ code: 1011 }), page.close({ code: 1011 })]);
}

function feed(cutoff = Infinity) {
  while (backlog.length && backlog[0].at <= cutoff) link.page.send(backlog.shift().message);
}

try {
  await host.open();
  await remote.open();
  await remote.ctx.grantPermissions(['clipboard-read', 'clipboard-write'], { origin: ORIGIN });
  await remote.page.routeWebSocket((url) => url.pathname === '/socket', (page) => {
    const server = page.connectToServer();
    link = { page, server };
    server.onMessage((message) => {
      if (throttleStart === null) page.send(message);
      else backlog.push({ at: performance.now(), message });
    });
  });
  remote.page.on('response', async (response) => {
    if (!response.url().endsWith('/api/lobby')) return;
    const data = await response.json().catch(() => null);
    if (data?.lobby.you?.go) matchIds.add(data.lobby.you.match);
  });
  await waitEmpty();
  await host.waitFor((s) => /· 0 HERE/.test(s.label), 'empty lobby');
  await host.join('Alice');
  await host.waitFor((s) => !s.form && !s.files && s.actions.includes('Ready'), 'host files', 180000);
  await remote.join('Bob');
  await remote.waitFor((s) => !s.form && !s.files && s.actions.includes('Ready'), 'remote files', 180000);
  await keepRunningMap(host);
  await remote.click('Ready');
  await host.click('Ready');
  await Promise.all([waitPlaying(host), waitPlaying(remote)]);

  const reconnect = remote.page.locator('#reconnect-button');
  const cleanStart = await sample(remote);
  let clean = true;
  for (let i = 0; i < 30; i++) {
    await sleep(1000);
    const [a, b] = await Promise.all([host.state(), remote.state()]);
    clean &&= a.inGame && b.inGame && /In the game/.test(a.game) && /In the game/.test(b.game);
  }
  const before = await sample(remote);
  check('30 seconds of clean co-op without warnings', clean && before.worldMs - cleanStart.worldMs >= 28000,
    { worldAdvanceMs: before.worldMs - cleanStart.worldMs });

  throttleStart = performance.now();
  feeder = setInterval(() => feed(throttleStart + (performance.now() - throttleStart) / 4), 50);
  await reconnect.waitFor({ state: 'visible', timeout: 22000 });
  const stale = await sample(remote);
  const hostNow = await sample(host);
  check('warning and Reconnect while frames arrive and stale snapshots are applied',
    /behind/.test((await remote.state()).game) && stale.messages > before.messages
      && stale.worldMs > before.worldMs && stale.lagMs >= 4000 && hostNow.worldMs - stale.worldMs >= 4000,
    { before, stale, hostWorldMs: hostNow.worldMs });

  clearInterval(feeder);
  throttleStart = null;
  feed();
  const openLink = link;
  await reconnect.waitFor({ state: 'hidden', timeout: 20000 });
  const recovered = await sample(remote);
  check('same socket catches up and clears warning without a click',
    link === openLink && /In the game/.test((await remote.state()).game) && recovered.lagMs < 1500,
    recovered);

  const closeAt = performance.now();
  await breakLink();
  await reconnect.waitFor({ state: 'visible', timeout: 5000 });
  const closed = await sample(remote);
  check('real socket closure warns immediately with its close code',
    /Game connection closed/.test((await remote.state()).game) && closed.closeCode === 1011,
    { observedWithinMs: Math.round(performance.now() - closeAt), code: closed.closeCode });
  const traceBeforeReconnect = await remote.page.evaluate(() => window.nzpConnectionTrace().current);
  const copy = remote.page.locator('#copy-game-trace');
  await copy.click();
  await remote.page.waitForFunction(() => document.querySelector('#copy-game-trace').textContent === 'Trace copied');
  const copied = await remote.page.evaluate(async () => JSON.parse(await navigator.clipboard.readText()));
  check('Copy connection trace writes the closed game trace to the clipboard',
    JSON.stringify(copied.current) === JSON.stringify(traceBeforeReconnect));
  await remote.shot('s11-connection-closed', 'acceptance');
  await reconnect.click();
  await waitPlaying(remote);
  const previous = await remote.page.evaluate(() => window.nzpConnectionTrace().previous);
  check('manual Reconnect reuses the running match and keeps the previous trace',
    link !== openLink && matchIds.size === 1 && !matchIds.has(null)
      && previous.at(-1).closeCode === closed.closeCode && /In the game/.test((await host.state()).game),
    { matchCount: matchIds.size, savedSamples: previous.length });
  trace = traceBeforeReconnect;

  // Let the host's live match finish while the remote player is disconnected.
  await breakLink();
  await reconnect.waitFor({ state: 'visible', timeout: 5000 });
  await host.waitFor((s) => !s.inGame && /Ready/.test(s.actions.join(' ')), 'Game Over lobby', 180000);
  const remoteLobby = await remote.waitFor((s) => !s.inGame, 'same match ended, back in the lobby', 10000);
  check('remote returns to the lobby when its match ends during the outage',
    !remoteLobby.form && remoteLobby.actions.includes('Ready') && !remoteLobby.actions.some((a) => /Drop in/.test(a)));
} catch (error) {
  if (results.every((r) => r.ok)) results.push({ name: 'scenario completed', ok: false, detail: error.message });
  log('FAIL', error.message);
  await remote.shot('s11-failure', 'failure').catch(() => {});
} finally {
  clearInterval(feeder);
  const latestTrace = await remote.page?.evaluate(() => window.nzpConnectionTrace?.()).catch(() => null);
  fs.writeFileSync(`${OUT}/s11.json`, JSON.stringify({ results, elapsed_s: Number(t()), trace, latestTrace }, null, 2));
  await Promise.all([host.close(), remote.close()]);
  log(`${results.filter((r) => r.ok).length}/${results.length} passed`);
  if (results.some((r) => !r.ok)) process.exitCode = 1;
}
