#!/usr/bin/env python3
"""Minimal fast GitHub pull-request check runner built on verification/lanes.py.

Selects required checks from the PR diff, runs only fast checks (selected unit
suites, static syntax checks, and compose config validation), and reports heavier
container/browser lanes honestly as NOT RUN rather than passing.
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from verification import lanes

COMMIT_SHA_RE = re.compile(r"^[0-9a-fA-F]{40}$")
FLASK_SUITES = frozenset({"web", "supervisor"})
COMPOSE_COMMANDS: tuple[tuple[str, list[str]], ...] = (
    ("compose:config", ["docker", "compose", "config", "--quiet"]),
    ("compose:env-example", ["docker", "compose", "--env-file", ".env.example", "config", "--quiet"]),
)


def validate_commit_sha(raw: str) -> str:
    """Accept only a strict 40-hex Git commit SHA."""
    if not isinstance(raw, str) or not COMMIT_SHA_RE.fullmatch(raw):
        raise ValueError(f"invalid 40-hex commit SHA: {raw!r}")
    return raw.lower()


def changes_for_base_sha(base_sha: str, root: Path = ROOT) -> list[lanes.Change]:
    sha = validate_commit_sha(base_sha)
    return lanes.git_diff_changes(f"{sha}..HEAD", root=root)


def _changes_from(args) -> list[lanes.Change]:
    if args.paths:
        return [lanes.Change(path=p, status="M") for p in args.paths]
    if args.git_diff:
        return lanes.git_diff_changes(args.git_diff, root=ROOT)
    return changes_for_base_sha(args.base_sha, root=ROOT)


def _fast_step_names(sel: dict) -> list[str]:
    steps = [f"unit:{suite}" for suite in sel["unit"]]
    if "py-compile" in sel["static"]:
        steps.append("static:py-compile")
    if "node-check" in sel["static"]:
        for path in sorted((ROOT / "verification/lobby-browsers").glob("*.mjs")):
            steps.append(f"static:node-check:{path.name}")
    if sel["compose"]:
        steps.extend(name for name, _ in COMPOSE_COMMANDS)
    return steps


def _not_run_report(sel: dict) -> dict:
    not_run: dict[str, dict] = {}
    if sel["image"]:
        not_run["image"] = {
            "status": "not_run",
            "reason": "Docker image build is not run in fast PR CI; run `python3 verification/lanes.py build --tag nzp-coop:local` on a supported Docker host.",
        }
    if sel["integration"]:
        not_run["integration"] = {
            "status": "not_run",
            "steps": sel["integration"],
            "reason": "Container and browser/gameplay integration suites require a supported Docker/browser host and are not run in fast PR CI; run `python3 verification/lanes.py integration --candidate --steps ...`.",
        }
    return not_run


def _render_summary_markdown(sel: dict, executed: list[dict], not_run: dict, complete: bool) -> str:
    lines = [
        "## Fast PR checks",
        "",
        f"- **Risk tier:** `{sel['risk']}`",
        f"- **Docs-only:** `{str(sel['docs_only']).lower()}`",
        f"- **Changed paths evaluated:** `{len(sel['paths'])}`",
        f"- **All selected lanes complete:** `{str(complete).lower()}`",
        "",
        "### Executed fast checks",
        "",
    ]
    if not executed:
        lines.append("No fast checks required for this diff.")
    else:
        lines.append("| Step | Status | Elapsed (s) |")
        lines.append("|---|---|---|")
        for rec in executed:
            status = "PASS" if rec["exit"] == 0 else f"FAIL (exit {rec['exit']})"
            lines.append(f"| `{rec['step']}` | {status} | {rec['elapsed_s']} |")

    lines.extend(["", "### Heavier lanes (NOT RUN in fast PR CI)", ""])
    if not not_run:
        lines.append("None required by selector.")
    else:
        if "image" in not_run:
            lines.append(f"- **`image`:** **NOT RUN** — {not_run['image']['reason']}")
        if "integration" in not_run:
            steps = ", ".join(f"`{s}`" for s in not_run["integration"]["steps"])
            lines.append(f"- **`integration` ({len(not_run['integration']['steps'])} steps):** **NOT RUN** ({steps}) — {not_run['integration']['reason']}")
    manual = sel.get("dependencies", {}).get("manual_checks") or []
    if manual:
        checks = ", ".join(f"`{m}`" for m in manual)
        lines.append(f"- **Manual checks:** **NOT RUN** ({checks})")
    lines.append("")
    return "\n".join(lines)


def _execute_fast_checks(sel: dict) -> list[dict]:
    records: list[dict] = []
    for suite in sel["unit"]:
        records.append(lanes.measure(f"unit:{suite}", lanes.UNIT_COMMANDS[suite]))
    if "py-compile" in sel["static"]:
        records.append(lanes.measure("static:py-compile", [
            "python3", "-B", "-c",
            "import ast,sys\nfor f in sys.argv[1:]: ast.parse(open(f).read(), f)",
            *lanes.PY_COMPILE_TARGETS,
        ]))
    if "node-check" in sel["static"]:
        for path in sorted((ROOT / "verification/lobby-browsers").glob("*.mjs")):
            records.append(lanes.measure(
                f"static:node-check:{path.name}",
                ["node", "--check", str(path.relative_to(ROOT))],
            ))
    if sel["compose"]:
        for name, argv in COMPOSE_COMMANDS:
            records.append(lanes.measure(name, argv))
    return records


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("plan", "run"):
        p = sub.add_parser(name)
        src = p.add_mutually_exclusive_group(required=True)
        src.add_argument("--base-sha", help="40-hex PR base commit SHA (diffs <base-sha>..HEAD)")
        src.add_argument("--git-diff", help="git diff revision or range (e.g. origin/main)")
        src.add_argument("--paths", nargs="+", help="explicit changed paths for testing")
        if name == "plan":
            p.add_argument("--github-output", help="append static step outputs (needs_flask) to this file")
        else:
            p.add_argument("--summary-md", help="append Markdown step summary to this file")
    args = ap.parse_args(argv)

    try:
        sel = lanes.select_changes(_changes_from(args))
    except (ValueError, subprocess.CalledProcessError) as error:
        print(f"pr_checks: {error}", file=sys.stderr)
        return 2

    needs_flask = bool(set(sel["unit"]) & FLASK_SUITES)
    not_run = _not_run_report(sel)

    if args.cmd == "plan":
        payload = {
            "selection": sel,
            "needs_flask": needs_flask,
            "fast_steps": _fast_step_names(sel),
            "not_run": not_run,
        }
        if args.github_output:
            with Path(args.github_output).open("a", encoding="utf-8") as fh:
                fh.write(f"needs_flask={'true' if needs_flask else 'false'}\n")
        print(json.dumps(payload, indent=1))
        return 0

    records = _execute_fast_checks(sel)
    failed = any(r["exit"] != 0 for r in records)
    complete = not failed and not not_run
    payload = {
        "selection": sel,
        "executed": [{k: r[k] for k in ("step", "exit", "elapsed_s")} for r in records],
        "not_run": not_run,
        "complete": complete,
    }
    if args.summary_md:
        with Path(args.summary_md).open("a", encoding="utf-8") as fh:
            fh.write(_render_summary_markdown(sel, records, not_run, complete))
    print(json.dumps(payload, indent=1))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
