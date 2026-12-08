// Screenshots of a running container: player sign-in, lobby, owner sign-in and the
// owner dashboard. The dashboard is captured as served: the player password is only
// ever shown after "Show password", which this script never presses, and the script
// fails if the password text is on the page. Writes <NZP_OUT>/screens/*.png and
// screens.json (page, URL, time, secure context; no secrets).
//
// Environment as lib.mjs, plus:
//   NZP_OWNER_ORIGIN           owner origin (required)
//   NZP_OWNER_PASSWORD_FILE    file holding the owner password (required; never printed)
//   NZP_IMAGE_LABEL            free text recorded with each shot (e.g. image id and tag)
import fs from 'node:fs';
import path from 'node:path';
import { Client, ORIGIN, OUT, log } from './lib.mjs';

const need = (name) => { const v = process.env[name]; if (!v) throw new Error(`set ${name}`); return v; };
const OWNER = need('NZP_OWNER_ORIGIN').replace(/\/$/, '');
const OWNER_PASSWORD = fs.readFileSync(need('NZP_OWNER_PASSWORD_FILE'), 'utf8').trim();
const PLAYER_PASSWORD = fs.readFileSync(need('NZP_PASSWORD_FILE'), 'utf8').trim();
const DIR = path.join(OUT, 'screens');
fs.mkdirSync(DIR, { recursive: true });
const shots = [];

async function shot(page, name, what) {
  const html = await page.content();
  if (html.includes(PLAYER_PASSWORD) || html.includes(OWNER_PASSWORD)) throw new Error(`${name}: a password is on the page; not captured`);
  const file = path.join(DIR, `${name}.png`);
  await page.screenshot({ path: file, fullPage: true, timeout: 90000 });
  shots.push({ file: path.basename(file), page: what, url: page.url(), at: new Date().toISOString(),
    secureContext: await page.evaluate(() => window.isSecureContext), image: process.env.NZP_IMAGE_LABEL || null });
  log('captured', name, page.url());
}

const { chromium } = await import(process.env.PLAYWRIGHT_CORE || 'playwright-core');
const browser = async (label) => {
  const dir = path.join(OUT, 'profiles', label);
  fs.rmSync(dir, { recursive: true, force: true });
  const ctx = await chromium.launchPersistentContext(dir, { executablePath: process.env.CHROME || undefined, headless: true,
    viewport: { width: 1200, height: 800 }, args: ['--use-gl=angle', '--use-angle=swiftshader', '--enable-unsafe-swiftshader', '--mute-audio'] });
  return [ctx, ctx.pages()[0] || await ctx.newPage()];
};

const player = new Client('shots-player');
try {
  const [pctx, p] = await browser('shots-player');
  player.ctx = pctx; player.page = p;
  await p.goto(ORIGIN + '/');
  await p.waitForSelector('input[name=password]');
  await shot(p, '01-player-sign-in', 'player sign-in');
  await p.fill('input[name=password]', PLAYER_PASSWORD);
  await Promise.all([p.waitForURL(ORIGIN + '/'), p.click('button[type=submit]')]);
  await p.waitForSelector('#lobby-card');
  // A scenario that just ran may still hold its names until its closed tabs stop checking in.
  await player.waitFor((x) => /· 0 HERE/.test(x.label), 'an empty lobby', 60000);
  await shot(p, '02-player-lobby', 'authenticated lobby before joining');
  await player.join('Alice');
  await player.waitFor((x) => !x.form && x.roster.length >= 1, 'joined');
  await player.waitFor((x) => !x.files, 'game files', 180000).catch(() => {});
  await shot(p, '03-player-lobby-joined', 'authenticated lobby after joining');

  // Owner: a separate browser profile, as a separate person would use.
  const [octx, o] = await browser('shots-owner');
  await o.goto(OWNER + '/');
  await o.waitForSelector('#owner-password');
  await shot(o, '04-owner-sign-in', 'owner sign-in');
  await o.fill('#owner-password', OWNER_PASSWORD);
  await Promise.all([o.waitForURL(OWNER + '/'), o.click('button[type=submit]')]);
  await o.waitForSelector('text=Show password');
  await shot(o, '05-owner-dashboard', 'owner dashboard (player password not revealed)');
  await octx.close();
} finally {
  fs.writeFileSync(path.join(DIR, 'screens.json'), JSON.stringify(shots, null, 2) + '\n');
  await player.close();
}
