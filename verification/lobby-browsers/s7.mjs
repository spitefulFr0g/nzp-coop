// Scenario 7 (preparation recovery, scripted): Host-visible failure and Retry, then a stale
// completion arriving after a newer choice. Runs only in its own candidate container with
// s7-fixtures.json (lanes.SCRIPTED), whose scripted results stand in for the supervisor's:
//   1. the Host's choice fails after 3 s: both pages show "Couldn't prepare" the map, only the
//      Host gets Retry, the Join line is held and places, Host and Ready are kept;
//   2. Retry (keyboard) succeeds after 3 s and the still-valid start signal starts the Countdown;
//   3. the Host chooses another map (completes after 8 s), then the first map again (14 s):
//      the superseded choice's completion arrives first and starts nothing; the latest does.
// Both players turn Ready off before any Countdown ends, so nobody enters the real game.
// No game starts. Reads published evidence only: no game status queries.
import { Client, log, OUT, t } from './lib.mjs';
import fs from 'node:fs';

const results = [];
const check = (name, ok, detail) => { results.push({ name, ok: Boolean(ok), detail }); log(ok ? 'PASS' : 'FAIL', name, detail ? JSON.stringify(detail) : ''); };
const people = (s) => s.roster.map((row) => row.replace(/\(you\)/, '').trim());
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

// Without its script the Host's choices would restart the real game: refuse instead.
const SCRIPT = JSON.parse(fs.readFileSync(new URL('./s7-fixtures.json', import.meta.url), 'utf8'));
let given = null;
try { given = JSON.parse(fs.readFileSync(process.env.NZP_FIXTURES_FILE || '', 'utf8')); } catch { /* none */ }
if (JSON.stringify(given) !== JSON.stringify(SCRIPT)) {
  console.error('s7 runs only in its own candidate container with s7-fixtures.json:\n'
    + '  python3 verification/lanes.py integration --candidate --steps s7');
  process.exit(2);
}

const NA = process.env.NA || 'Alice', NB = process.env.NB || 'Bob';
const a = await new Client('A').open();
const b = await new Client('B').open();
const seen = { A: [], B: [] };
const watch = (label) => (x) => { seen[label].push(x.title); return x; };
const retryShown = (c) => c.page.isVisible('#map-retry');
async function choose(name) {
  // Keyboard only: pick in the Host's picker, then Enter on Set map.
  await a.page.focus('#map-select');
  await a.page.selectOption('#map-select', name);
  await a.page.focus('#map-set');
  await a.page.keyboard.press('Enter');
}
async function bothUnready() {
  for (const c of [a, b]) await c.click('✓ Ready');
  for (const c of [a, b]) await c.waitFor((x) => !x.countbar && x.actions.includes('Ready'), `${c.label} not Ready`, 10000);
}

try {
  await a.waitFor((x) => /· 0 HERE/.test(x.label), 'an empty lobby', 120000);
  await a.join(NA);
  await a.waitFor((x) => !x.form, 'Alice joined');
  await b.join(NB);
  await b.waitFor((x) => !x.form && x.roster.length === 2, 'Bob joined');
  await a.waitFor((x) => !x.files && x.actions.includes('Ready'), 'A files', 240000);
  await b.waitFor((x) => !x.files && x.actions.includes('Ready'), 'B files', 240000);
  const options = await a.page.$$eval('#map-select option', (list) => list.map((o) => ({ name: o.value, title: o.textContent })));
  const [first, other] = options;
  if (!first || !other) throw new Error('the release needs two catalogue maps');

  // 1. A failed preparation, shown to everyone; Retry for the Host only.
  await choose(first.name);
  await a.waitFor((x) => x.title === `Preparing ${first.title}`, 'Preparing on the Host page', 10000);
  await a.click('Ready');
  await b.click('Ready');
  let s = await a.waitFor((x) => x.banner === `Couldn’t prepare ${first.title}`, 'A sees the failure', 15000);
  const order = people(s);
  s = await b.waitFor((x) => x.banner === `Couldn’t prepare ${first.title}`, 'B sees the failure', 5000);
  check('both pages show Couldn’t prepare and the map title', true, { banner: s.banner, title: s.title });
  check('only the Host gets Retry', await retryShown(a) && !await retryShown(b));
  await sleep(3000);
  for (const [c, label] of [[a, 'A'], [b, 'B']]) {
    s = watch(label)(await c.state());
    check(`${label}: the Join line is held and places, Host and Ready kept after a failure`,
      !s.countbar && !s.inGame && JSON.stringify(people(s)) === JSON.stringify(order), { order, now: people(s), title: s.title });
  }
  await a.shot('s7-01-failed-host', 'acceptance');
  await b.shot('s7-01-failed-other', 'acceptance');

  // 2. Retry with the keyboard; its success starts the Countdown for the still-valid start signal.
  await a.page.focus('#map-set');
  await a.page.keyboard.press('Tab');
  const onRetry = await a.page.evaluate(() => document.activeElement?.id);
  await a.page.keyboard.press('Enter');
  s = await b.waitFor((x) => x.title === `Preparing ${first.title}`, 'B sees Preparing again', 10000);
  check('Retry is reached with Tab and sent with Enter; everyone sees Preparing', onRetry === 'map-retry', { onRetry, title: s.title });
  for (const [c, label] of [[a, 'A'], [b, 'B']]) {
    s = watch(label)(await c.waitFor((x) => x.countbar, `${label} Countdown after the retry`, 15000));
    check(`${label}: a successful retry starts the Countdown with places kept`,
      JSON.stringify(people(s)) === JSON.stringify(order), { order, now: people(s), title: s.title });
  }
  await bothUnready();

  // 3. A -> B -> A: the superseded choice's completion arrives first and starts nothing.
  await choose(other.name);
  await a.waitFor((x) => x.title === `Preparing ${other.title}`, 'Preparing the other map', 10000);
  await choose(first.name);
  const chosenAt = Date.now();
  await a.waitFor((x) => x.title === `Preparing ${first.title}`, 'Preparing the first map again', 10000);
  await a.click('Ready');
  await b.click('Ready');
  await sleep(Math.max(0, chosenAt + 10000 - Date.now()));   // the other map's result arrived at ~8 s
  for (const [c, label] of [[a, 'A'], [b, 'B']]) {
    s = watch(label)(await c.state());
    check(`${label}: a stale completion after a newer choice starts nothing`,
      !s.countbar && s.title === `Preparing ${first.title}` && s.banner === `Preparing ${first.title}`
        && JSON.stringify(people(s)) === JSON.stringify(order), { title: s.title, banner: s.banner, now: people(s) });
  }
  await a.shot('s7-02-stale-ignored', 'acceptance');
  for (const [c, label] of [[a, 'A'], [b, 'B']]) {
    s = watch(label)(await c.waitFor((x) => x.countbar, `${label} Countdown for the latest choice`, 15000));
    check(`${label}: the latest choice's completion starts the Countdown`, !s.inGame, { title: s.title, after_s: (Date.now() - chosenAt) / 1000 });
  }
  await bothUnready();
  check('neither page left the lobby view', !seen.A.concat(seen.B).includes('Join the lobby'), seen);
} catch (error) {
  check('scenario error', false, String(error.message || error));
  await a.shot('s7-error-a', 'failure').catch(() => {});
  await b.shot('s7-error-b', 'failure').catch(() => {});
} finally {
  fs.writeFileSync(`${OUT}/s7.json`, JSON.stringify({ results, elapsed_s: Number(t()), titles: seen }, null, 1));
  await a.close(); await b.close();
  log(`${results.filter((r) => r.ok).length}/${results.length} passed`);
  if (!results.length || results.some((r) => !r.ok)) process.exitCode = 1;
}
