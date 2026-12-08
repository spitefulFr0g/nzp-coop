# Third-party notices

An NZP Co-op image contains software and game content made by other people.
The image is built from upstream downloads pinned by SHA-256 in
`pins/artifacts.json`; this file is copied into the image at
`/usr/share/doc/nzp-coop/NOTICE.md`. It records what the primary sources say
and is not legal advice.

| Component (in the image) | Upstream and pin | License |
|---|---|---|
| FTE dedicated server `nzportable64` (`/opt/nzp/runtime/server/`) | [nzp-team/fteqw](https://github.com/nzp-team/fteqw) commit `f68a2b547d2dc4bf6886b922baa1bff487cc5038`, release 249529537, asset `pc-nzp-linux64-nosdl.zip` (id 296603265) | GPL-2.0-or-later |
| WebGL engine `ftewebgl.js`, `ftewebgl.wasm` (browser files) | Same fteqw source; files from [nzp-team/nzp-team.github.io](https://github.com/nzp-team/nzp-team.github.io) commit `7f04e06502422630f69295ecacca75072458ab13` | GPL-2.0-or-later |
| Game code `nzp/progs.pk3` | [nzp-team/quakec](https://github.com/nzp-team/quakec) commit `7ab55bf7c4dbd3550921687ab7a002d0d8f7a7aa`, via the client repository above | GPL-2.0-or-later |
| **Modified** server game code `nzp/qwprogs.dat` (`/opt/nzp/runtime/nzp/`) | Built from quakec `7ab55bf7…` plus `game/game-over.patch` (in this repository and at `/usr/share/doc/nzp-coop/game-over.patch`) by `build/build_game_code.py` | GPL-2.0-or-later (modified work; see below) |
| Game content `nzp/game.pk3` | NZ:P Team assets, via the client repository above; shipped unmodified | CC BY-SA 4.0 (© NZ:P Team), with third-party items under their own terms (see below) |
| `default.fmf`, `nzportable.ico` | Client repository above | No license declared upstream (NZ:P Team) |

The GPL-2.0 text is at `/usr/share/common-licenses/GPL-2` in the image (Debian
base). The CC BY-SA 4.0 text and the content attributions ship inside
`game.pk3` itself (`licenses/cc-by-sa-4.0.txt`, `licenses/attributions.txt`),
which is why the pk3 is never modified.

## Modified game code

`qwprogs.dat` is a modified version of NZ:P's QuakeC server code. The change
(`game/game-over.patch`) shortens the Game Over wait and prints per-player
statistics so the launcher can send players back to the lobby. The complete
corresponding source is the quakec commit above plus that patch, built by
`build/build_game_code.py` with the compiler vendored in the quakec repository.

## Content that is not free for commercial use

Two assets in the pinned `game.pk3` carry terms that restrict commercial use:
the `Sky_Waldon01` skybox (see `gfx/env/READMEWaldon.txt` inside the pk3:
"Commercial use restricted") and "Black Wall Texture 5" used by the b1ood maps.
**Do not sell an NZP Co-op image or bundle it with a commercial product.**
Free self-hosting is the intended use.

## Images you build and give to others

Building the image yourself downloads the upstream files directly, so you
receive them under their own licenses. If you give a built image to anyone
else (a registry push, `docker save`, a tarball), you are distributing GPL
binaries and must also provide their corresponding source (the upstream commits
above plus `game/game-over.patch`) as GPL-2.0 section 3 requires, keep these
notices, and keep `game.pk3` unmodified.

"Nazi Zombies: Portable" and NZ:P belong to the NZ:P Team. This project is not
affiliated with them or with any game publisher.

## This repository's own code

The code and documentation written for NZP Co-op itself are licensed under the
MIT License. The full text is in [`LICENSE`](LICENSE), which images built from
this source also carry at `/usr/share/doc/nzp-coop/LICENSE`. This covers every
file in this repository except `game/game-over.patch`: that patch modifies
NZ:P's GPL-2.0-or-later QuakeC code and is itself GPL-2.0-or-later. In the
image, the MIT License covers only `/opt/nzp/app/`,
`/usr/local/bin/nzp-supervisor`, `/usr/local/bin/nzp-ctl` and the
listener-rebind shim `/opt/nzp/lib/nzp-reuseaddr.so` (built from
`game/nzp-reuseaddr.c`).

The MIT License applies to this project's own work only. It grants nothing for
the third-party components above. Anyone giving a built image to others must
still meet their terms: provide the GPL-2.0 corresponding source, keep
`game.pk3` unmodified under CC BY-SA 4.0, and respect the restrictions on
commercial use.
