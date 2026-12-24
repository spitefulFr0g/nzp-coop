// Scenario 5 (game-over map): two browsers stay connected until Game Over
// sends both back to the lobby with the last-match card, and the next match starts.
import { Client, keepRunningMap, log, sleep, readiness, deltaSeconds, withinBounds, waitForCondition, t, OUT } from './lib.mjs';
import fs from 'node:fs';
import { layoutProblems } from './geometry.mjs';

const results = [];
const check = (name, ok, detail) => { results.push({ name, ok: Boolean(ok), detail }); log(ok ? 'PASS' : 'FAIL', name, detail ? JSON.stringify(detail) : ''); };
const card = (c) => c.page.evaluate(() => {
  const n = document.querySelector('#match-card');
  if (!n || n.hidden) return null;
  return { head: n.querySelector('.section-label')?.textContent || '', sub: n.querySelector('.match-card-sub')?.textContent || '',
    rows: [...n.querySelectorAll('tbody tr')].map((r) => ({ me: r.classList.contains('me'), cells: [...r.cells].map((c) => c.textContent) })),
    toggle: n.querySelector('button')?.textContent || '' };
});
// The launcher's layout around the card (geometry.mjs): no sideways scroll, the map caption readable and clear of the tagline.
const layout = async (c, name) => {
  const { problems, measured } = await layoutProblems(c.page);
  check(`layout ${name}`, measured.art?.id === 'map-art' && problems.length === 0,
    { problems, art: measured.art, caption: measured.caption.map((x) => x.text), scrollWidth: measured.scrollWidth, viewport: measured.viewport, fonts: measured.fonts, card: measured.card });
};
const lineTime = (c, re) => { const l = c.lines.find((x) => re.test(x)); return l ? Number(l.split(' ')[0]) : null; };

const worldProgress = (clients) => Promise.all(clients.map(async (client) => {
  const handle = await client.page.waitForFunction(() => {
    const world = window.nzpConnectionTrace().current.filter((sample) => sample.worldMs > 0);
    const first = world.at(0)?.worldMs;
    const last = world.at(-1)?.worldMs;
    return last - first >= 2000 ? { first, last } : null;
  }, null, { timeout: 15000 });
  return handle.jsonValue();
}));

// Names can be changed when a previous run's members are still in the lobby.
const NA = process.env.NA || 'Alice', NB = process.env.NB || 'Bob';
// 1200x800: these captures are kept as the gameplay and lobby-card evidence.
const a = await new Client('A', { width: 1200, height: 800 }).open();
const b = await new Client('B', { width: 1200, height: 800 }).open();
// Navigation (NAVIGATED/LOADED) is recorded for every client by lib.mjs.
try {
  await a.waitFor((x) => /· 0 HERE/.test(x.label), 'an empty lobby', 120000);
  await a.join(NA);
  await a.waitFor((x) => !x.form, 'Alice joined');
  await b.join(NB);
  await b.waitFor((x) => !x.form && x.roster.length === 2, 'Bob joined');
  // Ready is available during downloading; this scenario needs both players loaded.
  await a.waitFor((x) => !x.files && x.actions.includes('Ready'), 'A files', 240000);
  await b.waitFor((x) => !x.files && x.actions.includes('Ready'), 'B files', 240000);
  await keepRunningMap(a);   // the map ballot has its own scenario (s8)
  await a.click('Ready');
  await b.click('Ready');
  await a.waitFor((x) => x.inGame && /In the game/.test(x.game), 'Alice playing', 120000);
  await b.waitFor((x) => x.inGame && /In the game/.test(x.game), 'Bob playing', 120000);
  check('both browsers apply advancing world snapshots in the first match', true, await worldProgress([a, b]));
  log('both playing; waiting for zombies to down both (idle)');
  await sleep(3000);
  await a.shot('s5-01-gameplay-a', 'acceptance');
  await b.shot('s5-01-gameplay-b', 'acceptance');
  const end = Date.now() + 300000;
  const GO = /\[INFO\]: (Game over|Escaped) at round/;
  while (Date.now() < end && lineTime(a, GO) === null && lineTime(b, GO) === null) await sleep(250);
  await waitForCondition(
    () => ({
      seenA: lineTime(a, GO),
      seenB: lineTime(b, GO),
      statsA: a.lines.filter((l) => /\[STATS\]/.test(l)).length,
      statsB: b.lines.filter((l) => /\[STATS\]/.test(l)).length,
    }),
    (x) => x.seenA !== null && x.seenB !== null && x.statsA >= 2 && x.statsB >= 2,
    'both browsers Game Over and stats lines',
    { timeout: 10000, pause: 100 }
  ).catch(() => {});
  const seenA = lineTime(a, GO), seenB = lineTime(b, GO);
  // A tab that misses the line (or whose console is dropped) is sent back by the lobby (you.ended).
  const go = Math.min(...[seenA, seenB].filter((x) => x !== null));
  const stats = [a, b].map((c) => c.lines.filter((l) => /\[STATS\]/.test(l)));
  // A connection after the spawn window waits for the next round and can have
  // zero stats. GameOver_Report includes those players too (game-over.patch).
  const completeStats = stats.every((rows) => {
    const parsed = rows.map((row) => /\[STATS\] (\d+) (\d+) (\d+) (\d+) (\d+) (.+)$/.exec(row));
    return parsed.length === 2 && parsed.every(Boolean)
      && [NA, NB].every((name) => parsed.some((row) => row[6] === name))
      && parsed.some((row) => Number(row[3]) > 0);
  });
  check('both browsers received Game Over and both players’ stats', seenA !== null && seenB !== null
    && completeStats,
    { seenA, seenB, stats });
  // Both browsers are watched at once for the same-page lobby screen and actions.
  const lobbyShown = (x) => !x.inGame && !x.form && x.actions.some((y) => /Ready/.test(y));
  const [[sa, backA], [sb, backB]] = await Promise.all([a, b].map(async (c) => {
    const end = Date.now() + 20000;
    while (Date.now() < end) {
      const s = await c.state().catch(() => null);   // the page is reloading
      if (s && lobbyShown(s)) return [s, Number(t())];
      await sleep(100);
    }
    throw new Error(`${c.label}: lobby not shown within 20 s of Game Over`);
  }));
  const leftA = lineTime(a, /\[launcher\] back to the lobby/), leftB = lineTime(b, /\[launcher\] back to the lobby/);
  const leaveA = deltaSeconds(leftA, seenA), leaveB = deltaSeconds(leftB, seenB);
  check('each browser shows GAME OVER for about four seconds before leaving', seenA !== null && seenB !== null
    && [leaveA, leaveB].every((seconds) => withinBounds(seconds, { min: 3.9, max: 5.5 })),
    { aLeaves: +leaveA.toFixed(1), bLeaves: +leaveB.toFixed(1) });
  // The target: about 5 s from Game Over to the lobby screen.
  const backDeltaA = deltaSeconds(backA, go), backDeltaB = deltaSeconds(backB, go);
  check('lobby screen shown about 5 s after Game Over (same page, no reload)',
    withinBounds(backDeltaA, { max: 5.5 }) && withinBounds(backDeltaB, { max: 5.5 }),
    { aSeconds: +backDeltaA.toFixed(1), bSeconds: +backDeltaB.toFixed(1) });
  // The lobby answers at once afterwards (no reload or engine teardown blocking it).
  let maxGap = 0;
  for (let i = 0, prev = Date.now(); i < 20; i++) { await b.state(); const now = Date.now(); maxGap = Math.max(maxGap, now - prev); prev = now; await sleep(100); }
  const navs = [a, b].map((c) => c.lines.filter((l) => / NAVIGATED /.test(l) && Number(l.split(' ')[0]) > go).length);
  // The keyboard works in the lobby again (the engine's key handlers are gone): Enter on the card's Hide toggle collapses it.
  const focus0 = await a.page.evaluate(() => document.activeElement?.id || document.activeElement?.tagName);
  await a.page.focus('#match-card-toggle');
  await a.page.keyboard.press('Enter');
  const afterEnter = await waitForCondition(() => card(a), (c) => c && c.toggle === 'Show', 'match card collapsed via Enter', { timeout: 5000, pause: 50 }).catch(() => card(a));
  check('keyboard works in the lobby after Game Over (focus on the title; Enter on Hide collapses the card)', focus0 === 'launch-title' && afterEnter && afterEnter.toggle === 'Show', { focus0, toggle: afterEnter?.toggle });
  await a.page.focus('#match-card-toggle');
  await a.page.keyboard.press('Enter');
  await waitForCondition(() => card(a), (c) => c && c.toggle === 'Hide', 'match card restored via Enter', { timeout: 5000, pause: 50 }).catch(() => {});
  check('lobby page stays responsive (page.evaluate answers within 1 s) and is not reloaded after Game Over', maxGap < 1000 && navs[0] === 0 && navs[1] === 0, { slowestAnswerMs: maxGap, reloads: navs });
  const ca = await card(a);
  check('last-match card with both players, own row highlighted', ca && /AT ROUND \d+/.test(ca.head) && ca.rows.length === 2 && ca.rows.some((r) => r.me && r.cells[0] === NA), ca);
  // Ready and Start now were already there when the lobby screen was first seen.
  check('gathering resumes at once: Ready and Start now (no Drop in)', sa.actions.includes('Start now') && sa.actions.includes('Ready') && !sa.actions.some((x) => /Drop in/.test(x)), { actions: sa.actions, seconds: +(backA - go).toFixed(1), rp: readiness()?.player_count });
  const s2 = await a.waitFor((x) => x.actions.includes('Start now') && x.actions.includes('Ready'), 'gathering with Start now', 10000);
  check('players come back not Ready', s2.roster.every((r) => /Not ready/.test(r)), s2.roster);
  await a.shot('s5-02-lobby-card', 'acceptance');
  await layout(a, '1200x800 with the card shown');
  await b.page.setViewportSize({ width: 390, height: 844 });
  await b.shot('s5-03-lobby-card-phone', 'acceptance');
  await layout(b, '390x844 with the card shown');
  await b.page.locator('#match-card button').click();
  const hidden = await waitForCondition(() => card(b), (c) => c && c.toggle === 'Show', 'match card hidden', { timeout: 5000, pause: 50 }).catch(() => card(b));
  check('Hide collapses the card, Show brings it back', hidden && hidden.rows.length === 0 && hidden.toggle === 'Show', hidden);
  await b.shot('s5-04-card-hidden-phone', 'acceptance');
  await layout(b, '390x844 with the card hidden');
  await b.page.locator('#match-card button').click();
  const restored = await waitForCondition(() => card(b), (c) => c && c.rows.length === 2, 'match card shown again', { timeout: 5000, pause: 50 }).catch(() => card(b));
  check('Show restores it', restored?.rows.length === 2);
  // Next match straight away.
  // Both players go into the next match: Bob Ready, then the host's Start now. Each Match
  // chooses its own map; the Host keeps the running one.
  await keepRunningMap(a);
  await b.click('Ready');
  await a.waitFor((x) => x.roster.some((r) => r.startsWith(NB) && /Ready/.test(r) && !/Not ready/.test(r)), 'B ready', 10000);
  const startAt = Number(t());
  await a.click('Start now');
  const [sNextA, sNextB] = await Promise.all([a, b].map((c) => c.waitFor((x) => x.inGame && /In the game/.test(x.game), `${c.label} in next match`, 120000).then((x) => [x, Number(t())])));
  check('next match: both players playing again after Start now (each page reloads for it)', sNextA[0].inGame && sNextB[0].inGame,
    { aSecondsFromStartNow: +(sNextA[1] - startAt).toFixed(1), bSecondsFromStartNow: +(sNextB[1] - startAt).toFixed(1), secondsFromGameOver: +(Math.max(sNextA[1], sNextB[1]) - go).toFixed(1) });
  check('both browsers apply advancing world snapshots in the fresh match', true, await worldProgress([a, b]));
  check('card gone in the next match', (await card(b)) === null);
  const resumed = [a, b].map((c) => c.lines.filter((l) => /fresh page for the next match/.test(l)).length);
  check('each page reloaded once, only for the next match', resumed[0] === 1 && resumed[1] === 1, { resumed });
} catch (error) {
  check('scenario finished', false, String(error.message || error));
  await a.shot('s5-error-a', 'failure').catch(() => {}); await b.shot('s5-error-b', 'failure').catch(() => {});
} finally {
  fs.writeFileSync(`${OUT}/s5.json`, JSON.stringify({ results, elapsed_s: Number(t()), a: a.lines.filter((l) => /INFO|STATS|joined|restart|Connected|launcher|NAVIGATED|LOADED/.test(l)).slice(-40), b: b.lines.filter((l) => /INFO|STATS|joined|restart|Connected|launcher|NAVIGATED|LOADED/.test(l)).slice(-40) }, null, 2));
  await a.back().catch(() => {}); await b.back().catch(() => {});
  await a.close(); await b.close();
  log(`${results.filter((r) => r.ok).length}/${results.length} passed`);
  if (results.some((result) => !result.ok)) process.exitCode = 1;
}
