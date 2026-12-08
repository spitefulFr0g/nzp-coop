// Launcher layout and theme regression without a container: the real launcher/index.html,
// style.css and launcher.js from this checkout in headless Chromium, with only the
// lobby answer stubbed (the shape web/auth.py's /api/lobby returns: a lobby after a
// Game Over on Nacht der Untoten, the last-match card shown).
//
// For every theme (LAYOUT_THEMES, default all five):
//   - geometry.mjs's rules at phone and desktop widths, the card expanded and collapsed
//     (Hide pressed), and the night-art fallback (no map picture);
//   - the geometry lock: the top bar, copy column, card, name field, Join button, art box
//     and its clip-path sit exactly where the first theme puts them;
//   - the game view (normal and filled) has the same size in every theme;
//   - every theme is dark (colour scheme, page, card and field), contrast floors on the text,
//     and keyboard focus: Tab through the lobby and the game view separately, every control
//     reached and every Tab stop with a visible focus ring; the same focus check run on
//     counterexample rings (transparent, faint, clipped away) must flag every stop;
//   - the map caption's contrast as composited on screen (over the art, any opacity included),
//     at every width, joined and as a visitor, over the dark fixture picture and over two
//     bright synthetic ones (white, yellow) that stand in for light map art.
// And the selector itself, at 390x844 and 1200x800: switching through all themes with
// the keyboard and with the mouse keeps the typed name, focus, roster, hidden card,
// actions, countdown and storage (only nzp-theme changes), sends nothing to the lobby,
// changes nothing in the page body, and the choice survives a reload.
//
// Run: PLAYWRIGHT_CORE=... CHROME=... node verification/lobby-browsers/layout.mjs
// Environment: PLAYWRIGHT_CORE, CHROME as lib.mjs; NZP_OUT output directory (default ./out);
// LAYOUT_WIDTHS to override the widths ("390x844,1200x800"); LAYOUT_THEMES to override the
// themes ("dust,dossier"); LAYOUT_PARTS to run only some parts ("layout,game,caption,switch",
// the default all; game is the game view, focus and contrast). Exit 1 when any check fails. Writes <NZP_OUT>/layout.json,
// layout-<theme>-<state>-<w>x<h>.png for each failing state (every state with LAYOUT_SHOTS=1)
// and, with THEME_SHOTS=1, theme-<theme>-<page>-<w>x<h>.png at 390x844 and 1200x800.
// Box lock across a change: LAYOUT_BOXES_SAVE=<file> writes the box of every shown element
// in the page body, per theme and state; LAYOUT_BOXES_FROM=<file> fails a state where any
// element (or the page height) differs by more than 0.5 px from that file, so a paint-only
// change can be shown to move nothing.
import fs from 'node:fs';
import path from 'node:path';
import zlib from 'node:zlib';
import crypto from 'node:crypto';
import { layoutProblems } from './geometry.mjs';

const { chromium } = await import(process.env.PLAYWRIGHT_CORE || 'playwright-core');
const HERE = path.dirname(new URL(import.meta.url).pathname);
const ROOT = path.resolve(HERE, '../..');
const OUT = process.env.NZP_OUT || path.join(HERE, 'out');
fs.mkdirSync(OUT, { recursive: true });
const ORIGIN = 'http://launcher.test';

// The required sizes first, then cheap neighbours: phones, the harness's 640x400, the
// last single-column width (760) and the first two-column ones, and common desktops.
const SIZES = (process.env.LAYOUT_WIDTHS || '390x844,1200x800,360x780,375x812,414x896,430x932,640x400,760x1000,761x1000,800x900,1024x768,1280x800,1366x768,1440x900')
  .split(',').map((s) => s.split('x').map(Number)).map(([width, height]) => ({ width, height }));
const ALL_THEMES = ['dust', 'optic', 'dossier', 'signal', 'briefing'];
const THEMES = (process.env.LAYOUT_THEMES || ALL_THEMES.join(',')).split(',');
const KEY_SIZES = [{ width: 390, height: 844 }, { width: 1200, height: 800 }];

const files = { '/': ['launcher/index.html', 'text/html'], '/launcher/style.css': ['launcher/style.css', 'text/css'], '/launcher/launcher.js': ['launcher/launcher.js', 'application/javascript'] };
// A small flat PNG stands in for the map picture (object-fit: cover; its size does not move the
// layout): dark by default, white and yellow as conservative bright backdrops for the caption.
function png(width, height, [r, g, b]) {
  const crcTable = Array.from({ length: 256 }, (_, n) => { let c = n; for (let k = 0; k < 8; k++) c = c & 1 ? 0xedb88320 ^ (c >>> 1) : c >>> 1; return c >>> 0; });
  const crc = (buf) => { let c = 0xffffffff; for (const x of buf) c = crcTable[(c ^ x) & 0xff] ^ (c >>> 8); return (c ^ 0xffffffff) >>> 0; };
  const chunk = (type, data) => { const len = Buffer.alloc(4); len.writeUInt32BE(data.length); const td = Buffer.concat([Buffer.from(type), data]); const c = Buffer.alloc(4); c.writeUInt32BE(crc(td)); return Buffer.concat([len, td, c]); };
  const ihdr = Buffer.alloc(13); ihdr.writeUInt32BE(width, 0); ihdr.writeUInt32BE(height, 4); ihdr.set([8, 2, 0, 0, 0], 8);
  const row = Buffer.concat([Buffer.from([0]), Buffer.from(Array.from({ length: width }, () => [r, g, b]).flat())]);
  const raw = Buffer.concat(Array.from({ length: height }, () => row));
  return Buffer.concat([Buffer.from([137, 80, 78, 71, 13, 10, 26, 10]), chunk('IHDR', ihdr), chunk('IDAT', zlib.deflateSync(raw)), chunk('IEND', Buffer.alloc(0))]);
}
const BACKDROPS = { dark: png(640, 360, [74, 62, 48]), white: png(640, 360, [255, 255, 255]), yellow: png(640, 360, [255, 240, 0]) };
const PARTS = new Set((process.env.LAYOUT_PARTS || 'layout,game,caption,switch').split(','));

// joined: this browser is Alice (host, Ready) with a countdown running; otherwise a visitor.
function lobbyAnswer({ image, joined = false, poll = 2 }) {
  const member = (name, host) => ({ name, host, you: false, ready: false, files: 'done', progress: 100, phase: 'gathering', autojoin: false });
  const stats = (name, points) => ({ name, rounds: 1, kills: 0, downs: 1, revives: 0, points });
  const members = [member('Alice', true), member('Bob', false)];
  const you = joined ? { ...members[0], you: true, ready: true, files: 'downloading', progress: 0, go: false } : undefined;
  if (joined) members[0] = { ...members[0], you: true, ready: true };
  return {
    status: { state: 'ready', release_id: 'webgl-layout-fixture', release_tag: '0123456789ab', map: 'ndu', map_title: 'Nacht der Untoten', players: 0 },
    map: { name: 'ndu', title: 'Nacht der Untoten', author: 'NZ:P Team', image },
    lobby: {
      members, outside: [], match_running: false, playing: 0, full: false, you,
      max_players: 4, countdown: joined ? 40 : null, countdown_total: 45, waiting_for_server: false, notice: null, poll,
      last_match: { kind: 'over', round: 1, players: [stats('Alice', 500), stats('Bob', 500)], expected: 2, id: 'fixture-match', map: 'Nacht der Untoten', length: 69 }
    },
    error: null
  };
}

const results = [];
const check = (name, ok, detail) => { results.push({ name, ok: Boolean(ok), detail }); console.log(ok ? 'PASS' : 'FAIL', name, ok ? '' : JSON.stringify(detail)); };
const browser = await chromium.launch({ executablePath: process.env.CHROME || undefined, headless: true });

// A page on the stubbed origin. theme: stored before the page loads (as a returning
// player's choice would be). Release files are held, so a joined player stays downloading.
async function openPage(size, { theme = null, image = true, joined = false, poll = 2, backdrop = 'dark' } = {}) {
  const page = await browser.newPage({ viewport: size });
  const lobbyOps = [];
  page.errors = [];
  page.on('pageerror', (e) => page.errors.push(e.message));
  await page.addInitScript(({ theme, joined }) => {
    try {
      if (theme && !sessionStorage.getItem('layout-seeded')) localStorage.setItem('nzp-theme', theme);
      if (joined) sessionStorage.setItem('nzp-lobby', JSON.stringify({ token: 'fixture-token', name: 'Alice' }));
      sessionStorage.setItem('layout-seeded', '1');
    } catch { /* no storage */ }
  }, { theme, joined });
  await page.route(`${ORIGIN}/**`, (route) => {
    const url = new URL(route.request().url());
    if (files[url.pathname]) {
      const [file, contentType] = files[url.pathname];
      return route.fulfill({ status: 200, contentType, body: fs.readFileSync(path.join(ROOT, file)) });
    }
    if (url.pathname === '/api/lobby') {
      let op = '?';
      try { op = JSON.parse(route.request().postData() || '{}').op; } catch { /* not JSON */ }
      lobbyOps.push({ op, at: Date.now() });
      return route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(lobbyAnswer({ image, joined, poll })) });
    }
    if (url.pathname.startsWith('/api/lobby/map/')) return route.fulfill({ status: 200, contentType: 'image/png', body: BACKDROPS[backdrop] });
    if (url.pathname.startsWith('/releases/')) return undefined;   // held: the download never finishes
    return route.fulfill({ status: 404, body: '' });
  });
  page.lobbyOps = lobbyOps;
  await page.goto(`${ORIGIN}/`);
  await page.waitForSelector('#match-card:not([hidden]) tbody tr');
  await page.waitForFunction((img) => !document.querySelector(img ? '#map-art' : '#night-art').hidden
    && (!img || (document.querySelector('#map-image').complete && document.querySelector('#map-image').naturalWidth > 0)), image);
  if (joined) await page.waitForFunction(() => document.querySelectorAll('#actions button').length > 0);
  return page;
}

const themeOf = (page) => page.evaluate(() => ({ html: document.documentElement.dataset.theme, select: document.querySelector('#theme-select')?.value ?? null, stored: localStorage.getItem('nzp-theme') }));

// The boxes the themes must not move (document coordinates, 0.5 px tolerance).
function lockBoxes(page) {
  return page.evaluate(() => {
    const shown = (n) => n && !n.hidden && n.getClientRects().length > 0;
    const r = (s, keys) => { const n = document.querySelector(s); if (!shown(n)) return null; const b = n.getBoundingClientRect(); const all = { left: b.left, top: b.top + scrollY, width: b.width, height: b.height }; return Object.fromEntries(keys.map((k) => [k, +all[k].toFixed(1)])); };
    const art = ['#map-art', '#night-art'].map((s) => document.querySelector(s)).find(shown);
    const narrow = innerWidth <= 760;
    return {
      topbar: r('.topbar', ['left', 'top', 'width', 'height']),
      copy: r('.hero-copy', ['left', 'width']),
      eyebrow: r('.eyebrow', ['left', 'width']),
      card: r('#lobby-card', ['left', 'width']),
      name: r('#player-name', ['width', 'height']),
      join: r('#join-button', ['width', 'height']),
      art: art ? { id: art.id, ...r(`#${art.id}`, art.id === 'map-art' && narrow ? ['left', 'width'] : ['left', 'width', 'height']), clip: getComputedStyle(art).clipPath } : null,
      footer: r('.footer', ['left', 'width']),
      scrollWidth: document.documentElement.scrollWidth,
      // The header keeps its parts whole with the selector in it: one-line links, nothing squeezed or cut.
      header: [...document.querySelectorAll('.topbar > *')].flatMap((n) => {
        const b = n.getBoundingClientRect(), bar = document.querySelector('.topbar').getBoundingClientRect();
        const lines = (el) => { const range = document.createRange(); range.selectNodeContents(el); return new Set([...range.getClientRects()].filter((q) => q.width > 0.5).map((q) => Math.round(q.top))).size; };
        const out = [];
        if (n.scrollWidth > n.clientWidth + 0.5) out.push(`${n.className} cut (${n.scrollWidth} > ${n.clientWidth})`);
        if (b.left < bar.left - 0.5 || b.right > bar.right + 0.5) out.push(`${n.className} outside the top bar`);
        if (n.matches('.account-link') && lines(n) > 1) out.push('Sign out wraps');
        if (n.matches('.brand') && lines(n.querySelector('strong')) > 1) out.push('brand wraps');
        const select = n.querySelector('select');
        if (select && select.scrollWidth > select.clientWidth + 0.5) out.push('theme select cut');
        return out;
      })
    };
  });
}
// Every shown element in the page body, in document order, and the page size.
function allBoxes(page) {
  return page.evaluate(() => {
    const out = { page: [document.documentElement.scrollWidth, document.documentElement.scrollHeight] };
    let i = 0;
    for (const n of document.body.querySelectorAll('*')) {
      if (!n.getClientRects().length) continue;
      const b = n.getBoundingClientRect();
      const key = `${i++} ${n.tagName.toLowerCase()}${n.id ? `#${n.id}` : ''}${typeof n.className === 'string' && n.className ? `.${n.className.trim().split(/\s+/).join('.')}` : ''}`;
      out[key] = [b.left, b.top + scrollY, b.width, b.height].map((v) => +v.toFixed(1));
    }
    return out;
  });
}
function boxesDiff(want, got) {
  const keys = [...new Set([...Object.keys(want), ...Object.keys(got)])];
  return keys.flatMap((k) => {
    const [w, g] = [want[k], got[k]];
    if (!w || !g) return [`${k}: ${w ? 'gone' : 'new'}`];
    return w.some((v, j) => Math.abs(v - g[j]) > 0.5) ? [`${k}: ${JSON.stringify(g)} != ${JSON.stringify(w)}`] : [];
  });
}
const boxesSaved = {};
const boxesFrom = process.env.LAYOUT_BOXES_FROM ? JSON.parse(fs.readFileSync(process.env.LAYOUT_BOXES_FROM, 'utf8')) : null;

function lockDiff(want, got) {
  const out = [];
  for (const [part, w] of Object.entries(want)) {
    const g = got[part];
    if (typeof w !== 'object' || w === null || g === null) { if (JSON.stringify(w) !== JSON.stringify(g)) out.push(`${part}: ${JSON.stringify(g)} != ${JSON.stringify(w)}`); continue; }
    for (const [k, v] of Object.entries(w)) {
      if (typeof v === 'number' ? Math.abs(v - g[k]) > 0.5 : v !== g[k]) out.push(`${part}.${k}: ${g[k]} != ${v}`);
    }
  }
  return out;
}

// Contrast of key text against the surface it sits on, and the focus ring of every control.
async function paintProblems(page) {
  await page.waitForTimeout(400);   // colour transitions (0.2 s) from the default theme settle first
  return page.evaluate(() => {
    const out = [];
    const root = getComputedStyle(document.documentElement);
    const token = (n) => root.getPropertyValue(n).trim();
    const rgb = (c) => { const m = c.match(/[\d.]+/g).map(Number); return { r: m[0], g: m[1], b: m[2], a: m.length > 3 ? m[3] : 1 }; };
    const hex = (h) => ({ r: parseInt(h.slice(1, 3), 16), g: parseInt(h.slice(3, 5), 16), b: parseInt(h.slice(5, 7), 16), a: 1 });
    const over = (fg, bg) => ({ r: fg.r * fg.a + bg.r * (1 - fg.a), g: fg.g * fg.a + bg.g * (1 - fg.a), b: fg.b * fg.a + bg.b * (1 - fg.a), a: 1 });
    const lum = (c) => { const l = [c.r, c.g, c.b].map((v) => { v /= 255; return v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4; }); return 0.2126 * l[0] + 0.7152 * l[1] + 0.0722 * l[2]; };
    const ratio = (a, b) => { const [x, y] = [lum(a), lum(b)].sort((p, q) => q - p); return (x + 0.05) / (y + 0.05); };
    const shown = (n) => n && !n.hidden && n.getClientRects().length > 0 && getComputedStyle(n).visibility !== 'hidden';
    // Opacity multiplies down the tree: a translucent ancestor fades its text towards what is behind it.
    const opacity = (n) => { let o = 1; for (let e = n; e; e = e.parentElement) o *= Number(getComputedStyle(e).opacity); return o; };
    const bg = hex(token('--bg')), panel = hex(token('--panel'));
    // Every theme is dark: dark surfaces and native controls.
    if (root.colorScheme !== 'dark') out.push(`color-scheme ${root.colorScheme}`);
    for (const [name, c] of [['--bg', bg], ['--panel', panel], ['--field', hex(token('--field'))]]) if (lum(c) >= 0.03) out.push(`${name} ${token(name)} is not dark`);
    const text = ['.brand-copy small', '.account-link', 'label[for="theme-select"]', '#theme-select', '#page-title', '.intro', '#lobby-label', '#launch-title',
      '#state-label', '.field-label', '#player-name', '.field-hint', '.roster-group', '.roster-list .who', '.roster-list .st', '.match-card .section-label',
      '.match-card-sub', '#match-card-toggle', '.match-table th', '.match-table td', '#release-note', '#my-files', '#map-label', '#map-title', '#map-author',
      '.footer span', '.footer a', '#actions .btn', '#join-button'];
    for (const sel of text) {
      for (const n of document.querySelectorAll(sel)) {
        if (!shown(n) || !n.textContent.trim()) continue;
        const cs = getComputedStyle(n);
        const own = rgb(cs.backgroundColor);
        const inCard = n.closest('#lobby-card');
        const surface = own.a === 1 ? own : (sel === '#theme-select' ? hex(token('--field')) : (inCard ? panel : bg));
        const colour = rgb(cs.color);
        const fg = over({ ...colour, a: colour.a * opacity(n) }, surface);
        const large = parseFloat(cs.fontSize) >= 24 || (parseFloat(cs.fontSize) >= 18.66 && Number(cs.fontWeight) >= 700);
        const floor = large ? 3 : 4.5;
        const got = ratio(fg, surface);
        if (got < floor) out.push(`${sel} "${n.textContent.trim().slice(0, 24)}" contrast ${got.toFixed(2)} < ${floor}`);
      }
    }
    return out;
  });
}

// Keyboard focus, the lobby and the game view each on its own (the game view hides the
// lobby, so one pass cannot reach both): real Tab presses from the top of the page. Every
// control the view shows must be reached, and every Tab stop must show a focus ring:
//   - computed: :focus-visible, an outline of at least 2 px, and its colour, with its alpha and
//     every ancestor's opacity composited over the surface it sits on, 3:1 against that surface;
//   - rendered: two screenshots of the focused page, with and without outlines, and the pixels
//     of the outline's band compared; at least the area of a 2 px line around the control
//     must change by 3:1 (so a ring that is clipped, covered or invisible fails).
// The surface is the page or card colour; for the game canvas (ring drawn inside it) that is
// the empty canvas here, not gameplay imagery.
const FOCUS_VIEWS = {
  lobby: ['.brand', '#theme-select', '.account-link', '#player-name', '#join-button', '#match-card-toggle', '#actions button:not(:disabled)', '.footer a'],
  game: ['.brand', '#theme-select', '.account-link', '#fill-button', '#fullscreen-button', '#back-button', '#game-canvas', '.footer a']
};
async function focusProblems(page) {
  const out = [];
  out.stops = {};
  out.rings = [];
  for (const [view, sels] of Object.entries(FOCUS_VIEWS)) {
    const expected = await page.evaluate(({ view, sels }) => {
      const game = document.querySelector('#game-view');
      window.focusView = { wasHidden: game.hidden };
      if (view === 'game') { document.body.classList.add('in-game'); game.hidden = false; }
      const shown = (n) => n && !n.hidden && n.getClientRects().length > 0 && getComputedStyle(n).visibility !== 'hidden';
      const label = (n) => (n.id ? `#${n.id}` : `"${n.textContent.trim().slice(0, 24)}"`);
      // Tab starts from a stop placed before everything else (out of the flow, so nothing moves).
      const start = document.createElement('span');
      start.id = 'focus-start'; start.tabIndex = 0; start.style.cssText = 'position: fixed; top: 0; left: 0; width: 1px; height: 1px;';
      document.body.prepend(start); start.focus();
      return sels.flatMap((s) => [...document.querySelectorAll(s)]).filter(shown).map(label);
    }, { view, sels });
    const reached = [];
    for (let i = 0; i < 60; i++) {
      await page.keyboard.press('Tab');
      const stop = await page.evaluate(() => {
        const n = document.activeElement;
        if (!n || n === document.body || n.id === 'focus-start') return null;
        const root = getComputedStyle(document.documentElement);
        const hex = (h) => ({ r: parseInt(h.slice(1, 3), 16), g: parseInt(h.slice(3, 5), 16), b: parseInt(h.slice(5, 7), 16) });
        // Computed colours: rgb()/rgba() in 0-255, color(srgb ...) in 0-1; the alpha is kept.
        const parse = (c) => {
          let m = c.match(/^rgba?\(([^)]*)\)$/);
          if (m) { const v = m[1].split(/[\s,/]+/).filter(Boolean).map(parseFloat); return { r: v[0], g: v[1], b: v[2], a: v.length > 3 ? v[3] : 1 }; }
          m = c.match(/^color\(srgb ([^)]*)\)$/);
          if (m) { const v = m[1].split(/[\s/]+/).filter(Boolean).map(parseFloat); return { r: v[0] * 255, g: v[1] * 255, b: v[2] * 255, a: v.length > 3 ? v[3] : 1 }; }
          return null;
        };
        const over = (fg, bg) => ({ r: fg.r * fg.a + bg.r * (1 - fg.a), g: fg.g * fg.a + bg.g * (1 - fg.a), b: fg.b * fg.a + bg.b * (1 - fg.a) });
        const lum = (c) => { const l = [c.r, c.g, c.b].map((v) => { v /= 255; return v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4; }); return 0.2126 * l[0] + 0.7152 * l[1] + 0.0722 * l[2]; };
        const ratio = (a, b) => { const [x, y] = [lum(a), lum(b)].sort((p, q) => q - p); return (x + 0.05) / (y + 0.05); };
        const cs = getComputedStyle(n);
        const where = hex(root.getPropertyValue(n.closest('#lobby-card') ? '--panel' : '--bg').trim());
        const colour = parse(cs.outlineColor);
        let opacity = 1;
        for (let e = n; e; e = e.parentElement) opacity *= Number(getComputedStyle(e).opacity);
        const b = n.getBoundingClientRect();
        return {
          label: n.id ? `#${n.id}` : `"${n.textContent.trim().slice(0, 24)}"`, visible: n.matches(':focus-visible'),
          style: cs.outlineStyle, width: parseFloat(cs.outlineWidth), colour: cs.outlineColor, opacity,
          contrast: colour ? +ratio(over({ ...colour, a: colour.a * opacity }, where), where).toFixed(2) : null,
          box: { left: b.left, top: b.top, right: b.right, bottom: b.bottom, offset: parseFloat(cs.outlineOffset) || 0 }
        };
      });
      if (!stop || reached.some((r) => r.label === stop.label)) break;
      reached.push(stop);
      if (!stop.visible) out.push(`${view}: ${stop.label} takes keyboard focus without :focus-visible`);
      else if (stop.style === 'none' || stop.width < 2) out.push(`${view}: ${stop.label} focus outline ${stop.style} ${stop.width}px`);
      else if (stop.contrast === null) out.push(`${view}: ${stop.label} focus ring colour unreadable: ${stop.colour}`);
      else if (stop.contrast < 3) out.push(`${view}: ${stop.label} focus ring contrast ${stop.contrast} < 3 (${stop.colour}, opacity ${stop.opacity})`);
      const rendered = await renderedRingProblem(page, { ...stop.box, width: stop.style === 'none' ? 0 : stop.width });
      out.rings.push({ view, label: stop.label, contrast: stop.contrast, changed: rendered.changed, need: rendered.need });
      if (rendered.problem) out.push(`${view}: ${stop.label} ${rendered.problem}`);
    }
    out.stops[view] = reached.map((r) => r.label);
    for (const want of expected) if (!reached.some((r) => r.label === want)) out.push(`${view}: ${want} never reached by Tab (stops: ${reached.map((r) => r.label).join(' ')})`);
    await page.evaluate(() => {
      const game = document.querySelector('#game-view');
      document.getElementById('focus-start').remove();
      if (document.activeElement) document.activeElement.blur();
      document.body.classList.remove('in-game'); game.hidden = window.focusView.wasHidden;
    });
  }
  return out;
}

// The focus ring as rendered: the focused page with and without outlines (nothing else
// changes, outlines take no space), compared inside the outline's band.
async function renderedRingProblem(page, { left, top, right, bottom, offset, width }) {
  const shot = async () => readPng(await page.screenshot({ animations: 'disabled' }));
  const withRing = await shot();
  await page.evaluate(() => { const s = document.createElement('style'); s.id = 'ring-probe'; s.textContent = '*, *:focus, *:focus-visible { outline-style: none !important; }'; document.head.append(s); });
  const without = await shot();
  await page.evaluate(() => document.getElementById('ring-probe').remove());
  const w = Math.max(width, 2);   // with no outline, still look where a 2 px one would be
  const outer = [left - offset - w, top - offset - w, right + offset + w, bottom + offset + w];
  const inner = [left - offset, top - offset, right + offset, bottom + offset];
  const inside = (r, x, y) => x >= r[0] && x < r[2] && y >= r[1] && y < r[3];
  let band = 0, seen = 0, changed = 0;
  for (let y = Math.floor(outer[1]); y < Math.ceil(outer[3]); y++) {
    for (let x = Math.floor(outer[0]); x < Math.ceil(outer[2]); x++) {
      if (!inside(outer, x + 0.5, y + 0.5) || inside(inner, x + 0.5, y + 0.5)) continue;
      band++;
      if (x < 0 || y < 0 || x >= withRing.width || y >= withRing.height) continue;
      seen++;
      if (ratioOf(withRing.at(x, y), without.at(x, y)) >= 3) changed++;
    }
  }
  // WCAG 2.2's focus-appearance area: a 2 px thick perimeter of the control (the part on screen).
  const need = Math.ceil(2 * 2 * ((right - left) + (bottom - top)) * (band ? seen / band : 0));
  const problem = !seen ? 'rendered focus ring off screen' : changed >= need ? null : `rendered focus ring: ${changed} px change by 3:1, need ${need}`;
  return { changed, need, problem };
}

// The focus check itself, shown to catch rings nobody can see: each counterexample restyles
// every focus ring of the real page, and the same Tab walk must then flag every stop it
// reaches, in the lobby and in the game view, by each layer named in expect.
// transparent: the theme's focus colour with alpha 0; faint: the same at 15 %; clipped: an
// opaque ring the element's own clip-path cuts away (its computed style still looks right).
const FOCUS_COUNTEREXAMPLES = {
  transparent: { css: (rgb) => `:focus-visible, input:focus-visible { outline-color: rgba(${rgb}, 0) !important; }`, expect: ['focus ring contrast', 'rendered focus ring'] },
  faint: { css: (rgb) => `:focus-visible, input:focus-visible { outline-color: rgba(${rgb}, .15) !important; }`, expect: ['focus ring contrast', 'rendered focus ring'] },
  clipped: { css: () => ':focus-visible, input:focus-visible { clip-path: inset(50%) !important; }', expect: ['rendered focus ring'] }
};
async function focusCounterexampleProblems(page, kind) {
  const rgb = await page.evaluate(() => {
    const h = getComputedStyle(document.documentElement).getPropertyValue('--focus').trim();
    return [1, 3, 5].map((i) => parseInt(h.slice(i, i + 2), 16)).join(', ');
  });
  await page.evaluate((css) => { const s = document.createElement('style'); s.id = 'focus-counter'; s.textContent = css; document.head.append(s); }, FOCUS_COUNTEREXAMPLES[kind].css(rgb));
  const found = await focusProblems(page);
  await page.evaluate(() => document.getElementById('focus-counter').remove());
  const out = [];
  for (const view of Object.keys(FOCUS_VIEWS)) {
    const stops = found.stops[view] || [];
    if (!stops.length) out.push(`${view}: no Tab stops reached`);
    for (const label of stops) {
      for (const layer of FOCUS_COUNTEREXAMPLES[kind].expect) {
        if (!found.some((p) => p.startsWith(`${view}: ${label} ${layer}`))) out.push(`${view}: ${label} passed the ${layer} check with a ${kind} focus ring`);
      }
    }
  }
  out.found = [...found];
  return out;
}

// A minimal PNG reader for Playwright's screenshots (8-bit RGB or RGBA, not interlaced).
function readPng(buf) {
  const width = buf.readUInt32BE(16), height = buf.readUInt32BE(20), depth = buf[24], type = buf[25];
  if (depth !== 8 || (type !== 2 && type !== 6) || buf[28] !== 0) throw new Error(`unsupported PNG: depth ${depth}, type ${type}, interlace ${buf[28]}`);
  const idat = [];
  for (let at = 8; at < buf.length;) {
    const len = buf.readUInt32BE(at), kind = buf.toString('ascii', at + 4, at + 8);
    if (kind === 'IDAT') idat.push(buf.subarray(at + 8, at + 8 + len));
    at += 12 + len;
  }
  const raw = zlib.inflateSync(Buffer.concat(idat));
  const bpp = type === 6 ? 4 : 3, stride = width * bpp;
  const px = Buffer.alloc(height * stride);
  for (let y = 0; y < height; y++) {
    const f = raw[y * (stride + 1)], src = raw.subarray(y * (stride + 1) + 1, (y + 1) * (stride + 1));
    for (let x = 0; x < stride; x++) {
      const a = x >= bpp ? px[y * stride + x - bpp] : 0, b = y ? px[(y - 1) * stride + x] : 0, c = x >= bpp && y ? px[(y - 1) * stride + x - bpp] : 0;
      const p = a + b - c, pa = Math.abs(p - a), pb = Math.abs(p - b), pc = Math.abs(p - c);
      const pred = [0, a, b, (a + b) >> 1, pa <= pb && pa <= pc ? a : pb <= pc ? b : c][f];
      px[y * stride + x] = (src[x] + pred) & 0xff;
    }
  }
  return { width, height, at: (x, y) => { const i = y * stride + x * bpp; return { r: px[i], g: px[i + 1], b: px[i + 2] }; } };
}
const lumOf = (c) => { const l = [c.r, c.g, c.b].map((v) => { v /= 255; return v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4; }); return 0.2126 * l[0] + 0.7152 * l[1] + 0.0722 * l[2]; };
const ratioOf = (a, b) => { const [x, y] = [lumOf(a), lumOf(b)].sort((p, q) => q - p); return (x + 0.05) / (y + 0.05); };

// The map caption's contrast in the picture the screen actually shows: ancestor opacity,
// the filtered map art, its fog and fades, the grain and the frame all included. Two
// screenshots: one with the caption's text made transparent (what is behind each glyph,
// any backing the caption itself paints included) and one with each
// caption part's text box filled with its own text colour (what a glyph pixel there
// shows, composited exactly as the text is). Every pixel inside each part's text must
// reach 4.5:1 against the pixel behind it.
const CAPTION_PARTS = ['#map-label', '#map-title', '#map-author'];
async function captionProblems(page) {
  await page.evaluate(() => { window.scrollTo(0, 0); for (const a of document.getAnimations()) { try { a.finish(); } catch { /* endless */ } } });
  await page.waitForTimeout(300);   // colour transitions settle
  const parts = await page.evaluate((sels) => sels.flatMap((sel) => {
    const n = document.querySelector(sel);
    if (!n || !n.textContent.trim() || !n.getClientRects().length || n.closest('[hidden]')) return [];
    const box = n.getBoundingClientRect(), range = document.createRange();
    range.selectNodeContents(n);
    // The text's own line boxes, cut to the element's box (a block's line-height can be smaller than its glyphs).
    const rects = [...range.getClientRects()].map((r) => ({
      x0: Math.ceil(Math.max(r.left, box.left)) + 1, y0: Math.ceil(Math.max(r.top, box.top)) + 1,
      x1: Math.floor(Math.min(r.right, box.right)) - 1, y1: Math.floor(Math.min(r.bottom, box.bottom)) - 1
    })).filter((r) => r.x1 > r.x0 && r.y1 > r.y0);
    return [{ sel, text: n.textContent.trim(), rects }];
  }), CAPTION_PARTS);
  if (!parts.length) return ['no map caption shown'];
  const styled = async (css) => {
    await page.evaluate((text) => { const s = document.createElement('style'); s.id = 'caption-probe'; s.textContent = text; document.head.append(s); }, css);
    await page.waitForTimeout(50);
    const shot = readPng(await page.screenshot({ animations: 'disabled' }));
    await page.evaluate(() => document.getElementById('caption-probe').remove());
    return shot;
  };
  const behind = await styled('.map-caption, .map-caption * { color: transparent !important; text-shadow: none !important; text-decoration: none !important; transition: none !important; }');
  const glyph = await styled(`${CAPTION_PARTS.join(', ')} { background-color: currentColor !important; transition: none !important; }`);
  const out = [];
  for (const { sel, text, rects } of parts) {
    let worst = Infinity, at = null, pixels = 0;
    for (const r of rects) {
      for (let y = r.y0; y < Math.min(r.y1, behind.height); y++) {
        for (let x = r.x0; x < Math.min(r.x1, behind.width); x++) {
          const got = ratioOf(glyph.at(x, y), behind.at(x, y));
          pixels++;
          if (got < worst) { worst = got; at = { x, y, text: glyph.at(x, y), behind: behind.at(x, y) }; }
        }
      }
    }
    if (!pixels) out.push(`${sel} "${text.slice(0, 24)}": no pixels measured`);
    else if (worst < 4.5) out.push(`${sel} "${text.slice(0, 24)}" composited contrast ${worst.toFixed(2)} < 4.5 at ${JSON.stringify(at)}`);
    page.captionWorst = { ...(page.captionWorst || {}), [sel]: +worst.toFixed(2) };
  }
  return out;
}

// The game view's size, normal and filled (shown for the measurement only).
function gameBoxes(page) {
  return page.evaluate(() => {
    const game = document.querySelector('#game-view');
    const box = (s) => { const b = document.querySelector(s).getBoundingClientRect(); return [b.left, b.width, b.height].map((v) => +v.toFixed(1)); };
    document.body.classList.add('in-game'); game.hidden = false;
    const normal = { wrap: box('.canvas-wrap'), canvas: box('#game-canvas') };
    game.classList.add('fill');
    const filled = { wrap: box('.canvas-wrap'), canvas: box('#game-canvas'), view: box('#game-view') };
    game.classList.remove('fill'); document.body.classList.remove('in-game'); game.hidden = true;
    return { normal, filled };
  });
}

try {
  const lock = {};   // first theme's boxes per state, the reference for the others
  for (const theme of PARTS.has('layout') ? THEMES : []) {
    for (const image of [true, false]) {
      for (const size of SIZES) {
        const page = await openPage(size, { theme, image });
        const applied = await themeOf(page);
        const states = image ? ['expanded', 'collapsed'] : ['expanded'];
        for (const state of states) {
          if (state === 'collapsed') {
            await page.click('#match-card-toggle');
            await page.waitForSelector('#match-card[data-hidden="true"]');
          }
          const tag = `${image ? 'map' : 'night'}-${state}-${size.width}x${size.height}`;
          const { problems, measured } = await layoutProblems(page);
          const cardOk = measured.card && measured.card.hidden === String(state === 'collapsed');
          const boxes = await lockBoxes(page);
          lock[tag] ||= { theme, boxes };
          const moved = lockDiff(lock[tag].boxes, boxes).map((d) => `moved from ${lock[tag].theme}: ${d}`);
          problems.push(...boxes.header);
          const every = await allBoxes(page);
          boxesSaved[`${theme} ${tag}`] = every;
          if (boxesFrom) {
            const was = boxesFrom[`${theme} ${tag}`];
            if (!was) problems.push('no saved boxes for this state');
            else problems.push(...boxesDiff(was, every).slice(0, 12).map((d) => `shifted from the saved boxes: ${d}`));
          }
          const themeOk = applied.html === theme && applied.select === theme;
          if (!themeOk) problems.push(`theme not applied: ${JSON.stringify(applied)}`);
          check(`layout ${theme} ${tag}`, problems.length === 0 && cardOk && moved.length === 0 && page.errors.length === 0,
            { problems, moved, errors: page.errors, card: measured.card, measured });
          if (problems.length || moved.length || !cardOk || process.env.LAYOUT_SHOTS) await page.screenshot({ path: path.join(OUT, `layout-${theme}-${tag}.png`), fullPage: true });
        }
        await page.close();
      }
    }
  }

  // Game view size, focus rings and contrast, per theme.
  const gameRef = {};
  for (const theme of PARTS.has('game') ? THEMES : []) {
    for (const size of KEY_SIZES) {
      const page = await openPage(size, { theme, joined: true, poll: 60 });
      const game = await gameBoxes(page);
      const key = `${size.width}x${size.height}`;
      gameRef[key] ||= { theme, game };
      const ref = gameRef[key];
      const sameSize = JSON.stringify(game) === JSON.stringify(ref.game);
      const filledOk = game.filled.canvas[1] === size.width && game.filled.canvas[2] === size.height;
      check(`game view ${theme} ${key}`, sameSize && filledOk && game.normal.canvas[1] > 0, { game, reference: ref });
      const focus = await focusProblems(page);
      const paint = [...await paintProblems(page), ...focus];
      check(`focus and contrast ${theme} joined ${key}`, paint.length === 0, { problems: paint, stops: focus.stops, rings: focus.rings });
      if (process.env.THEME_SHOTS) {
        await page.waitForTimeout(1000);   // one-shot theme animations, restarted by the game-view check, finish
        await page.screenshot({ path: path.join(OUT, `theme-${theme}-joined-${key}.png`), fullPage: true });
      }
      await page.close();
      const visitor = await openPage(size, { theme, poll: 60 });
      const visitorFocus = await focusProblems(visitor);
      const visitorPaint = [...await paintProblems(visitor), ...visitorFocus];
      check(`focus and contrast ${theme} visitor ${key}`, visitorPaint.length === 0, { problems: visitorPaint, stops: visitorFocus.stops, rings: visitorFocus.rings });
      for (const kind of Object.keys(FOCUS_COUNTEREXAMPLES)) {
        const missed = await focusCounterexampleProblems(visitor, kind);
        check(`focus check flags a ${kind} ring ${theme} ${key}`, missed.length === 0, { missed: [...missed], found: missed.found });
      }
      if (process.env.THEME_SHOTS) {
        await visitor.waitForTimeout(1000);
        await visitor.screenshot({ path: path.join(OUT, `theme-${theme}-lobby-${key}.png`), fullPage: true });
      }
      await visitor.close();
    }
  }

  // The map caption over each backdrop, at every width, joined and as a visitor.
  for (const theme of PARTS.has('caption') ? THEMES : []) {
    for (const size of SIZES) {
      const key = `${size.width}x${size.height}`;
      for (const joined of [true, false]) {
        for (const backdrop of Object.keys(BACKDROPS)) {
          const page = await openPage(size, { theme, joined, poll: 60, backdrop });
          const caption = await captionProblems(page);
          check(`map caption composited contrast ${theme} ${joined ? 'joined' : 'visitor'} ${backdrop} ${key}`, caption.length === 0 && page.errors.length === 0, { problems: caption, worst: page.captionWorst, errors: page.errors });
          await page.close();
        }
      }
    }
  }

  // The selector: switching is paint only.
  if (THEMES.length > 1 && PARTS.has('switch')) {
    for (const size of KEY_SIZES) {
      const key = `${size.width}x${size.height}`;
      for (const joined of [false, true]) {
        const page = await openPage(size, { joined, poll: 60 });
        const label = joined ? 'joined, countdown' : 'visitor, name typed, card hidden';
        if (!joined) {
          await page.click('#match-card-toggle');
          await page.waitForSelector('#match-card[data-hidden="true"]');
          await page.fill('#player-name', 'Zed');
        }
        await page.waitForTimeout(300);
        const snapshot = () => page.evaluate(() => {
          const txt = (s) => (document.querySelector(s)?.textContent || '').replace(/\s+/g, ' ').trim();
          const store = (area) => Object.fromEntries(Array.from({ length: window[area].length }, (_, i) => window[area].key(i)).sort().map((k) => [k, window[area].getItem(k)]));
          return {
            name: document.querySelector('#player-name').value, active: document.activeElement?.id || document.activeElement?.tagName,
            actions: [...document.querySelectorAll('#actions button')].map((b) => b.textContent.trim() + (b.disabled ? ' [disabled]' : '')),
            roster: [...document.querySelectorAll('#roster li')].map((li) => li.textContent.replace(/\s+/g, ' ').trim()),
            card: document.querySelector('#match-card').dataset.hidden, form: !document.querySelector('#join-form').hidden,
            label: txt('#lobby-label'), server: txt('#state-label'), countbar: !document.querySelector('#countbar').hidden,
            countdown: parseFloat(document.querySelector('#countbar-fill').style.width) || 0, title: txt('#launch-title'),
            local: store('localStorage'), session: store('sessionStorage'), theme: document.documentElement.dataset.theme,
            meta: document.querySelector('meta[name="theme-color"]').content, bg: getComputedStyle(document.documentElement).backgroundColor
          };
        });
        // Every change in the page body while switching (attributes, text, nodes), except the countdown's own ticking.
        await page.evaluate(() => {
          window.__mutations = [];
          new MutationObserver((list) => {
            for (const m of list) {
              const t = m.target.nodeType === 1 ? m.target : m.target.parentElement;
              if (t && (t.id === 'countbar-fill' || t.id === 'launch-title')) continue;
              window.__mutations.push(`${m.type} ${t?.id || t?.className || t?.tagName} ${m.attributeName || ''}`);
            }
          }).observe(document.body, { subtree: true, childList: true, attributes: true, characterData: true });
        });
        const before = await snapshot();
        const opsBefore = page.lobbyOps.length;
        const seen = [];
        const problems = [];
        // Keyboard: focus the select and walk down to the last theme and back up.
        await page.focus('#theme-select');
        for (const k of ['ArrowDown', 'ArrowDown', 'ArrowDown', 'ArrowDown', 'ArrowUp', 'ArrowUp', 'ArrowUp', 'ArrowUp']) {
          await page.keyboard.press(k);
          const s = await snapshot();
          seen.push(s.theme);
          if (s.active !== 'theme-select') problems.push(`focus left the select after ${k}: ${s.active}`);
        }
        const keyboardOrder = [...ALL_THEMES.slice(1), ...ALL_THEMES.slice(0, -1).reverse()];
        if (JSON.stringify(seen) !== JSON.stringify(keyboardOrder)) problems.push(`keyboard order ${seen.join(',')}`);
        // Mouse/selectOption: t1..t5..t1, twice.
        const metas = new Set();
        const looks = new Set();
        for (let round = 0; round < 2; round++) {
          for (const theme of [...ALL_THEMES, ...ALL_THEMES.slice(0, -1).reverse()]) {
            await page.selectOption('#theme-select', theme);
            const s = await snapshot();
            if (s.theme !== theme || s.local['nzp-theme'] !== theme) problems.push(`select ${theme}: page ${s.theme}, stored ${s.local['nzp-theme']}`);
            metas.add(`${theme}=${s.meta}`); looks.add(`${theme}=${s.bg}`);
          }
        }
        if (new Set([...looks].map((l) => l.split('=')[1])).size !== ALL_THEMES.length) problems.push(`themes do not look distinct: ${[...looks].join(' ')}`);
        if (new Set([...metas].map((l) => l.split('=')[1])).size !== ALL_THEMES.length) problems.push(`theme-color not updated: ${[...metas].join(' ')}`);
        await page.selectOption('#theme-select', 'signal');
        const after = await snapshot();
        const mutations = await page.evaluate(() => window.__mutations);
        const ops = page.lobbyOps.slice(opsBefore).map((o) => o.op);
        for (const k of ['name', 'actions', 'roster', 'card', 'form', 'label', 'server', 'countbar', 'session']) {
          if (JSON.stringify(before[k]) !== JSON.stringify(after[k])) problems.push(`${k} changed: ${JSON.stringify(before[k])} -> ${JSON.stringify(after[k])}`);
        }
        const localChanged = [...new Set([...Object.keys(before.local), ...Object.keys(after.local)])].filter((k) => before.local[k] !== after.local[k]);
        if (JSON.stringify(localChanged) !== JSON.stringify(['nzp-theme'])) problems.push(`localStorage keys changed: ${localChanged.join(',')}`);
        if (after.active !== 'theme-select') problems.push(`focus ended on ${after.active}`);
        if (joined && !(after.countbar && /^Starting in \d+$/.test(after.title) && after.countdown <= before.countdown && after.countdown > 0)) problems.push(`countdown reset or stopped: ${before.title} ${before.countdown}% -> ${after.title} ${after.countdown}%`);
        if (mutations.length) problems.push(`page body changed: ${[...new Set(mutations)].slice(0, 8).join('; ')}`);
        if (ops.length) problems.push(`lobby requests while switching: ${ops.join(',')}`);
        if (page.errors.length) problems.push(`page errors: ${page.errors.join('; ')}`);
        // The choice survives a reload; the page comes back with the same lobby state.
        await page.reload();
        await page.waitForSelector('#match-card:not([hidden]) .match-card-head');
        if (joined) await page.waitForFunction(() => document.querySelectorAll('#actions button').length > 0);
        const reloaded = await snapshot();
        if (reloaded.theme !== 'signal' || (await themeOf(page)).select !== 'signal') problems.push(`after reload theme ${reloaded.theme}`);
        if (JSON.stringify(reloaded.actions) !== JSON.stringify(before.actions) || reloaded.card !== before.card) problems.push(`after reload state ${JSON.stringify({ actions: reloaded.actions, card: reloaded.card })}`);
        check(`theme switch ${label} ${key}`, problems.length === 0, { problems, before: { ...before, local: undefined }, after: { ...after, local: undefined }, ops });
        await page.close();
      }
    }
    // An unknown stored value falls back to the default and is not kept.
    const page = await openPage(KEY_SIZES[0], { theme: 'neon<script>' });
    const odd = await themeOf(page);
    check('unknown stored theme falls back to the default', odd.html === 'dust' && odd.select === 'dust', odd);
    await page.close();
  }
} finally {
  await browser.close();
  if (process.env.LAYOUT_BOXES_SAVE) fs.writeFileSync(process.env.LAYOUT_BOXES_SAVE, JSON.stringify(boxesSaved) + '\n');
  const sha = (f) => crypto.createHash('sha256').update(fs.readFileSync(path.join(ROOT, f))).digest('hex');
  fs.writeFileSync(path.join(OUT, 'layout.json'), JSON.stringify({ results, themes: THEMES, sources: Object.fromEntries(Object.values(files).map(([f]) => [f, sha(f)])) }, null, 2) + '\n');
  console.log(`${results.filter((r) => r.ok).length}/${results.length} passed`);
  if (results.some((r) => !r.ok)) process.exitCode = 1;
}
