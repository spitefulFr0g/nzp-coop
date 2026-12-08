#!/usr/bin/env python3
"""Build our patched NZP server game code (qwprogs.dat) from pinned QuakeC source.

Unattended and repeatable; runs in the image's game-code build stage:
  1. fetch nzp-team/quakec at the pinned commit into <cache>/quakec/<commit>
  2. check the pinned compiler's sha256
  3. rebuild the unpatched server code and compare it with the stock qwprogs.dat
     from the release's progs.pk3, ignoring the compile date; stop on a mismatch
  4. stop if our patch (game/*.patch) does not apply cleanly
  5. build the patched qwprogs.dat, check it against the pinned SHA-256 and
     write it to --output

Needs Python with pandas 2.x for NZP's hash-table generator (--python; pandas 3
silently writes a broken table; see build/requirements-gamecode.txt). Inputs are
pinned in pins/artifacts.json under "game_code". Only the patch is committed,
never the compiled file.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile

ROOT = pathlib.Path(__file__).resolve().parents[1]
PINS = ROOT / "pins/artifacts.json"
CACHE = ROOT / ".cache/nzp"
DATE = re.compile(rb"Compiled \[\d{4}/\d{2}/\d{2}\]")


class BuildStop(Exception):
    pass


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def run(cmd: list[str], cwd: pathlib.Path) -> None:
    done = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True)
    if done.returncode != 0:
        tail = (done.stdout + done.stderr).strip().splitlines()[-15:]
        raise BuildStop(f"{' '.join(cmd[:3])} failed:\n" + "\n".join(tail))


def source_tree(pins: dict, cache: pathlib.Path) -> pathlib.Path:
    tree = cache / "quakec" / pins["commit"]
    if not (tree / ".git").is_dir():
        tree.parent.mkdir(parents=True, exist_ok=True)
        run(["git", "clone", "--quiet", pins["repository"], str(tree)], cache)
    run(["git", "-c", "advice.detachedHead=false", "checkout", "--quiet", "--force", pins["commit"]], tree)
    run(["git", "clean", "-fdxq"], tree)
    return tree


def compile_server(tree: pathlib.Path, python: str) -> bytes:
    """NZP's own build steps for the FTE server code (tools/qc-compiler-gnu.sh)."""
    run([python, "bin/qc_hash_generator.py", "-i", "tools/asset_conversion_table.csv",
         "-o", "source/server/hash_table.qc"], tree)
    table = (tree / "source/server/hash_table.qc").read_text(errors="replace")
    if "{misc/" in table or "{sounds/" in table:
        raise BuildStop("the hash table has unhashed paths: use pandas 2.x (--python)")
    (tree / "build/fte").mkdir(parents=True, exist_ok=True)
    run(["bin/fteqcc-cli-lin", "-O3", "-DFTE", "-Wall", "-srcfile", "progs/ssqc.src"], tree)
    return (tree / "build/fte/qwprogs.dat").read_bytes()


def same_but_date(a: bytes, b: bytes) -> bool:
    return len(a) == len(b) and DATE.sub(b"", a) == DATE.sub(b"", b)


def build(pins: dict, stock: bytes, patches: list[pathlib.Path], python: str, cache: pathlib.Path) -> bytes:
    if sha256(stock) != pins["stock_qwprogs_sha256"]:
        raise BuildStop("the stock qwprogs.dat is not the pinned one")
    tree = source_tree(pins, cache)
    compiler = (tree / "bin/fteqcc-cli-lin").read_bytes()
    if sha256(compiler) != pins["compiler_sha256"]:
        raise BuildStop("the vendored compiler is not the pinned one")
    (tree / "bin/fteqcc-cli-lin").chmod(0o755)
    if not same_but_date(compile_server(tree, python), stock):
        raise BuildStop("the unpatched rebuild does not match the stock qwprogs.dat: "
                        "find the QuakeC commit that matches this NZP build")
    run(["git", "clean", "-fdxq"], tree)
    for patch in patches:
        try:
            run(["git", "apply", "--check", str(patch)], tree)
        except BuildStop as exc:
            raise BuildStop(f"{patch.name} no longer applies; rework it against {pins['commit'][:7]}\n{exc}")
        run(["git", "apply", str(patch)], tree)
    try:
        built = compile_server(tree, python)
    finally:
        run(["git", "checkout", "--quiet", "--force", pins["commit"]], tree)
        run(["git", "clean", "-fdxq"], tree)
    # The compile date is the only nondeterminism: use the stock file's, so the
    # same patch always gives the same file (and release ID). This rewrites every
    # "Compiled [...]" stamp; the code has exactly one (checked against stock above).
    stamp = DATE.search(stock)
    return DATE.sub(lambda _m: stamp.group(0), built) if stamp else built


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--progs-pk3", type=pathlib.Path, required=True, help="the release's stock nzp/progs.pk3")
    ap.add_argument("--output", type=pathlib.Path, required=True, help="where to write the patched qwprogs.dat")
    ap.add_argument("--python", default=str(CACHE / "venv/bin/python"), help="Python with pandas 2.x")
    ap.add_argument("--pins", type=pathlib.Path, default=PINS)
    ap.add_argument("--cache", type=pathlib.Path, default=CACHE)
    args = ap.parse_args()
    pins = json.loads(args.pins.read_text())["game_code"]
    with zipfile.ZipFile(args.progs_pk3) as pk3:
        stock = pk3.read("qwprogs.dat")
    patches = [ROOT / p for p in pins["patches"]]
    built = build(pins, stock, patches, args.python, args.cache)
    expected = pins.get("patched_qwprogs_sha256")
    if expected and sha256(built) != expected:
        raise BuildStop(f"the patched qwprogs.dat is {sha256(built)}, not the pinned {expected}: "
                        "update patched_qwprogs_sha256 only after reviewing the patch change")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=args.output.parent, delete=False) as tmp:
        tmp.write(built)
    shutil.move(tmp.name, args.output)
    args.output.chmod(0o444)
    print(json.dumps({"output": str(args.output), "bytes": len(built), "sha256": sha256(built)}))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (BuildStop, OSError, KeyError, zipfile.BadZipFile) as exc:
        print(f"game code build stopped: {exc}", file=sys.stderr)
        raise SystemExit(1)
