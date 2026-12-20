# Disposable branch previews

Run an isolated, temporary NZP Co-op instance for any branch or commit without
touching existing deployments, volumes, credentials, or host network settings.

## Quick start

```sh
# 1. Start a fresh loopback-only preview for the current checkout
python3 verification/preview.py start

# 2. Read the freshly generated credentials locally (never paste into chat or PRs)
cat verification/out/previews/<preview_id>/secrets/owner
cat verification/out/previews/<preview_id>/secrets/player

# 3. Inspect running/known managed previews
python3 verification/preview.py list

# 4. Deterministically stop and delete the preview's container, network, volume, and secrets
python3 verification/preview.py stop <preview_id>
```

- **Owner panel:** open the printed `Owner URL` (`http://127.0.0.1:<owner_port>`),
  sign in with the local `owner` secret file, and press **Start** (or pass
  `--autostart` to `start`).
- **Player lobby:** open the printed `Player URL` (`http://127.0.0.1:<player_port>`)
  and sign in with the local `player` secret file.
- **Clean up everything:** `python3 verification/preview.py stop --all` stops all
  live managed previews; add `--purge` to also remove the `metadata.json` and log
  directory under `verification/out/previews/`.

## Isolation and safety guarantees

1. **Unique project and ephemeral data:** each `start` allocates a unique
   `preview_id` and Compose project name `nzp-prev-<preview_id>`, creating a
   dedicated Compose-namespaced volume (`nzp-prev-<preview_id>_nzp-data`) and
   bridge network (`nzp-prev-<preview_id>_default`).
2. **Loopback-only ports:** `compose.preview.yaml` uses `!override` on `ports`
   to bind both container ports (`8080` and `8081`) exclusively to `127.0.0.1`
   on free ephemeral host ports, overriding any ambient `NZP_BIND_ADDRESS`.
3. **Fresh test-only credentials:** each preview generates distinct random
   owner and player passwords under `verification/out/previews/<preview_id>/secrets/`
   (directory mode `0700`, files `0600`), mounted read-only at
   `/run/nzp-preview/secrets/`. `compose.preview.yaml` clears `NZP_OWNER_PASSWORD`
   and `NZP_PLAYER_PASSWORD` so ambient shell secrets cannot leak into a preview.
   Credential values are never written to `preview.env`, `metadata.json`, stdout,
   or Docker labels.
4. **Build context and git exclusion:** `verification/out/` is ignored by
   `.gitignore` and excluded by `.dockerignore`'s allowlist, so preview secrets,
   metadata, screenshots, and logs never enter git or a Docker build context.
5. **Exact source provenance:** every preview records `git_branch`, `git_commit`,
   `git_dirty`, `image_tag`, `image_id`, and `image_how` (`built`, `reused`, or
   `supplied`) in both `metadata.json` and Docker labels. By default `start`
   builds or reuses the exact-input image tag (`nzp-coop:candidate-<12 hex>`)
   matching the current Dockerfile and allowlisted build context.
6. **Capacity defaults:** `--max-players` accepts `1..8` and defaults to `8`
   (matching `compose.yaml`; the owner panel can toggle between 8-player and
   classic 4-player without exceeding the configured ceiling).
7. **Automatic rollback:** if `docker compose up` fails partway or container
   readiness (`nzp-ctl status` plus `/healthz` on both loopback ports) fails,
   `start` captures container logs to `startup-failure.log`, removes all owned
   Docker resources and secret files, and marks `metadata.json` as `rolled_back`.

## Lifecycle ownership and cleanup fencing

`compose.preview.yaml` stamps every preview container, volume, and network with:

- `nzp.preview.managed=true`
- `nzp.preview.id=<preview_id>`
- `nzp.preview.project=nzp-prev-<preview_id>`
- `nzp.preview.branch`, `nzp.preview.commit`, `nzp.preview.dirty`, `nzp.preview.image`, `nzp.preview.image_id`, `nzp.preview.image_how`, `nzp.preview.owner`

`verification/preview.py stop`:

- Refuses any `preview_id` that does not match `^[a-z0-9][a-z0-9-]{0,47}$` and
  derives the project name `nzp-prev-<preview_id>` directly from the ID rather
  than trusting `metadata.json`.
- Refuses tampered or corrupt `metadata.json`.
- Still cleans up owned Docker resources if `metadata.json` was lost, by
  querying Docker labels directly.
- Verifies all three ownership labels (`nzp.preview.managed`, `nzp.preview.id`,
  `nzp.preview.project`) on every container, network, and volume before removal.
  Any resource in the project scope with missing or mismatched labels is left
  untouched and reported as an ownership error.
- Serializes concurrent `start`/`stop` commands with file locks (`fcntl.flock`).
- Never runs `docker system prune`, `docker volume prune`, or `docker network prune`.

## Private remote access (not configured automatically)

`verification/preview.py` never modifies reverse proxies, Tailscale Serve/Funnel,
ACLs, firewalls, or DNS, and never binds non-loopback addresses.

If you explicitly want to expose one loopback preview privately over an existing
reverse proxy or private tailnet Serve route that is dedicated to previews (never
reusing a port already routed to another deployment), pass explicit loopback
ports, origins, and trusted proxy CIDRs:

```sh
python3 verification/preview.py start \
  --player-port 19080 --owner-port 19081 \
  --public-origin https://preview.example.com:8080 \
  --owner-origin https://preview.example.com:8081 \
  --trusted-proxies 127.0.0.1/32
```

Remember the FTE WebGL 63-character server address limit
(`wss://<host>:<port>/socket?r=<12 hex>`) when choosing a private hostname and
port, and never publish the owner port to the public internet.
