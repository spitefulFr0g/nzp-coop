<img src="assets/icon.svg" width="64" height="64" alt="">

# NZP Co-op

A self-hosted, browser-played co-op server for [Nazi Zombies: Portable](https://github.com/nzp-team)
(NZ:P) on the FTE engine, in one Docker image. Players sign in with one
password, pick a game, gather in its lobby, and play in their browser (WebGL). The owner
starts and stops the game, picks the map and manages the player password from a
separate owner panel.

- **Player port** (container port 8080): sign-in, the game picker (`/`), the Zombies lobby (`/nzp/`), game files and the game connection.
- **Owner port** (container port 8081): owner sign-in and the owner panel. Publish it only where the owner can reach it.
- The container itself speaks plain HTTP. HTTPS is the recommended setup for anything beyond your own machine; it comes from your reverse proxy or tunnel in front (see below).
- The game itself listens only inside the container; browsers reach it through the player port's `/socket` WebSocket after signing in.

**Platform:** linux/amd64 (x86_64) only. The pinned NZ:P server binary and the
QuakeC compiler used at build time are x86_64 builds; the build stops on any other
architecture. ARM hosts (including Apple Silicon without emulation) are not supported
and have not been tried.

## Screenshots

Captured from a local test server. The players and match results are example data.

| Lobby | Map vote and last match |
| --- | --- |
| ![Lobby with three example players, one marked ready, and Nacht der Untoten as the next map](docs/screenshots/lobby.jpg) | ![Lobby during a map vote between two maps, with example results from the last match](docs/screenshots/map-vote.jpg) |
| Players gather, mark themselves ready, and the host can set the next map. Example data. | Once everyone is ready, the squad votes on the next map. Example data. |

| In the game | Owner panel |
| --- | --- |
| ![A match running in the browser, with the example player Rook standing ahead](docs/screenshots/match.jpg) | ![Owner panel with game controls, the player limit, a hidden player password and the chosen map](docs/screenshots/owner-panel.png) |
| The match runs in the browser page. Example data. | The owner starts and stops the game, sets the player limit and picks the map. Example data. |

Game and map artwork in these images belongs to the NZ:P Team and the map authors and is not
covered by this repository's MIT License; see [`NOTICE.md`](NOTICE.md).

## Quick start (Docker Compose)

**From a published release**, download its `compose.yaml` into a new directory.
The file pins one prebuilt image with all 24 maps. Docker downloads about 194 MB
on a fresh host. Installs and restarts need no build tools or Archive.org access.

```sh
docker compose up -d
docker compose exec nzp nzp-ctl owner-password
```

**Offline**, use the same release's `nzp-coop-linux-amd64.tar.gz` and `SHA256SUMS`.
Follow the [offline installation instructions](docs/release-notes.md) to verify,
unpack and load the image. The included Compose file never pulls from a registry.

**From this checkout**, build locally if there is no published release or you are
developing the server. The first build downloads about 147 MB of pinned archives
and client files, including five ZIPs from Archive.org, plus build dependencies.
The build checks the downloads against [the pins](pins/artifacts.json).

```sh
docker compose up -d --build
docker compose exec nzp nzp-ctl owner-password
```

For any method, open `http://localhost:8081`, sign in as the owner, press **Start**,
and press **Show password** to get the player password. Players open `http://localhost:8080`.
To customize settings, copy the release's `env.example` (offline or checkout
`.env.example`) to `.env` beside `compose.yaml` and edit it before startup.

By default both ports are published on `127.0.0.1` only. To let other machines in,
set `NZP_BIND_ADDRESS` to this machine's LAN or VPN address and list the addresses
people will type in `NZP_PUBLIC_ORIGIN` / `NZP_OWNER_ORIGIN`:

```sh
NZP_BIND_ADDRESS=192.168.1.20
NZP_PUBLIC_ORIGIN=http://192.168.1.20:8080
NZP_OWNER_ORIGIN=http://192.168.1.20:8081
```

## Plain `docker run`

```sh
docker build -t nzp-coop:local .
docker volume create nzp-data
docker run -d --name nzp --restart unless-stopped --stop-timeout 30 \
  -p 127.0.0.1:8080:8080 -p 127.0.0.1:8081:8081 \
  -v nzp-data:/data \
  -e NZP_OWNER_PASSWORD_FILE=/run/secrets/owner_password \
  -v "$PWD/owner_password.txt:/run/secrets/owner_password:ro" \
  --security-opt no-new-privileges:true \
  --cap-drop ALL --cap-add CHOWN --cap-add DAC_OVERRIDE --cap-add FOWNER \
  --cap-add SETUID --cap-add SETGID --cap-add KILL \
  nzp-coop:local
```

The capability flags are optional hardening; they are the set `compose.yaml` uses and
the set the verification ran with. Do not use `--user`: the supervisor must start as
root inside the container to prepare `/data` and start each part as its own
unprivileged account (see [docs/architecture.md](docs/architecture.md)).

## Options

All options are environment variables. Each `*_PASSWORD` also has a `*_FILE` form
(for Docker or Compose secrets); set one or the other.

| Variable | Default | Meaning |
|---|---|---|
| `NZP_PUBLIC_ORIGIN` | `http://localhost:<player port>` | Every address players type, as `scheme://host[:port]`, space or comma separated. Sign-in and the game connection are refused from anything else. |
| `NZP_OWNER_ORIGIN` | `http://localhost:<owner port>` | The same for the owner panel. |
| `NZP_OWNER_PASSWORD` | generated | Owner password, 12–256 printable characters, not starting or ending with a space. Applied on every start; changing it signs the owner out. Without it, one is generated once: `nzp-ctl owner-password` prints it. |
| `NZP_PLAYER_PASSWORD` | generated | Player password, 8–256 printable characters, not starting or ending with a space. Applied when its value changes; otherwise the stored one (possibly rotated in the panel) stays. |
| `NZP_TRUSTED_PROXIES` | empty | IPs or networks of reverse proxies whose `X-Forwarded-For` header is trusted (for sign-in rate limits and logs). Nginx in the container takes the client address from that header only when the connection comes from one of these; it ignores any incoming `X-Real-IP` and sets its own for the web apps. Empty: the TCP peer is the client. |
| `NZP_COOKIE_SECURE` | `auto` | `auto` marks session cookies Secure when every configured origin is `https://`; `true`/`false` force it. |
| `NZP_SERVER_NAME` | `NZP Co-op` | Server name shown in game. |
| `NZP_MAX_PLAYERS` | `8` | 1–8 active co-op player ceiling (default `8`). The owner panel includes a persistent **8-player co-op** toggle (on by default; switch off for classic 4-player). Changes apply safely on the next match or next Restart without kicking active players, and never exceed an explicit `NZP_MAX_PLAYERS` limit. |
| `NZP_DEFAULT_MAP` | `ndu` | Map used until the owner chooses another. |
| `NZP_AUTOSTART` | `false` | `true` starts the game with the container. By default the game stays stopped until the owner presses Start. |
| `NZP_PLAYER_PORT`, `NZP_OWNER_PORT` | `8080`, `8081` | Ports inside the container (change the published ports instead, unless you need to). |

Compose-only settings in `.env`: `NZP_BIND_ADDRESS`, `NZP_PLAYER_HOST_PORT`,
`NZP_OWNER_HOST_PORT`.
`NZP_IMAGE` applies only to builds from a checkout.

Wrong settings stop the container at start with one message per problem
(`docker logs`). Passwords are never logged and never passed to the web apps or the
game; prefer the `_FILE` forms, since plain variables show in `docker inspect`.

Each player origin must fit the engine's 63-character server address limit
(`ws://host:port/socket?r=<12 hex>`); the container refuses longer ones.

## Plain HTTP, browsers and what changes over HTTPS

Over plain HTTP from anything other than `localhost`, browsers treat the page as an
insecure context. Everything still works (the game connects with `ws://`), with one
difference: the owner panel's **Copy password** button needs HTTPS or `localhost`, so
it is replaced by a note and **Show password** is used instead. Session cookies are
not marked Secure unless every origin is HTTPS.

Plain HTTP sends passwords and session cookies unencrypted. Use it on networks you
trust (your LAN, a VPN such as Tailscale or WireGuard), or put HTTPS in front.

## Reverse proxies and HTTPS

The container never terminates TLS. Any proxy works if it:

1. Forwards the player site to port 8080 and the owner panel to port 8081, on
   **different origins** (a different host name or port each). Never expose the owner
   port to the public internet.
2. Passes WebSocket upgrades on `/socket` (with `Upgrade`, `Connection` and
   `Sec-WebSocket-Protocol`), with a long read timeout (the game connection lasts the
   whole match).
3. Keeps the browser's `Host` and `Origin` headers.
4. Sends `X-Forwarded-For` and is listed in `NZP_TRUSTED_PROXIES` if you want real
   client addresses. Only `X-Forwarded-For` is read; an `X-Real-IP` from the proxy is
   ignored, because the container's Nginx sets `X-Real-IP` itself for the web apps.

Then list the HTTPS addresses in `NZP_PUBLIC_ORIGIN` / `NZP_OWNER_ORIGIN`.

Nginx example (certificates omitted):

```nginx
server {
    listen 443 ssl;
    http2 on;
    server_name nzp.example.com;

    location = /socket {
        proxy_pass http://127.0.0.1:8080;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection $http_connection;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        tcp_nodelay on;
        proxy_buffering off;
        proxy_read_timeout 1h;
        proxy_send_timeout 1h;
    }

    location / {
        proxy_pass http://127.0.0.1:8080;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        client_max_body_size 16k;
    }
}
```

Caddy example: `nzp.example.com { reverse_proxy 127.0.0.1:8080 }` (Caddy enables
HTTP/2 + TLS and passes WebSockets and `Host` by default).

Tailscale example, tailnet-only HTTPS on this machine's Tailscale name (run on the
host, not in the container; do not use Funnel for the owner port):

```sh
tailscale serve --bg --https=443  http://127.0.0.1:8080   # players
tailscale serve --bg --https=8443 http://127.0.0.1:8081   # owner
# NZP_PUBLIC_ORIGIN=https://<machine>.<tailnet>.ts.net
# NZP_OWNER_ORIGIN=https://<machine>.<tailnet>.ts.net:8443
# NZP_TRUSTED_PROXIES=127.0.0.1
```

### Low-latency deployment tips

- **Prefer direct peer paths over TCP relays.** FTE WebGL transports game state over
  TCP WebSockets (no UDP or WebRTC data channels). Any extra TCP relay hop — such as a
  Tailscale DERP TCP relay or Tailscale Funnel (`TLS-TCP` → relay → Go `ReverseProxy` →
  Nginx → FTE) — compounds TCP head-of-line blocking and adds noticeable RTT and
  jitter compared to a direct LAN address (`http://192.168.1.20:8080`), a direct
  WireGuard/Tailscale peer, or a single-hop TLS reverse proxy. On Tailscale, check
  `tailscale ping` to confirm peers connect directly rather than via DERP.
- **Keep `/socket` unbuffered with low-delay writes.** On an external Nginx proxy,
  enable `tcp_nodelay on;` (so small game packets flush without Nagle delay),
  `proxy_buffering off;`, and long WebSocket timeouts (`proxy_read_timeout 1h;`,
  `proxy_send_timeout 1h;`).
- **Use HTTP/2 + TLS for asset delivery.** Serving the player origin over HTTPS with
  HTTP/2 multiplexes parallel downloads (`game.pk3`, `progs.pk3`, `ftewebgl.wasm`, and
  on-demand map PK3s) and gives browsers a secure context so the launcher can store
  verified assets in `window.caches` automatically (plain-HTTP origins fall back to
  IndexedDB).

These Nginx, Caddy and Tailscale examples are untested documentation. One separate,
isolated TLS proxy test passed on an earlier image (see
[docs/verification.md](docs/verification.md)); it did not use these examples and was
not repeated on the current image.

## Maps

Every co-op map in the pinned NZ:P release is offered, plus five community maps from
the NZ:P [Map Releases](https://github.com/nzp-team/nzportable/discussions/categories/map-releases)
board, each pinned by SHA-256 in `pins/artifacts.json`:

| Map | Name for `NZP_DEFAULT_MAP` | Author |
|---|---|---|
| Kino der Toten | `nzp_kinodertoten` | NZ:P Team and LexiAshe |
| Town | `town` | glitcheking |
| Der Riese | `derriese` | glitcheking |
| Harvest Festival | `tink_HarvestFestival` | DrTinkletits |
| Croft Manor | `TR2_Manor` | F0mx |

Map names are case-sensitive. Browsers download every map once with the rest of the
game files (about 38 MB for these five) and keep them until the release changes. The
community maps state no license, and three are fan remakes of other games' maps: see
[NOTICE.md](NOTICE.md) before giving a built image to anyone.
[docs/updating-nzp.md](docs/updating-nzp.md) says how to add, update or remove a map.

## Running it

```sh
docker compose exec nzp nzp-ctl status            # game state, as the owner panel shows it
docker compose exec nzp nzp-ctl start             # start the game
docker compose exec nzp nzp-ctl stop              # stop the game
docker compose exec nzp nzp-ctl restart           # restart the game
docker compose exec nzp nzp-ctl logs              # recent game output
docker compose exec nzp nzp-ctl rotate-password   # new player password; signs every player out
docker compose exec nzp nzp-ctl owner-password    # the generated owner password, if any
docker compose logs -f                            # everything: supervisor, Nginx, web apps, game
```

- The game is **stopped** whenever the container starts (unless `NZP_AUTOSTART=true`).
  The map choice, both passwords and signed-in sessions survive restarts.
- **Health check** (`nzp-ctl health`): the supervisor answers, and both ports'
  `/healthz` work through Nginx to their web app. It never queries the game: the FTE
  server bans an address for 24 hours after more than 15 status queries in 30 seconds.
  A stopped game is healthy.
- **Stopping** the container stops the game (up to 15 seconds), then the web apps and
  Nginx. Keep `stop_grace_period` / `--stop-timeout` at 30 seconds or more.
- If the game is started more than 6 times in 5 minutes, further starts are refused
  for a while (the panel says so).
- If Nginx, a web app or the supervisor dies, the container exits and your restart
  policy brings it back.

## Data, backup and upgrades

Everything that persists is in the `/data` volume: owner and player password hashes
and session keys, the plaintext player password (for the owner's Show button), the
map choice, the owner's player-limit mode (`8` vs classic `4`), and the game's home
and logs. Back it up while the container is stopped:

```sh
docker compose stop
docker run --rm -v nzp-coop_nzp-data:/data:ro -v "$PWD:/backup" debian:trixie-slim \
  tar -C /data -czf /backup/nzp-data.tgz .
docker compose start
```

**Upgrading a release.** Back up the volume and keep your `.env`. Replace the release
Compose file and run `docker compose up -d`. For an offline upgrade, load the new
archive's image first and use its included Compose file. Keep the same Compose
project name to reuse the volume. Roll back with the previous release's file
and image.

**Upgrading from source.** Pull or edit this repository, then build under a new tag and start it
(`NZP_IMAGE=nzp-coop:<new> docker compose up -d --build`). **Rollback:** start the
previous tag again with the same volume. The volume layout is versioned
(`/data/.layout-version`); an image that expects a different layout refuses to start
with a message rather than converting it silently. Updating the pinned NZ:P files is described in
[docs/updating-nzp.md](docs/updating-nzp.md). There is no self-update mechanism.

## Troubleshooting

| Symptom | Cause |
|---|---|
| Container exits at start with `NZP_...:` messages | Invalid option; each problem is listed. |
| Sign-in page says the request was refused, or the game never connects (403 on `/socket`) | The address in the browser is not in `NZP_PUBLIC_ORIGIN` (exact scheme, host and port). |
| Owner panel buttons return 403 | The owner address is not in `NZP_OWNER_ORIGIN`. |
| Launcher says the game is offline | The owner has not pressed Start (the game is stopped after every container start). |
| `unhealthy` | `docker logs`: a web app or Nginx is not answering. The game's state does not affect health. |
| Players were all signed out | The player password was rotated or changed via `NZP_PLAYER_PASSWORD`. |
| After a rotation the game is stopped | The rotation's restart hit the start limit (6 starts in 5 minutes). Wait a few minutes, then press Start. |

## Development goals

- **Mobile touch support (planned):** touch-friendly controls for phones and tablets.
- **Halo multiplayer and campaign (planned):** an optional add-on that uses your own copy of the game; see [issue #24](https://github.com/spitefulFr0g/nzp-coop/issues/24).
- **GoldenEye support (planned).**

## More

- [Publishing a release](docs/distribution-research.md#publishing-a-release) and the required redistribution checks.
- [docs/architecture.md](docs/architecture.md): how the image works, the data layout and the security model.
- [docs/adr/](docs/adr/): the decisions behind it.
- [docs/verification.md](docs/verification.md): what was tested, with commands and results, and what was not.
- [docs/branch-previews.md](docs/branch-previews.md): isolated, loopback-only disposable branch previews (`verification/preview.py`).
- [GLOSSARY.md](GLOSSARY.md): the words used for lobby, match, owner and so on.

## Licenses

This repository's own code and documentation are under the MIT License
([LICENSE](LICENSE)). The exception is `game/game-over.patch`, which is
GPL-2.0-or-later because it modifies NZ:P's game code.

The MIT License covers this project's own work only. A built image also contains
GPL-2.0-or-later engine and game code (including the modified server game code)
and NZ:P game content under CC BY-SA 4.0, with some assets that are **not free
for commercial use**. Read [NOTICE.md](NOTICE.md) before giving a built image to
anyone.

"Nazi Zombies: Portable" belongs to the NZ:P Team; this project is not affiliated
with them.
