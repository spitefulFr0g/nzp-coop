#!/usr/bin/env python3
"""Lay out the verified NZP files the way the runtime image uses them.

Inputs: the cache written by build/fetch_artifacts.py and the patched
qwprogs.dat from build/build_game_code.py. Output (under --root):

  opt/nzp/releases/<release id>/client/   browser files served by Nginx (after sign-in),
      nzp/map-<name>.pk3                  the community maps (build/fetch_artifacts.py repacks them)
      client.json                         the files the launcher loads into the engine, with sizes
  opt/nzp/runtime/                        the game's -basedir (read-only to the game):
      server/nzportable64                 pinned dedicated server binary
      default.fmf, nzp/game.pk3, nzp/progs.pk3, nzp/map-<name>.pk3 -> the release's client copies
      nzp/qwprogs.dat                     our patched server game code (never sent to browsers)
      nzp/ftesrv.cfg -> /run/nzp/game/ftesrv.cfg   rendered from options at start
      home, logs -> /data/game/...        the only places the game may write
      fullchain.pem, privkey.pem -> /data/game/tls/...  engine-generated, TLS stays off
  opt/nzp/release.json                    release id and pins, read by the supervisor
  opt/nzp/manifest.json                   size and SHA-256 of every file above

Ownership and modes are applied by the Dockerfile (this runs unprivileged).
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import pathlib
import shutil
import sys


def digest(path: pathlib.Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def copy_checked(src: pathlib.Path, dst: pathlib.Path, expected: str) -> dict:
    actual = digest(src)
    if actual != expected:
        raise ValueError(f"{src.name}: SHA-256 {actual} is not the pinned {expected}")
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(src, dst)
    return {"bytes": dst.stat().st_size, "sha256": actual}


def release_id(pins: dict, game_code_sha: str, maps: list[dict] = ()) -> str:
    """<client id>.qc-<game code>.r<engine release>. The launcher caches downloads under the
    client id, so the map pk3s' own hashes are part of it: a changed map is downloaded again."""
    client = f"webgl-{pins['client']['commit'][:8]}-fte-{pins['engine']['source_reference'][:7]}"
    if maps:
        tag = hashlib.sha256(json.dumps([[m["name"], m["sha256"]] for m in maps]).encode()).hexdigest()[:8]
        client += f"-maps-{tag}"
    return f"{client}.qc-{game_code_sha[:8]}.r{pins['engine']['release_id']}"


def built_maps(pins: dict, cache: pathlib.Path) -> list[dict]:
    """The map pk3s fetch_artifacts.py made, which must be exactly the pinned maps, in pin order."""
    pinned = [(m["name"], m["sha256"]) for m in pins.get("maps", [])]
    if not pinned:
        return []
    made = json.loads((cache / "maps" / "maps.json").read_text())
    if [(m["name"], m["source_sha256"]) for m in made] != pinned:
        raise ValueError(f"built maps {[m['name'] for m in made]} are not the pinned maps {[n for n, _ in pinned]}")
    return made


# What the launcher loads into the browser engine, in order (the engine files load separately).
LAUNCHER_FILES = ("default.fmf", "nzp/game.pk3", "nzp/progs.pk3")
# Large uncompressed client files pre-compressed for Nginx gzip_static (deterministic mtime=0).
PRECOMPRESSED_FILES = ("ftewebgl.js", "ftewebgl.wasm")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--pins", type=pathlib.Path, required=True)
    ap.add_argument("--cache", type=pathlib.Path, required=True)
    ap.add_argument("--game-code", type=pathlib.Path, required=True)
    ap.add_argument("--root", type=pathlib.Path, required=True)
    args = ap.parse_args(argv)
    pins = json.loads(args.pins.read_text())
    game_sha = pins["game_code"]["patched_qwprogs_sha256"]
    maps = built_maps(pins, args.cache)
    rid = release_id(pins, game_sha, maps)
    opt = args.root / "opt/nzp"
    client_dir = opt / "releases" / rid / "client"
    runtime = opt / "runtime"
    files: dict[str, dict] = {}

    source = args.cache / "client" / pins["client"]["commit"]
    for item in pins["client"]["files"]:
        rel = pathlib.PurePosixPath(item["path"])
        dst = client_dir.joinpath(*rel.parts)
        files[f"releases/{rid}/client/{rel}"] = copy_checked(source.joinpath(*rel.parts), dst, item["sha256"])
        if item["path"] in PRECOMPRESSED_FILES:
            dst.with_name(dst.name + ".gz").write_bytes(gzip.compress(dst.read_bytes(), compresslevel=9, mtime=0))
    for item in maps:
        rel = pathlib.PurePosixPath(item["file"])
        files[f"releases/{rid}/client/{rel}"] = copy_checked(args.cache / "maps" / rel, client_dir.joinpath(*rel.parts), item["sha256"])
    loaded = [*LAUNCHER_FILES, *(m["file"] for m in maps)]
    listing = {
        "files": [{"path": p, **files[f"releases/{rid}/client/{p}"]} for p in loaded],
        "maps": {m["name"]: m["file"] for m in maps},
    }
    (client_dir / "client.json").write_text(json.dumps(listing, indent=2) + "\n")
    files[f"releases/{rid}/client/client.json"] = {"bytes": (client_dir / "client.json").stat().st_size,
                                                    "sha256": digest(client_dir / "client.json")}

    server = pins["engine"]["server"]
    files["runtime/server/nzportable64"] = copy_checked(args.cache / "server" / server["member"],
                                                        runtime / "server/nzportable64", server["member_sha256"])
    files["runtime/nzp/qwprogs.dat"] = copy_checked(args.game_code, runtime / "nzp/qwprogs.dat", game_sha)
    links = {
        "default.fmf": f"/opt/nzp/releases/{rid}/client/default.fmf",
        "nzp/game.pk3": f"/opt/nzp/releases/{rid}/client/nzp/game.pk3",
        "nzp/progs.pk3": f"/opt/nzp/releases/{rid}/client/nzp/progs.pk3",
        **{m["file"]: f"/opt/nzp/releases/{rid}/client/{m['file']}" for m in maps},
        "nzp/ftesrv.cfg": "/run/nzp/game/ftesrv.cfg",
        "home": "/data/game/home",
        "logs": "/data/game/logs",
        "fullchain.pem": "/data/game/tls/fullchain.pem",
        "privkey.pem": "/data/game/tls/privkey.pem",
    }
    for rel, target in links.items():
        path = runtime / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.symlink_to(target)
    release = {
        "release_id": rid,
        "client_commit": pins["client"]["commit"],
        "engine_source_reference": pins["engine"]["source_reference"],
        "engine_release_id": pins["engine"]["release_id"],
        "server_asset_id": server["asset_id"],
        "quakec_commit": pins["game_code"]["commit"],
        "game_code_sha256": game_sha,
        "patches": pins["game_code"]["patches"],
        "game_pk3": f"/opt/nzp/releases/{rid}/client/nzp/game.pk3",
        "map_pk3s": [f"/opt/nzp/releases/{rid}/client/{m['file']}" for m in maps],
        "maps": [{"name": m["name"], "file": m["file"], "sha256": m["sha256"], "source_sha256": m["source_sha256"]} for m in maps],
        "architecture": pins["architecture"],
    }
    (opt / "release.json").write_text(json.dumps(release, indent=2) + "\n")
    (opt / "manifest.json").write_text(json.dumps({"release_id": rid, "files": files, "links": links}, indent=2) + "\n")
    print(rid)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError, KeyError) as exc:
        print(f"image assembly failed: {exc}", file=sys.stderr)
        raise SystemExit(1)
