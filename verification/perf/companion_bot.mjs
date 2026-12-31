// Local companion player(s) for multi-player in-game performance benchmarks.
//
// Environment:
//   NZP_ORIGIN          player origin, e.g. http://127.0.0.1:18680 (required)
//   NZP_PASSWORD_FILE   file holding player password (or NZP_PASSWORD)
//   PLAYWRIGHT_CORE     path to playwright-core/index.mjs
//   CHROME              optional browser executable path
//   BOT_NAMES           comma-separated local player names (default: "Alice")
//   WAIT_FOR            remote player name to wait for before clicking Ready (default: "Bob")
//   MAP_CHOICE          map name Host selects once WAIT_FOR is Ready (optional)
//   DURATION_S          seconds to stay in-game after spawning (default: 55)
//   BURST_AT_S          optional seconds after Host spawns to trigger 4x game.pk3 download burst
//   OUT_DIR             directory for profiles/logs (default: verification/out/perf/bots)
import fs from 'node:fs';
import path from 'node:path';
import { execSync } from 'node:child_process';

const { chromium } = await import(process.env.PLAYWRIGHT_CORE || 'playwright-core');
const ORIGIN = (process.env.NZP_ORIGIN || '').replace(/\/$/, '');
if (!ORIGIN) throw new Error('Set NZP_ORIGIN');
const PASSWORD = process.env.NZP_PASSWORD || fs.readFileSync(process.env.NZP_PASSWORD_FILE, 'utf8').trim();
const BOT_NAMES = (process.env.BOT_NAMES || 'Alice').split(',').map((s) => s.trim()).filter(Boolean);
const WAIT_FOR = process.env.WAIT_FOR || 'Bob';
const MAP_CHOICE = process.env.MAP_CHOICE || '';
const DURATION_S = Number(process.env.DURATION_S || 55);
const BURST_AT_S = process.env.BURST_AT_S ? Number(process.env.BURST_AT_S) : null;
const OUT_DIR = process.env.OUT_DIR || 'verification/out/perf/bots';
const EXE = process.env.CHROME || undefined;
fs.mkdirSync(OUT_DIR, { recursive: true });

const t0 = Date.now();
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const log = (...a) => console.log(`[${((Date.now() - t0) / 1000).toFixed(2)}s ${new Date().toISOString()}]`, ...a);

async function openBot(name, idx) {
  const dir = path.join(OUT_DIR, `prof-${name}`);
  fs.rmSync(dir, { recursive: true, force: true });
  const ctx = await chromium.launchPersistentContext(dir, {
    executablePath: EXE,
    headless: true,
    viewport: { width: 640, height: 400 },
    args: ['--use-gl=angle', '--use-angle=swiftshader', '--enable-unsafe-swiftshader',
      '--autoplay-policy=no-user-gesture-required', '--mute-audio'],
  });
  const page = ctx.pages()[0] || await ctx.newPage();
  page.on('console', (m) => {
    const txt = m.text();
    if (/Connected to ws:|COM_WriteFile: ach\.dat|has joined|spawned\.|Game over|\[launcher\]|Downloading package/.test(txt)) {
      log(`BOT(${name}) CON:`, txt);
    }
  });
  await page.goto(ORIGIN + '/');
  if (page.url().includes('/auth/login')) {
    await page.fill('input[name=password]', PASSWORD);
    await Promise.all([page.waitForURL(ORIGIN + '/'), page.click('button[type=submit]')]);
  }
  // Builds from before the game picker serve the launcher at the root; this harness compares builds.
  if (!await page.$('#lobby-card')) await page.goto(ORIGIN + '/nzp/');
  await page.waitForSelector('#lobby-card');
  await page.fill('#player-name', name);
  await page.click('#join-button');
  await page.waitForFunction(() => {
    const f = document.querySelector('#my-files');
    const r = document.querySelector('#actions button');
    return r && (!f || f.hidden);
  }, undefined, { timeout: 90000 });
  log(`BOT(${name}) files ready (slot ${idx + 1})`);
  return { name, dir, ctx, page };
}

async function runActiveInputs(bot, durationMs) {
  const cdp = await bot.ctx.newCDPSession(bot.page);
  const enter = { key: 'Enter', code: 'Enter', windowsVirtualKeyCode: 13 };
  await bot.page.focus('#game-canvas').catch(() => {});
  await bot.page.keyboard.press('Backquote').catch(() => {});
  await sleep(300);
  for (const ch of 'bind f +attack') await cdp.send('Input.dispatchKeyEvent', { type: 'char', text: ch, key: ch });
  await cdp.send('Input.dispatchKeyEvent', { type: 'rawKeyDown', ...enter });
  await cdp.send('Input.dispatchKeyEvent', { type: 'keyUp', ...enter });
  await sleep(250);
  await bot.page.keyboard.press('Backquote').catch(() => {});
  await sleep(200);

  const end = Date.now() + durationMs;
  const moveKeys = ['w', 'a', 's', 'd'];
  let step = 0;
  while (Date.now() < end) {
    const inGame = await bot.page.evaluate(() => document.body.classList.contains('in-game')).catch(() => false);
    if (!inGame) break;
    const mk = moveKeys[step % moveKeys.length];
    await bot.page.keyboard.down(mk).catch(() => {});
    await bot.page.keyboard.down('f').catch(() => {});
    await sleep(180);
    await bot.page.keyboard.up('f').catch(() => {});
    await sleep(250);
    await bot.page.keyboard.up(mk).catch(() => {});
    if (step % 4 === 3) await bot.page.keyboard.press('r').catch(() => {});
    step += 1;
    await sleep(800);
  }
}

const bots = [];
try {
  for (let i = 0; i < BOT_NAMES.length; i += 1) {
    bots.push(await openBot(BOT_NAMES[i], i));
  }
  const host = bots[0];
  log(`Host (${host.name}) waiting for ${WAIT_FOR} to join and mark Ready...`);
  await host.page.waitForFunction((remoteName) => {
    const items = [...document.querySelectorAll('#roster li')].map((n) => n.textContent.replace(/\s+/g, ' ').trim());
    return items.some((x) => x.includes(remoteName) && x.includes('Ready'));
  }, WAIT_FOR, { timeout: 300000 });

  const isHost = await host.page.evaluate(() => !document.querySelector('#map-choice')?.hidden);
  if (isHost && MAP_CHOICE) {
    log(`Host (${host.name}) selecting map ${MAP_CHOICE}...`);
    await host.page.selectOption('#map-select', MAP_CHOICE);
    await host.page.click('#map-set');
    await sleep(250);
  }
  for (const bot of bots) {
    await bot.page.locator('#actions button', { hasText: 'Ready' }).first().click();
    log(`BOT(${bot.name}) clicked Ready`);
  }

  await Promise.all(bots.map((bot) =>
    bot.page.waitForFunction(
      () => document.body.classList.contains('in-game') && /In the game/.test(document.querySelector('#game-status')?.textContent || ''),
      undefined,
      { timeout: 120000 }
    ).then(() => log(`BOT(${bot.name}) IN THE GAME!`))
  ));

  const burstPromise = (async () => {
    if (BURST_AT_S === null) return;
    await sleep(BURST_AT_S * 1000);
    const cookies = await host.ctx.cookies(ORIGIN);
    const sess = cookies.find((c) => c.name === 'nzp_player_session')?.value;
    const status = await host.page.evaluate(() => fetch('/api/status', { credentials: 'same-origin' }).then((r) => r.json()));
    if (!sess || !status?.release_id) return;
    const startEpoch = Date.now();
    log(`BURST_START epoch=${startEpoch} release=${status.release_id}`);
    try {
      execSync(`bash -c 'for i in 1 2 3 4; do curl -s -o /dev/null -H "Cookie: nzp_player_session=${sess}" "${ORIGIN}/releases/${status.release_id}/nzp/game.pk3" --limit-rate 15M & done; wait'`, { timeout: 30000 });
    } catch (e) {
      log('BURST_ERR:', e.message);
    }
    const endEpoch = Date.now();
    log(`BURST_END epoch=${endEpoch} duration_ms=${endEpoch - startEpoch}`);
  })();

  await Promise.all([
    burstPromise,
    ...bots.map((bot) => runActiveInputs(bot, DURATION_S * 1000)),
  ]);
  log('All companion bots completed active window.');
} finally {
  for (const bot of bots) {
    await bot.ctx.close().catch(() => {});
    fs.rmSync(bot.dir, { recursive: true, force: true });
  }
}
