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
| **Modified** client game code `nzp/progs.pk3` (`csprogs.dat`) | [nzp-team/quakec](https://github.com/nzp-team/quakec) commit `7ab55bf7c4dbd3550921687ab7a002d0d8f7a7aa` plus `game/eight-player.patch` and `game/world-progress.patch` (in this repository and at `/usr/share/doc/nzp-coop/`), repacked into `progs.pk3` by `build/assemble_image.py` | GPL-2.0-or-later (modified work; see below) |
| **Modified** server game code `nzp/qwprogs.dat` (`/opt/nzp/runtime/nzp/`) | Built from quakec `7ab55bf7…` plus `game/game-over.patch` and `game/eight-player.patch` (in this repository and at `/usr/share/doc/nzp-coop/`) by `build/build_game_code.py` | GPL-2.0-or-later (modified work; see below) |
| Game content `nzp/game.pk3` | NZ:P Team assets, via the client repository above; shipped unmodified | CC BY-SA 4.0 (© NZ:P Team), with third-party items under their own terms (see below) |
| Community maps `nzp/map-<name>.pk3` | Five maps from the NZ:P [Map Releases](https://github.com/nzp-team/nzportable/discussions/categories/map-releases) board, pinned by SHA-256 in `pins/artifacts.json`; game content repacked unchanged (see below) | No license stated by their authors (see below) |
| `default.fmf`, `nzportable.ico` | Client repository above | No license declared upstream (NZ:P Team) |

The GPL-2.0 text is at `/usr/share/common-licenses/GPL-2` in the image (Debian
base). The CC BY-SA 4.0 text and the content attributions ship inside
`game.pk3` itself (`licenses/cc-by-sa-4.0.txt`, `licenses/attributions.txt`),
which is why the pk3 is never modified.

## Modified game code

`qwprogs.dat` and `csprogs.dat` (repacked into `nzp/progs.pk3`) are modified
versions of NZ:P's QuakeC server and client code. `game/game-over.patch`
shortens the Game Over wait, prints per-player statistics so the launcher can
send players back to the lobby, and optimizes server hitscan/relinking.
`game/eight-player.patch` fixes 5–8 player spawn placement, Round 1 Join Line
spawning, 8-player teleporter tracking, and 8-player scoreboard/revive/chat HUD
display. `game/world-progress.patch` exposes the timestamp of the snapshot
selected for rendering to the browser launcher. The complete corresponding
source is the quakec commit above plus those patches, built by `build/build_game_code.py`
with the compiler vendored in the quakec repository.

## Content that is not free for commercial use

Two assets in the pinned `game.pk3` carry terms that restrict commercial use:
the `Sky_Waldon01` skybox (see `gfx/env/READMEWaldon.txt` inside the pk3:
"Commercial use restricted") and "Black Wall Texture 5" used by the b1ood maps.
**Do not sell an NZP Co-op image or bundle it with a commercial product.**
Free self-hosting is the intended use.

## Community maps

These maps are downloaded at build time from the links their authors posted, checked
against the pinned size and SHA-256, and repacked: only their game folders are kept,
and no file is changed.

| Map (BSP name) | Author | Release post | Pinned download (SHA-256) |
|---|---|---|---|
| Kino der Toten (`nzp_kinodertoten`) | NZ:P Team (MotoLegacy) with LexiAshe; later fixes by DerpedCrusader | [#708](https://github.com/nzp-team/nzportable/discussions/708) | `kino.zip` (`d606ef21…`) |
| Town (`town`) | glitcheking | [#470](https://github.com/nzp-team/nzportable/discussions/470) | `town update.zip` (`2ef79d56…`) |
| Der Riese (`derriese`) | glitcheking | [#885](https://github.com/nzp-team/nzportable/discussions/885) | `derriese.zip` (`125d41c9…`) |
| Harvest Festival 1.1 (`tink_HarvestFestival`) | DrTinkletits; easter egg song by Jacob Giguere; skybox by [HAU]TOT | [#1288](https://github.com/nzp-team/nzportable/discussions/1288) | `Harvest_Festival_1.1.zip` (`9afed8bc…`) |
| Croft Manor 1.1.0 (`TR2_Manor`) | F0mx | [#963](https://github.com/nzp-team/nzportable/discussions/963) | `Croft_Manor.zip` (`ca1800f3…`) |

**None of the five states a license.** Harvest Festival's `licenses/` file is empty,
and Kino der Toten ships its sources without one. Without a license, the authors keep
all rights. Town and Der Riese are fan remakes of Call of Duty maps, and Croft Manor is
a fan map of a Tomb Raider level; those games' names and designs belong to their owners.

**Keep the 24-map image and offline bundle private unless you have permission
to repackage and redistribute all included content.** This repository records no
such grants for the five maps. Check the third-party assets and the undeclared
terms for `default.fmf` and `nzportable.ico` as well. A free download or a public
source repository does not establish redistribution rights.

## Images you build and give to others

Building the image yourself downloads the upstream files directly, so you
receive them under their own licenses. If you give a built image to anyone
else (a registry push, `docker save`, a tarball), you are distributing GPL
binaries and must also provide their corresponding source (the upstream commits
above plus `game/game-over.patch` and `game/eight-player.patch`) as GPL-2.0 section 3 requires, keep these
notices, and keep `game.pk3` unmodified.

"Nazi Zombies: Portable" and NZ:P belong to the NZ:P Team. This project is not
affiliated with them or with any game publisher.

## This repository's own code

The code and documentation written for NZP Co-op itself are licensed under the
MIT License. The full text is in [`LICENSE`](LICENSE), which images built from
this source also carry at `/usr/share/doc/nzp-coop/LICENSE`. This covers every
file in this repository except the QuakeC patches listed above. Those patches
modify NZ:P's GPL-2.0-or-later QuakeC code and are themselves GPL-2.0-or-later. In the
image, the MIT License covers only `/opt/nzp/app/`,
`/usr/local/bin/nzp-supervisor`, `/usr/local/bin/nzp-ctl` and the
listener-rebind shim `/opt/nzp/lib/nzp-reuseaddr.so` (built from
`game/nzp-reuseaddr.c`).

The MIT License applies to this project's own work only. It grants nothing for
the third-party components above. Anyone giving a built image to others must
still meet their terms: provide the GPL-2.0 corresponding source, keep
`game.pk3` unmodified under CC BY-SA 4.0, and respect the restrictions on
commercial use.
