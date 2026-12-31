(() => {
  'use strict';

  // The launcher lobby. The page joins the lobby on nzp-auth (/api/lobby),
  // downloads the game files at once, and checks in every 1-2 s with its own
  // state (gathering / connecting / playing, read from the engine console).
  // The lobby decides when this browser may connect (the join line); see
  // web/lobby.py and GLOSSARY.md.

  const $ = (id) => document.getElementById(id);
  const els = {
    state: $('server-state'), stateLabel: $('state-label'), card: $('lobby-card'),
    countbar: $('countbar'), countbarFill: $('countbar-fill'), label: $('lobby-label'), title: $('launch-title'),
    form: $('join-form'), name: $('player-name'), join: $('join-button'), joinLabel: $('join-label'), nameError: $('name-error'),
    banner: $('banner'), bannerText: $('banner-text'), roster: $('roster'), myFiles: $('my-files'),
    panel: $('panel'), panelTitle: $('panel-title'), panelText: $('panel-text'), panelBar: $('panel-bar'), panelBarFill: $('panel-bar-fill'),
    message: $('launch-message'), actions: $('actions'), release: $('release-note'),
    dispatchOpenSlots: $('dispatch-open-slots'), dispatchStart: $('dispatch-start'), dispatchCapacity: $('dispatch-capacity'), dispatchReady: $('dispatch-ready'),
    nightArt: $('night-art'), mapArt: $('map-art'), mapImage: $('map-image'), mapLabel: $('map-label'), mapTitle: $('map-title'), mapAuthor: $('map-author'),
    game: $('game-view'), gameStatus: $('game-status'), canvas: $('game-canvas'), back: $('back-button'),
    copyLobbyTrace: $('copy-lobby-trace'), copyGameTrace: $('copy-game-trace'),
    reconnect: $('reconnect-button'), fill: $('fill-button'), fullscreen: $('fullscreen-button'), matchCard: $('match-card'),
    mapChoice: $('map-choice'), mapSelect: $('map-select'), mapSet: $('map-set'), mapRetry: $('map-retry'),
    ballot: $('ballot'), ballotLeft: $('ballot-left'), ballotOptions: $('ballot-options')
  };
  // The release's client.json lists the files the engine loads: these three, then
  // its community map pk3s (nzp/map-<name>.pk3). Nothing else is accepted from it.
  const BASE_FILES = ['default.fmf', 'nzp/game.pk3', 'nzp/progs.pk3'];
  const MAP_FILE = /^nzp\/map-[a-z0-9_-]{1,32}\.pk3$/;
  const MAP_NAME = /^[A-Za-z0-9_-]{1,32}$/;
  const ASSET_CACHE_PREFIX = 'nzp-assets-';
  const IDB_NAME = 'nzp-assets';
  const IDB_STORE = 'files';
  const SESSION_KEY = 'nzp-lobby';
  const NAME_KEY = 'nzp-name';
  const serverWords = {
    ready: ['Ready to play', 'ready'], starting: ['Starting', 'starting'], stopping: ['Stopping', 'stopping'],
    stopped: ['Offline', 'offline'], failed: ['Unavailable', 'failed']
  };

  const me = {
    token: null, name: '', fresh: true, joining: false,
    files: { state: 'idle', pct: 0, error: '', data: null, releaseId: '', manifest: null, cache: null, mapData: new Map(), mapPending: new Map(), wasmModule: null, wasmPromise: null },
    game: { started: false, state: 'gathering', connected: false, run: '', dashes: 0, disconnected: false, stats: [], over: null }
  };
  const GAME_OVER_SHOWN = 4000;   // keep "GAME OVER" on screen this long, then back to the lobby
  const CARD_KEY = 'nzp-card-hidden';
  // After a Game Over the page keeps its spent engine and shows the lobby; it
  // reloads only when this player's next match starts, and this marker tells
  // the reloaded page to carry on into that match (not a fresh arrival).
  const RESUME_KEY = 'nzp-resume';
  const TRACE_KEY = 'nzp-last-connection';
  const TRACE_LENGTH = 60;
  const WORLD_SAMPLE_MS = 1000;
  const WORLD_DELAY_MS = 4000;
  const WORLD_RECOVER_MS = 1500;
  const RECONNECT_DELAY_MS = 4000;
  const WORLD_LINE = /^\[NZP WORLD\] (reset )?(\d+(?:\.\d+)?)$/;
  const PLAYING_TEXT = 'In the game. Click it to play.';
  let view = null;          // the last /api/lobby response
  let pollTimer = null;
  let countdownTimer = null;
  let countdownEnd = 0;
  let inflight = null;
  let queued = [];          // requests waiting for the one in flight, in order
  let pendingGameOver = null;
  let leavingOnPurpose = false;
  let reconnecting = false;
  const engine = { sockets: [], audio: [], connection: null };   // the engine's connections and sound, to stop them after Game Over
  let problemShown = false;
  let retrySent = false;    // the Host's Retry is on its way
  let mapPicked = false;    // the Host changed the map picker since it was last filled in
  let ballotShown = '';     // the ballot whose candidate buttons are on the page

  // The engine adds a capture-phase beforeunload listener that always blocks
  // leaving. This one is registered first, so it can let an intentional
  // "Back to launcher" through while accidental tab closes still prompt.
  window.addEventListener('beforeunload', (event) => {
    if (leavingOnPurpose || me.game.spent) event.stopImmediatePropagation();
  }, true);

  // ----- small helpers -----------------------------------------------------
  const storage = {
    get(area, key) { try { return window[area].getItem(key); } catch { return null; } },
    set(area, key, value) { try { window[area].setItem(key, value); } catch { /* private mode */ } },
    remove(area, key) { try { window[area].removeItem(key); } catch { /* private mode */ } }
  };

  // Read-only snapshots for a bug report. Keep the previous page's trace across
  // an intentional reload using tab-local storage. Never capture WebSocket data.
  let previousTrace = null;
  try {
    const saved = JSON.parse(storage.get('sessionStorage', TRACE_KEY));
    if (Array.isArray(saved)) previousTrace = saved;
  } catch { /* invalid tab storage */ }

  function connectionTrace() {
    return {
      current: engine.connection?.trace.map((sample) => ({ ...sample })) ?? [],
      previous: previousTrace?.map((sample) => ({ ...sample })) ?? null
    };
  }

  window.nzpConnectionTrace = connectionTrace;

  function showTraceControls() {
    els.copyLobbyTrace.hidden = !previousTrace?.length && !engine.connection?.trace.length;
    els.copyGameTrace.hidden = els.copyLobbyTrace.hidden;
  }

  function copyTraceWithSelection(text, button) {
    // LAN games can run on HTTP, where navigator.clipboard is unavailable.
    const field = document.createElement('textarea');
    field.value = text;
    field.readOnly = true;
    field.style.position = 'fixed';
    field.style.opacity = '0';
    // Keep the selection inside the game view when it is fullscreen.
    button.parentElement.appendChild(field);
    try {
      field.select();
      return document.execCommand('copy') === true;
    } catch {
      return false;
    } finally {
      field.remove();
      button.focus({ preventScroll: true });
    }
  }

  async function copyConnectionTrace(button) {
    const text = JSON.stringify(connectionTrace(), null, 2);
    let copied = false;
    try {
      if (navigator.clipboard?.writeText) {
        await navigator.clipboard.writeText(text);
        copied = true;
      }
    } catch { /* try copying the selection instead */ }
    if (!copied) copied = copyTraceWithSelection(text, button);
    if (!copied) {
      window.prompt('Copy this connection trace', text);
      return;
    }
    button.textContent = 'Trace copied';
    setTimeout(() => { button.textContent = 'Copy connection trace'; }, 2000);
  }

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  function ordinal(n) {
    const s = ['th', 'st', 'nd', 'rd'], v = n % 100;
    return n + (s[(v - 20) % 10] || s[v] || s[0]);
  }

  function validateName(value) {
    const name = value.trim().replace(/\s+/g, ' ');
    // Passed to the engine as a single argv item, but keep the alphabet narrow
    // so no engine command syntax can enter through it.
    return /^[A-Za-z0-9 _-]{2,20}$/.test(name) ? name : null;
  }

  function showNameError(text) {
    els.nameError.textContent = text;
    els.name.setAttribute('aria-invalid', text ? 'true' : 'false');
  }

  function message(text, kind = 'info', withLogin = false) {
    els.message.replaceChildren(document.createTextNode(text));
    if (withLogin) {
      const link = el('a', '', 'Sign in');
      link.href = '/auth/login';
      els.message.append(' ', link, ' to continue.');
    }
    els.message.dataset.kind = kind;
    els.message.hidden = false;
  }

  function clearMessage() {
    els.message.hidden = true;
    els.message.replaceChildren();
    delete els.message.dataset.kind;
  }

  function firstText(...values) {
    for (const value of values) if (typeof value === 'string' && value.trim()) return value.trim().slice(0, 320);
    return '';
  }

  // ----- talking to the lobby ----------------------------------------------
  function report() {
    const f = me.files.state;
    return {
      state: me.game.state, connected: me.game.connected, run: pendingGameOver?.run ?? me.game.run, left: me.game.disconnected,
      game_release: pendingGameOver?.release ?? me.game.release,
      game_match: pendingGameOver?.match ?? me.game.match,
      files: f === 'done' ? 'done' : f === 'failed' ? 'failed' : 'downloading',
      progress: Math.round(me.files.pct), fresh: me.fresh,
      ...(pendingGameOver ? { game_over: pendingGameOver.result, game_over_release: pendingGameOver.release } : {})
    };
  }

  function joinRequest() {
    const joining = report();
    if (pendingGameOver) {
      // Restore the connection before reporting its ending, including retries after a lost join response.
      joining.state = pendingGameOver.state;
      delete joining.game_over;
      delete joining.game_over_release;
    }
    return { op: 'join', name: me.name, report: joining };
  }

  async function post(body) {
    const response = await fetch('/api/lobby', {
      method: 'POST', credentials: 'same-origin', cache: 'no-store', signal: AbortSignal.timeout(6000),
      headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
      body: JSON.stringify(body)
    });
    if (response.status === 401 || response.status === 403) {
      const error = new Error('Sign in is required to join the lobby.');
      error.loginRequired = true;
      throw error;
    }
    let data = null;
    try { data = await response.json(); } catch { /* handled below */ }
    if (response.status === 409 && data && data.error === 'unknown_member') return data;
    if ([404, 502, 503, 504].includes(response.status)) {
      // The public link is open only while the game runs.
      const error = new Error('Can’t reach the lobby right now. The game server may be restarting; this page reconnects by itself, keeping your place.');
      error.unreachable = true;
      throw error;
    }
    if (!response.ok || !data || typeof data !== 'object' || !data.lobby || !data.status) {
      throw new Error(`The lobby did not answer (HTTP ${response.status}).`);
    }
    return data;
  }

  // One request at a time. Actions pressed meanwhile are sent next, each in turn;
  // a check-in waits only when nothing else is queued, since every request checks in.
  function send(op = 'checkin', extra = {}) {
    if (inflight) {
      if (op !== 'checkin') queued = [...queued.filter((q) => q.op !== 'checkin'), { op, extra }];
      else if (!queued.length) queued.push({ op, extra });
      return inflight;
    }
    const reconnectRequest = op === 'dropin' && Boolean(extra.match);
    inflight = (async () => {
      clearTimeout(pollTimer);
      try {
        let body;
        if (!me.token) {
          body = me.name && (op === 'join' || op === 'checkin' || reconnectRequest) ? joinRequest() : { op: 'peek' };
        } else {
          body = { op, token: me.token, report: report(), ...extra };
        }
        const sentFresh = body.report && body.report.fresh;
        const sentGameOver = body.report?.game_over && pendingGameOver;
        let data = await post(body);
        if (data.error === 'unknown_member') {
          // nzp-auth restarted (or this tab was dropped): rejoin with the same name, Ready cleared.
          me.token = null;
          me.fresh = true;
          data = await post(joinRequest());
        }
        if (data.token) {
          me.token = data.token;
          storage.set('sessionStorage', SESSION_KEY, JSON.stringify({ token: me.token, name: me.name }));
          if (pendingGameOver) send('checkin');
        }
        if (reconnectRequest && data.token && data.lobby.you && !data.error) {
          // The join restored this tab's identity. Replay only the player's
          // explicit same-match request, once, before applying any lobby view.
          me.fresh = false;
          data = await post({ op, token: me.token, report: report(), ...extra });
          if (data.error === 'unknown_member') throw new Error('The lobby lost your place again. Try Drop in from the launcher.');
        }
        if (data.lobby.you) {
          if (data.game_over_ack && sentGameOver && pendingGameOver === sentGameOver) pendingGameOver = null;
          if (sentFresh || body.op === 'join') me.fresh = false;
          me.name = data.lobby.you.name;
        } else if (me.name && data.error === 'name_taken') {
          // Our name was taken while we were away (or by someone else just now).
          me.name = '';
          me.token = null;
          storage.remove('sessionStorage', SESSION_KEY);
          showNameError('That name is taken.');
        } else if (data.error === 'invalid_name' || data.error === 'lobby_full') {
          me.name = '';
          showNameError(data.error === 'lobby_full' ? 'The lobby is full.' : 'Use 2–20 letters, numbers, spaces, _ or -.');
        }
        view = data;
        if (reconnectRequest) reconnecting = false;
        if (problemShown) { problemShown = false; clearMessage(); }
        if (data.error && data.error !== 'name_taken' && data.lobby.you) actionError(data.error);
        apply();
        schedule(data.lobby.poll);
      } catch (error) {
        if (reconnectRequest) reconnecting = false;
        connectionProblem(error);
        schedule(error.loginRequired ? 15 : 3);
      } finally {
        inflight = null;
        me.joining = false;
        els.join.disabled = false;
        const next = queued.shift();
        if (next) send(next.op, next.extra);
      }
    })();
    return inflight;
  }

  function schedule(seconds) {
    clearTimeout(pollTimer);
    if (leavingOnPurpose) return;   // the page is reloading: no more check-ins from it
    const delay = Math.max(0.25, Number(seconds) || 2) * 1000;
    pollTimer = setTimeout(() => send('checkin'), delay);
  }

  function actionError(code) {
    const cap = view?.lobby?.max_players || 8;
    const words = {
      match_ended: 'That match has ended.',
      match_full: `The match is full (${cap} of ${cap}).`,
      unknown_map: 'That map isn’t in this release.',
      ballot_closed: 'Voting for that map has closed.',
      not_allowed: 'That isn’t possible right now.',
      unknown_action: 'The lobby did not understand that.'
    };
    message(words[code] || 'The lobby refused that.', 'error');
  }

  function connectionProblem(error) {
    els.stateLabel.textContent = error.loginRequired ? 'Sign in required' : error.unreachable ? 'Reconnecting' : 'Connection problem';
    els.state.dataset.state = 'failed';
    // Whatever the lobby last said may be out of date: don't keep counting down.
    clearInterval(countdownTimer);
    els.countbar.hidden = true;
    if (/^Starting in/.test(els.title.textContent)) els.title.textContent = 'Reconnecting…';
    if (els.game.hidden) {
      problemShown = true;
      message(error.message || 'Could not reach the lobby.', 'error', Boolean(error.loginRequired));
    }
  }

  // ----- downloads -----------------------------------------------------------
  function isArrayBuffer(value) {
    return Boolean(value) && Object.prototype.toString.call(value) === '[object ArrayBuffer]';
  }

  function idbReq(request) {
    return new Promise((resolve, reject) => {
      request.onsuccess = () => resolve(request.result);
      request.onerror = () => reject(request.error || new Error('IndexedDB request failed'));
    });
  }

  async function openCacheStorage(cid) {
    try {
      if (!window.caches) return null;
      const keep = ASSET_CACHE_PREFIX + cid;
      for (const name of await window.caches.keys()) {
        if (name.startsWith(ASSET_CACHE_PREFIX) && name !== keep) await window.caches.delete(name);
      }
      const cache = await window.caches.open(keep);
      return {
        async get(key, expectedBytes) {
          const hit = await cache.match(key);
          if (!hit) return null;
          const buffer = await hit.arrayBuffer();
          const expected = expectedBytes || Number(hit.headers.get('content-length')) || 0;
          if (!expected || expected === buffer.byteLength) return buffer;
          await cache.delete(key);
          return null;
        },
        async put(key, bytes, contentType) {
          await cache.put(key, new Response(bytes, {
            headers: { 'Content-Type': contentType || 'application/octet-stream', 'Content-Length': String(bytes.byteLength) }
          }));
        },
        async delete(key) { await cache.delete(key); }
      };
    } catch { return null; }
  }

  async function openIndexedDbCache(cid) {
    // Plain-HTTP LAN origins lack window.caches (Secure Context only) and
    // Chromium's HTTP disk cache evicts game.pk3 (~94 MB). Keep verified
    // downloads in IndexedDB keyed by clientId-qualified URL and prune older releases.
    try {
      const idb = window.indexedDB;
      if (!idb || typeof idb.open !== 'function') return null;
      const db = await new Promise((resolve, reject) => {
        const req = idb.open(IDB_NAME, 1);
        req.onupgradeneeded = () => {
          const conn = req.result;
          if (!conn.objectStoreNames.contains(IDB_STORE)) conn.createObjectStore(IDB_STORE);
        };
        req.onsuccess = () => resolve(req.result);
        req.onerror = () => reject(req.error || new Error('IndexedDB open failed'));
        req.onblocked = () => reject(new Error('IndexedDB open blocked'));
      });
      db.onversionchange = () => { try { db.close(); } catch { /* ignore */ } };
      const keepPrefix = releaseRoot(cid);
      try {
        const tx = db.transaction(IDB_STORE, 'readwrite');
        const store = tx.objectStore(IDB_STORE);
        const keys = await idbReq(store.getAllKeys());
        for (const k of keys) {
          if (typeof k === 'string' && !k.startsWith(keepPrefix)) store.delete(k);
        }
      } catch { /* best-effort prune */ }
      return {
        async get(key, expectedBytes) {
          const tx = db.transaction(IDB_STORE, 'readonly');
          const record = await idbReq(tx.objectStore(IDB_STORE).get(key));
          if (!record) return null;
          let buffer = null;
          if (isArrayBuffer(record.buffer)) buffer = record.buffer;
          else if (ArrayBuffer.isView(record.buffer)) buffer = record.buffer.buffer.slice(record.buffer.byteOffset, record.buffer.byteOffset + record.buffer.byteLength);
          else if (isArrayBuffer(record)) buffer = record;
          if (!buffer) { await this.delete(key); return null; }
          const expected = expectedBytes || Number(record.size) || 0;
          if (expected && buffer.byteLength !== expected) {
            await this.delete(key);
            return null;
          }
          return buffer;
        },
        async put(key, bytes, contentType) {
          const buffer = bytes.byteOffset === 0 && bytes.byteLength === bytes.buffer.byteLength
            ? bytes.buffer : bytes.slice().buffer;
          const tx = db.transaction(IDB_STORE, 'readwrite');
          await idbReq(tx.objectStore(IDB_STORE).put(
            { buffer, size: bytes.byteLength, type: contentType || 'application/octet-stream' },
            key
          ));
        },
        async delete(key) {
          const tx = db.transaction(IDB_STORE, 'readwrite');
          await idbReq(tx.objectStore(IDB_STORE).delete(key));
        }
      };
    } catch { return null; }
  }

  async function openAssetCache(cid) {
    // The HTTP cache drops entries this large (game.pk3 is ~94 MB), so keep
    // verified downloads in Cache Storage (HTTPS/localhost) or IndexedDB (plain HTTP),
    // keyed by the immutable clientId-qualified URL. Older releases are removed.
    return (await openCacheStorage(cid)) || (await openIndexedDbCache(cid));
  }

  async function readFile(url, filename, progress, cache, key = url, expectedBytes = 0) {
    if (cache) {
      try {
        const buffer = await cache.get(key, expectedBytes);
        if (buffer) { progress(100); return buffer; }
      } catch { /* fall through to the network */ }
    }
    const response = await fetch(url, { credentials: 'same-origin', cache: 'default' });
    if (response.status === 401 || response.status === 403) {
      const error = new Error(`Sign in is required to download ${filename}.`);
      error.loginRequired = true;
      throw error;
    }
    if (!response.ok) throw new Error(`${filename} download failed (HTTP ${response.status}).`);
    const type = (response.headers.get('content-type') || '').toLowerCase();
    if (type.includes('text/html')) throw new Error(`${filename} returned a web page instead of a game file. Check your sign-in and retry.`);
    const expected = expectedBytes || Number(response.headers.get('content-length')) || 0;
    let bytes;
    let total = 0;
    if (response.body && response.body.getReader) {
      const reader = response.body.getReader();
      const chunks = [];
      try {
        while (true) {
          const { done, value } = await reader.read();
          if (done) break;
          chunks.push(value);
          total += value.byteLength;
          if (expected) progress(Math.min(99, total * 100 / expected));
        }
      } catch (error) {
        try { await reader.cancel(); } catch { /* already closed */ }
        throw new Error(`${filename} could not be downloaded completely: ${error.message || 'network error'}`);
      }
      if (expected && total !== expected) throw new Error(`${filename} download was incomplete.`);
      bytes = new Uint8Array(total);
      let offset = 0;
      for (const chunk of chunks) { bytes.set(chunk, offset); offset += chunk.byteLength; }
    } else {
      const buf = await response.arrayBuffer();
      bytes = new Uint8Array(buf);
      total = bytes.byteLength;
      if (expected && total !== expected) throw new Error(`${filename} download was incomplete.`);
    }
    progress(100);
    if (cache) {
      try {
        await cache.put(key, bytes, type);
      } catch { /* quota or private mode: play without caching */ }
    }
    return bytes.buffer;
  }

  const releaseRoot = (releaseId) => `/releases/${encodeURIComponent(releaseId)}/`;
  // Patched server releases share the download cache for their client ID.
  const clientId = (releaseId) => releaseId.split('.qc-')[0];

  // The files to load, from the release's client.json: base files (weighted by size)
  // plus on-demand community map pk3s and their map-name -> file mapping.
  async function releaseFiles(root) {
    const response = await fetch(root + 'client.json', { credentials: 'same-origin', cache: 'no-store' });
    if (response.status === 401 || response.status === 403) {
      const error = new Error('Sign in is required to download the game files.');
      error.loginRequired = true;
      throw error;
    }
    if (!response.ok) throw new Error(`The list of game files could not be loaded (HTTP ${response.status}).`);
    let listing = null;
    try { listing = await response.json(); } catch { /* handled below */ }
    const files = listing && Array.isArray(listing.files) ? listing.files : [];
    const paths = files.map((f) => f && f.path);
    const validFiles = files.length >= BASE_FILES.length
      && BASE_FILES.every((p, i) => paths[i] === p)
      && paths.slice(BASE_FILES.length).every((p) => typeof p === 'string' && MAP_FILE.test(p))
      && new Set(paths).size === paths.length
      && files.every((f) => Number.isSafeInteger(f.bytes) && f.bytes > 0);
    if (!validFiles) throw new Error('The list of game files is not valid. Reload the page and retry.');
    const mapFiles = new Map(files.slice(BASE_FILES.length).map((f) => [f.path, f.bytes]));
    const mapsByName = new Map();
    const hasExplicitMaps = Object.prototype.hasOwnProperty.call(listing, 'maps');
    if (hasExplicitMaps) {
      const rawMaps = listing.maps;
      if (!rawMaps || typeof rawMaps !== 'object' || Array.isArray(rawMaps)) {
        throw new Error('The list of game files is not valid. Reload the page and retry.');
      }
      for (const [mapName, filePath] of Object.entries(rawMaps)) {
        if (!MAP_NAME.test(mapName) || typeof filePath !== 'string' || !mapFiles.has(filePath)) {
          throw new Error('The list of game files is not valid. Reload the page and retry.');
        }
        mapsByName.set(mapName, { path: filePath, bytes: mapFiles.get(filePath) });
      }
    }
    const baseEntries = files.slice(0, BASE_FILES.length);
    const baseTotal = baseEntries.reduce((sum, f) => sum + f.bytes, 0);
    const base = baseEntries.map((f) => ({ path: f.path, bytes: f.bytes, weight: f.bytes * 100 / baseTotal }));
    return { base, mapFiles, mapsByName, hasExplicitMaps };
  }

  function mapEntryFor(mapName) {
    const manifest = me.files.manifest;
    if (!manifest || typeof mapName !== 'string' || !MAP_NAME.test(mapName)) return null;
    if (manifest.mapsByName.has(mapName)) return manifest.mapsByName.get(mapName);
    if (!manifest.hasExplicitMaps) {
      const candidate = `nzp/map-${mapName.toLowerCase()}.pk3`;
      if (manifest.mapFiles.has(candidate)) return { path: candidate, bytes: manifest.mapFiles.get(candidate) };
    }
    return null;
  }

  function ensureMapFile(mapName) {
    const entry = mapEntryFor(mapName);
    if (!entry) return Promise.resolve(null);
    const releaseId = me.files.releaseId;
    if (me.files.mapData.has(entry.path)) return Promise.resolve({ path: entry.path, buffer: me.files.mapData.get(entry.path) });
    if (me.files.mapPending.has(entry.path)) return me.files.mapPending.get(entry.path);
    const encoded = entry.path.split('/').map(encodeURIComponent).join('/');
    const promise = readFile(
      releaseRoot(releaseId) + encoded,
      entry.path,
      () => {},
      me.files.cache,
      releaseRoot(clientId(releaseId)) + encoded,
      entry.bytes
    ).then((buffer) => {
      if (me.files.releaseId === releaseId) me.files.mapData.set(entry.path, buffer);
      return { path: entry.path, buffer };
    }).finally(() => {
      if (me.files.releaseId === releaseId) me.files.mapPending.delete(entry.path);
    });
    me.files.mapPending.set(entry.path, promise);
    return promise;
  }

  function prefetchMapsForView() {
    if (!view || !me.files.manifest || me.game.started) return;
    const names = new Set();
    if (view.status && view.status.map) names.add(view.status.map);
    if (view.map && view.map.name) names.add(view.map.name);
    if (view.lobby && view.lobby.selection && view.lobby.selection.map) names.add(view.lobby.selection.map);
    if (view.lobby && view.lobby.you && view.lobby.you.vote) names.add(view.lobby.you.vote);
    for (const name of names) {
      if (mapEntryFor(name)) ensureMapFile(name).catch(() => {});
    }
  }

  // Pre-compile ftewebgl.wasm off the main thread into an immutable WebAssembly.Module.
  // Full engine pre-boot (running ftewebgl.js / _main() during LINE) is intentionally
  // avoided: _main() immediately opens WebGL (0x0 while hidden) and AudioContext,
  // attaches capture-phase input/beforeunload handlers that swallow Lobby clicks/keys,
  // and marks the page permanently spent (breaking Don't join / server-restart cancellation).
  // Pre-compiling the WASM binary has zero WebGL/audio/input side effects and stays
  // safely reusable across Join Line cancellations until startGame() consumes it.
  function prewarmWasm(releaseId) {
    if (!releaseId || me.files.releaseId !== releaseId) return Promise.resolve(null);
    if (me.files.wasmModule) return Promise.resolve(me.files.wasmModule);
    if (me.files.wasmPromise) return me.files.wasmPromise;
    const url = `${releaseRoot(releaseId)}ftewebgl.wasm`;
    const promise = (async () => {
      try {
        const response = await fetch(url, { credentials: 'same-origin', cache: 'default' });
        if (!response || !response.ok) return null;
        if (typeof WebAssembly !== 'object' || typeof WebAssembly.compile !== 'function') {
          await response.arrayBuffer().catch(() => null);
          return null;
        }
        const contentType = response.headers && typeof response.headers.get === 'function'
          ? (response.headers.get('content-type') || '') : '';
        const canStream = typeof WebAssembly.compileStreaming === 'function'
          && typeof Response === 'function' && response instanceof Response
          && /application\/wasm/i.test(contentType);
        let mod = null;
        if (canStream) {
          mod = await WebAssembly.compileStreaming(response);
        } else {
          const buf = await response.arrayBuffer();
          if (buf && buf.byteLength) mod = await WebAssembly.compile(buf);
        }
        if (mod && me.files.releaseId === releaseId) me.files.wasmModule = mod;
        return mod;
      } catch {
        return null;
      } finally {
        if (me.files.releaseId === releaseId && !me.files.wasmModule) me.files.wasmPromise = null;
      }
    })();
    me.files.wasmPromise = promise;
    return promise;
  }

  async function download(releaseId) {
    if (me.files.state === 'downloading' || (me.files.state === 'done' && me.files.releaseId === releaseId)) return;
    me.files = {
      state: 'downloading', pct: 0, error: '', data: null, releaseId,
      manifest: null, cache: null, mapData: new Map(), mapPending: new Map(),
      wasmModule: null, wasmPromise: null
    };
    render();
    const root = releaseRoot(releaseId);
    try {
      const manifest = await releaseFiles(root);
      const cache = await openAssetCache(clientId(releaseId));
      if (me.files.releaseId !== releaseId) return;
      me.files.manifest = manifest;
      me.files.cache = cache;
      prefetchMapsForView();
      const files = {};
      const pcts = new Array(manifest.base.length).fill(0);
      const updatePct = () => {
        let sum = 0;
        for (let i = 0; i < manifest.base.length; i += 1) sum += manifest.base[i].weight * pcts[i] / 100;
        me.files.pct = Math.min(99, sum);
        renderFiles();
      };
      // Download base files, warm ftewebgl.js in HTTP cache, and pre-compile ftewebgl.wasm in parallel.
      const baseDownloads = manifest.base.map(({ path: name, bytes }, idx) => {
        const encoded = name.split('/').map(encodeURIComponent).join('/');
        return readFile(
          root + encoded, name,
          (pct) => { pcts[idx] = pct; updatePct(); },
          cache, releaseRoot(clientId(releaseId)) + encoded, bytes
        ).then((buf) => { files[name] = buf; });
      });
      const jsWarmup = fetch(root + 'ftewebgl.js', { credentials: 'same-origin' }).then((r) => r.arrayBuffer()).catch(() => null);
      // Pre-compile ftewebgl.wasm in the background (off-thread in browsers) without
      // delaying files === 'done'; startGame() awaits wasmPromise if still in flight.
      prewarmWasm(releaseId);
      await Promise.all([...baseDownloads, jsWarmup]);
      if (me.files.releaseId !== releaseId) return;
      me.files.state = 'done';
      me.files.pct = 100;
      me.files.error = '';
      me.files.data = files;
      prefetchMapsForView();
    } catch (error) {
      me.files = {
        state: 'failed', pct: 0, error: error.message || 'The download failed.', data: null, releaseId,
        manifest: null, cache: null, mapData: new Map(), mapPending: new Map(),
        wasmModule: null, wasmPromise: null,
        loginRequired: Boolean(error.loginRequired)
      };
    }
    render();
    send('checkin');
  }

  // ----- the game ------------------------------------------------------------
  async function releaseTag(releaseId, status) {
    // First 12 hex digits of SHA-256(release id); matches web/auth.py release_tag.
    // The server sends it, because WebCrypto only exists in secure contexts
    // (HTTPS or localhost) and a plain-HTTP LAN address has none.
    if (status && status.release_id === releaseId && /^[0-9a-f]{12}$/.test(status.release_tag || '')) return status.release_tag;
    if (!window.crypto || !window.crypto.subtle) throw new Error('The server did not send its release tag. Reload the page and retry.');
    const digest = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(releaseId));
    return Array.from(new Uint8Array(digest).slice(0, 6), (b) => b.toString(16).padStart(2, '0')).join('');
  }

  function installReleaseCache(releaseId) {
    if (!('caches' in window) || !window.caches || typeof window.caches.open !== 'function') return;
    const cacheStorage = window.caches;
    const nativeOpen = cacheStorage.open.bind(cacheStorage);
    try {
      const isolatedOpen = (name) => nativeOpen(name === 'user' ? `nzp-fte-user-${releaseId}` : name);
      cacheStorage.open = isolatedOpen;
      if (cacheStorage.open !== isolatedOpen) throw new Error('Cache API could not be isolated.');
    } catch {
      throw new Error('This browser cannot safely isolate cached game files by release. Use a current browser and retry.');
    }
  }

  function setGameState(state, extra = {}) {
    Object.assign(me.game, { state }, extra);
    send('checkin');
  }

  function disconnected(text) {
    if (me.game.disconnected) return;
    me.game.disconnected = true;
    clearTimeout(engine.connection?.timer);
    els.gameStatus.textContent = `Disconnected: ${text.replace(/\s+/g, ' ').trim().slice(0, 160)}. Use “Back to launcher” to rejoin.`;
    els.gameStatus.dataset.kind = 'error';
    setGameState('gathering', { connected: false });
  }

  // Our game code (prep/quakec/game-over.patch) broadcasts one stats line per
  // player, then the Game Over line, in one frame. Whole lines only, and only
  // the stats block directly before the Game Over line counts. A player who
  // renames themselves in the engine could still imitate them; the lobby trusts
  // its members here.
  const STATS_LINE = /^\[STATS\] (\d{1,9}) (\d{1,9}) (\d{1,9}) (\d{1,9}) (\d{1,9}) (.{1,31})$/;
  const STATS_COUNT_LINE = /^\[STATS COUNT\] (1[0-6]|[0-9])$/;
  const GAME_OVER_LINE = /^\[INFO\]: (Game over|Escaped) at round (\d{1,5})\.$/;

  function traceConnection(connection, now) {
    const { trace, lastMessage, lastProgress, messages, worldMs, lagMs, closeCode } = connection;
    trace.push({
      atMs: Math.round(now),
      messages,
      lastMessageMs: lastMessage === null ? null : Math.round(lastMessage),
      lastProgressMs: lastProgress === null ? null : Math.round(lastProgress),
      worldMs,
      lagMs: lagMs === null ? null : Math.round(lagMs),
      closeCode
    });
    if (trace.length === 1) showTraceControls();
    if (trace.length > TRACE_LENGTH) trace.shift();
  }

  function saveConnectionTrace() {
    const trace = engine.connection?.trace;
    if (trace?.length) storage.set('sessionStorage', TRACE_KEY, JSON.stringify(trace));
  }

  function connectionWarning(text, reconnect = false) {
    els.gameStatus.textContent = text;
    els.gameStatus.dataset.kind = text === PLAYING_TEXT ? '' : 'error';
    if (els.reconnect.hidden && reconnect && document.pointerLockElement === els.canvas) {
      document.exitPointerLock();
    }
    els.reconnect.hidden = !reconnect;
  }

  function resetWorldClock(connection, now) {
    connection.watchSince = now;
    connection.bestOffset = null;
    connection.lagMs = null;
    connection.unhealthySince = null;
  }

  function worldProgress(worldMs, reset) {
    const connection = engine.connection;
    if (!connection || me.game.disconnected || me.game.over || me.game.spent || me.game.leaving || document.hidden === true) return;
    const now = performance.now();
    if (reset) resetWorldClock(connection, now);
    else if (connection.worldMs !== null && worldMs < connection.worldMs) return;
    if (reset || connection.worldMs !== worldMs) connection.lastProgress = now;
    connection.worldMs = worldMs;
    // Estimate added delay from the best offset seen in this world. The two
    // clocks have different origins, and regular receipt of old packets can
    // keep the snapshot clock moving even as it loses ground.
    const offset = now - worldMs;
    connection.bestOffset = Math.min(connection.bestOffset ?? offset, offset);
    connection.lagMs = offset - connection.bestOffset;
  }

  function checkWorld(connection) {
    if (engine.connection !== connection || me.game.spent || me.game.over || me.game.leaving || me.game.disconnected || leavingOnPurpose) return;
    const now = performance.now();
    if (document.hidden !== true && me.game.state === 'playing') {
      const lastProgress = Math.max(connection.lastProgress ?? 0, connection.watchSince);
      const stalled = now - lastProgress >= WORLD_DELAY_MS;
      const lagThreshold = connection.unhealthySince === null ? WORLD_DELAY_MS : WORLD_RECOVER_MS;
      const stale = connection.lagMs !== null && connection.lagMs >= lagThreshold;
      if (stalled || stale) {
        connection.unhealthySince ??= now;
        const reconnect = Boolean(me.game.match) && now - connection.unhealthySince >= RECONNECT_DELAY_MS;
        const text = stalled ? 'World updates have stopped.' : 'The game is behind the server.';
        if (text !== els.gameStatus.textContent || reconnect !== !els.reconnect.hidden) connectionWarning(text, reconnect);
      } else if (connection.lagMs !== null) {
        if (els.gameStatus.dataset.kind === 'error') connectionWarning(PLAYING_TEXT);
        connection.unhealthySince = null;
      }
    }
    traceConnection(connection, now);
    connection.timer = setTimeout(() => checkWorld(connection), WORLD_SAMPLE_MS);
  }

  function trackGameSocket(socket) {
    const connection = {
      trace: [], messages: 0, lastMessage: null, lastProgress: null, closeCode: null, worldMs: null
    };
    engine.connection = connection;
    resetWorldClock(connection, performance.now());
    socket.addEventListener('message', () => {
      connection.messages += 1;
      connection.lastMessage = performance.now();
    });
    socket.addEventListener('close', (event) => {
      const active = engine.connection === connection && !me.game.spent && !me.game.over && !me.game.leaving && !leavingOnPurpose;
      if (!active) return;
      connection.closeCode = event.code;
      traceConnection(connection, performance.now());
      disconnected('Game connection closed');
      connectionWarning('Game connection closed.', Boolean(me.game.match));
    });
    connection.timer = setTimeout(() => checkWorld(connection), WORLD_SAMPLE_MS);
  }

  // The engine's sockets and sound are tracked so a Game Over can stop it
  // without unloading the page: unloading a page that ran the engine blocked
  // it for 4-10 s on the test host (verification/game-over-browser-test.md).
  function trackEngine(wsUrl) {
    try {
      const NativeSocket = window.WebSocket;
      if (typeof NativeSocket === 'function') {
        window.WebSocket = class extends NativeSocket {
          constructor(...args) {
            super(...args);
            engine.sockets.push(this);
            if (this.url === wsUrl) trackGameSocket(this);
          }
        };
      }
      for (const name of ['AudioContext', 'webkitAudioContext']) {
        const NativeAudio = window[name];
        if (typeof NativeAudio === 'function') {
          window[name] = class extends NativeAudio { constructor(...args) { super(...args); engine.audio.push(this); } };
        }
      }
    } catch { /* untracked: the engine is still paused */ }
  }

  // Everything the engine (ftewebgl.js, FTEC.handleevent) listens to on the window, the document and the canvas.
  const ENGINE_EVENTS = ['keypress', 'keydown', 'keyup', 'mousedown', 'mouseup', 'mousemove', 'wheel', 'mousewheel', 'mouseout',
    'touchstart', 'touchend', 'touchcancel', 'touchleave', 'touchmove', 'dragenter', 'dragover', 'drop', 'message', 'resize',
    'pointerlockerror', 'pointerlockchange', 'mozpointerlockchange', 'webkitpointerlockchange', 'visibilitychange',
    'gamepadconnected', 'gamepaddisconnected', 'beforeunload', 'focus', 'blur'];

  function stopEngine() {
    clearTimeout(engine.connection?.timer);
    saveConnectionTrace();
    // FTE runs its own frame loop (FTEC.step), not Emscripten's main loop: its
    // "aborted" flag stops it. Its input handlers come off too, so they can't
    // swallow keys in the lobby.
    const fte = window.FTEC;
    if (fte && typeof fte === 'object') {
      fte.aborted = true;
      if (typeof fte.handleevent === 'function') {
        for (const target of [window, document, els.canvas]) {
          for (const type of ENGINE_EVENTS) target.removeEventListener(type, fte.handleevent, true);
        }
      }
      // Set as properties by ftewebgl.js, not as listeners.
      if (window.onresize) window.onresize = null;
      if (window.onhashchange) window.onhashchange = null;
    }
    try { if (window.Module && typeof window.Module.pauseMainLoop === 'function') window.Module.pauseMainLoop(); } catch { /* not started */ }
    for (const socket of engine.sockets) { try { socket.close(); } catch { /* already closed */ } }
    for (const audio of engine.audio) { try { Promise.resolve(audio.suspend()).catch(() => {}); } catch { /* closed */ } }
    // The WebGL context is left alone: giving it up (WEBGL_lose_context) blocked
    // the page for ~10 s on the test host, as freeing it at unload does.
  }

  // After the Game Over line: back to the lobby in this page, at once: stop the engine, hide the game and
  // check in as a reloaded page would (fresh: not Ready, out of the match). The
  // engine can't start twice in one page, so the page reloads when this
  // player's next match starts (resumeInFreshPage).
  function leaveToLobby(reconnectMatch = null) {
    if (me.game.spent) return;
    console.info('[launcher] back to the lobby');
    clearTimeout(me.game.loadedTimer);
    els.reconnect.hidden = true;
    try { if (document.pointerLockElement) document.exitPointerLock(); } catch { /* not locked */ }
    setFill(false);
    document.body.classList.remove('in-game');
    els.game.hidden = true;
    // A renewal whose response was lost can recover its member using the
    // old run and release, even though the engine on this page has stopped.
    const { run, release } = me.game;
    me.game = { started: true, spent: true, state: 'gathering', connected: false,
      run: reconnectMatch ? run : '', release: reconnectMatch ? release : undefined,
      dashes: 0, disconnected: false, stats: [], over: null };
    stopEngine();
    me.fresh = true;
    // Show the lobby from the last answer while the pending check-in or Drop in refreshes it.
    if (view && view.lobby.you) Object.assign(view.lobby.you, { go: false, ended: false, ready: false, phase: 'gathering' });
    render();
    // Focus to the lobby's title (the action buttons are rebuilt on every answer, so they can't hold it).
    els.title.tabIndex = -1;
    try { els.title.focus({ preventScroll: true }); } catch { /* not focusable */ }
    if (reconnectMatch) {
      reconnecting = true;
      send('dropin', { match: reconnectMatch });
    } else send('checkin');
  }

  function resumeInFreshPage() {
    if (leavingOnPurpose) return;
    leavingOnPurpose = true;
    clearTimeout(pollTimer);
    console.info('[launcher] fresh page for the next match');
    storage.set('sessionStorage', RESUME_KEY, me.token || '');
    els.title.textContent = 'Joining the match…';
    location.reload();
  }

  function gameOver(kind, round) {
    if (me.game.over) return;
    me.game.over = { kind, round, stats: me.game.stats.slice(0, 16), expected: me.game.statsCount };
    pendingGameOver = { result: me.game.over, run: me.game.run, release: me.game.release, match: me.game.match, state: me.game.state };
    els.gameStatus.textContent = `${kind === 'escaped' ? 'Escaped' : 'Game over'} at round ${round}. Back to the lobby in a moment…`;
    els.gameStatus.dataset.kind = '';
    send('checkin');
    els.reconnect.hidden = true;
    setTimeout(leaveToLobby, GAME_OVER_SHOWN);
  }

  function engineLine(text) {
    if (typeof text !== 'string' || me.game.disconnected || me.game.spent) return;
    const line = text.trim();
    if (line.startsWith('[STATS')) {
      const stats = STATS_LINE.exec(line);
      if (stats) {
        const [rounds, kills, downs, revives, points] = stats.slice(1, 6).map(Number);
        me.game.stats.push({ name: stats[6], rounds, kills, downs, revives, points });
        return;
      }
      const statsCount = STATS_COUNT_LINE.exec(line);
      if (statsCount) { me.game.statsCount = Number(statsCount[1]); return; }
      if (line.startsWith('[STATS] ')) return;   // a row we can't read (e.g. a long name) is left off; the others stay
    }
    if (line.startsWith('[INFO]: ')) {
      const over = GAME_OVER_LINE.exec(line);
      if (over) { gameOver(over[1] === 'Escaped' ? 'escaped' : 'over', Number(over[2])); return; }
    }
    if (line && !me.game.over) {
      if (me.game.stats.length) me.game.stats = [];
      me.game.statsCount = undefined;
    }
    if (me.game.over) return;
    if (text.includes('Connected to ws') && /Connected to wss?:/.test(text)) {   // wss:// behind HTTPS, ws:// on a plain-HTTP site
      els.gameStatus.textContent = 'Connected. Loading the map…';
      els.gameStatus.dataset.kind = '';
      if (!me.game.connected) setGameState(me.game.state === 'playing' ? 'playing' : 'connecting', { connected: true });
      return;
    }
    if (/Host_EndGame|oh noes/i.test(text) ||
        (/disconnect|connection lost|timed out|server is full|banned/i.test(text) && !/websocket closure/i.test(text))) {
      disconnected(text);
      return;
    }
    if (me.game.state === 'playing') return;
    // Fallback spawn signal. The first player into an empty server only gets
    // the restart line when a restart was left pending by the last match (NZP
    // queues it when the last player leaves, and it runs once the world
    // simulates again); otherwise nothing at all is printed for them. The
    // CSQC writes ach.dat 0.3-1 s before every spawn, and a pending restart
    // fires at that spawn, so 3 s after ach.dat with no restart the player is in.
    if (me.game.connected && !me.game.loadedTimer && /COM_WriteFile: ach\.dat/.test(text)) {
      me.game.loadedTimer = setTimeout(() => {
        if (!me.game.disconnected && me.game.state !== 'playing') markPlaying();
      }, 3000);
    }
    // Spawn signals: our QuakeC PutClientInServer marker, own join line, the
    // empty-server restart, or the second banner after "Connected".
    let spawned = line === `[INFO]: ${me.name} spawned.`
      || text.includes(`${me.name} has joined the game`)
      || /\[INFO\]: Issuing server restart/.test(text);
    if (me.game.connected && /-{10,}/.test(text)) {
      me.game.dashes += 1;
      if (me.game.dashes >= 2) spawned = true;
    }
    if (spawned) markPlaying();
  }

  function markPlaying() {
    clearTimeout(me.game.loadedTimer);
    me.game.loadedTimer = null;
    els.gameStatus.textContent = PLAYING_TEXT;
    if (engine.connection) resetWorldClock(engine.connection, performance.now());
    els.gameStatus.dataset.kind = '';
    setGameState('playing');
  }

  function watchEngineOutput() {
    // The engine writes its console straight to console.log (not
    // Module.print), so observe that to follow the connection.
    const original = console.log.bind(console);
    console.log = (...args) => {
      const text = args[0];
      const sample = typeof text === 'string' && WORLD_LINE.exec(text.trim());
      if (sample) {
        const worldMs = Math.round(Number(sample[2]) * 1000);
        if (Number.isFinite(worldMs)) worldProgress(worldMs, Boolean(sample[1]));
        return;
      }
      original(...args);
      try { engineLine(text); } catch { /* never break logging */ }
    };
  }

  function gameError(text, loginRequired = false) {
    els.gameStatus.textContent = text;
    els.gameStatus.dataset.kind = 'error';
    if (loginRequired) {
      const link = el('a', '', 'Sign in, then reload the launcher.');
      link.href = '/auth/login';
      els.gameStatus.replaceChildren(document.createTextNode(`${text} `), link);
    }
    if (!me.game.disconnected) {
      me.game.disconnected = true;
      setGameState('gathering', { connected: false });
    }
    els.back.focus();
  }

  // Ask dual-GPU browsers for the high-performance GPU when FTE creates its
  // WebGL context (Browser.createContext passes {}), falling back seamlessly if
  // the browser rejects the hint.
  const highPerfCanvases = new WeakSet();
  function preferHighPerformanceWebGL(canvas) {
    if (!canvas || typeof canvas.getContext !== 'function' || highPerfCanvases.has(canvas)) return;
    const nativeGetContext = canvas.getContext.bind(canvas);
    canvas.getContext = function getContext(type, attrs) {
      if (type === 'webgl2' || type === 'webgl' || type === 'experimental-webgl') {
        const requested = attrs && typeof attrs === 'object' ? attrs : {};
        if (!('powerPreference' in requested)) {
          try {
            const ctx = nativeGetContext(type, { ...requested, powerPreference: 'high-performance' });
            if (ctx) return ctx;
          } catch { /* fall back to engine defaults */ }
        }
      }
      return nativeGetContext(type, attrs);
    };
    highPerfCanvases.add(canvas);
  }

  async function startGame(run, release, match) {
    if (me.game.started) return;
    me.game.started = true;
    me.game.state = 'connecting';
    me.game.disconnected = false;   // a resumed page whose download failed (and was retried) had set it
    me.game.run = run || '';
    me.game.release = release;
    me.game.match = match;
    clearInterval(countdownTimer);
    countdownTimer = null;
    preferHighPerformanceWebGL(els.canvas);
    const releaseId = me.files.releaseId;
    const root = releaseRoot(releaseId);
    document.body.classList.add('in-game');
    els.game.hidden = false;
    els.gameStatus.textContent = 'Starting game engine…';
    els.gameStatus.dataset.kind = '';
    send('checkin');
    try {
      if (!view || view.status.release_id !== releaseId) throw new Error('The game was updated while you waited. Go back to the launcher to download it.');
      installReleaseCache(releaseId);
      // The gateway admits only clients whose loaded release matches the
      // server's. A short tag, because the engine truncates addresses at 63 characters.
      // ws:// when the page itself is plain HTTP (no proxy); the gateway checks the Origin either way.
      const scheme = location.protocol === 'https:' ? 'wss' : 'ws';
      const wsUrl = `${scheme}://${location.host}/socket?r=${await releaseTag(releaseId, view.status)}`;
      const activeMap = (view.status && view.status.map) || (view.map && view.map.name) || '';
      let mapAsset = null;
      const mapEntry = mapEntryFor(activeMap);
      if (mapEntry) {
        if (!me.files.mapData.has(mapEntry.path)) els.gameStatus.textContent = 'Downloading map files…';
        mapAsset = await ensureMapFile(activeMap);
      }
      const files = { ...me.files.data };
      if (mapAsset) files[mapAsset.path] = mapAsset.buffer;
      const wasmModule = me.files.wasmModule || (me.files.wasmPromise ? await me.files.wasmPromise : null);
      me.files.data = null;   // the engine owns them now
      me.files.mapData.clear();
      me.files.wasmModule = null;
      me.files.wasmPromise = null;
      const Module = {
        canvas: els.canvas,
        files,
        // Setting arguments prevents the upstream engine from reading URL
        // search/hash values for commands or a manifest.
        // Disable redundant WS downloads (release files are already in Module.files),
        // use requestAnimationFrame pacing (vid_vsync 1), and tune client net cvars.
        arguments: [
          '+set', 'cl_downloads', '0',
          '+set', 'vid_vsync', '1',
          '+set', 'rate', '60000',
          '+set', 'cl_netfps', '60',
          '+set', 'nzp_world_progress', '1',
          '+name', me.name,
          '+connect', wsUrl
        ],
        locateFile(path) { return root + path; },
        print(text) { if (typeof text === 'string') console.log(text); },
        printErr(text) { if (typeof text === 'string') console.warn(text); },
        setStatus(text) {
          if (typeof text === 'string' && text.trim() && !me.game.disconnected) els.gameStatus.textContent = text.slice(0, 220);
        },
        onRuntimeInitialized() {
          els.gameStatus.textContent = 'Game loaded. Connecting to the co-op server…';
          els.canvas.focus();
        },
        onAbort(reason) { gameError(`The game engine stopped: ${firstText(reason) || 'initialization failed'}`); },
        monitorRunDependencies(left) {
          if (left > 0) els.gameStatus.textContent = `Preparing game engine (${left} downloads remaining)…`;
        }
      };
      if (wasmModule) {
        Module.instantiateWasm = (imports, receiveInstance) => {
          WebAssembly.instantiate(wasmModule, imports).then(
            (result) => receiveInstance(result && result.instance ? result.instance : result, wasmModule),
            (reason) => gameError(`The game engine stopped: ${firstText(reason?.message || reason) || 'WASM instantiation failed'}`)
          );
          return {};
        };
      }
      window.Module = Module;
      watchEngineOutput();
      trackEngine(wsUrl);
      const script = document.createElement('script');
      script.src = `${root}ftewebgl.js`;
      script.async = true;
      script.onerror = () => gameError(`Could not load the game engine for release ${releaseId}. Go back to the launcher and retry.`);
      document.head.append(script);
    } catch (error) {
      gameError(error.message || 'The game could not be started.', Boolean(error.loginRequired));
    }
  }

  // ----- rendering -------------------------------------------------------------
  function apply() {
    // A poll sent before Reconnect can still grant the old engine release.
    if (!view || reconnecting) return;
    const you = view.lobby.you;
    if (view.status.release_id && me.token && me.files.state === 'idle') download(view.status.release_id);
    prefetchMapsForView();
    // A new release while this page's engine is spent: reload now, as a fresh arrival, to download it while gathering.
    if (me.game.spent && view.status.release_id && view.status.release_id !== me.files.releaseId) {
      leavingOnPurpose = true;
      location.reload();
      return;
    }
    // Reload a spent page (after Game Over) before it stalls the Join Line:
    // - once a confirmed Countdown has been shown for >= 1 s and this player is Ready,
    //   all spent Ready players reload in parallel during the remaining Countdown;
    // - or immediately if already in the Join Line or released (you.go), e.g. Start now skip / Drop in.
    const countdown = view.lobby.countdown;
    const countdownTotal = Number(view.lobby.countdown_total) || 3;
    const selectionReady = !view.lobby.selection || view.lobby.selection.state === 'ready';
    const preReloadCountdown = Boolean(
      you && you.ready && selectionReady
      && countdown !== null && countdown !== undefined
      && countdown <= Math.max(0, countdownTotal - 1.0)
    );
    if (you && me.game.spent && !pendingGameOver && (you.go || you.phase === 'line' || preReloadCountdown)) {
      resumeInFreshPage();
      return;
    }
    // Reloaded for a match that has since gone (countdown cancelled, sent back): just gathering.
    if (me.game.state === 'resuming' && !(you && you.go)) me.game.state = 'gathering';
    // Reloaded for a match but the game files failed: leave it (the lobby ignores "resuming", so say so).
    if (me.game.state === 'resuming' && me.files.state === 'failed') { me.game.state = 'gathering'; me.game.disconnected = true; send('checkin'); }
    if (you && you.phase === 'line' && !me.game.started && !me.game.spent && me.files.state === 'done' && me.files.releaseId) {
      prewarmWasm(me.files.releaseId);
    }
    if (you && you.go && !me.game.started && me.files.state === 'done') startGame(you.run, you.release, you.match);
    // Game Over ended the match while this browser hadn't seen it (still loading).
    // An engine that is up is stopped in place; one still starting can't be, so that page reloads (a fresh arrival).
    if (you && you.ended && me.game.started && !me.game.over && !me.game.spent) {
      if (me.game.disconnected) { leaveToLobby(); return; }
      if (me.game.connected || me.game.state === 'playing') {
        // Its own Game Over line hasn't come yet: still show the result for the usual time.
        if (!me.game.leaving) {
          me.game.leaving = true;
          els.gameStatus.textContent = 'Game over. Back to the lobby in a moment…';
          els.gameStatus.dataset.kind = '';
          els.reconnect.hidden = true;
          setTimeout(leaveToLobby, GAME_OVER_SHOWN);
        }
        if (els.game.hidden !== false) render();
        return;
      }
      leavingOnPurpose = true;
      location.reload();
      return;
    }
    // Skip rebuilding the hidden lobby DOM (.hero / .server-state are display:none)
    // while the WebGL engine is active on the main thread; leaveToLobby() re-renders.
    if (els.game.hidden !== false) render();
  }

  function statusText(m) {
    if (m.phase === 'playing') return ['Playing', 'st-playing'];
    if (m.phase === 'connecting') return ['Joining…', 'st-joining pulse'];
    if (m.phase === 'line') return [m.pos ? `Joining… #${m.pos}` : 'Joining…', 'st-joining pulse'];
    if (m.files === 'failed') return ['Download failed', 'st-bad'];
    if (m.ready) return ['✓ Ready', 'st-ready'];
    return ['Not ready', 'st-wait'];
  }

  function rosterRow(m) {
    const li = el('li');
    const who = el('span', m.you ? 'who me' : 'who', m.name);
    if (m.host) who.append(el('span', 'tag', 'HOST'));
    if (m.you) who.append(el('span', 'you', '(you)'));
    const [text, cls] = statusText(m);
    li.append(who, el('span', `st ${cls}`, text));
    if (m.phase === 'gathering' && m.files === 'downloading' && m.progress < 100) {
      const bar = el('div', 'bar');
      const fill = el('i');
      fill.style.width = `${m.progress}%`;
      bar.append(fill);
      li.append(bar);
    }
    return li;
  }

  function renderRoster(lobby) {
    const nodes = [];
    const members = lobby.members;
    if (!members.length && !lobby.outside.length) {
      nodes.push(el('p', 'roster-empty', 'Nobody is here yet.'));
    } else if (lobby.match_running) {
      const inMatch = members.filter((m) => m.phase !== 'gathering');
      const gathering = members.filter((m) => m.phase === 'gathering');
      nodes.push(el('p', 'roster-group', `IN THE MATCH · ${inMatch.length + lobby.outside.length}`));
      const list = el('ul', 'roster-list');
      inMatch.forEach((m) => list.append(rosterRow(m)));
      lobby.outside.forEach((name) => {
        const li = el('li');
        const who = el('span', 'who', name);
        who.append(el('span', 'you', '(not in lobby)'));
        li.append(who, el('span', 'st st-playing', 'Playing'));
        list.append(li);
      });
      nodes.push(list);
      if (gathering.length) {
        nodes.push(el('p', 'roster-group', `GATHERING · ${gathering.length}`));
        const g = el('ul', 'roster-list');
        gathering.forEach((m) => g.append(rosterRow(m)));
        nodes.push(g);
      }
    } else {
      const list = el('ul', 'roster-list');
      members.forEach((m) => list.append(rosterRow(m)));
      nodes.push(list);
    }
    els.roster.replaceChildren(...nodes);
  }

  // ----- the last-match card ----------------------------------------------------
  function matchLength(seconds) {
    if (typeof seconds !== 'number') return '';
    const m = Math.floor(seconds / 60);
    return `${m}:${String(seconds % 60).padStart(2, '0')}`;
  }

  function renderCard(card, you) {
    if (!card) { els.matchCard.hidden = true; return; }
    const hiddenKey = card.id || `${card.kind}:${card.round}:${card.length}`;
    const hidden = storage.get('sessionStorage', CARD_KEY) === hiddenKey;
    const head = el('div', 'match-card-head');
    const titles = el('div');
    titles.append(el('p', 'section-label', `${card.kind === 'escaped' ? 'ESCAPED' : 'GAME OVER'} AT ROUND ${card.round}`));
    const sub = [card.map, matchLength(card.length)].filter(Boolean).join(' · ');
    if (sub && !hidden) titles.append(el('p', 'match-card-sub', sub));
    const toggle = el('button', 'text-button', hidden ? 'Show' : 'Hide');
    toggle.type = 'button';
    toggle.setAttribute('aria-expanded', String(!hidden));
    toggle.id = 'match-card-toggle';
    toggle.addEventListener('click', () => {
      if (hidden) storage.remove('sessionStorage', CARD_KEY); else storage.set('sessionStorage', CARD_KEY, hiddenKey);
      render();
      const again = $('match-card-toggle');
      if (again) again.focus();
    });
    head.append(titles, toggle);
    const nodes = [head];
    if (!hidden && card.players.length) {
      const table = el('table', 'match-table');
      const tr = el('tr');
      ['Player', 'Rounds', 'Kills', 'Downs', 'Revives', 'Points'].forEach((h) => tr.append(el('th', '', h)));
      const thead = el('thead');
      thead.append(tr);
      const tbody = el('tbody');
      const mine = you ? you.name.toLowerCase() : '';
      card.players.forEach((p) => {
        const row = el('tr', p.name.toLowerCase() === mine ? 'me' : '');
        row.append(el('td', 'who', p.name));
        ['rounds', 'kills', 'downs', 'revives', 'points'].forEach((k) => row.append(el('td', '', String(p[k]))));
        tbody.append(row);
      });
      table.append(thead, tbody);
      nodes.push(table);
    }
    const refocus = document.activeElement && document.activeElement.id === 'match-card-toggle';
    els.matchCard.replaceChildren(...nodes);
    if (refocus) toggle.focus();
    els.matchCard.dataset.hidden = String(hidden);
    els.matchCard.hidden = false;
  }

  function renderFiles() {
    const you = view && view.lobby.you;
    const f = me.files;
    const showLine = you && you.phase === 'gathering' && !you.autojoin && f.state === 'downloading';
    els.myFiles.hidden = !showLine;
    if (showLine) els.myFiles.textContent = `Your game files: ${Math.floor(f.pct)}%. You can press Ready now.`;
    if (you && you.autojoin && f.state === 'downloading') {
      els.panelText.textContent = `Game files ${Math.floor(f.pct)}%`;
      els.panelBarFill.style.width = `${f.pct}%`;
    }
  }

  function button(label, op, { cls = '', disabled = false, onClick = null } = {}) {
    const b = el('button', `btn ${cls}`.trim(), label);
    b.type = 'button';
    b.disabled = disabled;
    b.addEventListener('click', onClick || (() => { b.disabled = true; clearMessage(); send(op); }));
    return b;
  }

  function panel(title, text, barPct = null) {
    els.panel.hidden = false;
    els.panelTitle.textContent = title;
    els.panelText.textContent = text;
    els.panelBar.hidden = barPct === null;
    if (barPct !== null) els.panelBarFill.style.width = `${barPct}%`;
  }

  function setBanner(state, text) {
    els.banner.hidden = !text;
    if (text) { els.banner.dataset.state = state; els.bannerText.textContent = text; }
  }

  function serverBannerText(status) {
    switch (status.state) {
      case 'ready': return '';
      case 'starting': return 'The game server is starting. You can still get ready; the countdown begins by itself once it’s up.';
      case 'stopping': return 'The game server is shutting down.';
      case 'stopped': return 'The game server is offline right now. You can still get ready.';
      default: {
        const reason = firstText(status.error, status.message, status.reason);
        return reason ? `The game server could not start: ${reason}` : 'The game server could not start. The owner may need to review the server logs.';
      }
    }
  }

  function renderMap(map, running) {
    const show = map && map.image;
    els.mapArt.hidden = !show;
    els.nightArt.hidden = Boolean(show);
    if (!show) return;
    const src = `/api/lobby/map/${encodeURIComponent(map.name)}.png`;
    if (els.mapImage.getAttribute('src') !== src) els.mapImage.src = src;
    els.mapLabel.textContent = running ? 'NOW PLAYING' : 'NEXT MATCH';
    els.mapTitle.textContent = map.title;
    els.mapAuthor.textContent = map.author ? `by ${map.author}` : '';
  }

  // The next map: what everyone sees while it is prepared, and the Host's picker.
  const SELECTION_FAILED = ['failed', 'start_limit'];
  function selectionText(selection) {
    if (!selection) return '';
    if (selection.state === 'waiting') return `Waiting for ${selection.title}`;
    if (selection.state === 'preparing') return `Preparing ${selection.title}`;
    if (selection.state === 'failed') return `Couldn’t prepare ${selection.title}`;
    if (selection.state === 'start_limit') return 'Server start limit reached. Try again in a few minutes.';
    return '';
  }
  // A Host choice made during a live Match waits for the next one.
  function stagedText(selection) {
    return selection && selection.state === 'staged' ? `Next match: ${selection.title}` : '';
  }

  // The map ballot: two candidate buttons, built once per ballot and updated in place so
  // keyboard focus survives polling. aria-pressed and "Your vote" mark this player's vote.
  function renderBallot(lobby, you) {
    const ballot = lobby.ballot;
    const show = Boolean(ballot && Array.isArray(ballot.candidates) && ballot.candidates.length);
    els.ballot.hidden = !show;
    if (!show) { ballotShown = ''; els.ballotOptions.replaceChildren(); return; }
    if (ballotShown !== ballot.id) {
      ballotShown = ballot.id;
      const id = ballot.id;
      els.ballotOptions.replaceChildren(...ballot.candidates.map((candidate) => {
        const option = el('button', 'ballot-option');
        option.type = 'button';
        option.dataset.map = candidate.map;
        if (candidate.image) {
          const picture = el('img');
          picture.alt = '';
          picture.addEventListener('error', () => picture.remove());
          picture.src = `/api/lobby/map/${encodeURIComponent(candidate.map)}.png`;
          option.append(picture);
        }
        option.append(el('span', 'ballot-name', candidate.title), el('span', 'ballot-votes'));
        option.addEventListener('click', () => { clearMessage(); send('vote', { ballot: id, map: candidate.map }); });
        return option;
      }));
    }
    const canVote = Boolean(you && you.phase === 'gathering');
    for (const option of els.ballotOptions.children) {
      const candidate = ballot.candidates.find((c) => c.map === option.dataset.map) || { votes: 0 };
      const mine = Boolean(you && you.vote === option.dataset.map);
      const count = `${candidate.votes} ${candidate.votes === 1 ? 'vote' : 'votes'}`;
      option.setAttribute('aria-pressed', String(mine));
      option.disabled = !canVote;
      option.querySelector('.ballot-votes').textContent = mine ? `✓ Your vote · ${count}` : count;
    }
    els.ballotLeft.textContent = `${Math.max(0, Math.ceil(Number(ballot.left) || 0))} s`;
  }

  function renderMapChoice(lobby, you) {
    const maps = Array.isArray(lobby.maps) ? lobby.maps : [];
    // Also during a live Match: the choice is staged for the next one.
    const show = Boolean(you && you.host && you.phase === 'gathering' && maps.length);
    els.mapChoice.hidden = !show;
    // Retry the failed (or refused) map: updated in place, so keyboard focus survives polling.
    const retry = show && !lobby.match_running && Boolean(lobby.selection) && SELECTION_FAILED.includes(lobby.selection.state);
    if (!retry && !els.mapRetry.hidden && document.activeElement === els.mapRetry) els.mapSelect.focus();
    els.mapRetry.hidden = !retry;
    if (retry) els.mapRetry.setAttribute('aria-label', `Retry ${lobby.selection.title}`);
    retrySent = false;
    if (!show) { mapPicked = false; return; }
    // Updated in place, never rebuilt on a check-in: focus and the Host's pick survive polling.
    const key = maps.map((m) => `${m.name}\n${m.title}`).join('\n');
    if (els.mapSelect.dataset.catalogue !== key) {
      const keep = els.mapSelect.value;
      els.mapSelect.replaceChildren(...maps.map((m) => {
        const option = el('option', '', m.title);
        option.value = m.name;
        return option;
      }));
      els.mapSelect.dataset.catalogue = key;
      if (mapPicked && maps.some((m) => m.name === keep)) els.mapSelect.value = keep;
    }
    if (!mapPicked) {
      const current = (lobby.selection && lobby.selection.map) || (view.map && view.map.name);
      if (current && maps.some((m) => m.name === current)) els.mapSelect.value = current;
    }
  }

  function tickCountdown() {
    const left = Math.max(0, (countdownEnd - performance.now()) / 1000);
    const total = (view && view.lobby.countdown_total) || 3;
    els.countbarFill.style.width = `${Math.min(100, left / total * 100)}%`;
    if (view && view.lobby.countdown !== null) els.title.textContent = `Starting in ${Math.max(1, Math.ceil(left))}`;
  }

  // The lobby's buttons are rebuilt on every update. Whoever is on one stays on its
  // replacement (Ready and its "on" state are the same control); a different action never takes focus.
  function render() {
    const was = document.activeElement;
    const held = was && (els.actions.contains(was) || els.dispatchStart.contains(was))
      ? { ready: was.classList.contains('ready-action'), text: was.textContent } : null;
    renderView();
    if (!held) return;
    const same = [...els.actions.children, ...els.dispatchStart.children]
      .find((b) => (held.ready ? b.classList.contains('ready-action') : b.textContent === held.text));
    if (same) same.focus({ preventScroll: true });
  }

  function renderView() {
    if (!view) return;
    const { lobby, status } = view;
    const you = lobby.you || null;
    const [stateLabel, stateKind] = serverWords[status.state] || serverWords.failed;
    els.stateLabel.textContent = stateLabel;
    els.state.dataset.state = stateKind;
    els.label.textContent = `LOBBY · ${lobby.members.length} HERE`;
    els.release.textContent = status.release_id ? `Client release ${status.release_id}` : '';
    const inLine = you && you.phase === 'line';
    renderMap(view.map, lobby.match_running || inLine || (you && you.autojoin));

    // Before joining: the name form, with the roster already visible below it.
    els.form.hidden = Boolean(you);
    els.join.disabled = me.joining;
    els.panel.hidden = true;
    els.actions.replaceChildren();
    els.dispatchStart.replaceChildren();

    // The server banner (state, waiting for the server, countdown called off).
    let bannerText = lobby.notice || serverBannerText(status);
    if (lobby.waiting_for_server) bannerText = 'Everyone’s ready, waiting for the server. The countdown begins by itself once it’s up.';
    const preparing = selectionText(lobby.selection);
    if (preparing && !lobby.notice) bannerText = preparing;
    const failed = Boolean(lobby.selection) && SELECTION_FAILED.includes(lobby.selection.state);
    setBanner(preparing && !lobby.notice ? (failed ? 'failed' : 'starting') : status.state === 'stopped' ? 'stopped' : status.state, bannerText);
    renderMapChoice(lobby, you);
    renderBallot(lobby, you);

    renderRoster(lobby);
    els.dispatchCapacity.textContent = lobby.match_running
      ? `${lobby.playing} / ${lobby.max_players} playing`
      : `${lobby.members.length} here`;
    const openSlots = !lobby.match_running && lobby.members.length ? Math.max(0, lobby.max_players - lobby.members.length) : 0;
    els.dispatchOpenSlots.replaceChildren(...Array.from({ length: openSlots }, () => el('li', '', 'Open slot')));
    els.dispatchReady.textContent = `${lobby.members.filter((member) => member.ready).length} / ${lobby.members.length} ready`;
    renderCard(lobby.last_match, you);

    // The countdown bar.
    clearInterval(countdownTimer);
    if (lobby.countdown !== null && lobby.countdown !== undefined) {
      countdownEnd = performance.now() + lobby.countdown * 1000;
      els.countbar.hidden = false;
      tickCountdown();
      countdownTimer = setInterval(tickCountdown, 200);
    } else {
      els.countbar.hidden = true;
    }

    if (!you) {
      els.title.textContent = 'Join the lobby';
      renderFiles();
      return;
    }

    const f = me.files;
    const actions = [];
    let title = 'Gathering';
    if (f.state === 'failed' && you.phase === 'gathering') {
      title = 'Download failed';
      message(`Download failed: ${f.error}`, 'error', Boolean(f.loginRequired));
      actions.push(button('Retry download ↻', null, { onClick: () => { clearMessage(); me.files.state = 'idle'; download(status.release_id); } }));
    } else if (inLine) {
      const ahead = you.ahead;
      if (you.index === 0) {
        title = (you.via !== 'release' && ahead) ? `Joining after ${ahead}…` : 'You’re next';
        let text = ahead ? `${ahead} is connecting. You go in after them.` : 'Connecting you in a moment.';
        if (you.ahead_first) text = you.first_wait >= 5 ? `Still waiting for ${ahead} to load… (${you.first_wait} s)` : `${ahead} is loading the map.`;
        if (you.via !== 'release' && ahead) text = `A match is starting. You’ll connect once ${ahead} is in.`;
        panel(title, text);
      } else {
        title = `You’re ${ordinal(you.pos)} in line`;
        panel(title, ahead ? `${ahead} goes in before you.` : 'You’ll connect when it’s your turn.');
      }
      actions.push(button('Don’t join', 'dontjoin', { cls: 'ghost' }));
    } else if (you.autojoin) {
      title = 'Match started';
      panel('You’ll join when your download finishes', `Game files ${Math.floor(f.pct)}%`, f.pct);
      actions.push(button('✓ Ready (cancel join)', 'unready', { cls: 'on' }));
    } else if (you.go) {
      title = 'Joining the match…';
    } else if (lobby.match_running) {
      title = 'Match in progress';
      const playing = lobby.playing;
      const mapTitle = (view.map && view.map.title) || status.map_title || 'The match';
      const next = stagedText(lobby.selection);
      panel(lobby.full ? 'Match full' : 'Match in progress', `${mapTitle} · ${playing}/${lobby.max_players} playing${next ? ` · ${next}` : ''}`);
      if (lobby.full) actions.push(button('Match full', 'dropin', { disabled: true }));
      else actions.push(button(f.state === 'done' ? 'Drop in →' : 'Drop in (downloading…)', 'dropin', { disabled: f.state !== 'done' }));
    } else {
      if (lobby.countdown !== null && lobby.countdown !== undefined) title = `Starting in ${Math.max(1, Math.ceil(lobby.countdown))}`;
      else if (lobby.selection && lobby.selection.state === 'start_limit') title = 'Server start limit reached';
      else if (preparing) title = preparing;
      else if (lobby.ballot) title = 'Voting for the next map';
      else if (stagedText(lobby.selection)) title = stagedText(lobby.selection);
      else if (lobby.waiting_for_server) title = 'Waiting for the server';
      actions.push(you.ready
        ? button('✓ Ready', 'unready', { cls: 'on ready-action' })
        : button('Ready', 'ready', { cls: 'ready-action' }));
      if (you.host) {
        els.dispatchStart.append(button('Start now', 'start', { cls: 'ghost', disabled: status.state !== 'ready' && !lobby.selection }));
      }
    }
    els.title.textContent = title;
    els.actions.replaceChildren(...actions);
    if (f.state !== 'failed' && els.message.dataset.kind === 'error' && /^Download failed/.test(els.message.textContent)) clearMessage();
    renderFiles();
  }

  // ----- wiring ------------------------------------------------------------------
  els.form.addEventListener('submit', (event) => {
    event.preventDefault();
    const name = validateName(els.name.value);
    if (!name) {
      showNameError('Use 2–20 letters, numbers, spaces, _ or -.');
      els.name.focus();
      return;
    }
    showNameError('');
    clearMessage();
    storage.set('localStorage', NAME_KEY, name);
    me.name = name;
    me.fresh = true;
    me.joining = true;
    els.join.disabled = true;
    send('join');
  });
  els.name.addEventListener('input', () => { if (els.nameError.textContent) showNameError(''); });
  els.mapSelect.addEventListener('change', () => { mapPicked = true; });
  els.mapChoice.addEventListener('submit', (event) => {
    event.preventDefault();
    if (!els.mapSelect.value) return;
    clearMessage();
    mapPicked = false;
    send('choose', { map: els.mapSelect.value });
  });
  els.mapRetry.addEventListener('click', () => {
    // Sent once until the next answer; not disabled, so keyboard focus stays on it.
    if (retrySent) return;
    retrySent = true;
    clearMessage();
    send('retry');
  });
  els.back.addEventListener('click', () => {
    leavingOnPurpose = true;
    saveConnectionTrace();
    location.reload();
  });
  showTraceControls();
  for (const button of [els.copyLobbyTrace, els.copyGameTrace]) {
    button.addEventListener('click', () => copyConnectionTrace(button));
  }
  els.reconnect.hidden = true;
  els.reconnect.addEventListener('click', () => {
    if (els.reconnect.hidden || me.game.over || me.game.leaving) return;
    leaveToLobby(me.game.match);
  });
  document.addEventListener('visibilitychange', () => {
    const connection = engine.connection;
    if (connection && !document.hidden) {
      connection.watchSince = performance.now();
    }
  });

  // ----- game window: fill the browser window, or real full screen -----------
  // The engine sizes its canvas only from window "resize" events, so announce
  // every layout change as one.
  const fullscreenElement = () => document.fullscreenElement || document.webkitFullscreenElement || null;
  function relayoutGame() { requestAnimationFrame(() => window.dispatchEvent(new Event('resize'))); }

  function setFill(on) {
    if (!on && fullscreenElement()) exitFullscreen();
    if (els.game.classList.contains('fill') === on) return;
    els.game.classList.toggle('fill', on);
    document.body.classList.toggle('game-fill', on);
    els.fill.textContent = on ? 'Shrink' : 'Fill window';
    relayoutGame();
  }

  function exitFullscreen() {
    const exit = document.exitFullscreen || document.webkitExitFullscreen;
    try { Promise.resolve(exit && exit.call(document)).catch(() => {}).finally(() => els.canvas.focus()); } catch { /* already out */ }
  }

  function toggleFullscreen() {
    if (fullscreenElement()) { exitFullscreen(); return; }
    setFill(true);
    const request = els.game.requestFullscreen || els.game.webkitRequestFullscreen;
    try {
      Promise.resolve(request.call(els.game, { navigationUI: 'hide' }))
        .catch(() => {}).finally(() => els.canvas.focus());
    } catch { els.canvas.focus(); }
  }

  function fullscreenChanged() {
    const on = Boolean(fullscreenElement());
    els.fullscreen.textContent = on ? 'Exit full screen' : 'Full screen';
    if (on) setFill(true);
    relayoutGame();
  }

  els.fullscreen.hidden = !(document.fullscreenEnabled || document.webkitFullscreenEnabled);
  els.fullscreen.addEventListener('click', toggleFullscreen);
  // The engine cancels mousedown, so focus would stay on a clicked button.
  els.fill.addEventListener('click', () => { setFill(!els.game.classList.contains('fill')); els.canvas.focus(); });
  els.canvas.addEventListener('pointerdown', () => { setFill(true); els.canvas.focus(); });
  document.addEventListener('fullscreenchange', fullscreenChanged);
  document.addEventListener('webkitfullscreenchange', fullscreenChanged);
  // Hide the controls while the mouse is captured; Escape brings them back.
  document.addEventListener('pointerlockchange', () => {
    els.game.classList.toggle('locked', document.pointerLockElement === els.canvas);
  });

  // A reload ("Back to launcher") keeps this tab's place in the lobby; the
  // first check-in says so (fresh), which clears Ready.
  try {
    const saved = JSON.parse(storage.get('sessionStorage', SESSION_KEY) || 'null');
    if (saved && typeof saved.token === 'string' && validateName(saved.name || '')) {
      me.token = saved.token;
      me.name = saved.name;
      if (storage.get('sessionStorage', RESUME_KEY) === saved.token) {
        // Reloaded to start the next match after a Game Over: not a fresh
        // arrival. The lobby gives the replacement page time to start.
        me.fresh = false;
        me.game.state = 'resuming';
      }
    }
  } catch { /* ignore */ }
  storage.remove('sessionStorage', RESUME_KEY);
  els.name.value = me.name || storage.get('localStorage', NAME_KEY) || '';
  send('checkin');
})();
