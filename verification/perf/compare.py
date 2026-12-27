#!/usr/bin/env python3
"""Compare two performance probe runs and parse Linux `ss -ti` TCP metrics.

Usage:
    python3 verification/perf/compare.py baseline.json candidate.json [--json out.json]
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any

# (metric_name, getter(run), direction) where direction is "lower" or "higher"
METRIC_SPECS: list[tuple[str, tuple[str, ...], str]] = [
    ("app_rtt_p50_ms", ("app_rtt_ms", "p50"), "lower"),
    ("app_rtt_p95_ms", ("app_rtt_ms", "p95"), "lower"),
    ("app_rtt_max_ms", ("app_rtt_ms", "max"), "lower"),
    ("input_to_ws_p50_ms", ("input_to_ws_ms", "p50"), "lower"),
    ("input_to_ws_p95_ms", ("input_to_ws_ms", "p95"), "lower"),
    ("sc_jitter_ms", ("steady", "sc", "jitter_ms"), "lower"),
    ("sc_p50_ms", ("steady", "sc", "p50_ms"), "lower"),
    ("sc_p95_ms", ("steady", "sc", "p95_ms"), "lower"),
    ("sc_p99_ms", ("steady", "sc", "p99_ms"), "lower"),
    ("sc_max_ms", ("steady", "sc", "max_ms"), "lower"),
    ("sc_coalesced_pct", ("steady", "sc", "coalesced_pct"), "lower"),
    ("sc_kbps", ("steady", "sc", "kbps"), "lower"),
    ("sc_hz", ("steady", "sc", "hz"), "higher"),
    ("cs_hz", ("steady", "cs", "hz"), "higher"),
    ("cs_p95_ms", ("steady", "cs", "p95_ms"), "lower"),
    ("fps_avg", ("steady", "fps", "avg"), "higher"),
    ("frame_p95_ms", ("steady", "fps", "p95_ms"), "lower"),
    ("frame_p99_ms", ("steady", "fps", "p99_ms"), "lower"),
    ("frame_max_ms", ("steady", "fps", "max_ms"), "lower"),
    ("long_tasks_count", ("steady", "long_tasks", "count"), "lower"),
    ("long_tasks_total_ms", ("steady", "long_tasks", "total_ms"), "lower"),
    ("lobby_polls_in_game", ("steady", "lobby_polls_in_game"), "lower"),
]


def _extract(data: dict[str, Any], path: tuple[str, ...]) -> float | None:
    cur: Any = data
    for key in path:
        if not isinstance(cur, dict) or key not in cur:
            return None
        cur = cur[key]
    if isinstance(cur, bool) or not isinstance(cur, (int, float)):
        return None
    return float(cur)


def improvement_pct(base: float, cand: float, direction: str) -> float:
    """Positive % means improvement, negative % means regression."""
    if base == 0.0:
        if cand == 0.0:
            return 0.0
        return -100.0 if direction == "lower" else 100.0
    if direction == "lower":
        return (base - cand) / abs(base) * 100.0
    return (cand - base) / abs(base) * 100.0


def compare_runs(baseline: dict[str, Any], candidate: dict[str, Any], target_pct: float = 50.0) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for name, path, direction in METRIC_SPECS:
        bval = _extract(baseline, path)
        cval = _extract(candidate, path)
        if bval is None or cval is None:
            continue
        imp = round(improvement_pct(bval, cval, direction), 2)
        rows.append({
            "metric": name,
            "direction": direction,
            "baseline": round(bval, 3),
            "candidate": round(cval, 3),
            "delta": round(cval - bval, 3),
            "improvement_pct": imp,
            "meets_50pct": imp >= target_pct,
        })
    return rows


_SS_RTT = re.compile(r"\brtt:([0-9.]+)/([0-9.]+)")
_SS_CWND = re.compile(r"\bcwnd:(\d+)")
_SS_RETRANS = re.compile(r"\bretrans:(\d+)/(\d+)")
_SS_LOST = re.compile(r"\blost:(\d+)")
_SS_MSS = re.compile(r"\bmss:(\d+)")
_SS_PACING = re.compile(r"\bpacing_rate\s+(\S+)")
_SS_CC = re.compile(r"^\s*(cubic|bbr|reno|vegas|bic|htcp|westwood)\b")


def parse_ss_ti(output: str, port: int) -> list[dict[str, Any]]:
    """Parse `ss -ti` output for ESTABLISHED connections involving `:port`."""
    lines = output.splitlines()
    results: list[dict[str, Any]] = []
    suffix = f":{port}"
    i = 0
    while i < len(lines):
        line = lines[i]
        parts = line.split()
        if len(parts) >= 5 and parts[0] == "ESTAB" and (parts[3].endswith(suffix) or parts[4].endswith(suffix)):
            detail = lines[i + 1] if i + 1 < len(lines) and lines[i + 1].startswith(("\t", " ")) else ""
            entry: dict[str, Any] = {
                "local": parts[3],
                "peer": parts[4],
                "recv_q": int(parts[1]),
                "send_q": int(parts[2]),
                "nodelay": "nodelay" in detail.split(),
            }
            if m := _SS_CC.search(detail):
                entry["cc"] = m.group(1)
            if m := _SS_RTT.search(detail):
                entry["rtt_ms"] = float(m.group(1))
                entry["rttvar_ms"] = float(m.group(2))
            if m := _SS_CWND.search(detail):
                entry["cwnd"] = int(m.group(1))
            if m := _SS_RETRANS.search(detail):
                entry["retrans_curr"] = int(m.group(1))
                entry["retrans_total"] = int(m.group(2))
            else:
                entry["retrans_curr"] = 0
                entry["retrans_total"] = 0
            if m := _SS_LOST.search(detail):
                entry["lost"] = int(m.group(1))
            else:
                entry["lost"] = 0
            if m := _SS_MSS.search(detail):
                entry["mss"] = int(m.group(1))
            if m := _SS_PACING.search(detail):
                entry["pacing_rate"] = m.group(1)
            results.append(entry)
            i += 2 if detail else 1
            continue
        i += 1
    return results


def format_table(rows: list[dict[str, Any]]) -> str:
    header = f"{'Metric':<24} {'Dir':<6} {'Baseline':>10} {'Candidate':>10} {'Delta':>10} {'Improve%':>9} {'50%+':>5}"
    lines = [header, "-" * len(header)]
    for r in rows:
        flag = "YES" if r["meets_50pct"] else "no"
        lines.append(
            f"{r['metric']:<24} {r['direction']:<6} {r['baseline']:>10.3f} {r['candidate']:>10.3f} "
            f"{r['delta']:>+10.3f} {r['improvement_pct']:>+8.1f}% {flag:>5}"
        )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("baseline", type=Path)
    ap.add_argument("candidate", type=Path)
    ap.add_argument("--json", type=Path, dest="out_json")
    args = ap.parse_args(argv)
    base = json.loads(args.baseline.read_text())
    cand = json.loads(args.candidate.read_text())
    rows = compare_runs(base, cand)
    print(format_table(rows))
    if args.out_json:
        args.out_json.write_text(json.dumps({"rows": rows}, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
