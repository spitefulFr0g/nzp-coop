'use strict';

// The picker's one live detail: whether the Zombies server is up and who is on it.
// /api/status answers from the supervisor's stored readiness, so this never queries the game.
const REFRESH_MS = 15000;

function describe(status) {
  if (status.state === 'ready') {
    const count = Number.isInteger(status.player_count) ? status.player_count : 0;
    const players = count === 0 ? 'nobody playing yet' : count === 1 ? '1 player in a match' : `${count} players in a match`;
    return `Ready, ${players}`;
  }
  return {
    starting: 'The server is starting',
    stopping: 'The server is stopping',
    stopped: 'The server is off. Ask the owner to start it.'
  }[status.state] || 'The server has a problem. Ask the owner to check it.';
}

async function refresh() {
  const line = document.querySelector('#nzp-state');
  let state = 'unknown';
  let text = 'Can’t reach the server right now';
  try {
    const response = await fetch('/api/status', { credentials: 'same-origin', cache: 'no-store' });
    if (response.status === 401) { location.assign('/auth/login'); return; }
    if (response.ok) {
      const status = await response.json();
      state = status.state;
      text = describe(status);
    }
  } catch { /* offline: say so below */ }
  line.dataset.state = state;
  if (line.textContent !== text) line.textContent = text;   // unchanged text is not announced again
}

refresh();
setInterval(() => { if (!document.hidden) refresh(); }, REFRESH_MS);
document.addEventListener('visibilitychange', () => { if (!document.hidden) refresh(); });
