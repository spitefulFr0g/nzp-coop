#!/usr/bin/env python3
"""Pick and run the checks a change needs, and record what each one cost.

Lanes, cheapest first:
  fast         unit suites (web, supervisor, verification, build) and syntax checks; seconds
  image        docker build under a new tag; the build's test stage reruns both suites
  compose      docker compose config
  integration  checks against a running container: check_gateway.py, check_owner.py,
               the browser scenarios s1-s12 and screenshots.mjs; minutes, and they use
               the game's start limit (6 starts in 300 s). s9 is scripted: it runs alone,
               in its own candidate container, with its fixture file (SCRIPTED)

Commands:
  select      --baseline MANIFEST.json|listing | --paths P... | --git-diff REV
                                                                   print risk and lanes as JSON
  fast        (same input options) [--summary FILE]                run the fast lane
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

A docs-only change (Markdown, docs/, assets/, .gitignore) selects low risk and no lane.
Small unrelated presentation or fixture edits select standard risk with targeted checks
instead of the full multiplayer suite. Unknown, ambiguous, auth/network/engine, and
policy changes select high risk and retain conservative safety coverage. Every number in
a summary says what it is: "measured" here, "historical" from an earlier record, or
"unavailable".
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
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
BROWSER = ["s1", "s2", "s3", "s4", "s5", "s6", "s7", "s8", "s9", "s10", "s11", "s12", "screenshots"]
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
          "s3": 1, "s6": 1, "s7": 1, "s8": 1, "s9": 0, "s10": 2, "s11": 0, "s12": 0, "owner": START_BURST}
# s11 and s12 need a long idle match, so they run before s6-s10 leave a harsher map loaded.
ORDER = ["ensure-running", "gateway", "s1", "s2", "s4", "s5", "s11", "s12", "s6", "s7", "s8", "s9", "s10", "s3", "screenshots",
         "owner"]
# Scenarios whose map preparation is scripted (web/fixtures.py): each runs alone in a
# candidate container started with its fixture file, never against a real preparation.
SCRIPTED = {"s9": "verification/lobby-browsers/s9-fixtures.json"}

RISK_ORDER = {"low": 0, "standard": 1, "high": 2}
AMBIGUOUS_STATUSES = frozenset({"T", "U", "X", "B"})
KNOWN_SAFE_STATUSES = frozenset({"A", "M", "D", "R", "C"})
SINGLE_PATH_STATUSES = frozenset({"A", "M", "D"}) | AMBIGUOUS_STATUSES


@dataclass(frozen=True)
class Rule:
    pattern: str
    unit: tuple[str, ...]
    static: tuple[str, ...]
    image: bool
    compose: bool
    integration: tuple[str, ...] | None  # None means the scenario stem itself
    risk: str
    category: str
    reason: str


@dataclass(frozen=True)
class Change:
    path: str
    status: str = "M"
    old_path: str | None = None


ALL_UNITS = tuple(sorted(UNIT_COMMANDS))
ALL_STATIC = ("node-check", "py-compile")

# First match wins. Deliberate policy narrowings and hardenings are documented in docs/verification.md.
RULES: list[Rule] = [
    Rule("NOTICE.md", (), (), True, False, (), "low", "packaging-notice",
         "shipped notice file; image build check only"),
    Rule("LICENSE", (), (), True, False, (), "low", "packaging-notice",
         "shipped license file; image build check only"),
    Rule("web/tests/*", ("web",), (), False, False, (), "low", "unit-tests",
         "web unit tests only; no runtime image or multiplayer impact"),
    Rule("nzp_supervisor/tests/*", ("supervisor",), (), False, False, (), "low", "unit-tests",
         "supervisor unit tests only; no runtime image or multiplayer impact"),
    Rule("web/admin.py", ("supervisor", "web"), (), True, False, ("owner", "screenshots"), "standard", "owner-panel",
         "owner panel backend; checks owner port and screenshots without multiplayer lobby scenarios"),
    Rule("web/admin_static/*", ("supervisor", "web"), (), True, False, ("owner", "screenshots"), "standard", "owner-panel",
         "owner panel static asset; checks owner port and screenshots without multiplayer lobby scenarios"),
    Rule("web/fixtures.py", ("supervisor", "web"), (), True, False, ("s9",), "standard", "verification-fixtures",
         "verification-only fixtures module (off in production); checks unit suites, image, and scripted s9 fixture scenario"),
    Rule("web/auth.py", ("supervisor", "web"), (), True, False, tuple(INTEGRATION), "high", "auth-security",
         "authentication, sessions, and WebSocket gateway; retains full conservative coverage"),
    Rule("web/*", ("supervisor", "web"), (), True, False, tuple(INTEGRATION), "high", "runtime-web",
         "player web/lobby/control runtime; retains full conservative coverage"),
    Rule("nzp_supervisor/*", ("supervisor", "web"), (), True, False, tuple(INTEGRATION), "high", "runtime-supervisor",
         "supervisor process, credentials, and game control; retains full conservative coverage"),
    Rule("launcher/*.css", ("web",), (), True, False, ("gateway", "s5", "screenshots"), "standard", "launcher-presentation",
         "launcher stylesheet; checks asset serving, layout geometry (s5), and screenshots without full multiplayer suite"),
    Rule("launcher/*.png", ("web",), (), True, False, ("gateway", "s5", "screenshots"), "standard", "launcher-presentation",
         "launcher image asset; checks asset serving, layout geometry (s5), and screenshots without full multiplayer suite"),
    Rule("launcher/*.svg", ("web",), (), True, False, ("gateway", "s5", "screenshots"), "standard", "launcher-presentation",
         "launcher image asset; checks asset serving, layout geometry (s5), and screenshots without full multiplayer suite"),
    Rule("launcher/*.webp", ("web",), (), True, False, ("gateway", "s5", "screenshots"), "standard", "launcher-presentation",
         "launcher image asset; checks asset serving, layout geometry (s5), and screenshots without full multiplayer suite"),
    Rule("launcher/*.ico", ("web",), (), True, False, ("gateway", "s5", "screenshots"), "standard", "launcher-presentation",
         "launcher icon asset; checks asset serving, layout geometry (s5), and screenshots without full multiplayer suite"),
    # Its unit tests are verification/tests/test_launcher_*.mjs.
    Rule("launcher/*", ("verification", "web"), (), True, False, ("gateway", *BROWSER), "high", "launcher-runtime",
         "launcher script or markup driving WebSocket, engine, and lobby UI; retains gateway and all browser scenarios"),
    Rule("verification/tests/*", ("verification",), (), False, False, (), "low", "unit-tests",
         "verification unit tests only"),
    Rule("verification/lanes.py", ALL_UNITS, ALL_STATIC, False, False, (), "high", "verification-policy",
         "verification selection policy and lane runner; runs all unit suites and static checks"),
    Rule("verification/preview.py", ("verification",), ("py-compile",), False, False, (), "high", "verification-policy",
         "disposable branch preview runner and container isolation; runs verification unit suite and python syntax check"),
    Rule("verification/__init__.py", ("verification",), ("py-compile",), False, False, (), "standard", "verification-harness",
         "verification package initializer; runs verification unit suite and python syntax check"),
    Rule("verification/artifact_*.py", ("verification",), ("py-compile",), False, False, (), "standard", "verification-harness",
         "private artifact transfer utilities; runs verification unit suite and python syntax check"),
    Rule("verification/candidate.py", ("verification",), ("py-compile",), False, False, (), "high", "verification-policy",
         "candidate verification harness and isolation policy; runs verification unit suite and python syntax check"),
    Rule("verification/perf/*.py", ("verification",), ("py-compile",), False, False, (), "standard", "verification-harness",
         "on-demand performance harness; runs verification unit suite and python syntax check"),
    Rule("verification/perf/*.mjs", ("verification",), ("node-check",), False, False, (), "standard", "verification-harness",
         "on-demand performance probes; runs verification unit suite and javascript syntax check"),
    # The pinned browser runtime every scenario runs on.
    Rule("verification/browser-runtime/*", ("verification",), (), False, False, tuple(BROWSER), "high", "verification-policy",
         "pinned browser runtime; runs verification unit suite and all browser scenarios"),
    Rule("verification/check_gateway.py", (), ("py-compile",), False, False, ("gateway",), "standard", "verification-check",
         "gateway verification script; runs syntax check and gateway integration step"),
    Rule("verification/check_owner.py", (), ("py-compile",), False, False, ("owner",), "standard", "verification-check",
         "owner verification script; runs syntax check and owner integration step"),
    Rule("verification/lobby-browsers/lib.mjs", ("verification",), ("node-check",), False, False, tuple(BROWSER), "high", "verification-harness",
         "shared browser harness library; runs verification suite, node syntax check, and all browser scenarios"),
    Rule("verification/lobby-browsers/wait.mjs", ("verification",), ("node-check",), False, False, tuple(BROWSER), "high", "verification-harness",
         "shared browser wait helper; runs verification suite, node syntax check, and all browser scenarios"),
    Rule("verification/lobby-browsers/screenshots.mjs", (), ("node-check",), False, False, ("screenshots",), "low", "verification-scenario",
         "screenshot capture script; runs syntax check and screenshots step"),
    Rule("verification/lobby-browsers/geometry.mjs", (), ("node-check",), False, False, ("s5",), "low", "verification-scenario",
         "layout geometry assertion helper; runs syntax check and s5"),
    # The container-free layout regression; run it by hand (docs/verification.md).
    Rule("verification/lobby-browsers/layout.mjs", (), ("node-check",), False, False, (), "low", "verification-scenario",
         "container-free layout check script; runs syntax check (run layout.mjs by hand)"),
    # The acceptance scenario's judgements, unit-tested in verification/tests/test_acceptance.mjs.
    Rule("verification/lobby-browsers/acceptance.mjs", ("verification",), ("node-check",), False, False, ("s10",), "standard", "verification-scenario",
         "acceptance judgement helper; runs verification suite, syntax check, and s10"),
    # The multiplayer capacity/slot-reuse scenario's judgements, unit-tested in verification/tests/test_harness_defects.mjs.
    Rule("verification/lobby-browsers/multiplayer.mjs", ("verification",), ("node-check",), False, False, ("s12",), "standard", "verification-scenario",
         "multiplayer capacity and slot-reuse judgement helper; runs verification suite, syntax check, and s12"),
    Rule("verification/lobby-browsers/s[1-9].mjs", (), ("node-check",), False, False, None, "standard", "verification-scenario",
         "single browser scenario; runs syntax check and that scenario"),
    Rule("verification/lobby-browsers/s[1-9][0-9].mjs", (), ("node-check",), False, False, None, "standard", "verification-scenario",
         "single browser scenario; runs syntax check and that scenario"),
    Rule("verification/lobby-browsers/s9-fixtures.json", ("verification",), (), False, False, ("s9",), "standard", "verification-fixtures",
         "s9 scripted fixture input; runs verification suite and scripted s9 scenario"),
    Rule("compose.yaml", (), (), False, True, (), "standard", "compose-config",
         "Compose deployment configuration; runs compose config check"),
    Rule(".env.example", (), (), False, True, (), "standard", "compose-config",
         "example environment configuration; runs compose config check"),
    Rule("Dockerfile", ALL_UNITS, (), True, False, tuple(INTEGRATION), "high", "build-policy",
         "container build policy; retains all unit suites, image build, and full integration"),
    Rule(".dockerignore", ALL_UNITS, (), True, False, tuple(INTEGRATION), "high", "build-policy",
         "build context allowlist policy; retains all unit suites, image build, and full integration"),
    Rule(".github/workflows/*", ALL_UNITS, ALL_STATIC, True, True, tuple(INTEGRATION), "high", "ci-policy",
         "CI/release workflow policy; retains full conservative coverage"),
    Rule("build/tests/*", ("build",), (), False, False, (), "low", "unit-tests",
         "build unit tests only"),
    Rule("build/*", ("build",), (), True, False, tuple(INTEGRATION), "high", "build-engine",
         "build and repack tooling; retains build unit suite, image build, and full integration"),
    Rule("pins/*", ("build",), (), True, False, tuple(INTEGRATION), "high", "build-engine",
         "pinned upstream artifacts; retains build unit suite, image build, and full integration"),
    Rule("game/*", (), (), True, False, tuple(INTEGRATION), "high", "engine",
         "game engine or server patch; retains image build and full integration"),
    Rule("container/*", (), (), True, False, tuple(INTEGRATION), "high", "runtime-container",
         "container entrypoint or control binary; retains image build and full integration"),
]
DOCS = ["*.md", "docs/*", "assets/*", ".gitignore"]


def _normalize_path(raw: str) -> str | None:
    if not raw or not raw.strip() or "\x00" in raw or raw.startswith("/") or "\\" in raw:
        return None
    parts = [p for p in raw.split("/") if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts):
        return None
    return "/".join(parts)


def parse_git_name_status(raw: bytes | str) -> list[Change]:
    """Parse `git diff --name-status -z -M` (preferred) or newline/tab-delimited name-status output.

    Renames and copies keep BOTH old and new paths so neither side can hide a sensitive change.
    Malformed or truncated entries raise ValueError instead of silently falling back to low risk.
    """
    if isinstance(raw, bytes):
        text = raw.decode("utf-8", errors="surrogateescape")
        nul_mode = True
    else:
        text = raw
        nul_mode = "\x00" in text

    changes: list[Change] = []
    if nul_mode:
        if not text:
            return []
        if not text.endswith("\x00"):
            raise ValueError("truncated NUL-delimited git name-status output: missing trailing NUL")
        tokens = text.split("\x00")[:-1]
        i = 0
        while i < len(tokens):
            code = tokens[i]
            i += 1
            if not code:
                raise ValueError("empty status token in git name-status output")
            kind = code[0]
            if kind in ("R", "C") and re.fullmatch(r"[RC][0-9]{0,3}", code):
                if i + 1 >= len(tokens):
                    raise ValueError(f"incomplete rename/copy entry for status {code!r}")
                old_path, new_path = tokens[i], tokens[i + 1]
                i += 2
                changes.append(Change(path=new_path, status=kind, old_path=old_path))
            elif code in SINGLE_PATH_STATUSES:
                if i >= len(tokens):
                    raise ValueError(f"missing path for status {code!r}")
                path = tokens[i]
                i += 1
                changes.append(Change(path=path, status=code))
            else:
                raise ValueError(f"unsupported git status token: {code!r}")
        return changes

    for line in text.splitlines():
        if not line.strip():
            continue
        parts = line.split("\t")
        code = parts[0]
        kind = code[:1]
        if kind in ("R", "C") and re.fullmatch(r"[RC][0-9]{0,3}", code):
            if len(parts) != 3:
                raise ValueError(f"incomplete rename/copy line: {line!r}")
            changes.append(Change(path=parts[2], status=kind, old_path=parts[1]))
        elif code in SINGLE_PATH_STATUSES:
            if len(parts) != 2:
                raise ValueError(f"invalid status line: {line!r}")
            changes.append(Change(path=parts[1], status=code))
        else:
            raise ValueError(f"unsupported git status token: {code!r}")
    return changes


def git_diff_changes(rev: str, root: Path = ROOT) -> list[Change]:
    """Read changed paths and statuses from `git diff --name-status -z -M <rev> --`."""
    if not rev or rev.startswith("-"):
        raise ValueError(f"invalid git diff revision: {rev!r}")
    proc = subprocess.run(["git", "-C", str(root), "diff", "--name-status", "-z", "-M", rev, "--"],
                          check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    return parse_git_name_status(proc.stdout)


def _apply_full_conservative(unit: set[str], static: set[str], integration: set[str]) -> tuple[bool, bool]:
    unit.update(ALL_UNITS)
    static.update(ALL_STATIC)
    integration.update(INTEGRATION)
    return True, True


def select_changes(changes: Iterable[Change]) -> dict:
    unit: set[str] = set()
    static: set[str] = set()
    integration: set[str] = set()
    unknown: list[str] = []
    decisions: list[dict] = []
    seen_paths: set[str] = set()
    image = compose = False
    max_risk = "low"

    def bump_risk(level: str) -> None:
        nonlocal max_risk
        if RISK_ORDER[level] > RISK_ORDER[max_risk]:
            max_risk = level

    expanded: list[tuple[str, str, str | None]] = []
    for change in changes:
        if change.status in ("R", "C"):
            if change.old_path is None:
                expanded.append((change.path, "X", "missing-old"))
            else:
                expanded.append((change.old_path, change.status, "old"))
                expanded.append((change.path, change.status, "new"))
        else:
            expanded.append((change.path, change.status, None))

    expanded.sort(key=lambda item: (item[0], item[1], item[2] or ""))

    for raw_path, status, side in expanded:
        norm = _normalize_path(raw_path)
        display_path = norm if norm is not None else raw_path
        seen_paths.add(display_path)

        if status not in KNOWN_SAFE_STATUSES:
            bump_risk("high")
            i, c = _apply_full_conservative(unit, static, integration)
            image |= i
            compose |= c
            entry = {"path": display_path, "status": status, "risk": "high",
                     "category": "ambiguous-status", "rule": None,
                     "reason": f"ambiguous git status {status!r}; retaining full conservative coverage"}
            if side:
                entry["side"] = side
            decisions.append(entry)
            continue

        if norm is None:
            bump_risk("high")
            unknown.append(raw_path)
            i, c = _apply_full_conservative(unit, static, integration)
            image |= i
            compose |= c
            entry = {"path": raw_path, "status": status, "risk": "high",
                     "category": "ambiguous-path", "rule": None,
                     "reason": "ambiguous or unsafe path; retaining full conservative coverage"}
            if side:
                entry["side"] = side
            decisions.append(entry)
            continue

        rule = next((r for r in RULES if fnmatch.fnmatchcase(norm, r.pattern)), None)
        if rule is None:
            if any(fnmatch.fnmatchcase(norm, d) for d in DOCS):
                entry = {"path": norm, "status": status, "risk": "low", "category": "docs",
                         "rule": "DOCS", "reason": "documentation or repo metadata only"}
                if side:
                    entry["side"] = side
                decisions.append(entry)
                continue
            bump_risk("high")
            unknown.append(norm)
            i, c = _apply_full_conservative(unit, static, integration)
            image |= i
            compose |= c
            entry = {"path": norm, "status": status, "risk": "high", "category": "unknown",
                     "rule": None, "reason": "unrecognized path; retaining full conservative coverage"}
            if side:
                entry["side"] = side
            decisions.append(entry)
            continue

        bump_risk(rule.risk)
        unit.update(rule.unit)
        static.update(rule.static)
        image |= rule.image
        compose |= rule.compose
        checks = rule.integration if rule.integration is not None else (Path(norm).stem,)
        integration.update(checks)
        if status == "D" and rule.integration is None:
            unit.add("verification")
        entry = {"path": norm, "status": status, "risk": rule.risk, "category": rule.category,
                 "rule": rule.pattern, "reason": rule.reason}
        if side:
            entry["side"] = side
        decisions.append(entry)

    paths = sorted(seen_paths)
    ordered_integration = [c for c in INTEGRATION if c in integration]
    lanes_needed = bool(unit or static or image or compose or ordered_integration)
    docs_only = bool(paths) and not lanes_needed and not unknown and all(d["category"] == "docs" for d in decisions)

    if not decisions:
        reasons = ["no changed paths"]
    else:
        reasons = list(dict.fromkeys(f"{d['path']} ({d['risk']}/{d['category']}): {d['reason']}" for d in decisions))
        risks_seen = {d["risk"] for d in decisions}
        if len(risks_seen) > 1:
            reasons.append(f"mixed-risk change ({', '.join(sorted(risks_seen, key=RISK_ORDER.__getitem__))}); "
                           f"escalated to {max_risk} risk with union of required checks")

    scripted_fixtures = {step: SCRIPTED[step] for step in ordered_integration if step in SCRIPTED}
    manual_checks = ["verification/lobby-browsers/layout.mjs"] if any(p.startswith("launcher/") for p in paths) else []
    dependencies = {
        "integration_order": [s["step"] for s in plan(ordered_integration)] if ordered_integration else [],
        "scripted_fixtures": scripted_fixtures,
        "separate_runs": list(scripted_fixtures),
        "manual_checks": manual_checks,
        "requires_image_for_integration": bool(image and ordered_integration),
    }

    return {
        "paths": paths,
        "risk": max_risk,
        "docs_only": docs_only,
        "unit": sorted(unit),
        "static": sorted(static),
        "image": image,
        "compose": compose,
        "integration": ordered_integration,
        "unknown": sorted(set(unknown)),
        "reasons": reasons,
        "decisions": decisions,
        "dependencies": dependencies,
    }


def select(paths: Iterable[str]) -> dict:
    return select_changes([Change(path=p, status="M") for p in paths])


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
def _changes_from(args) -> list[Change]:
    if args.paths:
        return [Change(path=p, status="M") for p in args.paths]
    if args.git_diff:
        return git_diff_changes(args.git_diff, root=ROOT)
    baseline = read_baseline(args.baseline)
    current = current_listing(ROOT, source_files())
    out = []
    for path in changed_paths(baseline, current):
        if path in baseline and path not in current:
            status = "D"
        elif path not in baseline and path in current:
            status = "A"
        else:
            status = "M"
        out.append(Change(path=path, status=status))
    return out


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
        src.add_argument("--git-diff", help="git diff revision or range (e.g. origin/main or origin/main..HEAD)")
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
        try:
            sel = select_changes(_changes_from(args))
        except (ValueError, subprocess.CalledProcessError) as error:
            print(f"lanes: {error}", file=sys.stderr)
            return 2
        print(json.dumps(sel, indent=1))
        return 0
    if args.cmd == "plan":
        print(json.dumps(plan(args.steps), indent=1))
        return 0
    if args.cmd == "fast":
        try:
            sel = select_changes(_changes_from(args))
        except (ValueError, subprocess.CalledProcessError) as error:
            print(f"lanes: {error}", file=sys.stderr)
            return 2
        records = []
        for suite in sel["unit"]:
            records.append(measure(f"unit:{suite}", UNIT_COMMANDS[suite]))
        scripts = [f for f in source_files(ROOT) if f.startswith("verification/") and (ROOT / f).exists()]
        if "py-compile" in sel["static"]:
            records.append(measure("static:py-compile", ["python3", "-B", "-c",
                                   "import ast,sys\nfor f in sys.argv[1:]: ast.parse(open(f).read(), f)",
                                   *(f for f in scripts if f.endswith(".py"))]))
        if "node-check" in sel["static"]:
            for f in scripts:
                if f.endswith(".mjs") and "/tests/" not in f:
                    records.append(measure(f"static:node-check:{Path(f).name}", ["node", "--check", f]))
        _write(records, args.summary)
        failed = any(r["exit"] for r in records)
        complete = not failed and not (sel["image"] or sel["compose"] or sel["integration"])
        print(json.dumps({"selection": sel, "fast": [{k: r[k] for k in ("step", "exit", "elapsed_s")} for r in records],
                          "still_required": {k: sel[k] for k in ("image", "compose", "integration")},
                          "complete": complete}, indent=1))
        return 1 if failed else 0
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
