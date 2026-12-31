// Launcher layout and theme regression without a container: the real launcher/index.html,
// style.css and launcher.js from this checkout in headless Chromium, with only the
// lobby answer stubbed (the shape web/auth.py's /api/lobby returns: a lobby after a
// Game Over on Nacht der Untoten, the last-match card shown).
//
// For Dispatch:
//   - geometry.mjs's rules at phone and desktop widths, the card expanded and collapsed
//     (Hide pressed), and the night-art fallback (no map picture);
//   - panel geometry and the normal and filled game view;
//   - viewport coverage, three/two/one-column reflow, preserved name/focus on resize,
//     DPR-independent geometry and enlarged preferred text from phone through 4K;
//   - dark surfaces (colour scheme, page, card and field), contrast floors on the text,
//     and keyboard focus: Tab through the lobby and the game view separately, every control
//     reached and every Tab stop with a visible focus ring; the same focus check run on
//     counterexample rings (transparent, faint, clipped away) must flag every stop;
//   - the map caption's contrast as composited on screen (over the art, any opacity included),
//     at every width, joined and as a visitor, over the dark fixture picture and over two
//     bright synthetic ones (white, yellow) that stand in for light map art;
//   - the Host's next-map control (mapchoice): reached and used with the keyboard alone, the
//     pick and focus kept across polling updates, Enter sends the choice, then "Preparing" and
//     "Waiting for" the map title shown, with no sideways scroll at phone and desktop widths;
//   - the map ballot (ballot) on the left where the Last match link was: both candidates fit
//     the controls column, a vote is cast with Enter and changed with Space from the keyboard
//     alone, the vote and focus survive polling updates, aria-pressed and "Your vote" mark it,
//     every candidate has a focus ring, and the Last match scores stay below the squad roster;
//   - preparation recovery (recovery): "Couldn't prepare" the map and the start-limit message
//     shown to everyone and readable, the Host's Retry reached and pressed with the keyboard,
//     its focus kept across polling updates, then "Preparing" again; only the Host gets Retry,
//     at phone and desktop widths with no sideways scroll.
//
// Run: PLAYWRIGHT_CORE=... CHROME=... node verification/lobby-browsers/layout.mjs
// Environment: PLAYWRIGHT_CORE, CHROME as lib.mjs; NZP_OUT output directory (default ./out);
// LAYOUT_WIDTHS to override the widths ("390x844,1200x800");
// LAYOUT_PARTS to run only some parts ("layout,game,caption,dispatch,responsive,mapchoice,ballot,recovery",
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
const THEMES = ['dispatch'];
const KEY_SIZES = [{ width: 390, height: 844 }, { width: 1200, height: 800 }];

const files = { '/nzp/': ['launcher/index.html', 'text/html'], '/launcher/style.css': ['launcher/style.css', 'text/css'], '/launcher/launcher.js': ['launcher/launcher.js', 'application/javascript'],
  '/launcher/dispatch-yard.png': ['launcher/dispatch-yard.png', 'image/png'] };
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
const PARTS = new Set((process.env.LAYOUT_PARTS || 'layout,game,caption,dispatch,responsive,mapchoice,ballot,recovery').split(','));

// joined: this browser is Alice (host, Ready) with a countdown running; otherwise a visitor.
function lobbyAnswer({ image, joined = false, poll = 2, lastMatch }) {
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
      last_match: lastMatch ? { kind: 'over', round: 1, players: [stats('Alice', 500), stats('Bob', 500)], expected: 2, id: 'fixture-match', map: 'Nacht der Untoten', length: 69 } : null
    },
    error: null
  };
}

const results = [];
const check = (name, ok, detail) => { results.push({ name, ok: Boolean(ok), detail }); console.log(ok ? 'PASS' : 'FAIL', name, ok ? '' : JSON.stringify(detail)); };
const browser = await chromium.launch({ executablePath: process.env.CHROME || undefined, headless: true });

// Release files are held so a joined player stays downloading.
async function openPage(size, { image = true, joined = false, poll = 2, backdrop = 'dark', lastMatch = true, customize, deviceScaleFactor = 1 } = {}) {
  const page = await browser.newPage({ viewport: size, deviceScaleFactor });
  const lobbyOps = [];
  page.errors = [];
  page.on('pageerror', (e) => page.errors.push(e.message));
  await page.addInitScript(({ joined }) => {
    try {
      if (joined) sessionStorage.setItem('nzp-lobby', JSON.stringify({ token: 'fixture-token', name: 'Alice' }));
    } catch { /* no storage */ }
  }, { joined });
  await page.route(`${ORIGIN}/**`, (route) => {
    const url = new URL(route.request().url());
    if (files[url.pathname]) {
      const [file, contentType] = files[url.pathname];
      return route.fulfill({ status: 200, contentType, body: fs.readFileSync(path.join(ROOT, file)) });
    }
    if (url.pathname === '/api/lobby') {
      let body = {};
      try { body = JSON.parse(route.request().postData() || '{}'); } catch { /* not JSON */ }
      const op = body.op || '?';
      lobbyOps.push({ op, map: body.map, ballot: body.ballot, at: Date.now() });
      const answer = lobbyAnswer({ image, joined, poll, lastMatch });
      customize?.(answer, body);
      return route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(answer) });
    }
    if (url.pathname.startsWith('/api/lobby/map/')) return route.fulfill({ status: 200, contentType: 'image/png', body: BACKDROPS[backdrop] });
    if (url.pathname.startsWith('/releases/')) return undefined;   // held: the download never finishes
    return route.fulfill({ status: 404, body: '' });
  });
  page.lobbyOps = lobbyOps;
  await page.goto(`${ORIGIN}/nzp/`);
  if (lastMatch) await page.waitForSelector('#match-card:not([hidden]) tbody tr');
  else await page.waitForFunction(() => document.querySelector('#lobby-label').textContent.includes('HERE'));
  await page.waitForFunction((img) => !document.querySelector(img ? '#map-art' : '#night-art').hidden
    && (!img || (document.querySelector('#map-image').complete && document.querySelector('#map-image').naturalWidth > 0)), image);
  if (joined) await page.waitForFunction(() => document.querySelectorAll('#actions button').length > 0);
  return page;
}

const themeOf = (page) => page.evaluate(() => document.documentElement.dataset.theme);

// The boxes the themes must not move (document coordinates, 0.5 px tolerance).
function lockBoxes(page) {
  return page.evaluate(() => {
    const shown = (n) => n && !n.hidden && n.getClientRects().length > 0;
    const r = (s, keys) => { const n = document.querySelector(s); if (!shown(n)) return null; const b = n.getBoundingClientRect(); const all = { left: b.left, top: b.top + scrollY, width: b.width, height: b.height }; return Object.fromEntries(keys.map((k) => [k, +all[k].toFixed(1)])); };
    const art = ['#map-art', '#night-art'].map((s) => document.querySelector(s)).find(shown);
    const narrow = innerWidth <= 760;
    return {
      topbar: r('.topbar', ['left', 'top', 'width', 'height']),
      card: r('#lobby-card', ['left', 'width']),
      name: r('#player-name', ['width', 'height']),
      join: r('#join-button', ['width', 'height']),
      art: art ? { id: art.id, ...r(`#${art.id}`, art.id === 'map-art' && narrow ? ['left', 'width'] : ['left', 'width', 'height']), clip: getComputedStyle(art).clipPath } : null,
      footer: r('.footer', ['left', 'width']),
      scrollWidth: document.documentElement.scrollWidth,
      header: [...document.querySelectorAll('.topbar > *, .footer .account-link')].flatMap((n) => {
        const barSelector = n.matches('.account-link') ? '.footer' : '.topbar';
        const b = n.getBoundingClientRect(), bar = document.querySelector(barSelector).getBoundingClientRect();
        const lines = (el) => { const range = document.createRange(); range.selectNodeContents(el); return new Set([...range.getClientRects()].filter((q) => q.width > 0.5).map((q) => Math.round(q.top))).size; };
        const out = [];
        if (n.scrollWidth > n.clientWidth + 0.5) out.push(`${n.className} cut (${n.scrollWidth} > ${n.clientWidth})`);
        if (b.left < bar.left - 0.5 || b.right > bar.right + 0.5) out.push(`${n.className} outside its bar`);
        if (n.matches('.account-link') && lines(n) > 1) out.push('Sign out wraps');
        if (n.matches('.brand') && lines(n.querySelector('strong')) > 1) out.push('brand wraps');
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
    const text = ['.dispatch-brand small', '.account-link', '#page-title', '#lobby-label', '#launch-title',
      '#state-label', '.field-label', '#player-name', '.field-hint', '.roster-group', '.roster-list .who', '.roster-list .st', '.match-card .section-label',
      '.match-card-sub', '#match-card-toggle', '.match-table th', '.match-table td', '#release-note', '#my-files', '#map-label', '#map-title', '#map-author',
      '.footer span', '.footer a', '#actions .btn', '#dispatch-start .btn', '.dispatch-menu a', '#join-button'];
    for (const sel of text) {
      for (const n of document.querySelectorAll(sel)) {
        if (!shown(n) || !n.textContent.trim()) continue;
        const cs = getComputedStyle(n);
        const own = rgb(cs.backgroundColor);
        const inCard = n.closest('#lobby-card');
        const surface = own.a === 1 ? own : (inCard ? panel : bg);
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
  lobby: ['.all-games', '.brand', '.account-link', '#player-name', '#join-button', '#match-card-toggle', '#actions button:not(:disabled)', '#map-select', '#map-set', '#map-retry:not([hidden])', '#dispatch-start button:not(:disabled)', '.dispatch-menu a', '#ballot-options button:not(:disabled)', '.footer a'],
  game: ['.brand', '.account-link', '#fill-button', '#fullscreen-button', '#back-button', '#game-canvas', '.footer a']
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

// A minimal PNG reader for Playwright screenshots.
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
  await page.locator('.map-caption').scrollIntoViewIfNeeded();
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
    const normal = { wrapWidth: game.querySelector('.canvas-wrap').clientWidth, canvas: box('#game-canvas') };
    game.classList.add('fill');
    const filled = { wrap: box('.canvas-wrap'), canvas: box('#game-canvas'), view: box('#game-view') };
    game.classList.remove('fill'); document.body.classList.remove('in-game'); game.hidden = true;
    return { normal, filled };
  });
}

try {
  if (PARTS.has('responsive')) {
    // CSS viewports include a desktop at 200% browser zoom (960x540).
    // DPR changes pixel density independently of the available layout space.
    const sizes = [[320, 568], [390, 844], [720, 900], [721, 900], [960, 540], [1200, 800], [1201, 800], [1920, 1080], [3840, 2160]];
    const baseline = new Map();
    for (const deviceScaleFactor of [1, 2]) {
      const page = await openPage({ width: 1920, height: 1080 }, { poll: 60, lastMatch: false, deviceScaleFactor });
      await page.locator('#player-name').fill('Player');
      for (const [width, height] of sizes) {
        await page.setViewportSize({ width, height });
        const measured = await page.evaluate(() => {
          const box = (selector) => {
            const b = document.querySelector(selector).getBoundingClientRect();
            return { left: b.left, top: b.top, right: b.right, bottom: b.bottom, width: b.width, height: b.height };
          };
          const font = (selector) => parseFloat(getComputedStyle(document.querySelector(selector)).fontSize);
          return {
            shell: box('.page-shell'), footer: box('.footer'), controls: box('.lobby-overview'),
            map: box('.map-art'), roster: box('.lobby-roster'), join: box('#join-button'),
            clientWidth: document.documentElement.clientWidth, scrollWidth: document.documentElement.scrollWidth,
            scrollHeight: document.documentElement.scrollHeight,
            titleFont: font('#page-title'), labelFont: font('.field-label'), inputFont: font('#player-name'),
            name: document.querySelector('#player-name').value, focused: document.activeElement.id,
            theme: document.documentElement.dataset.theme,
          };
        });
        const { shell, footer, controls, map, roster, join } = measured;
        const problems = [];
        if (Math.abs(shell.left) > 1 || Math.abs(shell.width - measured.clientWidth) > 1 || Math.abs(shell.top) > 1)
          problems.push('lobby shell does not fill the viewport width from the top edge');
        if (shell.height < height - 1 || Math.abs(footer.bottom - measured.scrollHeight) > 1)
          problems.push('lobby footer does not reach the bottom of the viewport or document');
        if (measured.scrollWidth > measured.clientWidth) problems.push('horizontal overflow');
        if (controls.left > 64) problems.push('content still has a capped desktop width');
        if (join.height < 44 || measured.inputFont < 16 || measured.labelFont < 12) problems.push('controls or text are too small');
        if (width > 1200 && !(controls.right < map.left && map.right < roster.left && Math.abs(controls.top - roster.top) < 1))
          problems.push('wide layout lost its three aligned panels');
        if (width > 720 && width <= 1200 && !(controls.right < map.left && roster.top >= controls.bottom && roster.right <= map.left))
          problems.push('medium layout needs two columns with roster below controls');
        if (width <= 720 && !(roster.top >= controls.bottom && map.top >= roster.bottom)) problems.push('narrow layout does not stack panels');
        if (measured.name !== 'Player' || measured.focused !== 'player-name' || measured.theme !== 'dispatch')
          problems.push('resizing changed the name, focus or theme');
        const key = `${width}x${height}`;
        if (deviceScaleFactor === 1) baseline.set(key, measured);
        else if (JSON.stringify(measured) !== JSON.stringify(baseline.get(key))) problems.push('DPR changed the CSS layout');
        check(`responsive Dispatch ${key} DPR ${deviceScaleFactor}`, problems.length === 0, { problems, measured });
        if (problems.length || process.env.LAYOUT_SHOTS) await page.screenshot({ path: path.join(OUT, `responsive-${key}-dpr${deviceScaleFactor}.png`), fullPage: true });
      }
      // Larger preferred text must also reflow rather than clip the name and Join.
      await page.addStyleTag({ content: ':root { font-size: 200%; }' });
      await page.setViewportSize({ width: 390, height: 844 });
      const enlarged = await page.evaluate(() => {
        const input = document.querySelector('#player-name').getBoundingClientRect();
        const button = document.querySelector('#join-button').getBoundingClientRect();
        return { width: document.documentElement.clientWidth, scrollWidth: document.documentElement.scrollWidth,
          input: input.width, button: button.width, height: button.height,
          separate: input.right <= button.left || input.bottom <= button.top };
      });
      check(`responsive Dispatch enlarged text DPR ${deviceScaleFactor}`,
        enlarged.scrollWidth <= enlarged.width && enlarged.input >= 256 && enlarged.height >= 88 && enlarged.separate, enlarged);
      await page.close();
    }
    for (const joined of [false, true]) {
      const page = await openPage({ width: 320, height: 900 }, { joined, poll: 60, customize: ({ lobby }) => {
        Object.assign(lobby.last_match.players[0], { rounds: 25, kills: 405, downs: 12, revives: 18, points: 52000 });
      } });
      await page.addStyleTag({ content: ':root { font-size: 200%; }' });
      const enlarged = await page.evaluate(() => {
        const problems = [];
        const vw = document.documentElement.clientWidth;
        if (document.documentElement.scrollWidth > vw) problems.push('document scrolls sideways');
        for (const selector of ['.brand', '.dispatch-title', '#dispatch-start button']) {
          const node = document.querySelector(selector);
          if (!node || !node.getClientRects().length) continue;
          const box = node.getBoundingClientRect();
          if (box.left < 0 || box.right > vw) problems.push(`${selector} outside the viewport`);
          if (selector.includes('button')) {
            const roster = document.querySelector('.lobby-roster').getBoundingClientRect();
            if (box.right > roster.right) problems.push('Start now outside the roster');
          }
        }
        for (const cell of document.querySelectorAll('.match-table td:not(.who)')) {
          const range = document.createRange(); range.selectNodeContents(cell);
          const text = range.getBoundingClientRect(), box = cell.getBoundingClientRect();
          if (text.left < box.left - .5 || text.right > box.right + .5) problems.push(`score ${cell.textContent} overflows its cell`);
        }
        const card = document.querySelector('#match-card');
        if (card.scrollWidth > card.clientWidth && !['auto', 'scroll'].includes(getComputedStyle(card).overflowX))
          problems.push('wide scores have no contained scroll area');
        return problems;
      });
      check(`responsive Dispatch 320px enlarged text ${joined ? 'host' : 'visitor'}`, enlarged.length === 0, { problems: enlarged });
      if (enlarged.length || process.env.LAYOUT_SHOTS) await page.screenshot({ path: path.join(OUT, `responsive-320-enlarged-${joined ? 'host' : 'visitor'}.png`), fullPage: true });
      await page.close();
    }
  }
  if (PARTS.has('mapchoice')) {
    const MAPS = [{ name: 'ndu', title: 'Nacht der Untoten' }, { name: '4all', title: 'F4ll' }];
    for (const size of [...KEY_SIZES, { width: 320, height: 800 }]) {
      const key = `${size.width}x${size.height}`;
      let selection = null;   // what the stubbed Lobby says about the next map
      let live = false;       // a Match is running (the Host is not in it)
      const page = await openPage(size, { joined: true, poll: 1, customize: (answer, body) => {
        answer.lobby.countdown = null;
        answer.lobby.maps = MAPS;
        if (live) Object.assign(answer.lobby, { match_running: true, playing: 1 });
        if (body.op === 'choose' && MAPS.some((m) => m.name === body.map)) selection = { map: body.map, title: MAPS.find((m) => m.name === body.map).title, state: 'preparing' };
        answer.lobby.selection = selection;
      } });
      await page.waitForSelector('#map-choice:not([hidden])');
      const fit = await page.evaluate(() => {
        const vw = document.documentElement.clientWidth;
        const controls = document.querySelector('.lobby-controls').getBoundingClientRect();
        const parts = ['#map-select', '#map-set'].map((s) => document.querySelector(s).getBoundingClientRect());
        return { sideways: document.documentElement.scrollWidth > vw,
          inside: parts.every((b) => b.left >= controls.left - .5 && b.right <= controls.right + .5 && b.left >= 0 && b.right <= vw),
          heights: parts.map((b) => Math.round(b.height)) };
      });
      check(`next-map control fits ${key}`, !fit.sideways && fit.inside && fit.heights.every((h) => h >= 44), fit);
      // Keyboard only: Tab from Ready to the picker, pick with an arrow key, survive two polls.
      await page.locator('#actions button').first().focus();
      await page.keyboard.press('Tab');
      const onSelect = await page.evaluate(() => document.activeElement?.id);
      await page.keyboard.press('ArrowDown');
      const polled = page.lobbyOps.length;
      await page.waitForTimeout(2600);
      const kept = await page.evaluate(() => ({ focus: document.activeElement?.id, value: document.querySelector('#map-select').value }));
      const polls = page.lobbyOps.length - polled;
      check(`next-map pick and focus survive polling ${key}`, onSelect === 'map-select' && kept.focus === 'map-select' && kept.value === '4all' && polls >= 2,
        { onSelect, kept, polls });
      await page.keyboard.press('Tab');
      const onSet = await page.evaluate(() => document.activeElement?.id);
      await page.keyboard.press('Enter');
      await page.waitForFunction(() => /Preparing F4ll/.test(document.querySelector('#launch-title').textContent), null, { timeout: 5000 }).catch(() => {});
      const sent = page.lobbyOps.filter((o) => o.op === 'choose').map((o) => o.map);
      const preparing = await page.evaluate(() => ({ title: document.querySelector('#launch-title').textContent,
        banner: document.querySelector('#banner').hidden ? '' : document.querySelector('#banner-text').textContent }));
      check(`next-map choice is sent with Enter and shows Preparing ${key}`,
        onSet === 'map-set' && sent.length === 1 && sent[0] === '4all' && preparing.title === 'Preparing F4ll' && preparing.banner === 'Preparing F4ll',
        { onSet, sent, preparing });
      selection = { ...selection, state: 'waiting' };
      await page.waitForFunction(() => /Waiting for F4ll/.test(document.querySelector('#launch-title').textContent), null, { timeout: 5000 }).catch(() => {});
      const waiting = await page.evaluate(() => ({ title: document.querySelector('#launch-title').textContent,
        banner: document.querySelector('#banner-text').textContent, sideways: document.documentElement.scrollWidth > document.documentElement.clientWidth }));
      check(`next-map expired Countdown shows Waiting for the map ${key}`,
        waiting.title === 'Waiting for F4ll' && waiting.banner === 'Waiting for F4ll' && !waiting.sideways && page.errors.length === 0,
        { waiting, errors: page.errors });
      // During a live Match the Host's choice is staged for the next one.
      live = true;
      selection = { ...selection, state: 'staged' };
      await page.waitForFunction(() => /Next match: F4ll/.test(document.querySelector('#panel')?.textContent || ''), null, { timeout: 5000 }).catch(() => {});
      const staged = await page.evaluate(() => ({ panel: document.querySelector('#panel')?.textContent || '',
        picker: !document.querySelector('#map-choice').hidden, sideways: document.documentElement.scrollWidth > document.documentElement.clientWidth }));
      check(`next-map choice during a live Match shows it staged ${key}`,
        /Next match: F4ll/.test(staged.panel) && staged.picker && !staged.sideways && page.errors.length === 0,
        { staged, errors: page.errors });
      const focus = await focusProblems(page);
      check(`next-map control focus rings ${key}`, focus.length === 0, { problems: [...focus], stops: focus.stops });
      if (process.env.LAYOUT_SHOTS) await page.screenshot({ path: path.join(OUT, `mapchoice-${key}.png`), fullPage: true });
      await page.close();
    }
  }
  if (PARTS.has('ballot')) {
    const CANDIDATES = [{ map: 'ndu', title: 'Nacht der Untoten', image: true }, { map: '4all', title: 'F4ll', image: false }];
    for (const size of [...KEY_SIZES, { width: 320, height: 800 }]) {
      const key = `${size.width}x${size.height}`;
      let vote = null;   // what the stubbed Lobby recorded for this player
      const page = await openPage(size, { joined: true, poll: 1, customize: (answer, body) => {
        answer.lobby.countdown = null;
        if (body.op === 'vote' && body.ballot === 'fixture-ballot' && CANDIDATES.some((c) => c.map === body.map)) vote = body.map;
        answer.lobby.ballot = { id: 'fixture-ballot', total: 7, left: 6,
          candidates: CANDIDATES.map((c) => ({ ...c, votes: (c.map === vote ? 1 : 0) + (c.map === 'ndu' ? 1 : 0) })) };
        answer.lobby.you = { ...answer.lobby.you, vote };
      } });
      await page.waitForSelector('#ballot:not([hidden]) .ballot-option');
      const fit = await page.evaluate(() => {
        const vw = document.documentElement.clientWidth;
        const controls = document.querySelector('.lobby-controls').getBoundingClientRect();
        const options = [...document.querySelectorAll('.ballot-option')].map((n) => n.getBoundingClientRect());
        const roster = document.querySelector('#roster').getBoundingClientRect();
        const scores = document.querySelector('.dispatch-last-match').getBoundingClientRect();
        return { sideways: document.documentElement.scrollWidth > vw, count: options.length,
          inside: options.every((b) => b.left >= controls.left - .5 && b.right <= controls.right + .5 && b.left >= 0 && b.right <= vw),
          heights: options.map((b) => Math.round(b.height)), lastMatchLink: Boolean(document.querySelector('a[href="#last-match-title"]')),
          scoresBelowRoster: scores.top >= roster.bottom - .5,
          titles: [...document.querySelectorAll('.ballot-name')].map((n) => n.textContent),
          pictures: [...document.querySelectorAll('.ballot-option')].map((n) => Boolean(n.querySelector('img'))) };
      });
      check(`ballot fits the controls column with scores below the roster ${key}`,
        !fit.sideways && fit.count === 2 && fit.inside && fit.heights.every((h) => h >= 44) && !fit.lastMatchLink && fit.scoresBelowRoster
        && fit.titles.join('|') === 'Nacht der Untoten|F4ll' && fit.pictures.join() === 'true,false', fit);
      // Keyboard only: Tab from the menu to the first candidate, Enter votes, focus and vote survive polls.
      await page.locator('.dispatch-menu a').first().focus();
      await page.keyboard.press('Tab');
      const onFirst = await page.evaluate(() => document.activeElement?.dataset.map);
      await page.keyboard.press('Enter');
      await page.waitForFunction(() => document.querySelector('.ballot-option[data-map="ndu"]')?.getAttribute('aria-pressed') === 'true', null, { timeout: 5000 }).catch(() => {});
      const polled = page.lobbyOps.length;
      await page.waitForTimeout(2600);
      const kept = await page.evaluate(() => ({ focus: document.activeElement?.dataset.map,
        pressed: [...document.querySelectorAll('.ballot-option')].map((n) => n.getAttribute('aria-pressed')),
        votes: [...document.querySelectorAll('.ballot-votes')].map((n) => n.textContent),
        title: document.querySelector('#launch-title').textContent }));
      check(`ballot vote with Enter keeps focus and shows Your vote across polling ${key}`,
        onFirst === 'ndu' && kept.focus === 'ndu' && kept.pressed.join() === 'true,false' && /Your vote · 2 votes/.test(kept.votes[0])
        && kept.title === 'Voting for the next map' && page.lobbyOps.length - polled >= 2, { onFirst, kept });
      await page.keyboard.press('Tab');
      await page.keyboard.press('Space');
      await page.waitForFunction(() => document.querySelector('.ballot-option[data-map="4all"]')?.getAttribute('aria-pressed') === 'true', null, { timeout: 5000 }).catch(() => {});
      const votes = page.lobbyOps.filter((o) => o.op === 'vote').map((o) => `${o.ballot}:${o.map}`);
      const changed = await page.evaluate(() => [...document.querySelectorAll('.ballot-option')].map((n) => n.getAttribute('aria-pressed')));
      check(`ballot vote changes with Space ${key}`,
        votes.join() === 'fixture-ballot:ndu,fixture-ballot:4all' && changed.join() === 'false,true' && page.errors.length === 0,
        { votes, changed, errors: page.errors });
      const focus = await focusProblems(page);
      check(`ballot focus rings ${key}`, focus.length === 0 && Object.values(focus.stops).flat().filter((s) => /Nacht|F4ll/.test(s)).length >= 2,
        { problems: [...focus], stops: focus.stops });
      if (process.env.LAYOUT_SHOTS) await page.screenshot({ path: path.join(OUT, `ballot-${key}.png`), fullPage: true });
      await page.close();
    }
  }
  if (PARTS.has('recovery')) {
    const MAPS = [{ name: 'ndu', title: 'Nacht der Untoten' }, { name: '4all', title: 'F4ll' }];
    const LIMIT = 'Server start limit reached. Try again in a few minutes.';
    const shown = (page) => page.evaluate(() => {
      const retry = document.querySelector('#map-retry');
      const banner = document.querySelector('#banner');
      const vw = document.documentElement.clientWidth;
      const box = retry && !retry.hidden ? retry.getBoundingClientRect() : null;
      const text = banner.hidden ? null : banner.getBoundingClientRect();
      return { title: document.querySelector('#launch-title').textContent,
        banner: banner.hidden ? '' : document.querySelector('#banner-text').textContent,
        retry: Boolean(box), retryHeight: box ? Math.round(box.height) : 0,
        inside: (!box || (box.left >= 0 && box.right <= vw)) && (!text || (text.left >= 0 && text.right <= vw)),
        sideways: document.documentElement.scrollWidth > vw };
    });
    for (const size of [...KEY_SIZES, { width: 320, height: 800 }]) {
      const key = `${size.width}x${size.height}`;
      for (const [state, words] of [['failed', 'Couldn’t prepare F4ll'], ['start_limit', LIMIT]]) {
        let selection = { map: '4all', title: 'F4ll', state };
        const page = await openPage(size, { joined: true, poll: 1, customize: (answer, body) => {
          answer.lobby.countdown = null;
          answer.lobby.maps = MAPS;
          if (body.op === 'retry') selection = { ...selection, state: 'preparing' };
          answer.lobby.selection = selection;
        } });
        await page.waitForSelector('#map-retry:not([hidden])', { timeout: 5000 }).catch(() => {});
        const failed = await shown(page);
        check(`recovery ${state}: everyone sees why and the Host gets Retry ${key}`,
          failed.banner === words && failed.retry && failed.retryHeight >= 44 && failed.inside && !failed.sideways, failed);
        // Keyboard only: Tab from the Set map button to Retry, and keep focus across two polls.
        await page.focus('#map-set');
        await page.keyboard.press('Tab');
        const polled = page.lobbyOps.length;
        await page.waitForTimeout(2600);
        const kept = await page.evaluate(() => document.activeElement?.id);
        const polls = page.lobbyOps.length - polled;
        // The Ready and Start now buttons are rebuilt on every poll; whoever is on one must stay on it.
        const stayed = [];
        for (const sel of ['#actions .ready-action', '#dispatch-start button']) {
          await page.focus(sel);
          const label = (await page.textContent(sel)).trim();
          const before = page.lobbyOps.length;
          for (let n = 0; n < 40 && page.lobbyOps.length < before + 2; n++) await page.waitForTimeout(100);
          await page.waitForTimeout(100);   // the last answer is rendered
          const now = await page.evaluate(() => document.activeElement.textContent.trim());
          stayed.push({ label, now, polls: page.lobbyOps.length - before });
        }
        check(`recovery ${state}: focus on Ready and Start now survives polling ${key}`, stayed.every((x) => x.now === x.label && x.polls >= 2), stayed);
        check(`recovery ${state}: Retry reached by keyboard and focus survives polling ${key}`, kept === 'map-retry' && polls >= 2, { kept, polls });
        const focus = await focusProblems(page);
        check(`recovery ${state}: focus rings ${key}`, focus.length === 0, { problems: [...focus], stops: focus.stops });
        await page.focus('#map-set');
        await page.keyboard.press('Tab');
        await page.keyboard.press('Enter');
        await page.waitForFunction(() => /Preparing F4ll/.test(document.querySelector('#launch-title').textContent), null, { timeout: 5000 }).catch(() => {});
        const after = await shown(page);
        const sent = page.lobbyOps.filter((o) => o.op === 'retry').length;
        const focusAfter = await page.evaluate(() => document.activeElement?.id);
        check(`recovery ${state}: Enter on Retry sends it and shows Preparing ${key}`,
          sent === 1 && after.title === 'Preparing F4ll' && after.banner === 'Preparing F4ll' && !after.retry && focusAfter === 'map-select'
            && page.errors.length === 0, { sent, after, focusAfter, errors: page.errors });
        if (process.env.LAYOUT_SHOTS) await page.screenshot({ path: path.join(OUT, `recovery-${state}-${key}.png`), fullPage: true });
        await page.close();
      }
      // Another player: the same status, no Retry.
      const page = await openPage(size, { joined: true, poll: 1, customize: (answer) => {
        answer.lobby.countdown = null;
        answer.lobby.members = answer.lobby.members.map((m) => ({ ...m, host: m.name === 'Bob' }));
        answer.lobby.you = { ...answer.lobby.you, host: false };
        answer.lobby.selection = { map: '4all', title: 'F4ll', state: 'failed' };
      } });
      await page.waitForFunction(() => /Couldn’t prepare F4ll/.test(document.querySelector('#banner-text').textContent), null, { timeout: 5000 }).catch(() => {});
      const other = await shown(page);
      check(`recovery: other players see the failure without Retry ${key}`, other.banner === 'Couldn’t prepare F4ll' && !other.retry && !other.sideways, other);
      await page.close();
    }
  }
  if (PARTS.has('dispatch')) {
    for (const lastMatch of [true, false]) {
      const page = await openPage(KEY_SIZES[1], { lastMatch });
      const shown = await page.locator('.dispatch-last-match > h2').isVisible();
      const empty = await page.locator('.dispatch-no-match').isVisible();
      const rows = await page.locator('#match-card tbody tr:visible').count();
      const theme = await themeOf(page);
      check(`Dispatch shows Last match on entry (${lastMatch ? 'with results' : 'empty'})`,
        theme === 'dispatch' && shown && empty === !lastMatch && rows === (lastMatch ? 2 : 0),
        { theme, shown, empty, rows });
      await page.close();
    }
    const dispatch = await openPage({ width: 1280, height: 800 }, { joined: true });
    const panels = await dispatch.evaluate(() => {
      const box = (selector) => document.querySelector(selector)?.getBoundingClientRect();
      const controls = box('.lobby-overview'), map = box('.map-art'), squad = box('.lobby-roster');
      return {
        leftEdge: Math.round(controls.left),
        gutters: [Math.round(map.left - controls.right), Math.round(squad.left - map.right)],
        top: [controls, map, squad].map((part) => Math.round(part.top)),
        startDocked: Boolean(document.querySelector('#dispatch-start button')),
        openSlots: document.querySelectorAll('#dispatch-open-slots li').length,
        accentAnchored: getComputedStyle(document.querySelector('#actions .btn.on')).position === 'relative',
      };
    });
    check('Dispatch uses aligned columns and the host action strip',
      panels.leftEdge >= 16 && panels.leftEdge <= 64 && panels.gutters.every((gap) => gap >= 12) &&
      panels.top.every((top) => top === panels.top[0]) && panels.startDocked && panels.openSlots === 2 && panels.accentAnchored, panels);
    await dispatch.close();

    for (const size of KEY_SIZES) {
      const page = await openPage(size, { joined: true, poll: 60 });
      await page.locator('.brand').focus();
      await page.keyboard.press('Tab');
      const first = await page.locator(':focus').evaluate((node) => node.parentElement.id);
      check(`Dispatch starts the joined lobby Tab sequence with Ready at ${size.width}px`, first === 'actions', { first });
      const type = await page.evaluate(() => {
        const size = (selector) => parseFloat(getComputedStyle(document.querySelector(selector)).fontSize);
        return { ready: size('#actions button'), menu: size('.dispatch-menu a') };
      });
      check(`Dispatch emphasizes Ready over the menu at ${size.width}px`, type.ready > type.menu, type);
      await page.close();

      const visitor = await openPage(size);
      const form = await visitor.evaluate(() => {
        const box = (selector) => document.querySelector(selector).getBoundingClientRect();
        return { name: box('#player-name').height, join: box('#join-button').height,
          menu: box('.dispatch-menu a').height, joinWidth: box('#join-button').width };
      });
      check(`Dispatch fits the join form to the control rail at ${size.width}px`,
        form.name === form.menu && form.join === form.menu && form.join >= 44 && form.joinWidth >= 44, form);
      await visitor.close();
    }

    const queue = await openPage(KEY_SIZES[1], { customize: ({ lobby }) => {
      for (const name of ['Cara', 'Dana', 'Eve']) lobby.members.push({ ...lobby.members[1], name });
    } });
    const waiting = await queue.locator('#dispatch-capacity').textContent();
    check('Dispatch counts waiting attendees separately from match seats', waiting === '5 here', { waiting });
    await queue.close();

    const active = await openPage(KEY_SIZES[1], { customize: ({ lobby }) => {
      Object.assign(lobby, { members: [], outside: ['Alice'], match_running: true, playing: 1 });
    } });
    const playing = await active.locator('#dispatch-capacity').textContent();
    check('Dispatch counts direct-connect players in an active match', playing === '1 / 4 playing', { playing });
    await active.close();

    const crowded = await openPage({ width: 661, height: 900 }, { customize: ({ map }) => {
      map.title = 'LongestMapTitleWithoutBreaks';
      map.author = 'LongestMapAuthorWithoutBreaks';
    } });
    const caption = await crowded.locator('.map-caption').evaluate((node) => {
      const box = node.getBoundingClientRect();
      const [title, author] = [...node.querySelectorAll('strong, span')].map((part) => {
        const range = document.createRange();
        range.selectNodeContents(part);
        return range.getBoundingClientRect();
      });
      return { contained: title.left >= box.left && author.right <= box.right, gap: author.left - title.right };
    });
    check('Dispatch gives long map titles and authors separate visible space', caption.contained && caption.gap >= 6, caption);
    await crowded.close();
  }
  for (const theme of PARTS.has('layout') ? THEMES : []) {
    for (const image of [true, false]) {
      for (const size of SIZES) {
        const page = await openPage(size, { image });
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
          problems.push(...boxes.header);
          const every = await allBoxes(page);
          boxesSaved[`${theme} ${tag}`] = every;
          if (boxesFrom) {
            const was = boxesFrom[`${theme} ${tag}`];
            if (!was) problems.push('no saved boxes for this state');
            else problems.push(...boxesDiff(was, every).slice(0, 12).map((d) => `shifted from the saved boxes: ${d}`));
          }
          const themeOk = applied === theme;
          if (!themeOk) problems.push(`theme not applied: ${JSON.stringify(applied)}`);
          check(`layout ${theme} ${tag}`, problems.length === 0 && cardOk && page.errors.length === 0,
            { problems, errors: page.errors, card: measured.card, measured });
          if (problems.length || !cardOk || process.env.LAYOUT_SHOTS) await page.screenshot({ path: path.join(OUT, `layout-${theme}-${tag}.png`), fullPage: true });
        }
        await page.close();
      }
    }
  }

  // Game view size, focus rings and contrast.
  for (const theme of PARTS.has('game') ? THEMES : []) {
    for (const size of KEY_SIZES) {
      const page = await openPage(size, { joined: true, poll: 60 });
      const game = await gameBoxes(page);
      const key = `${size.width}x${size.height}`;
      const normalOk = Math.abs(game.normal.canvas[1] - game.normal.wrapWidth) < 1 && game.normal.canvas[1] > 0;
      const filledOk = game.filled.canvas[1] === size.width && game.filled.canvas[2] === size.height;
      check(`game view ${theme} ${key}`, normalOk && filledOk, { game });
      const focus = await focusProblems(page);
      const paint = [...await paintProblems(page), ...focus];
      check(`focus and contrast ${theme} joined ${key}`, paint.length === 0, { problems: paint, stops: focus.stops, rings: focus.rings });
      if (process.env.THEME_SHOTS) {
        await page.waitForTimeout(1000);   // one-shot theme animations, restarted by the game-view check, finish
        await page.screenshot({ path: path.join(OUT, `theme-${theme}-joined-${key}.png`), fullPage: true });
      }
      await page.close();
      const visitor = await openPage(size, { poll: 60 });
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
          const page = await openPage(size, { joined, poll: 60, backdrop });
          const caption = await captionProblems(page);
          check(`map caption composited contrast ${theme} ${joined ? 'joined' : 'visitor'} ${backdrop} ${key}`, caption.length === 0 && page.errors.length === 0, { problems: caption, worst: page.captionWorst, errors: page.errors });
          await page.close();
        }
      }
    }
  }

} finally {
  await browser.close();
  if (process.env.LAYOUT_BOXES_SAVE) fs.writeFileSync(process.env.LAYOUT_BOXES_SAVE, JSON.stringify(boxesSaved) + '\n');
  const sha = (f) => crypto.createHash('sha256').update(fs.readFileSync(path.join(ROOT, f))).digest('hex');
  fs.writeFileSync(path.join(OUT, 'layout.json'), JSON.stringify({ results, themes: THEMES, sources: Object.fromEntries(Object.values(files).map(([f]) => [f, sha(f)])) }, null, 2) + '\n');
  console.log(`${results.filter((r) => r.ok).length}/${results.length} passed`);
  if (results.some((r) => !r.ok)) process.exitCode = 1;
}
