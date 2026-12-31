// Multi-browser lobby acceptance harness for a running NZP Co-op container.
//
// Environment (nothing here is specific to one machine):
//   NZP_ORIGIN           player origin the browsers open, e.g. http://localhost:8080 (required;
//                        must be listed in the container's NZP_PUBLIC_ORIGIN)
//   NZP_PASSWORD_FILE    file holding the player password (required; never printed)
//   NZP_CONTAINER        container name, for docker exec status reads (default nzp-coop-nzp-1)
//   PLAYWRIGHT_CORE      path to playwright-core's index.mjs (default: the playwright-core package)
//   CHROME               Chromium/headless-shell executable (default: Playwright's own)
//   NZP_OUT              output directory (default ./out, ignored by git)
//   VW, VH               browser viewport (default 640x400: several software-rendered
//                        engines at 1200x800 overload an 8-core host)
//   NZP_CAPTURE          which screenshots to take: "failure" (only when a scenario fails),
//                        "acceptance" (default: failures plus the captures a scenario keeps as
//                        evidence) or "all" (also every progress step)
// Readiness and connection counts come from files inside the container, never a
// status query to the game (FTE bans the querier after 15 queries in 30 s).
import fs from 'node:fs';
import path from 'node:path';
import { execFileSync } from 'node:child_process';
import { clickAndWaitForReload } from './wait.mjs';

const { chromium } = await import(process.env.PLAYWRIGHT_CORE || 'playwright-core');
const need = (name) => { const v = process.env[name]; if (!v) throw new Error(`set ${name}`); return v; };
export const ORIGIN = need('NZP_ORIGIN').replace(/\/$/, '');
const EXE = process.env.CHROME || undefined;
const CONTAINER = process.env.NZP_CONTAINER || 'nzp-coop-nzp-1';
const HERE = path.dirname(new URL(import.meta.url).pathname);
export const OUT = process.env.NZP_OUT || path.join(HERE, 'out');
// Each browser's console, connection and navigation record is kept as <scenario>-<label>.log.
const SCENARIO = path.basename(process.argv[1] || 'scenario', '.mjs');
fs.mkdirSync(OUT, { recursive: true });
const PASSWORD = fs.readFileSync(need('NZP_PASSWORD_FILE'), 'utf8').trim();
export const T0 = Date.now();
export const t = () => ((Date.now() - T0) / 1000).toFixed(1);
export const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
export const log = (...a) => console.log(`[${t()}]`, ...a);
const CAPTURE_LEVELS = { failure: 3, acceptance: 2, all: 1 };
const CAPTURE = CAPTURE_LEVELS[process.env.NZP_CAPTURE || 'acceptance'];
if (!CAPTURE) throw new Error('NZP_CAPTURE must be failure, acceptance or all');
const SHOT_LEVELS = { progress: 1, acceptance: 2, failure: 3 };
const inContainer = (...argv) => execFileSync('docker', ['exec', CONTAINER, ...argv], { encoding: 'utf8', stdio: ['ignore', 'pipe', 'pipe'] });
// Owner actions for scenarios: the same commands the owner panel sends.
export const ctl = (...argv) => { try { return inContainer('nzp-ctl', ...argv); } catch (e) { return String(e.stdout || e.message); } };

export class Client {
  constructor(label, viewport) {
    this.label = label; this.lines = [];
    this.viewport = viewport || { width: Number(process.env.VW || 640), height: Number(process.env.VH || 400) };
  }

  async open() {
    const dir = path.join(OUT, 'profiles', this.label);
    fs.rmSync(dir, { recursive: true, force: true });
    this.ctx = await chromium.launchPersistentContext(dir, {
      executablePath: EXE, headless: true, viewport: this.viewport,
      args: ['--use-gl=angle', '--use-angle=swiftshader', '--enable-unsafe-swiftshader', '--autoplay-policy=no-user-gesture-required', '--mute-audio']
    });
    this.page = this.ctx.pages()[0] || await this.ctx.newPage();
    this.page.on('console', (m) => { const text = m.text(); this.lines.push(`${t()} ${text}`); });
    this.page.on('pageerror', (e) => this.lines.push(`${t()} PAGEERROR ${e.message}`));
    this.page.on('dialog', (d) => d.accept().catch(() => {}));
    this.page.on('framenavigated', (f) => { if (f === this.page.mainFrame()) this.lines.push(`${t()} NAVIGATED ${f.url()}`); });
    this.page.on('load', () => this.lines.push(`${t()} LOADED`));
    // Test a launcher.js that isn't deployed yet against the live server.
    if (process.env.LAUNCHER_JS) {
      const body = fs.readFileSync(process.env.LAUNCHER_JS, 'utf8');
      await this.page.route(ORIGIN + '/launcher/launcher.js', (r) => r.fulfill({ status: 200, contentType: 'application/javascript', body }));
    }
    await this.page.goto(ORIGIN + '/nzp/');
    if (this.page.url().includes('/auth/login')) {
      await this.page.fill('input[name=password]', PASSWORD);
      await Promise.all([this.page.waitForURL(ORIGIN + '/'), this.page.click('button[type=submit]')]);
      await this.page.goto(ORIGIN + '/nzp/');   // sign-in leads to the game picker
    }
    await this.page.waitForSelector('#lobby-card');
    return this;
  }

  async join(name) {
    await this.page.fill('#player-name', name);
    await this.page.click('#join-button');
  }

  async state() {
    return this.page.evaluate(() => {
      const q = (s) => document.querySelector(s);
      const txt = (s) => (q(s)?.textContent || '').replace(/\s+/g, ' ').trim();
      const vis = (s) => { const n = q(s); return n && !n.hidden && n.offsetParent !== null; };
      return {
        title: txt('#launch-title'), label: txt('#lobby-label'), server: txt('#state-label'),
        form: vis('#join-form'), nameError: txt('#name-error'),
        banner: vis('#banner') ? txt('#banner-text') : '',
        roster: [...document.querySelectorAll('#roster li')].map((li) => li.textContent.replace(/\s+/g, ' ').trim()),
        groups: [...document.querySelectorAll('#roster .roster-group')].map((n) => n.textContent.trim()),
        files: vis('#my-files') ? txt('#my-files') : '',
        panel: vis('#panel') ? `${txt('#panel-title')} | ${txt('#panel-text')}` : '',
        message: vis('#launch-message') ? txt('#launch-message') : '',
        actions: [...document.querySelectorAll('#actions button'), ...document.querySelectorAll('#dispatch-start button')].map((b) => b.textContent.trim() + (b.disabled ? ' [disabled]' : '')),
        countbar: vis('#countbar'), map: vis('#map-art') ? `${txt('#map-label')} ${txt('#map-title')} ${txt('#map-author')}` : 'night-art',
        inGame: document.body.classList.contains('in-game'), game: txt('#game-status')
      };
    });
  }

  async click(label) {
    const buttons = this.page.locator('#actions button, #dispatch-start button', { hasText: label });
    await buttons.first().click();
  }

  async waitFor(pred, what, timeout = 60000) {
    const end = Date.now() + timeout;
    let s;
    while (Date.now() < end) {
      const next = await this.state().catch(() => null);   // null while the page reloads
      if (next) { s = next; if (await pred(s)) return s; }
      await sleep(250);
    }
    throw new Error(`${this.label}: timed out waiting for ${what}; last state ${JSON.stringify(s)}`);
  }

  // Captures take seconds on this software-GL host while engines run; never in a timed path.
  // kind: "progress" (only with NZP_CAPTURE=all), "acceptance" (kept as evidence) or "failure".
  async shot(name, kind = 'progress') {
    if (SHOT_LEVELS[kind] < CAPTURE) return;
    await this.page.screenshot({ path: path.join(OUT, `${name}.png`), timeout: 90000 });
  }

  async back() {
    await clickAndWaitForReload(this.page, '#back-button', { timeout: 30000 });
    await this.page.waitForSelector('#lobby-card', { state: 'visible', timeout: 30000 });
    await this.page.waitForFunction(() => !document.body.classList.contains('in-game'), null, { timeout: 30000 });
  }

  gameLines() { return this.lines.filter((l) => /Connected to wss?:|has joined|Issuing server restart|-{10,}|Host_EndGame|oh noes|isconnect|server is full|dropped|connected\./.test(l)); }

  async close() {
    try { fs.writeFileSync(path.join(OUT, `${SCENARIO}-${this.label}.log`), this.lines.join('\n') + '\n'); } catch { /* best effort */ }
    try { await this.ctx.close(); } catch { /* gone */ }
  }
}

// The supervisor's own start count (nzp-ctl status), never a game query. Waits until `need`
// more starts fit in its limit of 6 per 300 s, so back-to-back scenarios are not refused.
export async function startBudget(need = 1, timeout = 400000) {
  const end = Date.now() + timeout;
  for (let first = true; ; first = false) {
    let used = 6;
    try { used = JSON.parse(inContainer('nzp-ctl', 'status')).status.starts_in_window; } catch { /* retry */ }
    if (used + Math.min(need, 6) <= 6) return;
    if (first) log(`start budget: ${used} starts in the window, waiting`);
    if (Date.now() > end) throw new Error(`start budget: still ${used} starts in the window`);
    await sleep(5000);
  }
}

// Pure wait, timing, navigation, and CDP helpers live in wait.mjs (unit-tested).
export { waitHttp, deltaSeconds, withinBounds, waitForCondition, clickAndWaitForReload, createCdpThrottle } from './wait.mjs';

export function readiness() {
  try { return JSON.parse(inContainer('cat', '/run/nzp/game/readiness.json')); } catch { return null; }
}

// Published supervisor evidence until `pred` holds (no game query).
export async function waitEvidence(pred, what, timeout = 30000) {
  const end = Date.now() + timeout;
  let r;
  while (Date.now() < end) {
    r = readiness();
    if (r && pred(r)) return r;
    await sleep(500);
  }
  throw new Error(`timed out waiting for ${what}; last evidence ${JSON.stringify(r && { state: r.state, map: r.map, selection: r.selection })}`);
}

// A start signal on an unsettled map opens a ballot. Scenarios about other things settle the
// upcoming map first: the Host picks the map already running, the supervisor binds that run
// to the selection (no game start), and a start signal then leads straight to the Countdown.
// Usable before a start signal or during a ballot (a Host choice closes it).
export async function keepRunningMap(host) {
  const before = readiness();
  if (!before?.map) throw new Error('no running map in the published evidence');
  await host.page.waitForSelector(`#map-select option[value="${before.map}"]`, { state: 'attached', timeout: 30000 });
  await host.page.selectOption('#map-select', before.map);
  await host.page.click('#map-set');
  await waitEvidence((r) => r.state === 'ready' && r.map === before.map && r.selection && r.selection !== before.selection
    && r.invocation_id === before.invocation_id, `the running map ${before.map} bound to a new selection`);
  await host.waitFor((x) => !/^(Preparing|Voting)/.test(x.title), 'the running map confirmed', 15000);
}

export function sockets() {
  // Established connections to the game's loopback port inside the container (no status query used).
  const lines = inContainer('cat', '/proc/net/tcp').split('\n').slice(1);
  return lines.filter((l) => { const f = l.trim().split(/\s+/); return f[3] === '01' && f[1]?.endsWith(':6B6C'); }).length;
}

export async function waitEmpty(timeout = 90000) {
  const end = Date.now() + timeout;
  while (Date.now() < end) {
    const r = readiness();
    if (sockets() === 0 && r && r.state === 'ready' && r.player_count === 0) return;
    await sleep(1000);
  }
  throw new Error('server did not empty');
}
