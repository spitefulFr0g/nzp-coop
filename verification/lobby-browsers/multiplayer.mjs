// Pure judgements for the reusable multiplayer capacity & slot-reuse scenario (s11).
// No imports, no environment: unit-tested in verification/tests/test_harness_defects.mjs.

export const DEFAULT_MAX_PLAYERS = 8;

export function resolveMaxPlayers(readinessObj, fallback = DEFAULT_MAX_PLAYERS) {
  const n = Number(readinessObj?.max_players);
  if (Number.isInteger(n) && n >= 1 && n <= 8) return n;
  return fallback;
}

export function clientViewportForCapacity(index, maxPlayers, env = {}) {
  const hasExplicit = Boolean(env?.VW || env?.VH);
  if (hasExplicit) {
    return { width: Number(env.VW || 640), height: Number(env.VH || 400) };
  }
  if (maxPlayers > 4 && index > 0) {
    return { width: 320, height: 200 };
  }
  return { width: 640, height: 400 };
}

const stripTimestamp = (line) => line.replace(/^\d+(?:\.\d+)? /, '');

export function parseEngineUsers(lines) {
  const body = lines.map(stripTimestamp);
  const users = [];
  const header = body.findLastIndex((l) => /^userid\s+frags\s+name$/.test(l));
  if (header >= 0) {
    for (const l of body.slice(header + 1)) {
      if (/total users$/.test(l)) break;
      const m = /^\s*(\d+)\s+(-?\d+)\s+(.+)$/.exec(l);
      if (m) users.push({ userid: Number(m[1]), frags: Number(m[2]), name: m[3].trim() });
    }
  }
  return { users, names: users.map((u) => u.name) };
}

export function parseMapName(lines) {
  const body = lines.map(stripTimestamp);
  return body.map((l) => /^"mapname" is "(.*)"$/.exec(l)?.[1]).filter((x) => x !== undefined).at(-1) ?? null;
}

export function parseAmmo(lines, prefix = 's11-ammo') {
  const body = lines.map(stripTimestamp);
  const re = new RegExp(`^${prefix}:(\\d+)$`);
  return body.map((l) => re.exec(l)?.[1]).filter(Boolean).map(Number);
}

export function hasChatEcho(lines, senderName, token) {
  const body = lines.map(stripTimestamp);
  return body.some((l) => l.includes(token) && (l.includes(`${senderName}:`) || l.includes(`(${senderName})`)));
}

export function verifyActiveRoster(
  perClientEvidence,
  expectedNames,
  expectedMap,
  { inputClients = [], ammoPrefix = 's11-ammo' } = {}
) {
  const summary = {};
  const seenUserIds = new Set();
  let allSeeAll = true;
  let allOnMap = true;
  let allInputOk = true;

  for (const name of expectedNames) {
    const entry = perClientEvidence[name];
    const lines = entry?.lines || [];
    const parsed = parseEngineUsers(lines);
    const mapname = parseMapName(lines);
    const ammo = parseAmmo(lines, ammoPrefix);
    const selfRow = parsed.users.find((u) => u.name === name) || null;
    if (selfRow) seenUserIds.add(selfRow.userid);

    const seesAll = expectedNames.every((n) => parsed.names.includes(n)) && parsed.names.length === expectedNames.length;
    if (!seesAll) allSeeAll = false;
    if (mapname !== expectedMap) allOnMap = false;

    const checkedInput = inputClients.includes(name);
    const fired = ammo.length >= 2 && ammo.at(-1) < ammo[0];
    if (checkedInput && !fired) allInputOk = false;

    summary[name] = {
      userid: selfRow?.userid ?? null,
      users: parsed.names,
      mapname,
      ...(checkedInput ? { ammo, fired_and_reloaded: fired } : {}),
    };
  }

  const distinctSlots = seenUserIds.size === expectedNames.length;
  const ok = expectedNames.length > 0 && distinctSlots && allSeeAll && allOnMap && allInputOk;
  return {
    ok,
    detail: {
      expectedNames,
      uniqueUserIds: [...seenUserIds].sort((a, b) => a - b),
      distinctSlots,
      allSeeAll,
      allOnMap,
      allInputOk,
      clients: summary,
    },
  };
}

export function verifyFullRefusal({ panel, actions = [], apiStatus, apiError, maxPlayers }) {
  const ratio = `${maxPlayers}/${maxPlayers}`;
  const uiFull = typeof panel === 'string' && /Match full/.test(panel) && panel.includes(ratio);
  const buttonDisabled = Array.isArray(actions) && actions.some((a) => /Match full.*\[disabled\]/.test(a));
  const apiRefused = (apiStatus === 200 || apiStatus === 409) && apiError === 'match_full';
  return {
    ok: uiFull && buttonDisabled && apiRefused,
    detail: { panel, actions, apiStatus, apiError, maxPlayers, uiFull, buttonDisabled, apiRefused },
  };
}

export function verifySlotReuse({
  beforeNames,
  departedName,
  replacementName,
  replacementLines,
  replacementAllLines = [],
  expectedMap,
  departedLobbyState,
  maxPlayers,
}) {
  const expectedAfter = [...beforeNames.filter((n) => n !== departedName), replacementName];
  const parsed = parseEngineUsers(replacementLines || []);
  const mapname = parseMapName(replacementLines || []);
  const selfRow = parsed.users.find((u) => u.name === replacementName) || null;
  const seesUpdatedRoster = expectedAfter.every((n) => parsed.names.includes(n))
    && !parsed.names.includes(departedName)
    && parsed.names.length === maxPlayers;
  const fullLog = replacementAllLines.length ? replacementAllLines : (replacementLines || []);
  const spawned = fullLog.some((l) => new RegExp(`\\[INFO\\]: ${replacementName} spawned\\.`).test(l));
  const ratio = `${maxPlayers}/${maxPlayers}`;
  const departedSeesFull = Boolean(
    departedLobbyState
    && departedLobbyState.title === 'Match in progress'
    && typeof departedLobbyState.panel === 'string'
    && /Match full/.test(departedLobbyState.panel)
    && departedLobbyState.panel.includes(ratio)
  );
  const ok = Boolean(selfRow) && seesUpdatedRoster && mapname === expectedMap && spawned && departedSeesFull;
  return {
    ok,
    detail: {
      replacement: {
        name: replacementName,
        userid: selfRow?.userid ?? null,
        users: parsed.names,
        mapname,
        spawned,
      },
      expectedAfter,
      seesUpdatedRoster,
      departedLobbyState,
      departedSeesFull,
    },
  };
}
