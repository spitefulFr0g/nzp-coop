# syntax=docker/dockerfile:1
#
# NZP Co-op: one image with the Nginx gateway, the player and owner web apps,
# the supervisor and the pinned NZP dedicated server. See README.md.
#
# Build:  docker build -t nzp-coop:local .
# Only linux/amd64 (x86_64) is supported: the pinned server binary and the
# vendored QuakeC compiler are x86_64 builds.

ARG DEBIAN_IMAGE=debian:trixie-slim@sha256:8aa5a7bf5a1955bddbe7d74fcdd0b91ab30e74362a8b73af672b0481b35b44a0

# ---- 1. Fetch and verify the pinned NZP files -------------------------------
FROM ${DEBIAN_IMAGE} AS fetch
RUN apt-get update \
 && apt-get install -y --no-install-recommends python3 ca-certificates \
 && rm -rf /var/lib/apt/lists/* \
 && [ "$(dpkg --print-architecture)" = amd64 ] || { echo "NZP Co-op images can only be built for linux/amd64" >&2; exit 1; }
WORKDIR /src
COPY pins/artifacts.json pins/artifacts.json
COPY build/fetch_artifacts.py build/fetch_artifacts.py
# 1 skips only the GitHub API release identity check (rate limits); the size
# and SHA-256 checks on every file always run.
ARG NZP_SKIP_RELEASE_API=0
# Downloads are kept by SHA-256 in a build cache mount, so a rebuild fetches only files
# whose pins changed (`docker builder prune` clears it).
RUN --mount=type=cache,id=nzp-downloads,target=/downloads,sharing=locked set -e; skip=""; [ "$NZP_SKIP_RELEASE_API" = 1 ] && skip="--skip-release-api"; \
    python3 -I build/fetch_artifacts.py --manifest pins/artifacts.json --cache /cache --downloads /downloads $skip

# ---- 2. Build our patched server game code (qwprogs.dat) --------------------
FROM ${DEBIAN_IMAGE} AS gamecode
RUN apt-get update \
 && apt-get install -y --no-install-recommends python3 python3-venv ca-certificates git \
 && rm -rf /var/lib/apt/lists/* \
 && useradd --create-home --uid 10100 builder
USER builder
WORKDIR /home/builder/src
COPY --chown=builder build/requirements-gamecode.txt build/requirements-gamecode.txt
RUN python3 -m venv /home/builder/venv \
 && /home/builder/venv/bin/pip install --no-cache-dir --require-hashes --no-deps --only-binary=:all: -r build/requirements-gamecode.txt
COPY --chown=builder pins/artifacts.json pins/artifacts.json
COPY --chown=builder game/game-over.patch game/game-over.patch
COPY --chown=builder game/eight-player.patch game/eight-player.patch
COPY --chown=builder game/world-progress.patch game/world-progress.patch
COPY --chown=builder build/build_game_code.py build/build_game_code.py
COPY --from=fetch --chown=builder /cache/client /home/builder/cache/client
RUN python3 -I build/build_game_code.py --progs-pk3 /home/builder/cache/client/*/nzp/progs.pk3 \
      --output /home/builder/out/qwprogs.dat --client-output /home/builder/out/csprogs.dat \
      --python /home/builder/venv/bin/python --cache /home/builder/cache

# ---- 3. The listener-rebind shim (always preloaded into the game) -----------
FROM ${DEBIAN_IMAGE} AS shim
RUN apt-get update && apt-get install -y --no-install-recommends gcc libc6-dev && rm -rf /var/lib/apt/lists/*
COPY game/nzp-reuseaddr.c /src/nzp-reuseaddr.c
RUN mkdir /out && gcc -shared -fPIC -O2 -Wall -Wextra -Werror -o /out/nzp-reuseaddr.so /src/nzp-reuseaddr.c -ldl

# ---- 4. Lay out the release and the game runtime -----------------------------
FROM ${DEBIAN_IMAGE} AS assemble
RUN apt-get update && apt-get install -y --no-install-recommends python3 && rm -rf /var/lib/apt/lists/*
COPY pins/artifacts.json /src/pins/artifacts.json
COPY build/assemble_image.py /src/build/assemble_image.py
COPY --from=fetch /cache /cache
COPY --from=gamecode /home/builder/out/qwprogs.dat /gamecode/qwprogs.dat
COPY --from=gamecode /home/builder/out/csprogs.dat /gamecode/csprogs.dat
RUN python3 -I /src/build/assemble_image.py --pins /src/pins/artifacts.json --cache /cache \
      --game-code /gamecode/qwprogs.dat --client-game-code /gamecode/csprogs.dat --root /stage

# ---- 5. Runtime base: Debian packages and the accounts -----------------------
FROM ${DEBIAN_IMAGE} AS base
RUN apt-get update \
 && apt-get install -y --no-install-recommends nginx python3 python3-flask gunicorn tini \
 && rm -rf /var/lib/apt/lists/* /etc/nginx/sites-enabled/default \
 && groupadd --system --gid 10001 nzp-game && useradd --system --uid 10001 --gid nzp-game --home-dir /nonexistent --shell /usr/sbin/nologin nzp-game \
 && groupadd --system --gid 10002 nzp-auth && useradd --system --uid 10002 --gid nzp-auth --home-dir /nonexistent --shell /usr/sbin/nologin nzp-auth \
 && groupadd --system --gid 10003 nzp-admin && useradd --system --uid 10003 --gid nzp-admin --home-dir /nonexistent --shell /usr/sbin/nologin nzp-admin \
 && groupadd --system --gid 10004 nzp-web && useradd --system --uid 10004 --gid nzp-web --home-dir /nonexistent --shell /usr/sbin/nologin nzp-web
ENV PYTHONDONTWRITEBYTECODE=1 LANG=C.UTF-8

# ---- 6. Our application code, without tests ----------------------------------
FROM ${DEBIAN_IMAGE} AS app
COPY web /app/web
COPY nzp_supervisor /app/nzp_supervisor
COPY launcher /app/launcher
RUN rm -rf /app/web/tests /app/nzp_supervisor/tests && find /app -name __pycache__ -prune -exec rm -rf {} +

# ---- 7. Unit tests run against the runtime packages --------------------------
FROM base AS test
COPY web /src/web
COPY nzp_supervisor /src/nzp_supervisor
COPY launcher /src/launcher
WORKDIR /src
RUN python3 -m unittest discover -s web/tests -t . \
 && python3 -m unittest discover -s nzp_supervisor/tests -t . \
 && touch /tests-passed

# ---- 8. The runtime image --------------------------------------------------------
FROM base
COPY --from=test /tests-passed /opt/nzp/tests-passed
COPY --from=assemble /stage/opt/nzp /opt/nzp
COPY --from=shim /out/nzp-reuseaddr.so /opt/nzp/lib/nzp-reuseaddr.so
COPY --from=app /app /opt/nzp/app
COPY container/bin/nzp-supervisor container/bin/nzp-ctl /usr/local/bin/
COPY NOTICE.md /usr/share/doc/nzp-coop/NOTICE.md
COPY LICENSE /usr/share/doc/nzp-coop/LICENSE
COPY game/game-over.patch /usr/share/doc/nzp-coop/game-over.patch
COPY game/eight-player.patch /usr/share/doc/nzp-coop/eight-player.patch
COPY game/world-progress.patch /usr/share/doc/nzp-coop/world-progress.patch
# Browser files and our code: root-owned, world-readable. The game runtime:
# readable by the game only, and nothing in it is writable by the game (its
# home, logs and engine TLS pair are symlinks into /data/game).
RUN chown -R root:root /opt/nzp /usr/local/bin/nzp-supervisor /usr/local/bin/nzp-ctl \
 && chmod -R u=rwX,go=rX /opt/nzp/releases /opt/nzp/app /opt/nzp/lib /usr/share/doc/nzp-coop \
 && chmod 0644 /opt/nzp/release.json /opt/nzp/manifest.json \
 && chown -R -h root:nzp-game /opt/nzp/runtime \
 && find /opt/nzp/runtime -type d -exec chmod 0750 {} + \
 && chmod 0640 /opt/nzp/runtime/nzp/qwprogs.dat \
 && chmod 0750 /opt/nzp/runtime/server/nzportable64 \
 && chmod 0755 /usr/local/bin/nzp-supervisor /usr/local/bin/nzp-ctl
LABEL org.opencontainers.image.title="NZP Co-op" \
      org.opencontainers.image.description="Self-hosted browser co-op server for Nazi Zombies: Portable (FTE engine), with a player lobby and an owner panel"
EXPOSE 8080 8081
VOLUME ["/data"]
STOPSIGNAL SIGTERM
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 CMD ["/usr/local/bin/nzp-ctl", "health"]
ENTRYPOINT ["/usr/bin/tini", "--", "/usr/local/bin/nzp-supervisor"]
