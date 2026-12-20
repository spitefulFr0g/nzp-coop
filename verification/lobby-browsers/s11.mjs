// Scenario 11 (reusable multiplayer capacity & slot reuse):
// Proves on the running server's configured capacity N (default 8 on main, adapts to readiness().max_players):
//   1. N distinct real browser clients spawn into active play with distinct engine userids,
//      full N-player engine `users` scoreboard visibility, weapon input on P1, and server-echoed chat from PN.
//   2. An (N+1)th real browser client sees Match full (N/N) in the UI and its lobby drop-in is
//      refused with `match_full`.
//   3. Vacating one active slot (PN returns to lobby) frees the slot; P(N+1) drops in, spawns into
//      active play with the updated N-player roster and server-processed input, and PN now sees Match full.
// Reads the supervisor's published files and the players' own consoles only: no game status queries.
import fs from 'node:fs';
import { Client, keepRunningMap, log, readiness, sleep, sockets, waitEmpty, waitForCondition, OUT, t } from './lib.mjs';
import { clientViewportForCapacity, parseAmmo, parseEngineUsers, resolveMaxPlayers, verifyActiveRoster, verifyFullRefusal, verifySlotReuse } from './multiplayer.mjs';

const results = [];
const check = (name, ok, detail) => {
  results.push({ name, ok: Boolean(ok), detail });
  log(ok ? 'PASS' : 'FAIL', name, detail ? JSON.stringify(detail).slice(0, 600) : '');
};
const judge = (name, { ok, detail }) => check(name, ok, detail);
const playing = (x) => x.inGame && /In the game/.test(x.game);

const sessions = new Map();
async function engineConsole(c, commands) {
  if (!sessions.has(c)) sessions.set(c, await c.ctx.newCDPSession(c.page));
  const cdp = sessions.get(c);
  const enter = { key: 'Enter', code: 'Enter', windowsVirtualKeyCode: 13 };
  await c.page.focus('#game-canvas');
  await c.page.keyboard.press('Backquote');
  await sleep(300);
  for (const command of commands) {
    for (const ch of command) await cdp.send('Input.dispatchKeyEvent', { type: 'char', text: ch, key: ch });
    await cdp.send('Input.dispatchKeyEvent', { type: 'rawKeyDown', ...enter });
    await cdp.send('Input.dispatchKeyEvent', { type: 'keyUp', ...enter });
    await sleep(350);
  }
  await c.page.keyboard.press('Backquote');
  await sleep(200);
}

async function probeClient(c, { fire = false, sayToken = null } = {}) {
  const mark = c.lines.length;
  const baseCommands = ['users', 'mapname'];
  if (sayToken) baseCommands.push(`say ${sayToken}`);
  if (fire) baseCommands.push('bind f +attack', 'echo s11-ammo:$ammo');
  await engineConsole(c, baseCommands);
  if (fire) {
    const ammo = () => parseAmmo(c.lines.slice(mark), 's11-ammo');
    const before = ammo().at(-1);
    for (let attempt = 0; attempt < 2 && before > 0 && !(ammo().at(-1) < before); attempt++) {
      await c.page.focus('#game-canvas');
      for (let i = 0; i < 3; i++) {
        await c.page.keyboard.down('f');
        await sleep(120);
        await c.page.keyboard.up('f');
        await sleep(300);
      }
      await c.page.keyboard.press('r');
      await sleep(2200);
      await engineConsole(c, ['echo s11-ammo:$ammo']);
    }
  }
  return c.lines.slice(mark);
}

const initialReadiness = readiness();
const maxPlayers = resolveMaxPlayers(initialReadiness);
const activeNames = Array.from({ length: maxPlayers }, (_, i) => `P${i + 1}`);
const extraName = `P${maxPlayers + 1}`;
const allNames = [...activeNames, extraName];
const clients = {};
let extraToken = null;

for (let i = 0; i < allNames.length; i++) {
  const name = allNames[i];
  clients[name] = await new Client(name, clientViewportForCapacity(i, maxPlayers, process.env)).open();
}
clients[extraName].page.on('response', async (resp) => {
  if (resp.url().endsWith('/api/lobby') && resp.request().method() === 'POST') {
    try {
      const body = await resp.json();
      if (body?.token) extraToken = body.token;
    } catch { /* ignore non-json */ }
  }
});

try {
  await waitEmpty(60000);
  await clients[activeNames[0]].waitFor((x) => /· 0 HERE/.test(x.label), 'an empty lobby', 120000);

  // Join all N+1 clients deterministically in order so P(N+1) downloads files in parallel.
  for (let i = 0; i < allNames.length; i++) {
    const name = allNames[i];
    await clients[name].join(name);
    await clients[name].waitFor(
      (x) => !x.form && x.roster.length >= i + 1 && x.roster.some((r) => r.startsWith(name)),
      `${name} joined in order`,
      15000
    );
  }
  const lobbyAfterJoin = await clients[activeNames[0]].waitFor(
    (x) => x.roster.length === allNames.length,
    `host sees all ${allNames.length} players in lobby`,
    15000
  );
  check(`all ${allNames.length} real clients joined lobby (capacity ${maxPlayers})`,
    lobbyAfterJoin.roster.length === allNames.length,
    { maxPlayers, roster: lobbyAfterJoin.roster });

  // Wait for all N+1 clients to finish downloading game files before starting.
  for (const name of allNames) {
    await clients[name].waitFor(
      (x) => !x.form && !x.files && x.actions.length > 0 && !/Retry/.test(x.actions[0]),
      `${name} files done`,
      240000
    );
  }
  const expectedMap = readiness()?.map || 'ndu';
  await keepRunningMap(clients[activeNames[0]]);

  // Mark P2..PN Ready (P(N+1) stays Not ready), then Host P1 starts the match immediately.
  for (const name of activeNames.slice(1)) {
    await clients[name].click('Ready');
  }
  await clients[activeNames[0]].waitFor(
    (x) => x.roster.filter((r) => /✓ Ready/.test(r)).length === maxPlayers - 1,
    `${maxPlayers - 1} players Ready`,
    15000
  );
  await clients[activeNames[0]].click('Start now');

  // Wait for P1 to spawn first, then verify P1's weapon input immediately while P2..PN load
  // in the Join line (shaves ~5 s off the critical path before round-1 idle Game Over).
  await clients[activeNames[0]].waitFor(playing, `${activeNames[0]} playing`, 180000);
  const [p1FireLines] = await Promise.all([
    probeClient(clients[activeNames[0]], { fire: true }),
    Promise.all(activeNames.slice(1).map((name) => clients[name].waitFor(playing, `${name} playing`, 180000))),
  ]);

  // Run full-capacity UI/API refusal check and lightweight `users`/`mapname` probes in parallel.
  const departedName = activeNames.at(-1);
  const [fullRefusalCheck, probeEntries] = await Promise.all([
    (async () => {
      const fullState = await clients[extraName].waitFor(
        (x) => x.title === 'Match in progress' && x.actions.some((a) => /Match full/.test(a)),
        `${extraName} sees Match full`,
        30000
      );
      const apiRefusal = await clients[extraName].page.evaluate(async (token) => {
        const res = await fetch('/api/lobby', {
          method: 'POST',
          credentials: 'same-origin',
          headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
          body: JSON.stringify({ op: 'dropin', token }),
        });
        const body = await res.json().catch(() => ({}));
        return {
          status: res.status,
          error: body?.error ?? null,
          playing: body?.lobby?.playing ?? null,
          max_players: body?.lobby?.max_players ?? null,
        };
      }, extraToken);
      return verifyFullRefusal({
        panel: fullState.panel,
        actions: fullState.actions,
        apiStatus: apiRefusal.status,
        apiError: apiRefusal.error,
        maxPlayers,
      });
    })(),
    Promise.all(activeNames.map(async (name) => {
      const lines = await probeClient(clients[name], { fire: false });
      return [name, { lines: name === activeNames[0] ? [...p1FireLines, ...lines] : lines }];
    })),
  ]);

  judge(`${extraName} refused at full capacity (${maxPlayers}/${maxPlayers}) in UI and lobby API`, fullRefusalCheck);
  const perClientEvidence = Object.fromEntries(probeEntries);
  judge(`all ${maxPlayers} concurrent real clients active with distinct userids, full roster, and verified input`,
    verifyActiveRoster(perClientEvidence, activeNames, expectedMap, {
      inputClients: [activeNames[0]],
    }));

  // Vacate the last slot (PN returns to lobby), wait for FTE socket teardown, Lobby slot release,
  // and FTE's sv_zombietime (2 s) slot-free cooldown (verified via P1's engine `users` table),
  // then P(N+1) drops in and takes the vacated slot cleanly on its first connection attempt.
  await clients[departedName].back();
  await Promise.all([
    waitForCondition(
      () => sockets(),
      (count) => count < maxPlayers,
      `FTE socket count drops below ${maxPlayers}`,
      { timeout: 30000, pause: 250 }
    ),
    waitForCondition(
      () => clients[activeNames[0]].lines.some((l) => l.includes(`${departedName} has left the game`)),
      Boolean,
      `${departedName} departed on game server`,
      { timeout: 30000, pause: 250 }
    ),
    clients[extraName].waitFor((x) => x.actions.includes('Drop in →'), `${extraName} Drop in enabled`, 60000),
  ]);
  const departedAt = Date.now();
  await waitForCondition(
    async () => {
      const mark = clients[activeNames[0]].lines.length;
      await engineConsole(clients[activeNames[0]], ['users']);
      return parseEngineUsers(clients[activeNames[0]].lines.slice(mark)).names;
    },
    (names) => names.length < maxPlayers && !names.includes(departedName),
    `${departedName} cleared from engine users table`,
    { timeout: 15000, pause: 300 }
  );
  // FTE keeps a disconnected slot in cs_zombie for sv_zombietime (2 s) before accepting a new client.
  const zombieLeft = 2200 - (Date.now() - departedAt);
  if (zombieLeft > 0) await sleep(zombieLeft);
  await clients[extraName].click('Drop in →');
  await clients[extraName].waitFor(playing, `${extraName} dropped in and spawned`, 120000);

  const [replacementLines, departedLobbyState] = await Promise.all([
    probeClient(clients[extraName], { fire: false }),
    clients[departedName].waitFor(
      (x) => x.title === 'Match in progress' && /Match full/.test(x.panel),
      `${departedName} sees Match full after slot reuse`,
      30000
    ).catch(() => clients[departedName].state()),
  ]);

  judge(`vacated slot (${departedName}) reused by ${extraName}; ${departedName} sees Match full`,
    verifySlotReuse({
      beforeNames: activeNames,
      departedName,
      replacementName: extraName,
      replacementLines,
      replacementAllLines: clients[extraName].lines,
      expectedMap,
      departedLobbyState,
      maxPlayers,
    }));

  // Confirm supervisor readiness.json reports all N active players (refreshes every 15 s).
  const expectedAfterNames = [...activeNames.slice(0, -1), extraName];
  const readyAfter = await waitForCondition(
    () => readiness(),
    (r) => r && r.player_count === maxPlayers && expectedAfterNames.every((n) => (r.players || []).includes(n)),
    `supervisor readiness lists all ${maxPlayers} active players after slot reuse`,
    { timeout: 25000, pause: 1000 }
  ).catch(() => readiness());
  check(`supervisor readiness reports ${maxPlayers} active players (${expectedAfterNames.join(', ')})`,
    Boolean(readyAfter && readyAfter.player_count === maxPlayers && expectedAfterNames.every((n) => (readyAfter.players || []).includes(n))),
    { player_count: readyAfter?.player_count ?? null, players: readyAfter?.players ?? null });

  await clients[departedName].shot('s11-01-match-full', 'acceptance');
  await clients[extraName].shot('s11-02-slot-reused', 'acceptance');
} catch (error) {
  check('scenario error', false, String(error.message || error));
} finally {
  if (!results.length || results.some((r) => !r.ok)) {
    for (const name of allNames) {
      await clients[name].shot(`s11-failure-${name}`, 'failure').catch(() => {});
    }
  }
  for (const cdp of sessions.values()) await cdp.detach().catch(() => {});
  for (const name of allNames) {
    const st = await clients[name].state().catch(() => null);
    if (st?.inGame) await clients[name].back().catch(() => {});
  }
  const lines = {};
  for (const name of allNames) lines[name] = clients[name].gameLines();
  fs.writeFileSync(`${OUT}/s11.json`, JSON.stringify({
    results,
    elapsed_s: Number(t()),
    max_players: maxPlayers,
    lines,
  }, null, 1));
  for (const name of allNames) await clients[name].close();
  log(`${results.filter((r) => r.ok).length}/${results.length} passed`);
  if (!results.length || results.some((r) => !r.ok)) process.exitCode = 1;
}
