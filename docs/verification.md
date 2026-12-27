# Verification record

What was actually run against this repository's image, with commands and exit
statuses, and what was not run. Recorded 2026-12-05/06 by the implementing agent. Two
independent reviews found defects, and verifying the second round found one more (see
"Review findings and fixes"); this record covers the image with all fixes. The independent
re-review of that exact image (`2f1295ac24c3`) was bounded to the last round of fixes
and found nothing remaining in that scope: it re-ran both unit suites, its own
whitespace cases, s3 (6/6), a refused-restart rotation with an open game WebSocket
(socket closed at once, old session 401, honest panel message), restart persistence
(2.87 s) and the privacy checks, and compared the image's application files with the
source. It did not rebuild the image or repeat the other browser scenarios or the
proxy test. A later, separately dispatched independent run on the same image and
source covered browser scenarios s2 and s4 and an isolated TLS/WSS proxy test (rows
marked *(review, fix-3)*). This record is not a claim that every behaviour of the
original installation was re-verified on this image; see "Not verified".

Private values (passwords, session cookies, host names, real network addresses)
are not recorded here. `$WORK` stands for a private directory outside the repository
where passwords were written with mode 0600 and outputs were kept.

## Environment

- Host: x86_64, Debian GNU/Linux 13, Docker Engine and CLI 29.10.1, Docker Compose v5.8.1.
- Browsers: Chromium headless shell 158 driven by Playwright (playwright-core), Node 26,
  WebGL through SwiftShader (software rendering; no GPU).
- Fixed image: `nzp-coop:fix-3`, image id `2f1295ac24c3`, linux/amd64, 411 MB,
  release `webgl-7f04e065-fte-f68a2b5.qc-08751d54.r249529537`. Rows marked *(fix-2)*
  ran on `d5b95aa72921`, which differs only in how a refused restart after a rotation is
  reported; rows marked *(fix-1)* ran on `28a9052645f8`, which also differs in password
  input handling; rows marked *(e7d8b)* ran on the image before the rotation fixes
  (`e7d8b939253c`). Marked rows were not repeated on `2f1295ac24c3` and count only for
  the image they name. Browser scenarios s2 and s4 sign players in, and the password
  handling behind sign-in changed after fix-1 (password validation and how stored
  passwords are read in fix-2, rotation reporting in fix-3), so they were run again on
  `2f1295ac24c3` by the independent reviewer (rows marked *(review, fix-3)*). Rows
  marked *(review, fix-3)* ran on `2f1295ac24c3` from the source tree this record
  describes, by the independent reviewer.
- Test instance: Compose project `nzpdock-test` from this repository's `compose.yaml`
  (so with `no-new-privileges` and the reduced capability set), ports published only on
  a non-loopback private address of the Docker host (player 18590, owner 18591), its own
  volume, generated owner and player passwords. That address is written `192.168.1.20`
  below; the real one is kept out of this repository. A non-localhost plain-HTTP origin
  means every browser check ran in an **insecure context**
  (`window.isSecureContext === false`), the hardest case for the launcher.

`$WORK/test.env`:

```sh
NZP_IMAGE=nzp-coop:fix-3
NZP_BIND_ADDRESS=192.168.1.20
NZP_PLAYER_HOST_PORT=18590
NZP_OWNER_HOST_PORT=18591
NZP_PUBLIC_ORIGIN=http://192.168.1.20:18590
NZP_OWNER_ORIGIN=http://192.168.1.20:18591
```

## Results

| Check | Command | Exit | Result |
|---|---|---|---|
| Web unit tests | `python3 -m unittest discover -s web/tests -t .` | 0 | 102 tests OK |
| Supervisor unit tests | `python3 -m unittest discover -s nzp_supervisor/tests -t .` | 0 | 81 tests OK |
| Clean image build | `docker build --no-cache -t nzp-coop:fix-3 .` | 0 | every pin verified; patched `qwprogs.dat` reproduced with SHA-256 `08751d54…`; 102 + 81 tests ran inside the build. (For fix-1 a first attempt exited 1: the test stage lacked `launcher/` for a new test; the `Dockerfile` now copies it.) |
| Spaced password refused *(fix-2)* | `docker run --rm -e "NZP_PLAYER_PASSWORD= synthetic-player-password " nzp-coop:fix-2` | 2 | `NZP_PLAYER_PASSWORD: must not start or end with spaces`; the value is not echoed |
| Compose config *(e7d8b)* | `docker compose config` and `docker compose --env-file .env.example config --quiet` | 0, 0 | defaults publish on `127.0.0.1:8080/8081` |
| Upgrade in place, fix-2 → fix-3 | `docker compose -p nzpdock-test --env-file $WORK/test.env up -d --no-build` with `NZP_IMAGE=nzp-coop:fix-3`, same volume | 0 | `healthy` after 6 s; running image `2f1295ac24c3`; active set, owner key and hash and map choice unchanged; log "kept from the data volume"; owner and player sessions signed in on fix-2 still 200; game inactive |
| Upgrade in place, fix-1 → fix-2 *(fix-2)* | the same command with `NZP_IMAGE=nzp-coop:fix-2`, same volume | 0 | `healthy` after 7 s; active set, owner key and hash and map choice unchanged; log "kept from the data volume"; sessions signed in on fix-1 still 200 |
| Upgrade in place *(fix-1)* | `docker compose -p nzpdock-test --env-file $WORK/test.env up -d --no-build` with `NZP_IMAGE` changed from the e7d8b image to `nzp-coop:fix-1`, same volume | 0 | `healthy` after 6 s; the volume's two-file player credentials became one set behind `player/current` (owners and modes kept, plaintext file hash identical, legacy files removed); log "player password: kept from the data volume"; an owner and a player session signed in on the old image still answered 200 |
| Health | `docker exec nzpdock-test-nzp-1 nzp-ctl health` | 0 | |
| Health, negative *(e7d8b)* | `chgrp nzp-auth /run/nzp/auth/http.sock` inside, then `nzp-ctl health` | 1 | unhealthy when Nginx cannot reach the app; `nzp-ctl restart-app auth` restored it (exit 0, health 0) |
| Sign-in racing a rotation, real HTTP | `docker exec -i -e NZP_ORIGIN=… nzpdock-test-nzp-1 python3 - < live_race.py` (reviewer's script; pauses the auth worker with SIGSTOP during the password check, rotates through the control socket, resumes); 3 runs on fix-1, 2 on fix-2, 2 on fix-3 | 0 ×7 | each run: rotation ok, sign-in 303 (checked against the old hash), the session it issued **401** on `/api/status`. Before the fix: 200. |
| Owner port | `python3 verification/check_owner.py --owner-connect 192.168.1.20:18591 --owner-origin http://192.168.1.20:18591 --player-connect 192.168.1.20:18590 --player-origin http://192.168.1.20:18590 --owner-password-file $WORK/owner-password --manifest $WORK/manifest.json --map nzp_warehouse --rotate` | 0 | 42 checks (list below); the same on fix-2 |
| Player port | `python3 verification/check_gateway.py --connect 192.168.1.20:18590 --origin http://192.168.1.20:18590 --password-file $WORK/player-password --manifest $WORK/manifest.json` | 0 | 40 checks (list below); the same on fix-2 |
| Browser s1 *(fix-1)* | `node verification/lobby-browsers/s1.mjs` | 0 | 16/16 |
| Browser s1 | the same, while taking the final screenshots | 0 | 16/16 |
| Browser s2 *(fix-1)* | `VW=640 VH=400 node verification/lobby-browsers/s2.mjs` | 0 | 11/11, including the map precondition and "a slot frees once the server drops the closed tab" (16.5 s after the close, match still running) |
| Browser s3, s4 (first run) *(fix-1)* | as below | 1, 1 | 1/2 and 0/1: the game's start limit (6 per 5 minutes) refused s3's start after `check_owner.py`, s1 and s2; s5 then waited on a stopped game and was stopped without a result. Not counted (see harness notes). |
| Browser s3 *(fix-1)* | `nzp-ctl start`, then `timeout 900 node verification/lobby-browsers/s3.mjs` | 0 | 6/6 |
| Browser s3, review run *(fix-1)* | the same, by the independent reviewer | 1 | failed: Bob, not Alice, was host after the auth app restart (s3's assumption, see harness notes). Kept as failed. |
| Browser s3 *(fix-2)* | the same, after `check_owner.py`, `check_gateway.py` and two live races | 1 | 0/1, "server did not empty": the second race's rotation restarted the game, the start limit refused it, and the game stayed stopped. This found the misleading rotation message (see findings). Kept as failed. |
| Browser s3 | waited until at most 3 starts were in the window, `nzp-ctl start`, then `timeout 900 node verification/lobby-browsers/s3.mjs` | 0 | 6/6 with the corrected host check: after the auth app restart `["AliceHOSTPlaying","Bob(you)Not ready"]`, exactly one host |
| Browser s2, first run *(review, fix-3)* | `VW=640 VH=400 timeout 600 node verification/lobby-browsers/s2.mjs` | 1 | 10/11: the last step ("a slot frees once the server drops the closed tab") was not observed, because Game Over (round 1) came first and the next screen was the lobby, not the running match. Kept as failed; it was not relabelled. |
| Browser s2, retry *(review, fix-3)* | the same command, same image, harness and viewport, after s4 and the proxy test, without resetting the start limit | 0 | 11/11; the closed tab's slot freed 14.7 s after the close with the match still running |
| Browser s4 *(fix-1)* | `VW=640 VH=400 timeout 900 node verification/lobby-browsers/s4.mjs` | 0 | 7/7 |
| Browser s4 *(review, fix-3)* | `VW=640 VH=400 timeout 600 node verification/lobby-browsers/s4.mjs` | 0 | 7/7 |
| Browser s5 *(fix-1)* | `timeout 900 node verification/lobby-browsers/s5.mjs` | 0 | 13/13; Game Over → lobby screen in 4.5 s for both players (target ≤ 5.5 s), no page reload |
| Browser s5 | the same, while taking the final screenshots | 0 | 13/13; Game Over → lobby screen in 4.8 s and 4.1 s (target ≤ 5.5 s), no page reload |
| Screenshots | `node verification/lobby-browsers/screenshots.mjs` (with `NZP_OWNER_ORIGIN`, `NZP_OWNER_PASSWORD_FILE`) | 0 | 5 pages; the password is not on the owner dashboard |
| Restart persistence | sign in owner and player with the game running, `docker compose … stop`, `start` | 0, 0 | stop 0.65 s (0.67 s on fix-2), container exit code 0; `healthy` after 6 s; hashes of the active set, owner key and hash and map choice unchanged, same set; both sessions still 200; game inactive after start; health 0 |
| TLS/WSS proxy, isolated *(review, fix-3)* | the reviewer's own harness: a backend container from `2f1295ac24c3` and a separate Nginx TLS container with a self-signed `example.com` certificate, on an internal Docker network with no host-published ports; removed afterwards | 0 | 30/30 (see "Not verified" for what this does and does not cover) |
| Image matches source *(review, fix-3)* | the reviewer compared the image's packaged application files with the source tree | 0 | 20 source and asset files byte-identical. A first comparison exited 1 only because it also compared 11 generated `__pycache__/*.pyc` files, which differ by nature; with those excluded it exited 0. No application change was made. |
| Rotation when the restart is refused | `nzp-ctl stop`/`start` until 6 starts were in the window with the game running; sign in a player; rotate in the owner panel (CSRF, Origin, confirmation) | 0 | panel 200: "Every player has been signed out and disconnected, but the game did not start again" with the start-limit hint, not "is restarting"; the old player session 401; game `failed` (stopped, so no game connection survives); supervisor and owner logs name `start-limit-hit`; health 0 |
| Stop with the game running *(e7d8b)* | `docker compose … stop` | 0 | 0.72 s, container exit code 0, game stopped first |
| Resources during s1 *(e7d8b)* | `docker stats` every 3 s | | memory 114–145 MiB, CPU peak 35% of one core (two players), 14 processes |

The browser harness reads these environment variables (see `lib.mjs`):
`NZP_ORIGIN=http://192.168.1.20:18590`, `NZP_PASSWORD_FILE`, `NZP_CONTAINER=nzpdock-test-nzp-1`,
`PLAYWRIGHT_CORE`, `CHROME`, `NZP_OUT`; `screenshots.mjs` also `NZP_OWNER_ORIGIN`
and `NZP_OWNER_PASSWORD_FILE`.

Unmarked rows ran on `2f1295ac24c3`. Screenshots were taken from that image after the
independent sign-off and are kept outside the repository.

### Owner port checks (`check_owner.py`)

Signed out: `/` redirects to `/login`; `GET /api/status`, `/api/logs`, `/admin.js`,
`/maps/ndu.png` and every control `POST` answer 401 without HTML; the sign-in
stylesheet is public. Sign-in: wrong password 401, missing CSRF 403, success 303 with a
cookie that is HttpOnly, SameSite=Strict, host-only and (plain HTTP) not Secure.
Separation: the owner cookie opens nothing on the player port; `/login` does not exist
on the player port. Guards: `GET` cannot act (405), no Origin 403, the player origin
403, bad CSRF 403, unlisted action 404. Controls: stop, start (ready in about 3 s),
start while running, restart, form stop redirects, bounded logs. Map: unknown map 400;
switching to `nzp_warehouse` restarts the game on it, then the previous map is restored. Password: available to the owner,
never embedded in the page. Rotation: a signed-in player with an **open game
WebSocket** is disconnected (socket closed at once), the old session gets 401, the old
password is refused, the new one works, the game is ready again. Sign-out ends the
session.

### Player port checks (`check_gateway.py`)

`/` redirects to `/auth/login`; release files, launcher script and `/api/status` deny
without HTML; owner and unknown paths (`/api/start`, `/admin/`, `/login`,
`/api/password/reveal`, `/.env`, path traversal to the manifest, …) are 4xx; the
WebSocket upgrade without a session is 401. After sign-in: cookie attributes as above,
launcher and status (with `release_tag`), every release file byte-identical to the
image manifest with the right content types, upgrade refused for a foreign Origin and
for a missing or different release tag (403), accepted with `fteqw` (101). Logout
needs CSRF and ends the session.

### Process and network checks (inside the container)

- Processes and owners from `/proc`: tini and the supervisor as root; Nginx as 10004,
  the auth app as 10002, the owner app as 10003, `nzportable64` as 10001; all children
  `CapEff 0`, no supplementary groups.
- The game process maps `/opt/nzp/lib/nzp-reuseaddr.so` and has
  `LD_PRELOAD=/opt/nzp/lib/nzp-reuseaddr.so`.
- Listening TCP: `0.0.0.0`/`::` 8080 and 8081, and `127.0.0.1:27500` only while the
  game runs; no UDP sockets.
- After a container start, `state.json` is `inactive` and port 27500 is closed until
  Start.

### Privacy checks

Repeated on the fixed tree and image `2f1295ac24c3`, with the same results.

- `grep` of the whole working tree (not only tracked files) for the original host's
  names, tailnet values, personal names and e-mail addresses, and host home paths:
  no matches outside generic code (a build-stage `/home/builder` and the stripping of
  proxy identity headers).
- Build context (`COPY . /ctx` with this `.dockerignore`): exactly the 45 allowlisted
  files.
- Image: `docker history` and the exported filesystem (`/opt`, `/usr/local`,
  `/usr/share/doc/nzp-coop`, `/etc`) contain none of those values; no tests in
  `/opt/nzp/app`; image environment holds only `PATH`, `PYTHONDONTWRITEBYTECODE`,
  `LANG`.
- Container logs show password sources ("set from NZP_OWNER_PASSWORD(_FILE)",
  "generated", "kept") but never values.

## Test-first record

| Change | RED | GREEN |
|---|---|---|
| Port of the web apps (password sign-in, control socket, origin lists, plain HTTP) | 96 tests, 32 failures + 10 errors | 96 OK |
| `Service.signal` shadowed the `signal` module (crashed at first SIGTERM in the container) | new `test_main` import/environment test failed | renamed to `send`; container stops cleanly |
| Duplicate wasm MIME type warning; "owner signed out" logged on first start | 3 failures | 20 OK |
| Health check passed while Nginx could not reach the apps under `cap_drop: ALL` (setgid bit dropped without `CAP_FSETID`) | 4 failures + 3 errors | 58 OK; live negative check above |
| Rotation defects from review (next section) | web: 1 failure; supervisor: 8 failures | web 99, supervisor 72 OK |
| Owner hash written before the owner session key | 1 failure with the old order | 73 OK |
| Launcher header said "Player sign in" to signed-in players | 1 failure | 100 OK; it now says "Sign out" (to the page with the sign-out button) |
| Passwords with spaces at either end (second review) | 3 failures + 1 error | web 101, supervisor 77 OK |
| A rotation whose game restart was refused (start limit) still reported "a running game is restarting" | supervisor: 4 errors (no testable rotation step); web: 1 failure | web 102, supervisor 81 OK |

## Review findings and fixes

| Finding (independent review) | Regression test, failing first | Fix |
|---|---|---|
| A sign-in whose password check overlapped a rotation got a session signed with the **new** key: the old password still produced a valid session (real-HTTP reproduction: 303, then 200) | `test_a_sign_in_overlapping_a_rotation_gets_no_lasting_session` (rotation injected between password check and reply): `/auth/check` 204 instead of 401 | the auth app reads the hash and key once per request and signs with that copy |
| Rotation replaced two files one after the other: a failure between them left the new hash active beside the old plaintext copy, the owner's Show password was wrong, and a restart reported "kept" | `test_rotation_is_all_or_nothing_whichever_step_fails` (each file-system step failed in turn), repair and migration tests: 8 failures | one set directory per password, made active by renaming one symlink; repair at start |
| (second review) The config accepted passwords with spaces at either end, but the new consistency check stripped the stored copy: re-applying the same variable signed players out on every start, and a legacy pair with such a password was "repaired" (password discarded). The owner panel's Show also stripped it. | config, storage and reveal tests: 3 failures + 1 error | such passwords are refused at config time (spaces inside are kept); stored copies are read with only their final newline removed |
| (found while verifying fix-2) When the game restart after a rotation was refused by the start limit, the supervisor still replied plain "done" and the panel said "a running game is restarting" while the game stayed stopped | `RotationTests` with a fake game whose start is refused, and `test_rotation_says_when_the_game_could_not_start_again`: 4 errors + 1 failure | the rotation step is a separate function; its reply carries `restart_error`, and the panel says the game did not start again and why |
| (found while fixing) An owner password change replaced the hash before the session key | `test_an_interrupted_owner_change_has_signed_owners_out_and_is_applied_again`: fails with the old order | key first, then hash |

Both reviewer reproductions were re-run on the fixed tree: the in-process race now
ends with 401; the partial-rotation script no longer reaches its injection point (the
second rename no longer exists), so the same failure was injected at the new commit
rename (old set stays active, no leftovers) and just after it (new set active,
consistent, restart reports "kept").

## Harness changes made while verifying

The browser scenarios came from the original host-specific harness and were made
generic (origin, password file, container and browser paths from the environment;
readiness read with `docker exec`; owner actions through `nzp-ctl`). Beyond that:

- s3 now expects the lobby to stay up and show **Offline** while the owner has the game
  stopped (in a container only the game stops; the site stays up), instead of a
  reconnecting site.
- On this software-rendered host, idle players are downed in round 1 within about a
  minute, ending the match (Game Over) before some scripted steps. s1 and s2 therefore
  poll the server's player count instead of fixed 17–18 s sleeps, s1's in-game
  screenshots moved to s5, and s2/s4 ran with 640×400 viewports (five SwiftShader
  engines at 1200×800 overloaded the 8-core host). Earlier failing runs, all traced
  to this, are not counted above.
- Each scenario waits for an empty lobby first and exits non-zero on any failure.
- s2's last step (a closed tab frees a match slot) needs the match to last about a
  minute after everyone spawns. In one review run on Warehouse, Game Over came 8 s after
  the tab closed and the step timed out. s2 now checks first that the next match is on
  Nacht der Untoten, and if Game Over still comes first it fails that step as "not
  observed" instead of timing out; it never counts it as passed. `check_owner.py` puts
  the previous map back after its map test.
- s3 assumed Alice is host after the auth app restarts. The restarted app rebuilds
  the lobby from browsers checking in again, so whoever checks in first is host (the
  glossary's "in the lobby longest"); in the second review run Bob was, and s3 failed
  on that assumption. That run stays recorded as failed. s3 now requires Alice playing,
  Bob gathering and not Ready, and exactly one host, whichever player it is.
- The game refuses more than 6 starts in 5 minutes. Running `check_owner.py`, s1 and
  s2 back to back used that allowance, so s3's start was refused and s3/s4 failed (s5
  waited on a stopped game and was stopped without a result). Those runs are kept as
  evidence and not counted; s3–s5 were run again after the window had passed.

## Unit test speed-up (after fix-3)

The unit suites spent most of their time hashing passwords: the supervisor's
credential tests made real 600000-iteration PBKDF2 hashes (about 0.2 s each), and the
web tests made a fresh hash of the same few fixture passwords in every `setUp`. Two
test-only changes, no application change:

- `nzp_supervisor/tests/test_credentials.py` hashes with 1000 iterations for the
  duration of the module. The new `HashCostTests` checks that the production setting
  is still `pbkdf2:sha256:600000` with one real hash; it fails if that setting is
  lowered (checked by lowering it in a separate run: exit 1).
- `web/tests/test_apps.py` hashes each fixture password once (`fixture_hash`) and
  reuses it; `test_lobby.py` uses the same helper. Every sign-in still verifies a real
  hash.

Equivalence, from the syntax trees of the test files before and after: 183 tests kept
with identical bodies (693 assertion calls in both), none removed, one added; only
module setup, `setUp` methods and helpers changed.

Same host, Python 3.13.5, `PYTHONDONTWRITEBYTECODE=1`, three runs each (unittest's
reported time):

| Suite | Before | After |
|---|---|---|
| Web | 102 tests OK in 6.46–6.47 s | 102 tests OK in 3.34–3.35 s |
| Supervisor | 81 tests OK in 19.52–19.57 s | 82 tests OK in 3.32–3.38 s |

## Choosing checks

`verification/lanes.py` picks the checks a change needs from the changed paths and
records what each one cost (its own tests: `verification/tests/test_lanes.py`; the
browser harness's `wait.mjs` has `verification/tests/test_wait.mjs`, which the
verification suite runs with `node --test`). The launcher's unit tests,
`verification/tests/test_launcher_*.mjs`, run in that suite too, so a `launcher/` script or
markup change selects it.

```
python3 verification/lanes.py select --git-diff origin/main
python3 verification/lanes.py select --paths web/lobby.py docs/architecture.md
python3 verification/lanes.py select --baseline <candidate>/MANIFEST.json   # or a sha256sum listing
python3 verification/lanes.py fast --git-diff origin/main --summary fast.json
python3 verification/lanes.py fast --baseline <candidate>/MANIFEST.json --summary fast.json
python3 verification/lanes.py integration --candidate --steps s5                  # one command, below
python3 verification/lanes.py integration --container <name> --steps s1 s2 --summary run.json
python3 verification/lanes.py build --tag nzp-coop:<tag> --summary build.json --log build.log
python3 verification/lanes.py summarize fast.json run.json build.json --bytes receipt=<file>
```

- **Risk tiers (`low`, `standard`, `high`) and explainability:** `select` classifies every
  changed path and status into a risk tier and emits `risk`, `reasons`, per-input
  `decisions`, and explicit `dependencies` (`integration_order`, `scripted_fixtures`,
  `separate_runs`, `manual_checks`, `requires_image_for_integration`). Mixed changes
  escalate to the highest risk present and take the union of required checks.
  - **`low`**: docs-only (`*.md`, `docs/`, `assets/`, `.gitignore` — no lanes), pure unit
    test changes (`web/tests/`, `nzp_supervisor/tests/`, `verification/tests/`,
    `build/tests/` — only that suite), shipped notice files (`NOTICE.md`, `LICENSE` —
    image only), and isolated non-multiplayer harness helpers (`layout.mjs`,
    `screenshots.mjs`, `geometry.mjs`).
  - **`standard`**: targeted runtime, UI presentation, fixture, compose, or single-check
    changes that avoid the full multiplayer suite when safe:
    - Owner panel (`web/admin.py`, `web/admin_static/*`): `supervisor` + `web` unit
      suites, `image`, and `owner` + `screenshots` (avoids `s1`–`s10`).
    - Launcher presentation assets (`launcher/*.css`, `*.png`, `*.svg`, `*.webp`,
      `*.ico`): `web` unit suite, `image`, and `gateway` + `s5` + `screenshots` (plus
      manual `layout.mjs` reminder; avoids `s1`–`s4`, `s6`–`s10`).
    - Verification fixtures (`web/fixtures.py`): `supervisor` + `web` unit suites,
      `image`, and scripted `s9` with its explicit `s9-fixtures.json` dependency (off in
      production; avoids the other 12 integration steps).
    - `compose.yaml` / `.env.example` (`compose` check), `check_gateway.py` (`gateway`),
      `check_owner.py` (`owner`), `s9-fixtures.json` (`verification` + `s9`),
      `acceptance.mjs` (`verification` + `s10`), and single `s<n>.mjs` scenarios.
  - **`high`**: auth/session/WebSocket (`web/auth.py`), player/lobby/supervisor runtime
    (`web/*`, `nzp_supervisor/*`), launcher logic/markup (`launcher/launcher.js`,
    `launcher/index.html`), engine/container/build/pins (`game/*`, `container/*`,
    `build/*`, `pins/*`), policy files (`verification/lanes.py`,
    `verification/candidate.py`, `verification/browser-runtime/*`, `Dockerfile`,
    `.dockerignore`, `.github/workflows/*`), shared browser harness (`lib.mjs`,
    `wait.mjs`), unknown or traversal/absolute paths, and ambiguous git statuses (`T`,
    `U`, `X`, `B`, or unrecognized). All retain conservative safety coverage.
- **Git diff input (`--git-diff REV`):** reads `git diff --name-status -z -M <rev> --`,
  evaluating deletions (`D`) and **both** old and new paths of renames/copies (`R`, `C`)
  so moving a high-risk file into `docs/` still retains high-risk coverage. Ambiguous
  statuses (`T`, `U`, `X`, `B`) escalate to `high` with all lanes; malformed output or
  flag-like revisions exit 2. Limitation: `--git-diff` sees tracked git diffs only; use
  `--baseline` when untracked files must also be detected.
- **Deliberate policy changes from the earlier flat selector:**
  - *Narrowings*: `launcher/*.css|*.png|*.svg|*.webp|*.ico` previously matched
    `launcher/*` (12 integration steps including all 10 multiplayer scenarios) and now
    selects `gateway`, `s5`, and `screenshots` (3 steps). `web/fixtures.py` previously
    matched `web/*` (all 13 integration steps) and now selects `s9` (1 scripted step) plus
    both unit suites and `image`.
  - *Hardenings*: `verification/lanes.py` previously ran only the `verification` unit
    suite and now selects `high` risk with all 4 unit suites plus `node-check` and
    `py-compile` (including `ast.parse` of `verification/lanes.py` itself). `Dockerfile`
    and `.dockerignore` now also run all 4 unit suites. `.github/workflows/*` is now an
    explicit `high`-risk `ci-policy` rule retaining full coverage. Path traversal
    (`docs/../web/auth.py`), absolute paths, and empty paths fail conservatively to
    `high` risk with all lanes instead of matching `DOCS`.
- **Fast lane** (seconds): the unit suites the paths reach, `ast` parsing of
  `lanes.py` and the checker/candidate scripts, `node --check` on the browser scenarios.
  `fast` prints `complete: true` only when every fast step exited 0 **and** no `image`,
  `compose`, or `integration` work remains in `still_required`; a passing fast run with
  pending heavier lanes always reports `complete: false`.
- **Image, compose, integration** (minutes): printed as still required; `build` and
  `integration` run them and record the time, exit code and, for builds, cached and
  executed steps.
- **Docs-only rule:** Markdown files, `docs/`, `assets/` and `.gitignore` select `low`
  risk and nothing else: no tests, no build, no container. `NOTICE.md` and `LICENSE` are
  copied into the image, so they select an image check only. A path no rule knows selects
  `high` risk and everything.
- `build/` and `pins/` also select the build suite (`build/tests`: map pins, the map
  repack and the release layout); a change under `build/tests/` selects only that suite.
- A change to `launcher/` should also run the container-free layout check by hand
  (`layout.mjs`, below); no lane runs it (listed in `dependencies.manual_checks`).
- A tracked file deleted from the working tree counts as changed. Any other error
  reading a file stops the selection.
- `integration --container NAME` runs the browser steps with `NZP_CONTAINER=NAME`. If
  `NZP_CONTAINER` is already set to another container, it stops before doing anything.
- **Start budget:** the game refuses more than 6 starts in 300 s. `integration` runs
  steps in a fixed order (start the game if stopped, gateway, s1, s2, s4, s5, s11, s12,
  s6, s7, s8, s9, s10, s3, screenshots, owner) and, before a step that starts the game (s6, s7, s8 and s3
  one start each, s10 two, `check_owner.py` six), waits until the supervisor's own count
  (`nzp-ctl status`: `starts_in_window`) leaves room. s3 does the same itself. Neither
  queries the game. A wait is reported (`lanes: start budget: ... waiting`) and recorded
  as the step's `budget_wait_s`; only a wait longer than `--budget-timeout` fails.
- Each summary labels its numbers: `measured` in that run, `historical` copied from an
  earlier record, `estimate`, or `unavailable` (provider token usage and billing are
  not visible to these tools and are always listed as unavailable).
- Runs of a step with another harness, viewport (`VW`/`VH`) or capture mode
  (`NZP_CAPTURE`) are separate variants in a summary, not retries of each other;
  `integration` records the viewport and capture mode it ran a browser step with.

### Full-server scenario (`s12`)

`python3 verification/lanes.py integration --candidate --steps s12` fills the server with
real browser clients. It reads the player limit from `readiness.json` (8 by default), opens
one client more than the limit, and checks that:

- every client up to the limit spawns, with distinct engine user ids and a full roster;
- the extra client sees `Match full` and the lobby refuses its drop-in;
- when a player leaves, the extra client takes the free slot and the leaver sees `Match full`.

At more than four players the other clients render at 320x200, because software WebGL
cannot keep nine larger ones running. The judgements are pure functions in `multiplayer.mjs`,
tested by `test_harness_defects.mjs`.

### Game connection and Reconnect

Run `python3 verification/lanes.py integration --candidate --steps s11` for two
real browser engines. It checks clean play, delayed downstream frames arriving in
order, catch-up on the same connection, a closed socket, manual Reconnect into
the same match, and a match that ends while the remote player is disconnected.

For a connection report, evaluate `nzpConnectionTrace()` in the browser console.
The trace holds the latest 60 samples from the current game and the previous
game page in that tab, if available. Each sample includes the count and most
recent timing of incoming WebSocket messages, the timestamp and progression of
the world snapshot FTE selected to render, and any unexpected close code.
Browser timings are milliseconds from that page's time origin. `lagMs` measures
the increase over the best snapshot offset observed for that world. The trace
contains timing data and codes only.

### Comparing in-game performance

`verification/perf/` measures one build against another. It is run by hand; no lane starts it.

1. `server_harness.py start --out DIR` starts a throwaway server named `nzp-perf-bench`.
   Add `--bind 192.168.1.20` to let another computer on the LAN join.
2. `companion_bot.mjs` plays as the host, and `client_probe.mjs` joins and records frame
   times, packet timing and input delay. Their settings are listed at the top of each file.
3. `server_harness.py monitor` records the server's CPU, memory and TCP figures. It never
   queries the game's status.
4. `server_harness.py stop --out DIR` keeps the log and removes the container, volume and passwords.
5. `compare.py baseline.json candidate.json` prints the difference for each measurement.

### One-command candidate runs (`integration --candidate`)

From a clean checkout, with Docker, Git, Node and npm on `PATH`:

```
python3 verification/lanes.py integration --candidate --steps s5
python3 verification/lanes.py integration --candidate --steps s5 --fixtures <file.json>
```

`verification/candidate.py` does the whole run and exits 0 only if every step and
every scenario check passed (it can also be run directly with the same options):

1. Checks its prerequisites and names each missing one with what it is for; exit 2.
2. Installs the browser runtime pinned in `verification/browser-runtime/`
   (`package-lock.json`: an exact playwright-core with its integrity hash) with
   `npm ci` into `verification/out/browser-runtime/`, then the headless Chromium that
   version pins, into the same directory (`PLAYWRIGHT_BROWSERS_PATH`). Both are reused
   while the pin is unchanged. It never looks for a browser elsewhere: inherited
   `CHROME`, `PLAYWRIGHT_CORE`, `PLAYWRIGHT_BROWSERS_PATH`, `NZP_CONTAINER` and
   `LAUNCHER_JS` are dropped from the scenarios' environment.
3. Builds the image as `nzp-coop:candidate-<12 hex>`, named after the Dockerfile and the
   `.dockerignore` build context's contents, or reuses that tag when it exists.
4. Starts it as `nzp-candidate-<run>` with Compose's hardening, its own volume, player
   and owner ports on free loopback ports (`http://127.0.0.1:<port>`), and random
   passwords written with mode 0600 to the run directory and mounted read-only as
   `NZP_*_PASSWORD_FILE`. Waits for `nzp-ctl status` and `/healthz`.
5. Runs `lanes.py integration --container nzp-candidate-<run>` with the steps, so the
   usual order and start-budget wait apply (a new container starts with an empty
   window). `gateway` and `owner` run too: the harness copies `/opt/nzp/manifest.json`
   out of the candidate into the run directory (`docker cp`) and sets `NZP_GATEWAY_ARGS`
   and `NZP_OWNER_ARGS` to this container's loopback ports and origins, its password
   files and that manifest, with records in the run directory. `owner` runs without
   `--map` and `--rotate`.
6. Keeps the evidence, removes the container, its volume and the password files, and
   (unless `--keep-profiles`) the browser profiles.

Everything lands in `verification/out/candidate/<run>/` (ignored by git):
`summary.txt` and `summary.json` (pass/fail, per-step exit, time and budget wait,
per-scenario check counts and failed check names), `harness.log`, `runtime.log`,
`build.log`/`build.json` when it built, `scenarios.log`, `lanes.json`, each scenario's
`<scenario>.json`, `gateway.json`/`owner.json` and `manifest.json` for those checks
(they write a record only when every check passed; a failing check's assertion is in
`scenarios.log`), screenshots, `<scenario>-<browser>.log` (every console line plus
`NAVIGATED`/`LOADED` records, kept by `lib.mjs`), `container.log`, and
`supervisor/` (`nzp-ctl status`, `readiness.json`, `state.json`, `map.json`: the
supervisor's own records, never a game query).

The first scenario is **s5**: two players reach Game Over, return to the Lobby and go
into the next Match.

**Adding a scenario:** write `verification/lobby-browsers/<name>.mjs` with `lib.mjs`'s
`Client`, record each check as `{name, ok, detail}` and write
`{results, elapsed_s}` to `${OUT}/<name>.json` (a missing, empty or malformed record
counts as a failure), set `process.exitCode = 1` on any failed check, and close every
client in `finally` so its log is kept. Then add the name to `BROWSER`, `ORDER` and
`STARTS` (the supervisor starts it causes) in `lanes.py`, and a selection rule if it
is not `s<digit>.mjs`.

**Verification fixtures** (`web/fixtures.py`) exist only in a candidate run given
`--fixtures`: the file is mounted read-only and named by `NZP_VERIFICATION_FIXTURES`,
which the supervisor passes to the web apps only when set. The Dockerfile, Compose and
`.env.example` never set it (tested), and a named file that is missing or invalid stops
the player app instead of being ignored. Settings, all optional:

```json
{"countdown_seconds": 2, "ballot_seconds": 3,
 "preparation": [{"delay_s": 4, "result": "ok"}, {"delay_s": 0.5, "result": "failed"}]}
```

`countdown_seconds` and `ballot_seconds` take 0.5 to 60. `preparation` scripts the
results (`ok`, `failed`, `start_limit`) of the next preparation attempts in order, each
after its delay, so a later attempt can finish before an earlier one; past the script
the real preparation runs. A scripted attempt is never sent to the supervisor: once its
delay has passed, the player app publishes its result to the Lobby the way the supervisor
publishes progress (`ok` marks the running game ready for that selection and attempt
without changing its map; `failed` and `start_limit` a failed preparation; the result
that arrived last wins). A failure with no delay is answered as an immediate refusal.
The Lobby applies all three settings. Different-map playback always uses the real game.

A scripted scenario (`lanes.SCRIPTED`: s9) carries its own fixture file and runs alone:
`python3 verification/lanes.py integration --candidate --steps s9` mounts
`verification/lobby-browsers/s9-fixtures.json` (unless `--fixtures` names another), and
the harness refuses it together with other steps. The scenario reads the file its
container runs with (`NZP_FIXTURES_FILE`) and exits 2 without it, so it can never make
real preparations restart the game.

### Browser harness settings

- `VW`/`VH` set the player viewports, default 640×400. s5's two players and
  `screenshots.mjs` use 1200×800 for the pictures they exist to take. Five
  SwiftShader engines at 1200×800 overload an 8-core host (see above).
- `NZP_CAPTURE`: `acceptance` (default) keeps the pictures a scenario exists to
  produce (s5's gameplay and card pictures, `screenshots.mjs`) and failure pictures;
  `failure` keeps only failure pictures; `all` also keeps the progress pictures of
  every step.
- Waits are on conditions, not fixed sleeps, except where the delay is the thing under
  test: s3's 20 s outage and s4's download-abort delay stay.
  - s3 waits for start budget before the owner's start, then for the restarted
    login/lobby app to answer `/healthz` (it used to sleep 6 s). Each request in that
    wait is cut off at the wait's deadline, so a request that never answers cannot
    stall it (`wait.mjs`).
  - s2 waits up to 5 s for Cara's page to show "3rd in line" (it used to read it once).
  - `screenshots.mjs` waits for an empty lobby before joining as Alice.
- Each scenario's JSON has `elapsed_s`.

### Launcher layout (`geometry.mjs`, `layout.mjs`)

`geometry.mjs` measures the rendered launcher after `document.fonts.ready`: the page
must not scroll sideways (`scrollWidth <= clientWidth`), the map or night art must stay
inside the viewport, and every line of the map caption (label, title, author) must be
rendered, 8 px clear of the viewport edges, inside the art and its clip-path, and must
not touch the tagline, the page title or the top bar.

- s5 applies it to the real lobby after Game Over: 1200×800 with the card shown, and
  390×844 with the card shown and hidden.
- `layout.mjs` needs no container. It serves this checkout's `launcher/` files to
  headless Chromium with a stubbed `/api/lobby` answer (two players after a Game Over,
  the last-match card shown). It checks the map art with the card shown and hidden, and
  the night art, at 390×844 and 1200×800 plus neighbouring phone, tablet and desktop
  sizes (`LAYOUT_WIDTHS` overrides them). It writes `layout.json` and a picture of each
  failing state (of every state with `LAYOUT_SHOTS=1`) to `NZP_OUT`. `LAYOUT_PARTS`
  (`layout,game,caption,switch`, all by default) runs only some of its parts.

```
PLAYWRIGHT_CORE=... CHROME=... NZP_OUT=<dir> node verification/lobby-browsers/layout.mjs
```

Its `mapchoice` part covers the Host's next-map control at 390×844, 1200×800 and
320×800: it fits without sideways scroll, is reached from Ready with Tab, keeps the
Host's arrow-key pick and focus across two polling updates, sends the choice with Enter,
then shows "Preparing" and "Waiting for" the map title in the title and banner, shows a
choice made during a live Match as "Next match:" the map in the Match panel with the picker
still offered, and every Tab stop keeps a visible focus ring.

Its `recovery` part covers the failure and start-limit status at the same widths: the
Host's page and another player's show "Couldn’t prepare" the map or "Server start limit
reached. Try again in a few minutes." in the banner with no sideways scroll; only the Host
gets Retry (at least 44 px high), reached with Tab from Set map, keeping focus across two
polling updates with a visible focus ring; Enter sends one retry, the page shows
"Preparing" the map again and focus moves to the map picker.

s6 (one game start, run after s5) is the browser check for the next map: two players
Ready, the Host changes the map with the keyboard in the Countdown's last second, both
pages show "Waiting for" the map once the deadline passes during preparation, the order,
Host and Ready stay as they were, and both enter on the new map in Join line order
without pressing Play again, after the supervisor's evidence shows that map for a
selection on a new run. The release needs a second co-op map. It leaves the game on that
map; s3's owner start returns it to the owner's choice.

The `ballot` part of `layout.mjs` covers the map ballot at the same widths: both candidates fit the
controls column where the Last match link was, with the picture where there is one, the
Last match scores stay below the squad roster, a vote is cast with Enter and changed with
Space from the keyboard alone, the vote (aria-pressed and "Your vote") and focus survive
two polling updates, and every candidate has a visible focus ring.

s7 (one game start, run after s6) is the browser check for a map staged during a live
Match: both players play, the Host steps back to the Lobby, chooses another map (shown as
"Next match:", while the supervisor's evidence keeps the old run and map and has no new
preparation), and drops back in. Both reach Game Over. While it reads the supervisor's
`readiness.json` every 0.3 s (a file read, never a game query), every read that ended
before both pages logged `[launcher] back to the lobby` (less 0.25 s) must show the old
run still ready and no preparation asked for, with at least three reads during the Game
Over display. Both then press Ready and enter the staged map on a new run in Join line
order, keeping their places and Host. Its samples are kept in `s7.json`.

s8 (at most one game start, run after s7) is the browser check for the ballot: two
players Ready open it, both vote from the keyboard (Bob changes his vote), both pages mark
and count the votes, the ballot closes on its deadline with places, Host and Ready kept,
and both enter on the winner in Join line order without pressing Play again, after the
supervisor's evidence shows the winning map for a new selection. It prefers a candidate
other than the running map, so the release needs a second co-op map.

Since a start signal on an unsettled map opens the ballot, s1–s7 first settle the map
already running (`keepRunningMap` in `lib.mjs`: the Host picks it, the supervisor reuses
the run, no game start); s3 does so again after the owner's restart drops the selection,
and s5 before its second match. s7's second Match needs no settling: the staged choice is
its map.

s9 (scripted, no game start, run alone) is the browser check for recovery: the Host's
choice fails, both pages show "Couldn’t prepare" and the map title, only the Host gets
Retry, the Join line is held with places, Host and Ready kept; Retry, reached with Tab and
sent with Enter, succeeds and the still-valid start signal starts the Countdown. Then the
Host chooses another map and the first again; the superseded choice's completion arrives
first and starts nothing, the latest one starts the Countdown. Both players turn Ready off
before any Countdown ends, so nobody enters the real game.

s10 (two game starts, run after s9) is the spec's end-to-end acceptance check for the next
Match on a different map. Two browser profiles join in a recorded order (Alice, then Bob;
Alice is Host) and play a Match on the running map to Game Over. Then twice, first with the
map chosen by the Host's picker during the ballot (which ends it at once), then with the
map settled by the next ballot:

- both pages finish showing Game Over (about four seconds each) while every read of the
  supervisor's `readiness.json` (every 0.3 s, a file read) still shows the old run ready
  and no preparation asked for; the first changed read comes after both have left;
- both press Ready; the roster's places, Host and Ready are recorded, and every view on
  both pages during "Preparing", "Waiting for" and the Countdown keeps them;
- both pages name the selected map while it is prepared, and the supervisor's evidence
  (state `ready`, the map, a new 16-hex selection, a new run) is published after the
  choice and stays the same until the first page is released;
- the Join line connects Alice, then Bob, each page reloading once by itself for the
  Match; the join form shows only while that reload resumes the player (from the reload
  until 5 s after it navigates: unloading the old page took up to 16.5 s on this host);
- in the game, each player's own engine console, typed as text input, answers `mapname`
  with the selected map and `users` (the engine's own scoreboard) with both players. Three
  shots and a reload (`r`) lower the reserve ammunition (`echo $ammo`), which only happens
  when the server applies that player's input. The shots come from a key the player binds
  to `+attack` in the same console. A click on the canvas takes the pointer lock and the
  full-window view, and after that this host answered the console 15–34 s late. The
  supervisor's published player list names both players on that map.

The judgements live in `acceptance.mjs` and are unit-tested on recorded examples by
`verification/tests/test_acceptance.mjs` (run by the verification suite). An idle player
is downed within about a minute, so each player's control check starts the moment that
player is in. The Host's map has to end in Game Over before the ballot cycle can start, and
not every catalogue map does (`weapon_test` has no zombies). So the Host picks
`nzp_warehouse` when it is offered (`S10_HOST_MAP` overrides it), and the ballot, whose
winner can be any map, comes last. Whether each player can see the other's character on screen is not checked
by machine. The two gameplay pictures each player's page takes are kept as evidence.

Layout fix, test first (headless Chromium; Impact and Trebuchet MS were not installed, so
the fallback fonts rendered; `document.fonts.status` was `loaded` in every check):

| Run | Stylesheet | Result |
|---|---|---|
| `layout.mjs`, before the fix | original | 12/42. At 390×844, card shown and hidden: `scrollWidth 394 > 390`, the map caption ran to the screen edge and the title overlapped the tagline. At 1200×800: `scrollWidth 1213 > 1200`, the art 13 px past the edge. The same faults at 360–430, 640, 760, 761–1024 wide; 1280–1440 passed. |
| `layout.mjs`, after the fix | fixed | 42/42 |
| Image build (`lanes.py build`) | fixed | 0; 31 of 43 steps cached, the test stage ran (web 102, supervisor 82 tests) |
| `lanes.py integration`, isolated container on 127.0.0.1: gateway, s1–s5, screenshots | fixed | 0; gateway 40 checks, s1 16/16, s2 11/11, s3 7/7, s4 7/7, s5 16/16 (13 + the three layout checks), 5 pages |

The fix keeps the art inside the page margin (it bleeds 53 px only from 1250 px wide,
32 px below that, 14 px on phones) and, up to 760 px wide, puts the map caption in the
flow above the copy instead of over it.

### Launcher themes (prototype)

Five selectable themes, all dark: `dust` Dust Grid (the default), `optic` Night Optic,
`dossier` Dossier, `signal` Signal Room and `briefing` Cold Briefing.

- **Switching:** a native `<select id="theme-select">` in the header switches between
  them. It sits outside `#actions` and is not a submit button.
- **Paint only:**
  - A theme sets `<html data-theme>` tokens, type family, texture and decoration. Colour
    tokens drive every text colour, so contrast holds in every theme.
  - Switching changes only that attribute, `meta[name=theme-color]` and localStorage
    `nzp-theme`. Only a listed name is applied or stored.
  - Switching makes no lobby request and no re-render, and touches no session state.
- **Removed text:** the tagline under the header and the night-art caption are gone,
  with no replacement. The empty `.eyebrow` element stays, because `geometry.mjs`
  measures it, and it keeps one line's height.
- **Checks:**
  - Unit tests: `LauncherThemeTests` in `web/tests/test_apps.py`.
  - Browser: `layout.mjs`, which now runs for every theme (`LAYOUT_THEMES` narrows it,
    and `THEME_SHOTS=1` also writes `theme-<id>-{lobby,joined}-<w>x<h>.png` at 390×844
    and 1200×800). Per theme it covers:
    - geometry.mjs's rules;
    - a geometry lock against the first theme (top bar, copy column, card, name field,
      Join button, art box and clip-path);
    - a whole header (no wrapping or cut parts);
    - the same game-view size, normal and filled;
    - dark surfaces;
    - a 3 px focus ring on every control;
    - contrast floors (4.5:1 for small text, 3:1 for large text and focus rings).
  - The swap check, at 390×844 and 1200×800, as a visitor (name typed, card hidden) and
    as a joined host (countdown running):
    - It walks the select with the arrow keys, then selects every theme twice with the
      mouse.
    - The typed name, focus, roster, actions, card state, countdown and sessionStorage
      stay as they were. In localStorage only `nzp-theme` changes.
    - No lobby request is sent and nothing in the page body changes.
    - The choice survives a reload.

Results (headless Chromium 158, playwright-core from the T3 runtime, stubbed lobby on a
fake origin, no container; only DejaVu fonts installed, so the fallbacks rendered):

| Run | Result |
|---|---|
| `LauncherThemeTests`, before the launcher change | 41 failures in 14 tests |
| `LauncherThemeTests` all-dark check, before Dossier was reworked as a dark theme | `test_every_theme_is_dark` and the scheme check failed for `dossier` (`light`) |
| `layout.mjs`, before the launcher change | every layout check failed (`theme not applied`); the swap check stopped (no `#theme-select`) |
| `layout.mjs` header check, before the header fix | failed at 360×780: "Sign out wraps" |
| Unit suites after | web 117 (102 + 15 new), supervisor 82, verification 34; all OK |
| `layout.mjs` after (5 themes × 42 layout states, 10 game-view, 20 focus/contrast, 4 swap, 1 unknown-value fallback) | 245/245 |
| Geometry against the pre-change page (12 states: map and night art at 360–1280 px) | `dust`, `optic`, `signal` and `briefing` place every measured box exactly as before. `dossier` keeps every left edge and width; only vertical positions move, because its serif display type wraps the title onto more lines. |

Not run: the image build and the integration steps that `lanes.py select` lists for
`launcher/` (gateway, s1–s5, screenshots). They need a built image and a running
container.

#### Atmosphere refinement (second reference)

A second owner-supplied lobby screenshot is used only as style inspiration. It is not
in the repository, and nothing from it is copied: no branding, layout, labels, map art,
logos, icons or marks. Its cues are added as paint only, in `launcher/style.css`.
`index.html` and `launcher.js` are unchanged.

- **Fog:** each theme's new `--fog` token is a grey. It adds a low haze, a thin light
  shaft and a lighter sky to `.map-art::after` and `.hero-art::after`, under the
  existing edge fades, so the caption area stays dark. The page background gets a faint
  bloom of the same grey. Every `--art-filter` now removes colour first and lowers
  contrast (≤ 1.05). The existing map and night art are the only pictures, and no URL
  was added.
- **Map preview frame:** `.map-art::before` draws a translucent `--frame` line 16 px
  inside the art, fading out towards the copy, with the caption inside it. Up to 760 px
  wide, it frames the caption block. Each theme has its own frame: solid in Dust Grid,
  Signal Room and Cold Briefing, dashed in Night Optic, double in Dossier.
- **Vertical emphasis:** a 2 px `--spine` stroke runs down one edge of the card and
  fades out. It is on the left in Dust Grid, Night Optic and Signal Room, and on the
  right in Dossier and Cold Briefing, where the folder edge and film edge already use
  the left side.
- **One warm highlight:** `--active` is a warm amber in every theme, including the
  green Night Optic. Only your own roster row uses it, for its marker and tint.
- **Roster slots:** every row is a faint slot, with its marker in one column just
  outside the text. Status figures use tabular numerals. The theme variants are
  scanlines in Night Optic, dashed rules in Dossier, teal channel markers in Signal
  Room and a centred cold band in Cold Briefing.
- **Quiet footer:** a faint band under the rule, tabular figures, and the divider and
  "About NZP" arrow in `--dim` instead of the accent. All words are unchanged.

No box moves. `layout.mjs` can now prove this: `LAYOUT_BOXES_SAVE=<file>` records the
box of every shown element in the page body (and the page size) per theme and state, and
`LAYOUT_BOXES_FROM=<file>` fails a state where anything differs by more than 0.5 px.

Results (the same headless Chromium 158 and stubbed lobby, no container, DejaVu
fallback fonts):

| Run | Result |
|---|---|
| `layout.mjs` on the unchanged launcher, `LAYOUT_BOXES_SAVE` (the baseline) | 245/245; 210 states, 18,480 element boxes saved |
| The same baseline compared with itself (`LAYOUT_BOXES_FROM`, `dust` and `dossier`) | 65/65 (deterministic) |
| `LauncherAtmosphereTests` (7 new), before the stylesheet change | 13 failures and 13 errors in 7 tests |
| Unit suites after | web 124 (117 + 7 new), supervisor 82, verification 34; all OK |
| `lanes.py fast --paths` (the four changed files) | 0; `unit:web` and `node --check` on all ten harness files |
| `layout.mjs` after, with `LAYOUT_BOXES_FROM` the baseline, `LAYOUT_SHOTS=1`, `THEME_SHOTS=1` | 245/245 in 115.9 s. No element box or page size differs from the baseline in any of the 210 states. The 10 game-view, 20 focus/contrast, 4 swap and 1 fallback checks also passed. 230 pictures were written (210 layout states and 20 theme pages). |

Screenshots were inspected by eye at 1200×800, 390×844 and 360×780, in every theme,
for the lobby and joined pages and for the night-art fallback. These are pictures of a
stubbed page in headless Chromium. They are not evidence about the container runtime.

Known visual limits:
- The stub's map picture is one flat colour, so the fog, shaft and frame were seen only
  over that colour and over the CSS night art. The real map pictures come from the game
  data at runtime and were not available offline.
- Only DejaVu fonts were installed.
- Up to 760 px wide, the frame surrounds only the caption, because the map picture
  there is a faded backdrop behind the title.

Not run, because each needs a built image and a running isolated container: the image
build and the `lanes.py integration` steps that `lanes.py select` lists for these paths
(gateway, s1–s5, screenshots).

#### Review fixes: map caption contrast and keyboard focus

Two review findings, both reproduced in `layout.mjs` before any stylesheet change:

- **Map caption on phones:** up to 760 px the whole `.map-art` box had `opacity: .6`,
  which faded the caption with the picture. A new check measures the caption as the
  screen shows it. It takes two screenshots, one with the caption hidden and one with
  each caption part's text box filled with its own colour, and requires 4.5:1 at every
  pixel. The art is now dimmed by a 40 % `--bg` inset shade on `.map-art::after`, so
  the caption keeps its full colour. The 8 px "NEXT MATCH" label also failed at desktop
  width in Dossier and Cold Briefing. It now uses a new per-theme token,
  `--caption-accent`. That token equals `--accent-hover` in Dust Grid, Night Optic and
  Signal Room, and is a lighter tint of the same hue in Dossier (`#ed9d92`) and Cold
  Briefing (`#ff8f85`).
- **Keyboard focus:** the focus check ran only with `body.in-game` set, which hides the
  lobby, so no lobby control was ever checked. It now presses Tab from the top of the
  page, separately in the lobby and in the game view. Every control the view shows must
  be reached, and every Tab stop needs `:focus-visible` and an outline of at least 2 px
  with 3:1 contrast. This found the game canvas: it is a Tab stop with `outline: none`.
  It now draws a 3 px `--focus` ring inside its own edge.

| Run | Result |
|---|---|
| `layout.mjs` on the unchanged launcher, with the new checks | 231/265. All 20 focus/contrast checks failed: the caption was faded at 390×844 (composited worst 1.87:1, Dossier label), and lobby controls were never checked. 14 caption checks failed: every theme at 390×844, plus the label at 1200×800 in Dossier (3.76) and Cold Briefing (4.04). |
| The same, with the Tab-based focus check | 231/265. The lobby passes. The game canvas fails in every theme: `focus outline none`. |
| `layout.mjs` after, `LAYOUT_BOXES_FROM` a baseline saved on the unchanged stylesheet, `THEME_SHOTS=1` | 265/265. No element box or page size moved. Lowest caption contrast: 5.26:1 (Dossier label, 390×844). The floor stays at 4.5. |
| Unit suites after | web 125, supervisor 82, verification 34; all OK |
| `lanes.py fast --paths` (stylesheet and `layout.mjs`) | 0 |

Limit: the stub map picture is one flat colour. The caption figures hold for that picture
only. Real map art, which can be lighter behind the caption, was not measured. Not run:
the image build and `lanes.py integration` (no container was built or started).

#### Review follow-up: caption over bright art, focus rings with alpha

Two follow-up findings on the fixes above:

- **Caption contrast was measured over one dark picture at two sizes.** The caption check
  now runs at all 14 sizes (360–430 phones, 640, both sides of the 760 px breakpoint, and
  desktops), joined and as a visitor. `LAYOUT_WIDTHS` narrows it, for example to
  `390x844,1200x800` for a quick run. Each case uses three flat stub pictures: the dark one
  (74, 62, 48), white and yellow (255, 240, 0). White is the brightest possible backdrop.
  Yellow is there because some themes' art filters shift hue. The screenshot that captures
  the background now makes only the caption text transparent instead of hiding the whole
  caption, so a backing the caption paints counts as background. On the stylesheet before
  this follow-up the dark-picture values were unchanged by this probe. Fix: `.map-caption`
  gets an opaque `var(--bg)` plate, feathered by a `0 0 14px 8px var(--bg)` shadow. This is
  paint only: no padding and no box change. The text therefore keeps its page contrast over
  any picture. The art keeps its own dimming.
- **The focus check dropped the outline's alpha.** A 3 px outline in the focus colour at
  alpha 0 would pass. The computed check now composites the outline colour at its alpha,
  times every ancestor's opacity, over the surface. It also reads `color(srgb …)` values
  and fails a colour it cannot read. A rendered check was added: for every Tab stop it takes
  two screenshots, with and without outlines, and requires the pixels in the outline's band
  to change by 3:1 over at least the area of a 2 px line around the control. Once per theme
  and key size, the same Tab walk runs against three counterexamples, and every stop in the
  lobby and the game view must be flagged:
  - transparent: the focus colour at alpha 0, which both checks must flag;
  - faint: the focus colour at 15 %, which both checks must flag;
  - clipped: the element's own `clip-path: inset(50%)`, which the rendered check must flag.

| Run | Result |
|---|---|
| Offline RED, `test_the_map_caption_has_its_own_opaque_backing` | FAIL: `.map-caption` has no background |
| `layout.mjs` RED on the unchanged stylesheet and the old focus check, `LAYOUT_PARTS=game,caption` | 170/480. Caption: 140/140 dark pass, with the same figures as the earlier final run (lowest 5.20). 0/140 white and 0/140 yellow pass. Lowest: 1.53:1 (Dust, white). Counterexamples: 0/30 pass, because the old check accepted every transparent, faint and clipped ring. Game view and real focus/contrast: 30/30. |
| New focus check, stylesheet unchanged, `LAYOUT_PARTS=game` | 60/60. Every counterexample is flagged by the expected checks. Real rings: lowest computed contrast 9.86:1. Smallest rendered margin: 682 px changed against 600 needed (Signal Room theme select, game view, 1200×800). |
| Caption sweep after the plate, `LAYOUT_PARTS=caption` (run twice; the two `layout.txt` files are identical) | 420/420. The lowest figure is the same over all three pictures: Dust 8.28, Night Optic 9.95, Dossier 8.66, Signal Room 8.76, Cold Briefing 8.30 (390×844, joined). |
| `LAYOUT_PARTS=layout,game,switch`, `LAYOUT_BOXES_FROM` the baseline saved before the previous fix, `THEME_SHOTS=1` | 275/275. The 210 layout states show no element box or page-size shift. Also passed: 10 game views, 20 focus/contrast checks, 30 counterexamples and 5 switch/fallback checks. The theme pictures show the five themes still distinct. |
| Unit suites after | web 126, supervisor 82, verification 34; all OK |
| `lanes.py fast --paths` (stylesheet, `layout.mjs`, `test_apps.py`, this file) | 0 |

Limits:

- The bright pictures are synthetic flat colours. No real map picture was used.
- The theme pictures were taken over the dark stub only.
- On the game canvas the ring is drawn inside the canvas. Here it was measured against the
  empty canvas, not against gameplay imagery, so no contrast claim is made for a running
  game.
- The rendered check covers the outline only; other focus styling, such as a field's
  border colour, is not credited.

Not run: the image build and `lanes.py integration`.

### Harness timing, before and after

One isolated container (image `env01-adc0cf512c9c`, ports on 127.0.0.1, own volume),
the same host, harness from candidate `adc0cf512c9c` ("before") and the changed
harness ("after"). All numbers are measured wall time from `lanes.py`, in seconds:

| Step | Before | After | Note |
|---|---|---|---|
| s1 | 67.1, 16/16 | 46.3, 16/16 | fewer pictures |
| s2 | 69.7, 11/11 (`VW=640 VH=400`) | 65.7, 11/11 (second run) | first run after: 10/11, Cara read once before her page updated; now a condition wait |
| s3 | 91.3, 6/6 | 61.2, 7/7 (second run) | `/healthz` wait instead of 6 s; adds a check that the app restarted; first run after: 5/6, it polled `/auth/healthz`, which the player port does not publish |
| s4 | 103.0, 7/7 (`VW=640 VH=400`) | 102.0, 7/7 | no improvement: download delays dominate |
| s5 | 135.9, 13/13 | 134.3, 13/13 | no improvement: gameplay until Game Over dominates |
| screenshots | 63.4, exit 1 | 18.8, 5 pages (second run) | run right after s5, both harnesses failed with "That name is taken" (s5's closed tabs still held Alice); after now waits about 13 s for the empty lobby |

The first "before" s2 and s4 runs used the old default viewport (1200×800) and failed
(s2 5/7 after a player never got in, s4 7/8); they are kept, not counted. Pictures
written by the passing s1–s5 runs: before 23 files, 8.2 MB; after 5 files, 1.7 MB
(s5's acceptance pictures). `screenshots.mjs` writes its 5 pages either way.

## Responsive Dispatch lobby

The lobby now fills the available viewport with its original Dispatch palette,
scanlines, backdrop, borders, font families and map art. The shell uses a dynamic
viewport minimum height; its content uses bounded fluid gutters instead of the
1600 px outer and 1080 px inner caps. Wide windows keep the three panels; at
75 rem and below the roster moves below the controls, and at 45 rem and below
the panels stack. The footer follows the content when a short window needs to
scroll. Controls and text use relative sizing; the name form, title, header and
footer can wrap when text is enlarged.
Wide score tables scroll within the Last match panel so complete numeric values
stay in separate cells at large text sizes.

`layout.mjs` adds a `responsive` part (included by default). It resizes the same
page from 320 px through 3840 px, including breakpoint neighbours and a 960×540
CSS viewport representing a 1920×1080 window at 200% browser zoom. It checks the
shell and footer coverage, panel positions, usable control sizes, no horizontal
scroll, and preservation of the typed name, focus and Dispatch theme. It repeats
at DPR 1 and 2, requiring identical CSS geometry, and checks 200% preferred text.
At 320 px, both visitor and host views also check the brand, title, Start now
containment and multi-digit scores with enlarged text.
The effective zoom viewport and enlarged text are modelled; these are not tests
of a physical display or browser zoom controls.

Test-first evidence: on the original stylesheet, all 12 initial viewport/DPR
checks failed. At 1920×1080 the shell was 1600×699, the content started at x=420,
and Join was 37 px tall. The final combined browser run passes 172/172:
34 responsive/Dispatch, 42 layout, 12 game/focus and 84 caption checks, with
source fingerprints matching the final stylesheet. The fast lane passes its
112 web tests and Node syntax checks; the rebuilt image passes 112 web and
82 supervisor tests. Live resize checks against that image pass at 390, 960,
1280, 1920 and 3840 px, with its served CSS hash matching the checkout.

Runtime checking exposed an s5 assumption: it required every connected player to
have exactly one down. A player arriving after the spawn window can wait for the
next round, and `GameOver_Report` in `game/game-over.patch` includes that player's
zero stats. The responsive image repeatedly passed 15/16 s5 checks, failing only
that assumption; an original-stylesheet comparison passed 16/16. s5 now waits
for both downloads before Ready and checks complete numeric stats for both named
players in both browsers, with at least one actual down. Counterexamples for
all-zero, duplicate, missing and malformed stats are rejected. The return to
lobby, keyboard, card geometry and next-match checks are unchanged.
The corrected final-image s5 run passes 16/16 and all five screenshot captures
complete. The initial implementation also passed the full gateway, s1–s5 and
screenshots integration lane.
Results and screenshots are kept under ignored `verification/out/` paths.

## Next-Match acceptance (s10)

Each run used `python3 verification/lanes.py integration --candidate --steps s10` on image
`nzp-coop:candidate-e245c5bb7a97`, built from integration/spec-8 at 5985c0f (the scenario
files are not in the image). Each run had its own container with an empty start window, so
no budget wait was needed (0 s). It used three starts: the first start, then one per
preparation. Output is in `verification/out/candidate/<run>/`.

| Run | Exit | Checks | Result |
|---|---|---|---|
| six runs before `20261214-100946` | 0 | — | A throwaway probe in place of s10, used to find the engine commands the checks read (`users`, `mapname`, `$ammo`) and how to type them (text input; a key-down reaches the engine twice). Not the scenario; not counted. |
| `20261214-100946-1c607b` | 1 | 17/24 | Kept as failed. The engine writes `\rConnected`, which the Join line check missed. Game Over on `b1oodv4` came before the control checks finished. In the Host cycle, evidence for the same map published in an earlier Match was counted. The reload's join form was counted as a rejoin. |
| `20261214-101533-9b9067` | 0 | 24/24 | Ballot → `hangar`, Host → `ndu` |
| `20261214-102444-542ec1` | 1 | 23/24 | Kept as failed. The join form showed as the reload navigated, 16.5 s after the page logged it, outside a grace counted from the log line. |
| `20261214-103014-db22e5` | 1 | 22/24 | Kept as failed. After the click that fired, Bob's console answered too late, and Game Over on `nzp_warehouse` came first. |
| `20261214-103602-fa0750` | 1 | 12/13 | Kept as failed. The ballot chose `weapon_test`, which has no zombies, so its Match never reached Game Over within 360 s. |
| `20261214-104458-2e4add` | 0 | 24/24 | Host → `nzp_warehouse`, ballot → `4all` |
| `20261214-104957-648ea8` | 0 | 24/24 | Final run, on commit f578e00: Host → `nzp_warehouse`, ballot → `lexi_house` |

Lanes selected for the full spec change, run on the same tree:

| Check | Command | Exit | Result |
|---|---|---|---|
| Unit suites | the three `unittest discover` commands in `AGENTS.md` | 0, 0, 0 | web 185, supervisor 113, verification 68 tests (the last includes the node tests) |
| Fast lane | `lanes.py fast --paths <this change>` | 0 | verification suite and `node --check` on every scenario |
| Image | `lanes.py build --tag nzp-coop:s10-check` | 0 | 42 of 43 steps cached. The test stage ran in this session's first candidate build from the same inputs: web 185, supervisor 113 tests OK |
| Layout | `layout.mjs` with the pinned runtime from `verification/out/browser-runtime/` | 0 | 229/229, all parts |

## Community maps (issue 23)

Five community maps are pinned in `pins/artifacts.json` and repacked into
`nzp/map-<name>.pk3` by the build. Runs used `lanes.py integration --candidate` on this
branch; output is in `verification/out/candidate/<run>/` and `verification/out/maps/`.

| Check | Run or command | Exit | Result |
|---|---|---|---|
| Unit suites | the four `unittest discover` commands in `AGENTS.md` | 0 | web, supervisor, verification (with the node tests) and build (29 tests: map pins, repacking, `client.json`, retries, the download store) |
| Fast lane | `lanes.py fast --paths <this change>` | 0 | all unit suites and the compile checks |
| Real repack | `build_maps` against the pinned `game.pk3` | 0 | no stock file replaced; the same pk3 hashes as the image build (repacking is deterministic) |
| Gateway + s10 | `20261215-124721-386c0b` | 0 | gateway 56/56 (`client.json` and each map pk3 protected, `nzp/map-..%2fx.pk3` refused); s10 24/24, Host → `nzp_kinodertoten`, ballot → `town`, both players' engines reported each `mapname` and reached Game Over |
| s10, Host → `TR2_Manor` | `20261215-125230-d24e48` | 0 | 24/24 |
| s10, Host → `tink_HarvestFestival` | `20261215-125639-9abf51` | 0 | 24/24 (mixed-case name: readiness now compares case-insensitively) |
| s10, Host → `derriese` | `20261215-130038-24778a` | 0 | 24/24 |
| Final branch, gateway + s10 | `20261215-132210-710dd5` | 0 | gateway 56/56, s10 24/24 (Host → `nzp_warehouse`, ballot → `nzp_warehouse2`). The changed fetch step reran with the download cache in 9.4 s, and the release id matched the first build's (`webgl-7f04e065-fte-f68a2b5-maps-876412f9.qc-08751d54.r249529537`) |
| Layout | `layout.mjs` | 1 | 228/229: one Tab focus-ring check failed. `main` fails one focus-ring check of the same kind on the same machine (228/229), so it is not caused by this change |

The first candidate build spent 950 s fetching: an Internet Archive download stalled until
its 60 s read timeout. A later build fetched everything in 27 s. Two changes followed:

- A map download that fails (timeout, connection error, short file) is tried three times.
- Downloads are kept by SHA-256 in the `nzp-downloads` BuildKit cache mount. Proof: after
  a pin-file edit invalidated the fetch step, a rebuild whose fetch step had no network at
  all (`RUN --network=none`, release API check skipped) verified every client file, all
  five maps and both engine archives from the cache in 8.3 s. `--no-cache` and
  `--no-cache-filter` give the step an empty cache mount, so they always download.

## Private artifact export and receiver

Verification screenshots live under ignored paths (`verification/out/`) and never enter
Git or the Docker build context (`.dockerignore` allowlist). When a caller has no native
private read-only binary download handle (only upload-only thread attachments, browser
inspection tools, and read-only `t3_thread_read`), two non-runtime utilities transfer
PNG or WebP captures fail-closed:

- **`verification/artifact_export.py`** (read-only on source files):
  - `manifest` emits one compact JSON object with strict allowlisted keys
    (`type`, `version`, `name`, `source`, `media_type`, `width`, `height`, `size`,
    `sha256`, `parts`, `max_part_b64_chars`).
  - `part --part K` emits one compact JSON object per 1-indexed part, each bounded to at
    most `6800` base64 characters (`MAX_PART_B64_CHARS = 6800`).
  - `export-json` writes a portable `{"manifest", "parts"}` JSON bundle (`0600`) for
    offline tests.
  - `derive-webp` derives a readable WebP from an existing PNG via the pinned Playwright
    browser `<canvas>` (`toDataURL('image/webp', quality)`) and verifies the decoded
    dimensions match the source without modifying the source PNG.
- **`verification/artifact_receive.py`** (fail-closed):
  - Live mode (`--thread-id ... --receipts-dir ... [--after-position N] [--expected-source S]`)
    discovers only the exact read-only `t3_thread_read` tool via stock Hermes registry dispatch
    (`tools.mcp.manager.discover_mcp_tools(allowed_mcp_names=[mcp_name])` and
    `tools.registry.registry.dispatch`), saves exact unmodified raw responses to the private
    receipts directory (`0700` dir, `0600` files), unwraps stock `{"result": "<json>"}`
    dispatch envelopes (failing closed on error or unknown wrappers), validates `threadId`/
    `sourceThreadId`/`runId`/`itemId`/completed `command_execution` exit-0 framing, reassembles
    strictly contiguous `textOffset`/`nextTextOffset` slices ending with a terminal `null`, and
    rejects upstream `[Earlier output truncated]` markers even when `textTruncated` is `false`.
  - Portable mode (`--from-json`) validates the same manifest allowlist, optional pinned
    `--expected-source`, part count, base64 canonical encoding, byte size, SHA-256, PNG/WebP
    header dimensions (and optional Pillow decode when installed), then writes atomically
    (`0600`) with path traversal and symlink refusal, leaving no files on failure.

## Risk-based verification selection

`verification/lanes.py` now emits explainable `low` / `standard` / `high` risk tiers,
per-path `decisions`, top-level `reasons`, explicit `dependencies` (integration order,
scripted fixtures, separate-run requirement for `s9`, and manual `layout.mjs` reminders),
and `--git-diff <rev>` input parsing (covering deletions, both old and new paths of
renames/copies, and conservative escalation on ambiguous statuses or traversal paths).

### Test-first record (risk-based selection)

| Change | RED | GREEN |
|---|---|---|
| Risk tiers, explainable decisions/dependencies, `--git-diff` parsing (deletions, both rename sides, ambiguous statuses), path-traversal safety, policy hardening, `fast` `complete` flag | `python3 -m unittest discover -s verification/tests -t .`: 91 tests, 16 errors (1.043 s) | 92 tests OK (1.070 s); all 4 unit suites (459 tests) + `py-compile` + 16 `node --check` files OK via `lanes.py fast --git-diff origin/main` |
| Review finding: reject truncated NUL-delimited `git diff --name-status -z` missing trailing NUL | `test_malformed_git_name_status_raises_value_error`: 1 failure (`ValueError not raised` on `b"M\x00docs/a.md"`) | 92 tests OK; full `lanes.py fast --git-diff origin/main` OK (`complete: true`) |

### Measured checks on this branch

| Check | Command | Exit | Measured result |
|---|---|---|---|
| Baseline unit suites (before edits) | `web/tests`, `nzp_supervisor/tests`, `verification/tests`, `build/tests` | 0 | 201 OK (4.324 s), 129 OK (15.437 s), 76 OK (1.023 s), 37 OK (0.032 s) |
| Fast lane on branch diff (`high` risk: `verification/lanes.py` policy) | `python3 verification/lanes.py fast --git-diff origin/main --summary verification/out/fast-risk-verification.json` | 0 | 459 unit tests OK (`build` 0.091 s, `supervisor` 15.820 s, `verification` 1.161 s, `web` 4.575 s), `py-compile` 0.032 s, 16 `node --check` files 0.020–0.028 s each; `still_required`: none; `complete: true` |
| Candidate `gateway` check (`20261220-005728-9c46e9`) | `python3 verification/lanes.py integration --candidate --steps gateway --summary verification/out/gateway-candidate.json` | 0 | Reused `nzp-coop:candidate-bc158ca0f97b`; `ensure-running` 0.241 s, `gateway` 56/56 in 1.499 s (total steps 1.740 s; one-time Chromium runtime provisioning ~95 s cached in `verification/out/browser-runtime/`) |
| Candidate scripted `s9` fixture check (`20261220-005922-e893c6`) | `python3 verification/lanes.py integration --candidate --steps s9 --summary verification/out/s9-candidate.json` | 0 | Reused `nzp-coop:candidate-bc158ca0f97b` and browser runtime; mounted `s9-fixtures.json`; `ensure-running` 5.182 s, `s9` 12/12 in 30.216 s (total steps 35.398 s, wall 40 s) |

### Selector and verification cost comparison (measured vs limitations)

- **Selector CLI overhead (measured):** 45.7–50.9 ms across 12 representative
  `lanes.py select` scenarios (Python startup + rule evaluation).
- **Avoided integration steps for deliberate `standard`-risk narrowings:**
  - `launcher/style.css` / `launcher/*.png`: reduced from 12 integration steps
    (`gateway` + `s1`–`s10` + `screenshots`) to 3 (`gateway`, `s5`, `screenshots`) plus
    manual `layout.mjs` reminder — avoids 9 multiplayer browser scenarios.
  - `web/fixtures.py`: reduced from 13 integration steps to 1 scripted step (`s9`,
    measured 35.398 s steps / 40 s wall with cached image and browser runtime) — avoids
    12 unrelated integration checks while preserving fixture coverage.
- **Added fast-lane cost for deliberate policy hardening:**
  - `verification/lanes.py`: previously ran only `verification/tests` (~1.1 s); now runs
    all 4 unit suites + static checks (measured 22.0 s total in `lanes.py fast`).
- **Limitations:** the full 13-step integration suite was not re-run on this branch
  because no image-included runtime files changed (the candidate image tag
  `nzp-coop:candidate-bc158ca0f97b` is identical to `origin/main`), so savings in total
  multiplayer wall-clock minutes are inferred from the step counts above and earlier
  per-scenario records rather than a fresh full-suite rerun on this commit.

## Fast PR checks (GitHub Actions)

`.github/workflows/pr-checks.yml` runs on every pull request. It validates the Compose
file, then runs `lanes.py fast --git-diff <base>..HEAD`: the unit suites and syntax checks
the diff needs. Image and browser checks do not run there; the output lists them under
`still_required`, so run those locally before merging.

## Not verified

- **Reverse proxies and HTTPS beyond an isolated test**: two isolated TLS proxy tests
  ran, both with the reviewer's own Nginx container and a self-signed certificate for
  `example.com`, on an internal Docker network with no host-published ports.
  - On `2f1295ac24c3` *(review, fix-3)*: 30/30 checks passed: certificate and host
    name; Secure, HttpOnly, SameSite=Strict, host-only cookies and relative redirects
    on both sign-ins; owner dashboard without either password; each cookie refused on
    the other origin; forged proxy identity headers grant nothing; CSRF and Origin
    checks on owner controls, password reveal, player sign-in and lobby; authenticated
    game status and protected JS/WASM over TLS; a WSS upgrade with the current
    release, and refusal of foreign, missing or `null` Origin, stale or missing
    release and missing session; `X-Forwarded-For` and `X-Real-IP` ignored from an
    untrusted peer, a forged leftmost entry not trusted, the client address taken
    from `X-Forwarded-For` through a listed proxy (recursively), and `X-Real-IP`
    alone never replacing it.
  - Earlier, during the first independent review: 10 checks passed against the
    reviewer's own independent rebuild of the source as it was before the rotation
    fixes (tagged `nzp-coop:sol-review`), not the `nzpdock-test` instance.

  Not tested: the README's Nginx, Caddy and Tailscale examples, a publicly trusted
  certificate, and access through a proxy from another machine.
- **Access from another machine**: all checks ran on the Docker host itself, against the
  private address above. Reachability from a LAN or VPN peer was not tested.
- **Real browsers with GPUs, Firefox, Safari, mobile devices**: only headless Chromium
  with software WebGL.
- **Other architectures**: only linux/amd64 was built and run; nothing else is supported.
- **`read_only: true`** root filesystem: not tried, so not documented.
- **Community maps in long games**: each map was played by two headless players to Game
  Over on round 1 only. Not tried: Kino der Toten's teleporter with two players, Croft
  Manor's ending, and Town's performance in late rounds.
- **Long-running behaviour**: no soak test; each instance ran for minutes to tens of
  minutes.
- **Upgrade from older releases**: only the in-place upgrades between this work's own
  images (above) were tested.
