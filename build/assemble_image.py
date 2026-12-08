#!/usr/bin/env python3
"""Lay out the verified NZP files the way the runtime image uses them.

Inputs: the cache written by build/fetch_artifacts.py and the patched
qwprogs.dat from build/build_game_code.py. Output (under --root):

  opt/nzp/releases/<release id>/client/   browser files served by Nginx (after sign-in)
  opt/nzp/runtime/                        the game's -basedir (read-only to the game):
      server/nzportable64                 pinned dedicated server binary
      default.fmf, nzp/game.pk3, nzp/progs.pk3 -> the release's client copies (symlinks)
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


def release_id(pins: dict, game_code_sha: str) -> str:
    client = f"webgl-{pins['client']['commit'][:8]}-fte-{pins['engine']['source_reference'][:7]}"
    return f"{client}.qc-{game_code_sha[:8]}.r{pins['engine']['release_id']}"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--pins", type=pathlib.Path, required=True)
    ap.add_argument("--cache", type=pathlib.Path, required=True)
    ap.add_argument("--game-code", type=pathlib.Path, required=True)
    ap.add_argument("--root", type=pathlib.Path, required=True)
    args = ap.parse_args()
    pins = json.loads(args.pins.read_text())
    game_sha = pins["game_code"]["patched_qwprogs_sha256"]
    rid = release_id(pins, game_sha)
    opt = args.root / "opt/nzp"
    client_dir = opt / "releases" / rid / "client"
    runtime = opt / "runtime"
    files: dict[str, dict] = {}

    source = args.cache / "client" / pins["client"]["commit"]
    for item in pins["client"]["files"]:
        rel = pathlib.PurePosixPath(item["path"])
        files[f"releases/{rid}/client/{rel}"] = copy_checked(source.joinpath(*rel.parts), client_dir.joinpath(*rel.parts), item["sha256"])

    server = pins["engine"]["server"]
    files["runtime/server/nzportable64"] = copy_checked(args.cache / "server" / server["member"],
                                                        runtime / "server/nzportable64", server["member_sha256"])
    files["runtime/nzp/qwprogs.dat"] = copy_checked(args.game_code, runtime / "nzp/qwprogs.dat", game_sha)
    links = {
        "default.fmf": f"/opt/nzp/releases/{rid}/client/default.fmf",
        "nzp/game.pk3": f"/opt/nzp/releases/{rid}/client/nzp/game.pk3",
        "nzp/progs.pk3": f"/opt/nzp/releases/{rid}/client/nzp/progs.pk3",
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
