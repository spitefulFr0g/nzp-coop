#!/usr/bin/env python3
"""Build our patched NZP server (qwprogs.dat) and client (csprogs.dat) game code from pinned QuakeC source.

Unattended and repeatable; runs in the image's game-code build stage:
  1. fetch nzp-team/quakec at the pinned commit into <cache>/quakec/<commit>
  2. check the pinned compiler's sha256
  3. rebuild the unpatched server (and, with --client-output, client) code and
     compare each with the stock file from the release's progs.pk3, ignoring
     the compile date; stop on a mismatch
  4. stop if our patches (game/*.patch) do not apply cleanly
  5. build the patched qwprogs.dat (and csprogs.dat when --client-output is
     given), check every output against its pinned SHA-256 before writing
     anything, and write the outputs read-only

Needs Python with pandas 2.x for NZP's hash-table generator (--python; pandas 3
silently writes a broken table; see build/requirements-gamecode.txt). Inputs are
pinned in pins/artifacts.json under "game_code". Only the patches are committed,
never the compiled files.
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


def compile_client(tree: pathlib.Path) -> bytes:
    """NZP's own build step for the FTE client code (tools/qc-compiler-gnu.sh)."""
    (tree / "build/fte").mkdir(parents=True, exist_ok=True)
    run(["bin/fteqcc-cli-lin", "-DFTE", "-Wall", "-srcfile", "progs/csqc.src"], tree)
    return (tree / "build/fte/csprogs.dat").read_bytes()


def same_but_date(a: bytes, b: bytes) -> bool:
    return len(a) == len(b) and DATE.sub(b"", a) == DATE.sub(b"", b)


def _apply_stock_date(built: bytes, stock: bytes) -> bytes:
    # The compile date is the only nondeterminism: use the stock file's, so the
    # same patch always gives the same file (and release ID). This rewrites every
    # "Compiled [...]" stamp; the code has exactly one (checked against stock above).
    stamp = DATE.search(stock)
    return DATE.sub(lambda _m: stamp.group(0), built) if stamp else built


def build(pins: dict, stock: bytes, patches: list[pathlib.Path], python: str, cache: pathlib.Path,
          stock_client: bytes | None = None) -> bytes | tuple[bytes, bytes]:
    if sha256(stock) != pins["stock_qwprogs_sha256"]:
        raise BuildStop("the stock qwprogs.dat is not the pinned one")
    if stock_client is not None and sha256(stock_client) != pins["stock_csprogs_sha256"]:
        raise BuildStop("the stock csprogs.dat is not the pinned one")
    tree = source_tree(pins, cache)
    compiler = (tree / "bin/fteqcc-cli-lin").read_bytes()
    if sha256(compiler) != pins["compiler_sha256"]:
        raise BuildStop("the vendored compiler is not the pinned one")
    (tree / "bin/fteqcc-cli-lin").chmod(0o755)
    if not same_but_date(compile_server(tree, python), stock):
        raise BuildStop("the unpatched rebuild does not match the stock qwprogs.dat: "
                        "find the QuakeC commit that matches this NZP build")
    if stock_client is not None and not same_but_date(compile_client(tree), stock_client):
        raise BuildStop("the unpatched rebuild does not match the stock csprogs.dat: "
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
        built_client = compile_client(tree) if stock_client is not None else None
    finally:
        run(["git", "checkout", "--quiet", "--force", pins["commit"]], tree)
        run(["git", "clean", "-fdxq"], tree)
    norm_server = _apply_stock_date(built, stock)
    if built_client is not None:
        return norm_server, _apply_stock_date(built_client, stock_client)
    return norm_server


def _write_readonly(path: pathlib.Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        tmp.write(data)
    shutil.move(tmp.name, path)
    path.chmod(0o444)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--progs-pk3", type=pathlib.Path, required=True, help="the release's stock nzp/progs.pk3")
    ap.add_argument("--output", type=pathlib.Path, required=True, help="where to write the patched qwprogs.dat")
    ap.add_argument("--client-output", type=pathlib.Path, default=None, help="where to write the patched csprogs.dat")
    ap.add_argument("--python", default=str(CACHE / "venv/bin/python"), help="Python with pandas 2.x")
    ap.add_argument("--pins", type=pathlib.Path, default=PINS)
    ap.add_argument("--cache", type=pathlib.Path, default=CACHE)
    args = ap.parse_args()
    pins = json.loads(args.pins.read_text())["game_code"]
    with zipfile.ZipFile(args.progs_pk3) as pk3:
        stock = pk3.read("qwprogs.dat")
        stock_client = pk3.read("csprogs.dat") if args.client_output else None
    patches = [ROOT / p for p in pins["patches"]]
    result = build(pins, stock, patches, args.python, args.cache, stock_client=stock_client)
    if args.client_output:
        built, built_client = result
    else:
        built, built_client = result, None
    expected = pins.get("patched_qwprogs_sha256")
    if expected and sha256(built) != expected:
        raise BuildStop(f"the patched qwprogs.dat is {sha256(built)}, not the pinned {expected}: "
                        "update patched_qwprogs_sha256 only after reviewing the patch change")
    if args.client_output and built_client is not None:
        expected_client = pins.get("patched_csprogs_sha256")
        if expected_client and sha256(built_client) != expected_client:
            raise BuildStop(f"the patched csprogs.dat is {sha256(built_client)}, not the pinned {expected_client}: "
                            "update patched_csprogs_sha256 only after reviewing the patch change")
    _write_readonly(args.output, built)
    summary = {"output": str(args.output), "bytes": len(built), "sha256": sha256(built)}
    if args.client_output and built_client is not None:
        _write_readonly(args.client_output, built_client)
        summary["client_output"] = str(args.client_output)
        summary["client_bytes"] = len(built_client)
        summary["client_sha256"] = sha256(built_client)
    print(json.dumps(summary))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (BuildStop, OSError, KeyError, zipfile.BadZipFile) as exc:
        print(f"game code build stopped: {exc}", file=sys.stderr)
        raise SystemExit(1)
