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
| `game_code` | QuakeC `commit`, `compiler_sha256`, `stock_qwprogs_sha256`, `patches`, `patched_qwprogs_sha256` | [nzp-team/quakec](https://github.com/nzp-team/quakec) |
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
   commit, and `stock_qwprogs_sha256` to the SHA-256 of `qwprogs.dat` inside the new
   client `progs.pk3`. Check `game/game-over.patch` still
   applies (`git apply --check` in a clone); refresh it if not, keeping its behaviour:
   a short Game Over wait and one `[STATS]` line per player, which the launcher relies on.
5. **Patched game code hash.** Build once with the old `patched_qwprogs_sha256`. The
   gamecode stage first rebuilds the unpatched source and stops unless it reproduces
   the release's `qwprogs.dat` (apart from the embedded build date); then it applies
   the patch and stops with the new hash. Review the patch change, then pin that hash.
6. **Build** with `docker build -t nzp-coop:<new tag> .` The release id, and so every
   browser's cache key and WebSocket release tag, changes automatically.
7. **Verify** with the checks and browser scenarios in [verification.md](verification.md),
   especially s5 (Game Over returns players to the lobby), which depends on the patch.
8. **Update `NOTICE.md`** with the new commits and asset ids.

If the GitHub API is rate limited during a build, `--build-arg NZP_SKIP_RELEASE_API=1`
skips only the release identity lookup; sizes and hashes are still checked.
