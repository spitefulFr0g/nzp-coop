# Updating the pinned NZ:P files

Every NZ:P input is pinned in `pins/artifacts.json`; the build refuses anything that
does not match. Moving to a newer NZ:P means editing the pins deliberately, rebuilding,
and re-running the checks in [verification.md](verification.md). There is no
automatic update.

## What is pinned

| Section | Pins | Source |
|---|---|---|
| `client` | `commit`, `raw_base_url` (which must name the same commit), and per file `bytes`, `git_blob_sha1`, `sha256` | [nzp-team/nzp-team.github.io](https://github.com/nzp-team/nzp-team.github.io): the WebGL engine (`ftewebgl.js`, `ftewebgl.wasm`), `default.fmf`, `nzp/game.pk3`, `nzp/progs.pk3`, `nzportable.ico` |
| `engine` | `source_reference` (fteqw commit), `release_id`, and for the server zip its GitHub `asset_id`, `bytes`, `sha256`, plus the `member_sha256` of `nzportable64` | [nzp-team/fteqw](https://github.com/nzp-team/fteqw) releases (`pc-nzp-linux64-nosdl.zip`) |
| `maps` | per community map `name` (its BSP name, case-sensitive), `title`, `source` (its release post), `url` (HTTPS), `bytes`, `sha256` | The NZ:P [Map Releases](https://github.com/nzp-team/nzportable/discussions/categories/map-releases) board |
| `game_code` | QuakeC `commit`, `compiler_sha256`, `stock_qwprogs_sha256`, `stock_csprogs_sha256`, `patches`, `patched_qwprogs_sha256`, `patched_csprogs_sha256` | [nzp-team/quakec](https://github.com/nzp-team/quakec) |
| `build/requirements-gamecode.txt` | exact versions with `--hash` | PyPI wheels used by the QuakeC build scripts |
| `Dockerfile` `DEBIAN_IMAGE` | image digest | Docker Hub `debian:trixie-slim` |

The engine release tag (`bleeding-edge`) is rolling, so the server zip is fetched by its
immutable asset id, never by tag.

## Steps

1. **Pick matching versions.** The browser engine and the server must come from the
   same fteqw source; the client repository's commit message or release notes name it.
   The QuakeC commit must be the one the client's `progs.pk3` was built from.
2. **Client files.** For the new client commit, record each file's size, git blob
   SHA-1 (`git ls-tree -l <commit> <path>` in a clone) and SHA-256 of the downloaded
   file. Update `client.commit` and `client.files`, and set `client.raw_base_url` to
   the same commit (`https://raw.githubusercontent.com/nzp-team/nzp-team.github.io/<commit>/`):
   the build downloads every client file from that URL, so a stale one fetches the old
   files and the hash checks fail.
3. **Server.** From the fteqw release, note the asset id
   (`gh api repos/nzp-team/fteqw/releases/<release id>/assets`), size and SHA-256 of
   the zip, and the SHA-256 of `nzportable64` inside it. Check it is still an x86_64
   ELF needing only glibc ≤ the base image's (Debian trixie ships 2.41).
4. **Game code.** Update `game_code.commit` and `compiler_sha256` for the new QuakeC
   commit, and `stock_qwprogs_sha256` / `stock_csprogs_sha256` to the SHA-256s of
   `qwprogs.dat` and `csprogs.dat` inside the new client `progs.pk3`. Check
   `game/game-over.patch` and `game/eight-player.patch` still apply (`git apply --check`
   in a clone); refresh them if not, keeping their behaviour: a short Game Over wait and
   one `[STATS]` line per player (which the launcher relies on), plus 5–8 player spawn,
   teleporter, and HUD/scoreboard/revive support.
5. **Patched game code hashes.** Build once with the old `patched_qwprogs_sha256` and
   `patched_csprogs_sha256`. The gamecode stage first rebuilds the unpatched source and
   stops unless it reproduces the release's stock `qwprogs.dat` and `csprogs.dat` (apart
   from the embedded build date); then it applies the patches and stops with any new
   hash. Review the patch changes, then pin both hashes.
6. **Build** with `docker build -t nzp-coop:<new tag> .` The release id, and so every
   browser's cache key and WebSocket release tag, changes automatically.
7. **Verify** with the checks and browser scenarios in [verification.md](verification.md),
   especially s5 (Game Over returns players to the lobby), which depends on the patch.
8. **Update `NOTICE.md`** with the new commits and asset ids.

## Community maps

Each entry in `maps` is one map's download, normally an Internet Archive zip linked
from its release post. The build (`build/fetch_artifacts.py`) checks the zip's size and
SHA-256, then repacks it into `nzp/map-<lowercased name>.pk3`:

- A leading `nzp/` shared by every file is removed.
- Only `maps/`, `gfx/`, `models/`, `sounds/`, `tracks/` and `data/` are kept, in any letter case.
  Dotfiles, nested zips, readmes, licence stubs and editor projects are dropped.
- The zip must contain `maps/<name>.bsp` with exactly the pinned name.
- The build stops if a file would replace a file in the stock `game.pk3` (in any letter
  case), or if two maps ship the same path with different contents.

Browsers load every map pk3 listed in the release's `client.json`, and the game server
loads them from its `nzp/` folder. The map pk3s' hashes are part of the release id
(`-maps-<8 hex>`), so a changed map makes every browser download it again.

To **add or update** a map:

1. Download its zip, then record its size (`stat -c %s`) and SHA-256 (`sha256sum`).
2. Find its BSP name (`unzip -l <zip> | grep '\.bsp$'`) and add or replace the entry in
   `maps`. Order is free; the catalogue sorts maps by title.
3. Run `python3 -m unittest discover -s build/tests -t .`, then build. A clash with a
   stock file or another map stops the build and names the file.
4. Start the game on the map from the owner panel. Then play it with two browsers
   until Game Over and back to the lobby (see [verification.md](verification.md)).
5. Update the map table in `README.md` and the community maps section in `NOTICE.md`.

To **remove** a map, delete its entry and its rows in `README.md` and `NOTICE.md`.
An owner choice or `NZP_DEFAULT_MAP` naming a removed map falls back to `ndu`.

If the GitHub API is rate limited during a build, `--build-arg NZP_SKIP_RELEASE_API=1`
skips only the release identity lookup; sizes and hashes are still checked.

### Downloads

The image build keeps every downloaded file (client files, engine archives and map zips)
in a BuildKit cache mount, `nzp-downloads`, named by its pinned SHA-256. A rebuild
downloads only files whose pins changed; a kept file that no longer matches its size and
hash is downloaded again, and a download that does not match is never kept. A stalled
map download is tried three times. Clear the cache with `docker builder prune`. `docker
build --no-cache` also downloads everything again. Running `build/fetch_artifacts.py`
without `--downloads` keeps no download store; it still reuses what is already in its
`--cache` folder (`.cache/nzp` by default).
