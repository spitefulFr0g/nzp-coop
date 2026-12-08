# 6. A reproducible build from pinned, verified downloads

Status: accepted

## Context

The image is built from upstream NZ:P files (engine, browser client, game content,
QuakeC source) plus our patch to the server game code. Builds must not silently pick
up different files.

## Decision

- `pins/artifacts.json` lists every downloaded file with its size and SHA-256 (and git
  blob SHA-1 / GitHub release asset id where applicable). The fetch stage refuses any
  mismatch.
- The patched `qwprogs.dat` is built in the image from the pinned QuakeC commit plus
  `game/game-over.patch`, with hash-pinned Python wheels, and must match a pinned
  SHA-256.
- The Debian base is pinned by digest. Debian packages are not individually pinned:
  they follow the trixie archive at build time.
- Only linux/amd64 is supported, because the pinned server binary and the vendored
  QuakeC compiler are x86_64.
- The browser and server share one copy of `game.pk3` and `progs.pk3` in the image
  (runtime symlinks), so they can never disagree.

## Consequences

- Updating NZ:P is an explicit edit of the pins (see `docs/updating-nzp.md`).
- Two builds at different times can differ in Debian package versions, not in NZ:P
  files or our patched game code.
