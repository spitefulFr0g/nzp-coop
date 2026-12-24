#!/usr/bin/env python3
"""Pick and run the checks a change needs, and record what each one cost.

Lanes, cheapest first:
  fast         unit suites (web, supervisor, verification, build) and syntax checks; seconds
  image        docker build under a new tag; the build's test stage reruns both suites
  compose      docker compose config
  integration  checks against a running container: check_gateway.py, check_owner.py,
               the browser scenarios s1-s11 and screenshots.mjs; minutes, and they use
               the game's start limit (6 starts in 300 s). s9 is scripted: it runs alone,
               in its own candidate container, with its fixture file (SCRIPTED)

Commands:
  select      --baseline MANIFEST.json|listing  or  --paths P...      print the lanes as JSON
  fast        (same path options) [--summary FILE]                 run the fast lane
  plan        --steps STEP...                                      integration order and start needs
  integration --candidate --steps STEP... [--fixtures FILE]       build or reuse a candidate image, run
              the browser, gateway and owner steps against it in its own container and tear it
              down (candidate.py makes NZP_GATEWAY_ARGS / NZP_OWNER_ARGS for that container)
  integration --container NAME --steps STEP... [--summary FILE]    run integration steps in order,
              waiting for start budget first; browser steps take their settings from the
              environment (see lobby-browsers/lib.mjs) with NZP_CONTAINER set to NAME (a
              different inherited NZP_CONTAINER is refused before anything runs);
              gateway/owner take their arguments from NZP_GATEWAY_ARGS / NZP_OWNER_ARGS
  build       --tag TAG [--summary FILE]                           docker build with time and cache counts
  summarize   FILE... [--bytes LABEL=PATH...]                      merge cost records into one summary

A docs-only change (Markdown, docs/, assets/, .gitignore) selects no lane at all. A path
the rules do not know selects every lane. Every number in a summary says what it is:
"measured" here, "historical" from an earlier record, or "unavailable".
"""
from __future__ import annotations

import argparse
import fnmatch
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable, Iterable

ROOT = Path(__file__).resolve().parents[1]
BROWSER = ["s1", "s2", "s3", "s4", "s5", "s6", "s7", "s8", "s9", "s10", "s11", "screenshots"]
INTEGRATION = ["gateway", "owner", *BROWSER]
UNIT_COMMANDS = {
    "web": ["python3", "-B", "-m", "unittest", "discover", "-s", "web/tests", "-t", "."],
    "supervisor": ["python3", "-B", "-m", "unittest", "discover", "-s", "nzp_supervisor/tests", "-t", "."],
    "verification": ["python3", "-B", "-m", "unittest", "discover", "-s", "verification/tests", "-t", "."],
    "build": ["python3", "-B", "-m", "unittest", "discover", "-s", "build/tests", "-t", "."],
}
START_BURST, START_WINDOW = 6, 300.0
# Supervisor starts each integration step makes (start, restart, map switch, rotation).
STARTS = {"ensure-running": 1, "gateway": 0, "s1": 0, "s2": 0, "s4": 0, "s5": 0, "screenshots": 0,
          "s3": 1, "s6": 1, "s7": 1, "s8": 1, "s9": 0, "s10": 2, "s11": 0, "owner": START_BURST}
ORDER = ["ensure-running", "gateway", "s1", "s2", "s4", "s5", "s6", "s7", "s8", "s9", "s10", "s11", "s3", "screenshots",
         "owner"]
# Scenarios whose map preparation is scripted (web/fixtures.py): each runs alone in a
# candidate container started with its fixture file, never against a real preparation.
SCRIPTED = {"s9": "verification/lobby-browsers/s9-fixtures.json"}

# (pattern, unit suites, static checks, image, compose, integration); first match wins.
RULES: list[tuple[str, list[str], list[str], bool, bool, list[str]]] = [
    ("NOTICE.md", [], [], True, False, []),
    ("LICENSE", [], [], True, False, []),
    ("web/tests/*", ["web"], [], False, False, []),
    ("nzp_supervisor/tests/*", ["supervisor"], [], False, False, []),
    ("web/admin.py", ["supervisor", "web"], [], True, False, ["owner", "screenshots"]),
    ("web/admin_static/*", ["supervisor", "web"], [], True, False, ["owner", "screenshots"]),
    ("web/*", ["supervisor", "web"], [], True, False, INTEGRATION),
    ("nzp_supervisor/*", ["supervisor", "web"], [], True, False, INTEGRATION),
    ("launcher/*", ["web"], [], True, False, ["gateway", *BROWSER]),
    ("verification/tests/*", ["verification"], [], False, False, []),
    ("verification/lanes.py", ["verification"], [], False, False, []),
    ("verification/__init__.py", ["verification"], [], False, False, []),
    ("verification/candidate.py", ["verification"], ["py-compile"], False, False, []),
    # Private read-only artifact export/receive utilities (non-runtime, excluded from image).
    ("verification/artifact_export.py", ["verification"], ["py-compile"], False, False, []),
    ("verification/artifact_receive.py", ["verification"], ["py-compile"], False, False, []),
    # The pinned browser runtime every scenario runs on.
    ("verification/browser-runtime/*", ["verification"], [], False, False, BROWSER),
    ("verification/check_gateway.py", [], ["py-compile"], False, False, ["gateway"]),
    ("verification/check_owner.py", [], ["py-compile"], False, False, ["owner"]),
    ("verification/lobby-browsers/lib.mjs", ["verification"], ["node-check"], False, False, BROWSER),
    ("verification/lobby-browsers/wait.mjs", ["verification"], ["node-check"], False, False, BROWSER),
    ("verification/lobby-browsers/screenshots.mjs", [], ["node-check"], False, False, ["screenshots"]),
    ("verification/lobby-browsers/geometry.mjs", [], ["node-check"], False, False, ["s5"]),
    # The container-free layout regression; run it by hand (docs/verification.md).
    ("verification/lobby-browsers/layout.mjs", [], ["node-check"], False, False, []),
    # The acceptance scenario's judgements, unit-tested in verification/tests/test_acceptance.mjs.
    ("verification/lobby-browsers/acceptance.mjs", ["verification"], ["node-check"], False, False, ["s10"]),
    ("verification/lobby-browsers/s[1-9].mjs", [], ["node-check"], False, False, None),  # the scenario itself
    ("verification/lobby-browsers/s[1-9][0-9].mjs", [], ["node-check"], False, False, None),
    ("verification/lobby-browsers/s9-fixtures.json", ["verification"], [], False, False, ["s9"]),
    ("compose.yaml", [], [], False, True, []),
    (".env.example", [], [], False, True, []),
    ("Dockerfile", [], [], True, False, INTEGRATION),
    (".dockerignore", [], [], True, False, INTEGRATION),
    ("build/tests/*", ["build"], [], False, False, []),
    ("build/*", ["build"], [], True, False, INTEGRATION),
    ("pins/*", ["build"], [], True, False, INTEGRATION),
    ("game/*", [], [], True, False, INTEGRATION),
    ("container/*", [], [], True, False, INTEGRATION),
]
DOCS = ["*.md", "docs/*", "assets/*", ".gitignore"]


def select(paths: Iterable[str]) -> dict:
    unit, static, integration, unknown = set(), set(), set(), []
    image = compose = False
    paths = sorted(set(paths))
    for path in paths:
        rule = next((r for r in RULES if fnmatch.fnmatchcase(path, r[0])), None)
        if rule is None:
            if any(fnmatch.fnmatchcase(path, d) for d in DOCS):
                continue
            unknown.append(path)
            continue
        _, u, s, i, c, checks = rule
        unit.update(u); static.update(s); image |= i; compose |= c
        integration.update(checks if checks is not None else [Path(path).stem])
    if unknown:
        unit.update(UNIT_COMMANDS); static.update(["node-check", "py-compile"])
        image = compose = True
        integration.update(INTEGRATION)
    lanes_needed = bool(unit or static or image or compose or integration)
    return {"paths": paths, "docs_only": bool(paths) and not lanes_needed and not unknown,
            "unit": sorted(unit), "static": sorted(static), "image": image, "compose": compose,
            "integration": [c for c in INTEGRATION if c in integration], "unknown": unknown}


# ---- change detection ---------------------------------------------------------------
def sha256_file(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def read_baseline(path: Path) -> dict[str, str]:
    """A candidate MANIFEST.json, or a `sha256sum` listing ("<hex>  <path>" per line)."""
    text = Path(path).read_text()
    if text.lstrip().startswith("{"):
        return {m["path"]: m["sha256"] for m in json.loads(text)["members"]}
    out = {}
    for line in text.splitlines():
        if line.strip():
            digest, name = line.split(None, 1)
            out[name.strip().removeprefix("*").removeprefix("./")] = digest
    return out


def source_files(root: Path = ROOT) -> list[str]:
    listed = subprocess.run(["git", "-C", str(root), "ls-files", "-co", "--exclude-standard", "-z"],
                            check=True, stdout=subprocess.PIPE).stdout
    return sorted(p for p in listed.decode().split("\0") if p)


def current_listing(root: Path, files: Iterable[str]) -> dict[str, str]:
    """Hashes of the files that exist. `git ls-files -c` still lists a tracked file deleted
    from the worktree; it is left out here, so it shows as changed. Only lstat's
    FileNotFoundError means deleted; any other error (an unreadable parent directory, a
    directory in the file's place, an unreadable file, a dangling symlink) is raised."""
    listing = {}
    for name in files:
        path = Path(root) / name
        try:
            path.lstat()
        except FileNotFoundError:
            continue
        listing[name] = sha256_file(path)
    return listing


def changed_paths(baseline: dict[str, str], current: dict[str, str]) -> list[str]:
    return sorted(p for p in set(baseline) | set(current) if baseline.get(p) != current.get(p))


# ---- start budget and integration order ----------------------------------------------
def wait_for_start_budget(need: int, status: Callable[[], dict], *, sleep=time.sleep, clock=time.monotonic,
                          timeout: float = 600.0, poll: float = 5.0, burst: int = START_BURST,
                          report: Callable[[str], None] = lambda note: None) -> float:
    """Wait until `need` more starts fit in the supervisor's window; returns seconds waited.

    Reads the supervisor's own count (nzp-ctl status: starts_in_window), never the game.
    A need above the limit waits for an empty window. `report` hears once that a wait began."""
    need = min(need, burst)
    begin = clock()
    reported = False
    while True:
        used = int(status().get("starts_in_window", 0))
        if used + need <= burst:
            return clock() - begin
        if not reported:
            report(f"start budget: {used} starts in the window, {need} needed; waiting up to {int(timeout)} s")
            reported = True
        if clock() - begin >= timeout:
            raise TimeoutError(f"start budget: {used} starts in the window, {need} needed")
        sleep(poll)


def plan(steps: Iterable[str]) -> list[dict]:
    wanted = set(steps) | {"ensure-running"}
    unknown = wanted - set(ORDER)
    if unknown:
        raise ValueError(f"unknown steps: {sorted(unknown)}")
    return [{"step": s, "starts": STARTS[s]} for s in ORDER if s in wanted]


# ---- cost records ----------------------------------------------------------------
def _run(argv: list[str]) -> int:
    return subprocess.run(argv, cwd=ROOT).returncode


def measure(step: str, argv: list[str], *, runner=_run, clock=time.monotonic, attempt: int = 1, **extra) -> dict:
    begin = clock()
    code = runner(argv)
    record = {"kind": "measured", "step": step, "command": argv, "exit": code,
              "elapsed_s": round(clock() - begin, 3), "attempt": attempt}
    record.update(extra)
    return record


def build_cache_stats(log: str) -> dict:
    steps = set(re.findall(r"^#(\d+) \[(?!internal)", log, re.M))
    cached = set(re.findall(r"^#(\d+) CACHED", log, re.M)) & steps
    return {"steps": len(steps), "cached": len(cached), "executed": len(steps) - len(cached)}


def byte_record(label: str, path: Path) -> dict:
    return {"kind": "measured", "item": label, "bytes": Path(path).stat().st_size, "path": str(path)}


# Settings that make a run a different variant of a step (another harness, viewport or
# capture mode), not a retry of it.
VARIANT_KEYS = ("harness", "viewport", "capture")


def variant(record: dict) -> dict:
    return {k: record[k] for k in VARIANT_KEYS if record.get(k)}


def summarize(records: list[dict]) -> dict:
    measured = [r for r in records if r.get("kind") == "measured" and "elapsed_s" in r]
    by_run: dict[tuple, list[dict]] = {}
    for r in measured:
        by_run.setdefault((r["step"], tuple(variant(r).items())), []).append(r)
    def name(step, settings):
        return f"{step} [{'; '.join(f'{k}={v}' for k, v in settings)}]" if settings else step
    variants: dict[str, list[dict]] = {}
    for step, settings in sorted(by_run, key=lambda key: (key[0], len(key[1]), json.dumps(key[1]))):
        variants.setdefault(step, []).append(dict(settings))
    return {
        "measured": {
            "total_s": round(sum(r["elapsed_s"] for r in measured), 3),
            "count": len(measured),
            "failed_steps": sorted({name(r["step"], tuple(variant(r).items())) for r in measured
                                    if r.get("exit") not in (0, None)}),
            "retried_steps": sorted({name(*key) for key, rs in by_run.items() if len(rs) > 1}),
            "variants": {step: vs for step, vs in variants.items() if len(vs) > 1},
            "slowest": [{"step": r["step"], "elapsed_s": r["elapsed_s"], **variant(r)}
                        for r in sorted(measured, key=lambda r: -r["elapsed_s"])[:10]],
            "bytes": [r for r in records if r.get("kind") == "measured" and "bytes" in r],
            "builds": [r for r in measured if "cache" in r],
        },
        "historical": {"count": sum(1 for r in records if r.get("kind") == "historical"),
                       "records": [r for r in records if r.get("kind") == "historical"]},
        "estimates": [r for r in records if r.get("kind") == "estimate"],
        "unavailable": [r["item"] for r in records if r.get("kind") == "unavailable"],
    }


# ---- command line ------------------------------------------------------------------
def _paths_from(args) -> list[str]:
    if args.paths:
        return args.paths
    return changed_paths(read_baseline(args.baseline), current_listing(ROOT, source_files()))


def _write(records: list[dict], path: str | None) -> None:
    if path:
        Path(path).write_text(json.dumps({"records": records, "summary": summarize(records)}, indent=1) + "\n")


def parse_ctl_status(text: str) -> dict:
    """The game's state from `nzp-ctl status` (the supervisor's own record, not a game query)."""
    reply = json.loads(text)
    if reply.get("ok") is not True or not isinstance(reply.get("status"), dict):
        raise ValueError(f"nzp-ctl status failed: {reply.get('error', 'no status')}")
    return reply["status"]


def child_environment(container: str, environ: dict) -> dict:
    """The environment for integration children, bound to the selected container.

    The browser scenarios read NZP_CONTAINER; one inherited for another container would
    make them act on it while `--container` names this one, so that is refused."""
    inherited = environ.get("NZP_CONTAINER")
    if inherited and inherited != container:
        raise ValueError(f"NZP_CONTAINER is {inherited!r} but --container is {container!r}; "
                         "unset it or make them match")
    return {**environ, "NZP_CONTAINER": container}


def browser_settings(environ: dict) -> dict:
    """The viewport and capture mode a browser step runs with, for its cost record."""
    out = {}
    if environ.get("VW") or environ.get("VH"):
        out["viewport"] = f"VW={environ.get('VW', '')} VH={environ.get('VH', '')}"
    if environ.get("NZP_CAPTURE"):
        out["capture"] = environ["NZP_CAPTURE"]
    return out


def _docker_status(container: str) -> dict:
    proc = subprocess.run(["docker", "exec", container, "nzp-ctl", "status"], stdout=subprocess.PIPE, text=True)
    return parse_ctl_status(proc.stdout)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("select", "fast"):
        p = sub.add_parser(name)
        src = p.add_mutually_exclusive_group(required=True)
        src.add_argument("--baseline", type=Path)
        src.add_argument("--paths", nargs="+")
        p.add_argument("--summary")
    p = sub.add_parser("plan"); p.add_argument("--steps", nargs="+", required=True)
    p = sub.add_parser("integration")
    target = p.add_mutually_exclusive_group(required=True)
    target.add_argument("--container", help="a running container to check")
    target.add_argument("--candidate", action="store_true",
                        help="build or reuse a candidate image and check it in its own container (candidate.py)")
    p.add_argument("--steps", nargs="+", required=True)
    p.add_argument("--fixtures", help="with --candidate: a verification fixture file (web/fixtures.py)")
    p.add_argument("--summary"); p.add_argument("--budget-timeout", type=float, default=600.0)
    p = sub.add_parser("build"); p.add_argument("--tag", required=True); p.add_argument("--summary")
    p.add_argument("--log", help="write the build output here")
    p = sub.add_parser("summarize"); p.add_argument("files", nargs="*"); p.add_argument("--bytes", nargs="*", default=[])
    args = ap.parse_args(argv)

    if args.cmd == "select":
        print(json.dumps(select(_paths_from(args)), indent=1))
        return 0
    if args.cmd == "plan":
        print(json.dumps(plan(args.steps), indent=1))
        return 0
    if args.cmd == "fast":
        sel = select(_paths_from(args))
        records = []
        for suite in sel["unit"]:
            records.append(measure(f"unit:{suite}", UNIT_COMMANDS[suite]))
        if "py-compile" in sel["static"]:
            records.append(measure("static:py-compile", ["python3", "-B", "-c",
                                   "import ast,sys\nfor f in sys.argv[1:]: ast.parse(open(f).read(), f)",
                                   "verification/check_gateway.py", "verification/check_owner.py",
                                   "verification/candidate.py", "verification/artifact_export.py",
                                   "verification/artifact_receive.py"]))
        if "node-check" in sel["static"]:
            for f in sorted((ROOT / "verification/lobby-browsers").glob("*.mjs")):
                records.append(measure(f"static:node-check:{f.name}", ["node", "--check", str(f.relative_to(ROOT))]))
        _write(records, args.summary)
        print(json.dumps({"selection": sel, "fast": [{k: r[k] for k in ("step", "exit", "elapsed_s")} for r in records],
                          "still_required": {k: sel[k] for k in ("image", "compose", "integration")}}, indent=1))
        return 1 if any(r["exit"] for r in records) else 0
    if args.cmd == "integration" and args.candidate:
        argv = [sys.executable, "-B", "verification/candidate.py", "--steps", *args.steps,
                "--budget-timeout", str(args.budget_timeout)]
        if args.fixtures:
            argv += ["--fixtures", args.fixtures]
        if args.summary:
            argv += ["--summary", args.summary]
        return subprocess.run(argv, cwd=ROOT).returncode
    if args.cmd == "integration" and args.fixtures:
        ap.error("--fixtures needs --candidate: fixtures are only for an isolated candidate container")
    if args.cmd == "integration":
        try:
            env = child_environment(args.container, dict(os.environ))
        except ValueError as error:
            print(f"lanes: {error}", file=sys.stderr)
            return 2
        run_child = lambda argv: subprocess.run(argv, cwd=ROOT, env=env).returncode
        records = []
        status = lambda: _docker_status(args.container)
        for step in plan(args.steps):
            name = step["step"]
            waited = wait_for_start_budget(step["starts"], status, timeout=args.budget_timeout,
                                           report=lambda note: print(f"lanes: {note}", file=sys.stderr, flush=True)) \
                if step["starts"] else 0.0
            if name == "ensure-running":
                if status().get("active_state") == "active":
                    records.append({"kind": "measured", "step": name, "exit": 0, "elapsed_s": 0.0, "attempt": 1,
                                    "note": "already running", "budget_wait_s": round(waited, 3)})
                    continue
                argv = ["docker", "exec", args.container, "nzp-ctl", "start"]
            elif name in ("gateway", "owner"):
                argv = ["python3", "-B", f"verification/check_{name}.py",
                        *shlex.split(os.environ.get(f"NZP_{name.upper()}_ARGS", ""))]
            else:
                argv = ["node", f"verification/lobby-browsers/{name}.mjs"]
            extra = browser_settings(env) if name in BROWSER else {}
            records.append(measure(name, argv, runner=run_child, budget_wait_s=round(waited, 3), **extra))
            _write(records, args.summary)
        print(json.dumps(summarize(records), indent=1))
        return 1 if any(r["exit"] for r in records) else 0
    if args.cmd == "build":
        log = []
        def runner(argv):
            proc = subprocess.run(argv, cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            log.append(proc.stdout)
            return proc.returncode
        record = measure("image", ["docker", "build", "--progress=plain", "-t", args.tag, "."], runner=runner)
        record["cache"] = build_cache_stats(log[0])
        if args.log:
            Path(args.log).write_text(log[0])
        _write([record], args.summary)
        print(json.dumps(record, indent=1))
        return record["exit"]
    if args.cmd == "summarize":
        records = []
        for f in args.files:
            records.extend(json.loads(Path(f).read_text())["records"])
        for item in args.bytes:
            label, _, path = item.partition("=")
            records.append(byte_record(label, Path(path)))
        records.append({"kind": "unavailable", "item": "provider token usage and billing (not exposed to this tool)"})
        print(json.dumps(summarize(records), indent=1))
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
