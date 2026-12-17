// Scenario 4: a failed download clears Ready (Retry); a Ready player still downloading at
// the end of the countdown joins automatically; a waiting player's "Don't join".
import { Client, keepRunningMap, log, sleep, waitEmpty, OUT, t } from './lib.mjs';
import fs from 'node:fs';

const results = [];
const check = (name, ok, detail) => { results.push({ name, ok: Boolean(ok), detail }); log(ok ? 'PASS' : 'FAIL', name, detail ? JSON.stringify(detail).slice(0, 500) : ''); };

const a = await new Client('A').open();
const b = await new Client('B').open();
const c = await new Client('C').open();
const g = await new Client('G').open();
try {
  await waitEmpty(60000);
  await a.waitFor((x) => /· 0 HERE/.test(x.label), 'an empty lobby', 120000);
  await a.join('Alice'); await b.join('Bob'); await c.join('Cara');
  // 1. Failed download
  await g.page.route('**/nzp/game.pk3', async (route) => { await sleep(4000); await route.abort(); });
  await g.join('Gus');
  await g.waitFor((x) => x.actions.includes('Ready') && /game files/.test(x.files), 'Gus downloading', 20000);
  await g.click('Ready');
  let s = await g.waitFor((x) => x.title === 'Download failed', 'download failed', 30000);
  check('a failed download shows the error with Retry and clears Ready', s.actions.includes('Retry download ↻') && s.roster.some((r) => /Gus.*\(you\)Download failed/.test(r)) && /Download failed/.test(s.message), s);
  await g.shot('s4-01-download-failed');
  // 2. Retry, slowly
  await g.page.unroute('**/nzp/game.pk3');
  const cdp = await g.ctx.newCDPSession(g.page);
  await cdp.send('Network.enable');
  // Throttle Gus so he is still downloading through the countdown (~30 s for the
  // ~136 MB release with community maps, matching the original 94 MB at 3 MiB/s)
  // while still finishing in time to auto-join before idle round 1 ends.
  await cdp.send('Network.emulateNetworkConditions', { offline: false, latency: 0, downloadThroughput: 4.5 * 1024 * 1024, uploadThroughput: -1 });
  await g.click('Retry download');
  s = await g.waitFor((x) => x.actions.includes('Ready') && /game files/.test(x.files) && x.roster.some((r) => /Gus.*\(you\)Not ready/.test(r)), 'retrying', 20000);
  check('Retry restarts the download; Ready must be pressed again', true, s.roster);
  await g.click('Ready');
  // 3. Others join and Ready: the countdown starts although Gus is still downloading
  for (const x of [a, b, c]) await x.waitFor((y) => y.actions.includes('Ready'), 'ready button', 120000);
  await keepRunningMap(a);   // the map ballot has its own scenario (s8)
  await a.click('Ready'); await b.click('Ready'); await c.click('Ready');
  s = await g.waitFor((x) => /Starting in/.test(x.title), 'countdown with Gus downloading', 15000);
  check('the countdown starts while a Ready player is still downloading', /game files/.test(s.files) && s.roster.length === 4 && s.roster.every((r) => /✓ Ready/.test(r)), s);
  // 4. Bob waits in line and presses Don't join; Cara moves up
  s = await b.waitFor((x) => x.actions.includes('Don’t join'), 'Bob in line', 15000);
  await b.click('Don’t join');
  s = await b.waitFor((x) => x.roster.some((r) => /Bob\(you\)Not ready/.test(r)), 'Bob back gathering', 10000);
  check('Don’t join takes a waiting player out of the line, Ready cleared', !s.inGame, s);
  s = await c.waitFor((x) => /You’re next|In the game|Joining/.test(x.title + x.game), 'Cara next', 10000);
  check('the next player moves up', true, { title: s.title, panel: s.panel });
  await b.shot('s4-02-dont-join');
  s = await g.waitFor((x) => /You’ll join when your download finishes/.test(x.panel), 'auto-join panel', 15000);
  check('a Ready player still downloading sees "You’ll join when your download finishes"', s.title === 'Match started' && s.actions.includes('✓ Ready (cancel join)'), s);
  await g.shot('s4-03-autojoin-waiting');
  // Lift the artificial download throttle once auto-join is confirmed so Gus finishes
  // downloading and spawns before idle players are downed in round 1.
  await cdp.send('Network.emulateNetworkConditions', { offline: false, latency: 0, downloadThroughput: -1, uploadThroughput: -1 });
  s = await g.waitFor((x) => /In the game/.test(x.game), 'Gus joins by himself', 180000);
  check('the download finishes and the player joins automatically', true, s.game);
  await c.waitFor((x) => /In the game/.test(x.game), 'Cara in', 60000);
  if (process.env.NZP_CAPTURE === 'all') { await sleep(1000); await g.shot('s4-04-gus-in-game'); }
} catch (error) {
  check('scenario error', false, String(error.message || error));
  for (const [k, x] of Object.entries({ a, b, c, g })) await x.shot(`s4-error-${k}`, 'failure').catch(() => {});
} finally {
  fs.writeFileSync(`${OUT}/s4.json`, JSON.stringify({ results, elapsed_s: Number(t()), A: a.gameLines(), C: c.gameLines(), G: g.gameLines() }, null, 1));
  for (const x of [a, b, c, g]) await x.close();
  log(`${results.filter((r) => r.ok).length}/${results.length} passed`);
  if (!results.length || results.some((r) => !r.ok)) process.exitCode = 1;
}
