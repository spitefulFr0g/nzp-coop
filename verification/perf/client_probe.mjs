// Self-contained remote/local player in-game & network performance probe.
// Runs identically locally or on a remote Windows/Linux client (zero repo imports).
//
// Environment:
//   NZP_ORIGIN          player origin, e.g. http://192.168.1.20:18680 (required)
//   NZP_PASSWORD        player password (or NZP_PASSWORD_FILE)
//   PLAYWRIGHT_CORE     path to playwright-core/index.mjs
//   CHROME              optional browser executable path
//   PLAYER_NAME         player name (default: "Bob")
//   ROLE                "solo" or "joiner" (default: "joiner")
//   MAP_CHOICE          optional map name to pick when ROLE=solo
//   DURATION_S          steady-state gameplay sampling seconds (default: 40)
//   WARM_RELOAD_CHECK   "1" to measure a warm reload before joining a match (default: "0")
//   USE_GPU             "1" for hardware GPU (--headless=new --ignore-gpu-blocklist), "0" for SwiftShader
//   OUT_JSON            path to write structured JSON report (default: perf-report.json)
//   PROFILE_DIR         temporary persistent browser profile directory (deleted on exit)
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { pathToFileURL } from 'node:url';

const pwSpec = process.env.PLAYWRIGHT_CORE || 'playwright-core';
const { chromium } = await import(path.isAbsolute(pwSpec) ? pathToFileURL(pwSpec).href : pwSpec);
const ORIGIN = (process.env.NZP_ORIGIN || '').replace(/\/$/, '');
if (!ORIGIN) throw new Error('Set NZP_ORIGIN');
const PASSWORD = process.env.NZP_PASSWORD || fs.readFileSync(process.env.NZP_PASSWORD_FILE, 'utf8').trim();
const PLAYER_NAME = process.env.PLAYER_NAME || 'Bob';
const ROLE = process.env.ROLE || 'joiner';
const MAP_CHOICE = process.env.MAP_CHOICE || '';
const DURATION_S = Number(process.env.DURATION_S || 40);
const WARM_RELOAD_CHECK = process.env.WARM_RELOAD_CHECK === '1';
const USE_GPU = process.env.USE_GPU !== '0';
const OUT_JSON = process.env.OUT_JSON || 'perf-report.json';
const PROFILE_DIR = process.env.PROFILE_DIR || path.join(os.tmpdir(), `nzp-perf-prof-${Date.now()}`);
const EXE = process.env.CHROME || undefined;

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const pct = (arr, p) => {
  if (!arr.length) return null;
  const s = [...arr].sort((a, b) => a - b);
  const idx = Math.min(s.length - 1, Math.max(0, (p / 100) * (s.length - 1)));
  const lo = Math.floor(idx), hi = Math.ceil(idx);
  return +(s[lo] + (s[hi] - s[lo]) * (idx - lo)).toFixed(3);
};

function summarizeStream(events, startT, endT) {
  const ev = events.filter((e) => e.t >= startT && e.t <= endT);
  if (ev.length < 2) {
    return { packets: ev.length, hz: 0, avg_bytes: 0, p95_bytes: 0, max_bytes: 0, kbps: 0 };
  }
  const durS = Math.max(0.001, (endT - startT) / 1000);
  const bytes = ev.map((e) => e.len);
  const totalBytes = bytes.reduce((a, b) => a + b, 0);
  const deltas = [];
  let jitter = 0;
  let coalesced = 0;
  for (let i = 1; i < ev.length; i += 1) {
    const d = ev[i].t - ev[i - 1].t;
    deltas.push(d);
    if (d < 1.0) coalesced += 1;
    if (i > 1) {
      const diff = Math.abs(d - deltas[i - 2]);
      jitter += (diff - jitter) / 16; // RFC 3550 smoothed inter-arrival jitter
    }
  }
  return {
    packets: ev.length,
    hz: +(ev.length / durS).toFixed(2),
    avg_bytes: +(totalBytes / ev.length).toFixed(1),
    p95_bytes: pct(bytes, 95),
    max_bytes: Math.max(...bytes),
    kbps: +(totalBytes / 1024 / durS).toFixed(2),
    min_ms: +Math.min(...deltas).toFixed(3),
    p50_ms: pct(deltas, 50),
    p90_ms: pct(deltas, 90),
    p95_ms: pct(deltas, 95),
    p99_ms: pct(deltas, 99),
    max_ms: +Math.max(...deltas).toFixed(3),
    jitter_ms: +jitter.toFixed(3),
    coalesced_pct: +(coalesced * 100 / deltas.length).toFixed(2),
    gaps_gt_25ms: deltas.filter((d) => d > 25).length,
    gaps_gt_40ms: deltas.filter((d) => d > 40).length,
    gaps_gt_60ms: deltas.filter((d) => d > 60).length,
    gaps_gt_100ms: deltas.filter((d) => d > 100).length,
  };
}

function summarizeFps(frames, startT, endT) {
  const fsIn = frames.filter((f) => f.t >= startT && f.t <= endT && f.dt > 0 && f.dt < 2000);
  if (!fsIn.length) return { frames: 0, avg: 0 };
  const dts = fsIn.map((f) => f.dt);
  const durS = Math.max(0.001, (endT - startT) / 1000);
  return {
    frames: fsIn.length,
    avg: +(fsIn.length / durS).toFixed(2),
    p50_ms: pct(dts, 50),
    p95_ms: pct(dts, 95),
    p99_ms: pct(dts, 99),
    max_ms: +Math.max(...dts).toFixed(3),
    gt_16_7ms: dts.filter((d) => d > 16.7).length,
    gt_25ms: dts.filter((d) => d > 25).length,
    gt_33_3ms: dts.filter((d) => d > 33.33).length,
  };
}

fs.rmSync(PROFILE_DIR, { recursive: true, force: true });
const launchArgs = USE_GPU
  ? ['--headless=new', '--ignore-gpu-blocklist', '--autoplay-policy=no-user-gesture-required', '--mute-audio']
  : ['--use-gl=angle', '--use-angle=swiftshader', '--enable-unsafe-swiftshader',
    '--autoplay-policy=no-user-gesture-required', '--mute-audio'];

const ctx = await chromium.launchPersistentContext(PROFILE_DIR, {
  executablePath: EXE,
  headless: !USE_GPU,
  viewport: { width: 1280, height: 720 },
  args: launchArgs,
});

try {
  const page = ctx.pages()[0] || await ctx.newPage();

  // Inject WebSocket, rAF, LongTask, input, and background /api/lobby instrumentation.
  await page.addInitScript(() => {
    const stats = {
      wsUrl: null, wsCreatedAt: null, wsOpenAt: null, wsCreatedEpoch: null, wsOpenEpoch: null,
      sent: [], recv: [], frames: [], longTasks: [], keydowns: [], lobbyPollsInGame: [],
      inGameSince: null,
    };
    window.__perf = stats;

    // Track WebSocket packets with high-res and wall-clock timestamps.
    const NativeWS = window.WebSocket;
    window.WebSocket = class InstrumentedWebSocket extends NativeWS {
      constructor(url, protocols) {
        super(url, protocols);
        if (String(url).includes('/socket')) {
          stats.wsUrl = String(url);
          stats.wsCreatedAt = performance.now();
          stats.wsCreatedEpoch = Date.now();
          this.addEventListener('open', () => {
            stats.wsOpenAt = performance.now();
            stats.wsOpenEpoch = Date.now();
          });
          this.addEventListener('message', (ev) => {
            if (stats.recv.length < 30000) {
              const len = ev.data instanceof ArrayBuffer ? ev.data.byteLength
                : (typeof ev.data === 'string' ? ev.data.length : (ev.data?.size || 0));
              stats.recv.push({ t: performance.now(), epoch: Date.now(), len });
            }
          });
        }
      }
      send(data) {
        const len = data?.byteLength ?? data?.length ?? 0;
        let hasPing = false;
        try {
          if (data && data.byteLength && data.byteLength < 256) {
            const view = data instanceof ArrayBuffer ? new Uint8Array(data)
              : new Uint8Array(data.buffer, data.byteOffset, data.byteLength);
            // Detect ASCII "perf-ping" marker inside outgoing reliable WS frame
            let txt = '';
            for (let i = 0; i < view.length; i += 1) {
              const b = view[i];
              txt += (b >= 32 && b < 127) ? String.fromCharCode(b) : ' ';
            }
            if (txt.includes('perf-ping')) hasPing = true;
          }
        } catch {}
        if (stats.sent.length < 30000) {
          stats.sent.push({ t: performance.now(), epoch: Date.now(), len, hasPing });
        }
        return super.send(data);
      }
    };

    // Track background /api/lobby fetches while in-game.
    const nativeFetch = window.fetch.bind(window);
    window.fetch = async (input, init) => {
      const url = typeof input === 'string' ? input : (input?.url || '');
      const t0 = performance.now();
      const resp = await nativeFetch(input, init);
      if (url.includes('/api/lobby') && document.body?.classList.contains('in-game')) {
        stats.lobbyPollsInGame.push({ t: t0, dur_ms: +(performance.now() - t0).toFixed(2), status: resp.status });
      }
      return resp;
    };

    // Track rAF deltas continuously.
    let lastRaf = 0;
    function rafLoop(now) {
      if (lastRaf > 0 && document.body?.classList.contains('in-game')) {
        if (stats.frames.length < 30000) stats.frames.push({ t: now, epoch: Date.now(), dt: +(now - lastRaf).toFixed(3) });
      }
      lastRaf = now;
      requestAnimationFrame(rafLoop);
    }
    requestAnimationFrame(rafLoop);

    // Track browser main-thread Long Tasks (>= 50ms) during gameplay.
    try {
      const obs = new PerformanceObserver((list) => {
        if (!document.body?.classList.contains('in-game')) return;
        for (const entry of list.getEntries()) {
          stats.longTasks.push({ t: +entry.startTime.toFixed(2), dur_ms: +entry.duration.toFixed(2) });
        }
      });
      obs.observe({ type: 'longtask', buffered: true });
    } catch {}

    // Track keydown timestamps for input-to-WS-send latency.
    window.addEventListener('keydown', (e) => {
      if (document.body?.classList.contains('in-game') && (e.key === 'p' || e.key === 'f' || e.key === 'w')) {
        stats.keydowns.push({ key: e.key, t: performance.now(), epoch: Date.now() });
      }
    }, true);
  });

  const consoleLines = [];
  const pingEchoes = [];
  page.on('console', (m) => {
    const text = m.text();
    const nowEpoch = Date.now();
    consoleLines.push({ epoch: nowEpoch, text });
    if (text.includes('perf-ping')) {
      pingEchoes.push({ epoch: nowEpoch, text });
    }
  });

  const tNav = Date.now();
  await page.goto(ORIGIN + '/');
  if (page.url().includes('/auth/login')) {
    await page.fill('input[name=password]', PASSWORD);
    await Promise.all([page.waitForURL(ORIGIN + '/'), page.click('button[type=submit]')]);
  }
  // Builds from before the game picker serve the launcher at the root; this harness compares builds.
  if (!await page.$('#lobby-card')) await page.goto(ORIGIN + '/nzp/');
  await page.waitForSelector('#lobby-card');

  const envInfo = await page.evaluate(() => {
    const c = document.createElement('canvas');
    const gl = c.getContext('webgl2') || c.getContext('webgl');
    const dbg = gl ? gl.getExtension('WEBGL_debug_renderer_info') : null;
    return {
      origin: location.origin,
      isSecureContext: window.isSecureContext,
      hasCaches: Boolean(window.caches),
      hasIndexedDB: Boolean(window.indexedDB),
      hardwareConcurrency: navigator.hardwareConcurrency,
      webglVersion: gl ? gl.getParameter(gl.VERSION) : null,
      webglRenderer: gl && dbg ? gl.getParameter(dbg.UNMASKED_RENDERER_WEBGL) : null,
    };
  });

  await page.fill('#player-name', PLAYER_NAME);
  const tJoin = Date.now();
  await page.click('#join-button');
  await page.waitForFunction(() => {
    const f = document.querySelector('#my-files');
    const r = document.querySelector('#actions button');
    return r && (!f || f.hidden);
  }, undefined, { timeout: 120000 });
  const coldDownloadMs = Date.now() - tJoin;

  let warmReload = null;
  if (WARM_RELOAD_CHECK) {
    const tRel = Date.now();
    await page.reload({ waitUntil: 'domcontentloaded' });
    await page.waitForSelector('#lobby-card');
    await page.waitForFunction(() => {
      const f = document.querySelector('#my-files');
      const r = document.querySelector('#actions button');
      return r && (!f || f.hidden);
    }, undefined, { timeout: 120000 });
    const dur = Date.now() - tRel;
    const netBytes = await page.evaluate(() =>
      performance.getEntriesByType('resource')
        .filter((r) => r.name.includes('/releases/'))
        .map((r) => ({ path: r.name.split('/releases/')[1], transferSize: r.transferSize, dur_ms: +r.duration.toFixed(1) }))
    );
    warmReload = {
      duration_ms: dur,
      total_transfer_bytes: netBytes.reduce((s, r) => s + (r.transferSize || 0), 0),
      files: netBytes,
    };
  }

  // Ready & match entry
  const milestones = {};
  if (ROLE === 'solo' && MAP_CHOICE) {
    await page.waitForSelector(`#map-select option[value="${MAP_CHOICE}"]`, { state: 'attached', timeout: 30000 });
    await page.selectOption('#map-select', MAP_CHOICE);
    await page.click('#map-set');
    await sleep(300);
  }
  milestones.t_ready = Date.now();
  await page.locator('#actions button', { hasText: 'Ready' }).first().click();

  await page.waitForFunction(
    () => document.body.classList.contains('in-game') && /In the game/.test(document.querySelector('#game-status')?.textContent || ''),
    undefined,
    { timeout: 180000 }
  );
  milestones.t_in_game = Date.now();

  // Query active engine cvars & bind combat + app-RTT ping key once
  const cdp = await ctx.newCDPSession(page);
  const enter = { key: 'Enter', code: 'Enter', windowsVirtualKeyCode: 13 };
  const cvarStartIdx = consoleLines.length;
  await page.focus('#game-canvas');
  await page.keyboard.press('Backquote');
  await sleep(350);
  const setupCmds = [
    'users', 'mapname', 'rate', 'cl_netfps', 'cl_c2spps', 'cl_maxfps', 'vid_vsync',
    'cl_nopred', 'cl_nolerp', 'cl_predict_players', 'cl_predict_players_latency',
    'cl_predict_timenudge', 'cl_lerp_players', 'cl_lerp_smooth', 'cl_lerp_maxinterval',
    'gl_finish', 'bind f +attack', 'bind p "say perf-ping"',
  ];
  for (const cmd of setupCmds) {
    for (const ch of cmd) await cdp.send('Input.dispatchKeyEvent', { type: 'char', text: ch, key: ch });
    await cdp.send('Input.dispatchKeyEvent', { type: 'rawKeyDown', ...enter });
    await cdp.send('Input.dispatchKeyEvent', { type: 'keyUp', ...enter });
    await sleep(220);
  }
  await sleep(400);
  await page.keyboard.press('Backquote');
  await sleep(300);
  const cvarLines = consoleLines.slice(cvarStartIdx).map((l) => l.text);

  // Mark steady-state window start (excluding connect burst and cvar queries!)
  const steadyStart = await page.evaluate(() => ({ t: performance.now(), epoch: Date.now() }));
  const moveKeys = ['w', 'a', 's', 'd'];
  const pingTriggers = [];
  let step = 0;
  const steadyEndEpoch = Date.now() + DURATION_S * 1000;
  while (Date.now() < steadyEndEpoch) {
    const stillInGame = await page.evaluate(() => document.body.classList.contains('in-game')).catch(() => false);
    if (!stillInGame) break;
    // Periodic app-RTT ping probe every ~2.5s (well below FTE flood protect)
    if (step % 2 === 0 && pingTriggers.length < 15) {
      const tTrigger = Date.now();
      await page.keyboard.press('p');
      pingTriggers.push(tTrigger);
    }
    const mk = moveKeys[step % moveKeys.length];
    await page.keyboard.down(mk);
    await page.keyboard.down('f');
    await sleep(160);
    await page.keyboard.up('f');
    await sleep(220);
    await page.keyboard.up(mk);
    if (step % 5 === 4) await page.keyboard.press('r');
    step += 1;
    await sleep(850);
  }
  const steadyEnd = await page.evaluate(() => ({ t: performance.now(), epoch: Date.now() }));

  const raw = await page.evaluate(() => window.__perf);

  // Compute input-to-WS-send latency from steady-state keydowns
  const inputToWs = [];
  for (const kd of raw.keydowns) {
    if (kd.t < steadyStart.t || kd.t > steadyEnd.t) continue;
    const nextSend = raw.sent.find((s) => s.t >= kd.t && s.t - kd.t < 200);
    if (nextSend) inputToWs.push(+(nextSend.t - kd.t).toFixed(3));
  }

  // Compute application-layer RTT: pair each steady-state 'p' keydown (bound to "say perf-ping")
  // with the immediately following outgoing WS send and the server's echoed console line.
  const pingKeydowns = raw.keydowns.filter((k) => k.key === 'p' && k.t >= steadyStart.t && k.t <= steadyEnd.t);
  const appRttSamples = [];
  const inputToEchoSamples = [];
  const usedEchoes = new Set();
  for (const kd of pingKeydowns) {
    const nextSend = raw.sent.find((s) => s.t >= kd.t && s.t - kd.t < 200);
    const sendEpoch = nextSend ? nextSend.epoch : kd.epoch;
    const matchIdx = pingEchoes.findIndex((e, idx) => !usedEchoes.has(idx) && e.epoch >= sendEpoch && e.epoch - sendEpoch < 2000);
    if (matchIdx >= 0) {
      usedEchoes.add(matchIdx);
      appRttSamples.push(pingEchoes[matchIdx].epoch - sendEpoch);
      inputToEchoSamples.push(pingEchoes[matchIdx].epoch - kd.epoch);
    }
  }

  // Steady-state summaries + 5s buckets
  const steadySc = summarizeStream(raw.recv, steadyStart.t, steadyEnd.t);
  const steadyCs = summarizeStream(raw.sent, steadyStart.t, steadyEnd.t);
  const steadyFps = summarizeFps(raw.frames, steadyStart.t, steadyEnd.t);
  const steadyLongTasks = raw.longTasks.filter((l) => l.t >= steadyStart.t && l.t <= steadyEnd.t);
  const steadyLobbyPolls = raw.lobbyPollsInGame.filter((p) => p.t >= steadyStart.t && p.t <= steadyEnd.t);

  const buckets = [];
  const bucketMs = 5000;
  for (let bt = steadyStart.t; bt + 1000 < steadyEnd.t; bt += bucketMs) {
    const be = Math.min(steadyEnd.t, bt + bucketMs);
    const epochStart = Math.round(steadyStart.epoch + (bt - steadyStart.t));
    const epochEnd = Math.round(steadyStart.epoch + (be - steadyStart.t));
    buckets.push({
      iso_start: new Date(epochStart).toISOString(),
      iso_end: new Date(epochEnd).toISOString(),
      sc: summarizeStream(raw.recv, bt, be),
      cs: summarizeStream(raw.sent, bt, be),
      fps: summarizeFps(raw.frames, bt, be),
    });
  }

  // Top 10 S->C gaps during steady-state
  const scSteadyEv = raw.recv.filter((e) => e.t >= steadyStart.t && e.t <= steadyEnd.t);
  const scGaps = [];
  for (let i = 1; i < scSteadyEv.length; i += 1) {
    scGaps.push({
      gap_ms: +(scSteadyEv[i].t - scSteadyEv[i - 1].t).toFixed(3),
      iso_end: new Date(scSteadyEv[i].epoch).toISOString(),
      len: scSteadyEv[i].len,
    });
  }
  scGaps.sort((a, b) => b.gap_ms - a.gap_ms);

  const report = {
    meta: {
      player: PLAYER_NAME,
      role: ROLE,
      map_choice: MAP_CHOICE || null,
      duration_s: +((steadyEnd.t - steadyStart.t) / 1000).toFixed(2),
      steady_iso_start: new Date(steadyStart.epoch).toISOString(),
      steady_iso_end: new Date(steadyEnd.epoch).toISOString(),
    },
    env: envInfo,
    downloads: { cold_ms: coldDownloadMs, warm_reload: warmReload },
    match_entry: {
      ready_to_in_game_ms: milestones.t_in_game - milestones.t_ready,
      ws_handshake_ms: raw.wsOpenAt && raw.wsCreatedAt ? +(raw.wsOpenAt - raw.wsCreatedAt).toFixed(2) : null,
      progs_redownloaded: consoleLines.some((l) => l.text.includes('Downloading package/nzp/dlcache/progs.pk3')),
      spawn_signal_seen: consoleLines.some((l) => /spawned\.|has joined the game/.test(l.text)),
    },
    app_rtt_ms: {
      samples: appRttSamples.length,
      min: appRttSamples.length ? Math.min(...appRttSamples) : null,
      p50: pct(appRttSamples, 50),
      p95: pct(appRttSamples, 95),
      max: appRttSamples.length ? Math.max(...appRttSamples) : null,
      input_to_echo_p50: pct(inputToEchoSamples, 50),
      input_to_echo_p95: pct(inputToEchoSamples, 95),
      raw: appRttSamples,
    },
    input_to_ws_ms: {
      samples: inputToWs.length,
      p50: pct(inputToWs, 50),
      p95: pct(inputToWs, 95),
      max: inputToWs.length ? Math.max(...inputToWs) : null,
    },
    steady: {
      sc: steadySc,
      cs: steadyCs,
      fps: steadyFps,
      long_tasks: {
        count: steadyLongTasks.length,
        total_ms: +steadyLongTasks.reduce((s, l) => s + l.dur_ms, 0).toFixed(2),
        max_ms: steadyLongTasks.length ? Math.max(...steadyLongTasks.map((l) => l.dur_ms)) : 0,
      },
      lobby_polls_in_game: steadyLobbyPolls.length,
      lobby_poll_avg_ms: steadyLobbyPolls.length
        ? +(steadyLobbyPolls.reduce((s, p) => s + p.dur_ms, 0) / steadyLobbyPolls.length).toFixed(2) : 0,
    },
    buckets,
    top_sc_gaps: scGaps.slice(0, 10),
    cvars_raw: cvarLines,
  };

  fs.mkdirSync(path.dirname(path.resolve(OUT_JSON)), { recursive: true });
  fs.writeFileSync(OUT_JSON, JSON.stringify(report, null, 2) + '\n');
  console.log(JSON.stringify({
    meta: report.meta,
    env: report.env,
    downloads: { cold_ms: report.downloads.cold_ms, warm_reload_ms: report.downloads.warm_reload?.duration_ms, warm_transfer_bytes: report.downloads.warm_reload?.total_transfer_bytes },
    match_entry: report.match_entry,
    app_rtt_ms: report.app_rtt_ms,
    input_to_ws_ms: report.input_to_ws_ms,
    steady: report.steady,
    top_sc_gaps: report.top_sc_gaps.slice(0, 5),
  }, null, 2));
} finally {
  await ctx.close().catch(() => {});
  fs.rmSync(PROFILE_DIR, { recursive: true, force: true });
}
