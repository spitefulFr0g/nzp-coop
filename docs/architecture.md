# Architecture

How the NZP Co-op image is put together. The reasons behind each choice are in
[adr/](adr/); words such as lobby, match, owner and Game Over are defined in
[../GLOSSARY.md](../GLOSSARY.md).

## Processes

```
tini (PID 1)
└─ nzp-supervisor            root; Python asyncio; prepares /data and /run/nzp, renders configs
   ├─ nginx                  nzp-web   (10004)  player port 8080, owner port 8081
   ├─ gunicorn web.auth:app  nzp-auth  (10002)  player sign-in, launcher status, lobby, WebSocket checks
   ├─ gunicorn web.admin:app nzp-admin (10003)  owner sign-in and owner panel
   └─ nzportable64           nzp-game  (10001)  the FTE dedicated server, only while the owner has it started
```

- The supervisor is the only root process. Each child starts as its own account with
  no supplementary groups and no capabilities (`CapEff` 0).
- Children's output is prefixed (`[nginx]`, `[auth]`, `[admin]`, `[game]`) and goes
  to the container log. The last 80 lines / 30 KiB of game output are also kept in
  memory for the owner panel and `nzp-ctl logs`.
- If Nginx or a web app exits unexpectedly, the supervisor stops everything and the
  container exits with status 1, so the restart policy applies. The game may stop and
  start without affecting the container.
- On SIGTERM/SIGINT/SIGHUP the supervisor stops the game (SIGTERM, SIGKILL after
  15 s), then the web apps and Nginx, and exits 0.

## Requests

```
browser ──► :8080 nginx ─┬─ /auth/login, /auth/logout ─────────► auth app (unix socket)
                         ├─ /, /nzp/, /launcher/*, /releases/* ► files, after auth_request → auth app
                         ├─ /api/status, /api/lobby* ──────────► auth app (session required)
                         ├─ /socket ── auth_request (session + release tag) + Origin check
                         │             └────────────────────────► game, ws://127.0.0.1:27500
                         ├─ /healthz ──────────────────────────► auth app
                         ├─ /favicon.ico ── the release's nzportable.ico (no session)
                         └─ anything else: 404
owner   ──► :8081 nginx ─┬─ /login (rate limited), / and /api/* ► admin app (unix socket)
                         ├─ /favicon.ico ── the release's nzportable.ico (no session)
                         └─ /healthz ──────────────────────────► admin app
admin app ─► /run/nzp/control.sock ─► supervisor (start, stop, restart, logs, rotate-password, set-player-limit)
auth app  ─► /run/nzp/lobby.sock ───► supervisor (prepare: the Lobby's next map, nothing else)
```

- `/` is the game picker (`launcher/home.html`) and `/nzp/` the Zombies launcher
  (`launcher/index.html`); `/nzp` redirects to it. Signed-out visitors to either go to
  sign-in, which leads to the picker. `/socket` and `/api/*` stay at the root.
- The game listens only on `tcp://127.0.0.1:27500` inside the container, WebSocket
  only: UDP, HTTP, TLS and DTLS are off in the rendered `ftesrv.cfg`. Port 27500 is
  never published.
- Each port forwards only its own session cookie (`nzp_player_session` or
  `nzp_admin_session`) to its app, because browsers share cookies between ports of
  the same host. Proxy identity headers (`Authorization`, `X-Forwarded-User`,
  `Tailscale-User-*`) are removed.
- `/socket` requires a player session, an `Origin` listed in `NZP_PUBLIC_ORIGIN`, and
  `?r=<tag>` naming the release the browser loaded (the first 12 hex digits of the
  SHA-256 of the release id). Cookies are not passed to the game.
- The launcher picks `ws://` or `wss://` from the page's own scheme and takes the
  release tag from `/api/status`, because `crypto.subtle` does not exist on insecure
  (plain HTTP, non-localhost) pages.
- POSTs on both apps require the exact `Origin` and a CSRF token; sign-in on both
  ports is rate limited by Nginx and by the app (10 failures per 15 minutes per
  client address).
- App sockets live in `/run/nzp/{auth,admin}/http.sock`, mode 0770, owned by the
  app's account and handed to Nginx's group by the supervisor once the app listens.

## The control socket

`/run/nzp/control.sock` (root:nzp-admin 0660) takes one JSON request per connection
(at most 4096 bytes) and checks the caller with `SO_PEERCRED`: root and nzp-admin may
use `ping`, `status`, `start`, `stop`, `restart`, `logs`, `rotate-password` and
`set-player-limit`; only root (that is, `docker exec … nzp-ctl`) may use `restart-app`. `nzp-ctl` is the
command-line client.

`/run/nzp/lobby.sock` (root:nzp-auth 0660) is the player app's own socket, served the
same way. Its peer (nzp-auth) may use only `prepare`: `{"cmd": "prepare", "map": <name>,
"selection": <16 hex>, "attempt": <16 hex>, "owner": <epoch>}`, sent when the Lobby settles the next map: a
closed ballot, the only map in the catalogue, or the Host's choice. The auth app has
checked the session and the Origin of the request that settled it, that a direct choice
comes from the current Host and a vote from a gathering member, and that the map is in the
Release's catalogue. A Host choice made during a live Match is staged: the Lobby sends it
only once that Match is over, that is, nobody is in it or listed on the server and every
page Game Over sent back has shown its result and checked in fresh (or the last player has
left). The Lobby's own count is not proof the server is empty: the supervisor still waits
for its own probe, below. The supervisor checks the arguments and the catalogue again,
then answers at once:

- `reused` when the running game is already on that map with the saved effective player
  limit: no restart; the next probe of this run (started after the request) publishes it
  ready for the selection and attempt.
- `preparing`: the game is restarted on that map, and the new run's evidence carries the
  selection and attempt. A server that has been ready is restarted only once a probe
  started after the request finds nobody on it; until then the old game keeps running and
  is probed every 3 s through the shared limiter. The start budget is checked on request
  and again before the running game is stopped.
- an error: `unknown_map`, `not_running` (a stopped game stays stopped),
  `start-limit-hit` or `owner_action` (below).

The auth app waits 3 s for an answer. The supervisor may still be stopping the previous
game when the call times out, so the Lobby keeps the selection dispatched without
recording a refusal. It resends the same request only after 20 s in which neither the
supervisor's published `preparation` nor the running game names the request's selection
and attempt. Each unanswered resend starts another 20 s wait.

One preparation is outstanding at a time and the latest request wins: a superseded one
starts nothing, even when a refusal supersedes it. A repeat of the current selection and
attempt starts nothing new: it gets the first answer, or the failure once that attempt
has failed. `readiness.json` carries the latest request's progress as `preparation`
(`map`, `selection`, `attempt`, `state`: `waiting`, `preparing`, `ready` or `failed`,
with a `reason` on failure). A probe confirms only the selection and attempt bound when
it started, so an earlier attempt's late result cannot complete a retry. A prepared run
that exits or is not ready within the readiness timeout fails for its selection and
attempt and is not restarted; `prepare` with a new attempt (or another map) may then
start the game again, within the start budget.

A crash restart keeps the Lobby's map; an owner start, restart or stop drops Lobby work
and goes back to the owner's choice (`map/choice`, which `prepare` never writes). Each of
those Owner actions first publishes a new fence in `readiness.json`, `owner`: an `epoch`
that only Owner actions move on, and the Owner's map `choice` then (null at boot). `prepare`
carries the epoch the Lobby last saw, and a request from before the latest Owner action is
refused with `owner_action` and starts nothing, so a late Lobby request cannot undo it.

The Lobby takes a new epoch for an Owner action, however its own work stands: it drops its
restart expectation, every preparation it requested (so their late progress and evidence no
longer count), the ballot and the selection, and calls off the start signal and Countdown,
holding new ones until the game shows the change (the run it saw stops or is replaced). A
stopped game stays stopped: the Lobby sends nothing while it is down unless its own
preparation failed, and the supervisor refuses `not_running` to everything but an Owner
Start. When the action brings a different Owner `choice`, that map becomes the Lobby's
selection once the Owner's run of it is ready (it is not prepared again); an action that
keeps the choice leaves the next map to a ballot or the Host. The Owner picker still
restarts a running game at once, a live Match included, and clears a staged Host pick.

## Game lifecycle and readiness

The supervisor publishes the game's state in `/run/nzp/game/state.json`
(`ActiveState`, `SubState`, `InvocationID`, `Result`, `ExecMainStatus`) and
`readiness.json`. A start is *ready* once a WebSocket status query to the game
(over loopback, through a limiter of at most 10 queries per 30 s; FTE bans at more
than 15) reports the expected map. It is probed every 3 s while starting and every
15 s while ready. A start that is not ready within 100 s is stopped and reported as
failed. A run prepared for the Lobby adds `selection` and `attempt` to its
`readiness.json`; the Lobby starts its Countdown (or releases one whose deadline passed
while it waited, "Waiting for" the map) only when the current run's ready evidence shows
the selected map with the latest selection and attempt. A refusal, or published progress
that the latest selection's current attempt failed, keeps the selection (shown as
"Couldn't prepare" the map, or the start-limit message), holds the Join line (even should
that attempt's run turn up ready later) and keeps
places, Host, Ready and a still-valid start signal; the Host's `retry` sends a new attempt
for the same selection, and a new choice a new selection. Progress for any other selection
or attempt is ignored, and a game that is down while the supervisor works on one of the
Lobby's own requests is not taken for an Owner stop or a crash, nor is a new run published
for the latest selection's still-unconfirmed attempt (so it keeps that selection rather than
opening a fresh ballot). More than 6 starts in 5 minutes are refused. The game always runs with the
listener-rebind shim (`LD_PRELOAD=/opt/nzp/lib/nzp-reuseaddr.so`) so a restart can
listen again at once.

The Docker health check (`nzp-ctl health`) never queries the game: it pings the
supervisor and requests `/healthz` on both ports.

## Passwords and sessions

| | Owner | Player |
|---|---|---|
| Set by | `NZP_OWNER_PASSWORD[_FILE]` on every start, or generated once | `NZP_PLAYER_PASSWORD[_FILE]` when its value changes, or generated once, or rotated in the panel |
| Stored as | PBKDF2-SHA256 (600 000 rounds) hash | Hash plus a plaintext copy readable only by the owner app (for Show/Copy) |
| Sessions | Signed cookie, key in the volume; replaced when the password changes | Signed cookie, key stored with the hash; replaced on every change |
| Changing it | Signs the owner out | Signs every player out at once (the auth app re-reads the file on each request) and restarts a running game, closing open game connections |

Each player password, with its session key and plaintext copy, is one *set*: a
directory `player/set-<random>/` written and flushed completely, then made active by
moving the `player/current` symlink with a single rename. That rename is the only
commit, so the old set or the new set is active, never a mix; the apps open both files
through `current`. If a change fails before the rename, nothing changes; sets left by
an interrupted change are removed at the next start, and a set whose plaintext copy
does not match its hash is replaced with a new password ("repaired" in the log).

The auth app reads the player hash and session key once per request and uses that
copy both to check a password and to sign the session it issues. A sign-in that
overlaps a rotation therefore gets a cookie signed with the old key, which is no longer
accepted, instead of a valid session for a password that was just revoked.

The owner's session key is replaced before the owner hash, so a change interrupted
between the two has already signed owners out and is applied again at the next start.

## Data layout

`/data` (the only volume), layout version 1 (`/data/.layout-version`). Volumes from
before the player sets kept `player/credentials.json` and `player/password` directly;
the first start of this image moves a matching pair into a set (sessions survive) and
replaces a mismatched one.

| Path | Owner, mode | Contents |
|---|---|---|
| `owner/password-hash.json`, `owner/session-key` | root:nzp-admin 0640 | owner hash, owner session key |
| `player/current` | symlink | the active player set, `set-<random>/` (root 0755) |
| `player/current/credentials.json` | root:nzp-auth 0640 | player hash and session key |
| `player/current/password` | root:nzp-admin 0640 | plaintext player password |
| `map/choice` | nzp-admin | chosen map |
| `players/limit` | nzp-admin:root 0640 | owner's player-limit mode (`8` or classic `4`) |
| `secrets/owner-password` | root 0600 | generated owner password (only if none was supplied) |
| `secrets/player-variable.json` | root 0600 | hash of the last `NZP_PLAYER_PASSWORD` applied |
| `game/{home,logs,tls}` | nzp-game 0700 | the only places the game can write |

## Image contents

| Path | |
|---|---|
| `/opt/nzp/releases/<release id>/client/` | browser files (engine JS/WASM, `game.pk3`, `progs.pk3`, the community maps' `nzp/map-<name>.pk3`, `default.fmf`, and `client.json` listing what the launcher loads), root-owned, served only after sign-in |
| `/opt/nzp/runtime/` | the game's `-basedir`, root:nzp-game, read-only to the game; `game.pk3`, `progs.pk3` and the map pk3s are symlinks to the release copies (one copy in the image) |
| `/opt/nzp/runtime/nzp/qwprogs.dat` | the modified server game code |
| `/opt/nzp/{release,manifest}.json` | release id, pins, and size + SHA-256 of every file above |
| `/opt/nzp/app/` | `web/`, `nzp_supervisor/`, `launcher/` without tests |
| `/usr/share/doc/nzp-coop/` | `LICENSE`, `NOTICE.md`, `game-over.patch`, `eight-player.patch`, `world-progress.patch` |

The release id names every pinned input, for example
`webgl-7f04e065-fte-f68a2b5-csqc-1f15d830-maps-1a2b3c4d.qc-08751d54.r249529537` (client
commit, engine source, patched client game code hash, the community map pk3s' hashes,
server game code hash, engine release).

The co-op map catalogue is every `maps/<name>.bsp` in `game.pk3`, then in each map
pk3. A name that an earlier pk3 already offers, in any letter case, keeps the earlier
map. The web apps (`web/maps.py`) and the supervisor (`nzp_supervisor/game.py`) apply
the same rule. Map names are 1–32 letters, digits, `_` or `-`, and are case-sensitive.

## Build

Eight stages in the `Dockerfile`:

1. **fetch**: downloads every pinned file and checks size, SHA-256 and, for the GitHub
   files, the git blob SHA-1 and release asset identity.
2. **gamecode**: as an unprivileged user, installs hash-pinned Python wheels, applies
   the patches listed in `game_code.patches` to the pinned QuakeC source,
   compiles server (`qwprogs.dat`) and client (`csprogs.dat`) progs, and requires both
   outputs to match `patched_qwprogs_sha256` and `patched_csprogs_sha256`.
3. **shim**: compiles `game/nzp-reuseaddr.c`.
4. **assemble**: lays out the release and runtime (`build/assemble_image.py`),
   deterministically repacking `nzp/progs.pk3` with the patched `csprogs.dat`.
5. **base**: Debian trixie-slim pinned by digest, Debian's `nginx`, `python3-flask`,
   `gunicorn` and `tini`, and the four accounts.
6. **app**: our code without tests.
7. **test**: runs both unit test suites against the runtime packages; the image does
   not build if they fail.
8. the runtime image.

The build context is an allowlist (`.dockerignore`): only the files the Dockerfile
copies are sent to the builder.
