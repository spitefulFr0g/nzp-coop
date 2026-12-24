#!/usr/bin/env python3
"""Isolated server harness & zero-query telemetry collector for in-game perf tests.

Starts a candidate container bound to requested address(es), collects server CPU,
memory, host TCP socket metrics (`ss -ti`), and container logs without ever
sending extra Quake status queries to the game, and tears down cleanly.

Examples:
    python3 verification/perf/server_harness.py start \\
        --name nzp-perf-bench --bind 127.0.0.1 --bind 192.168.1.20 \\
        --player-port 18680 --owner-port 18681 --out verification/out/perf/run1
    python3 verification/perf/server_harness.py monitor \\
        --name nzp-perf-bench --player-port 18680 --duration 60 \\
        --out verification/out/perf/run1/server-telemetry.json
    python3 verification/perf/server_harness.py stop --name nzp-perf-bench --out verification/out/perf/run1
"""
from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from verification import candidate, lanes  # noqa: E402
from verification.perf.compare import parse_ss_ti  # noqa: E402


def _capture(argv: list[str], timeout: float = 15.0) -> subprocess.CompletedProcess:
    return subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                          errors="replace", timeout=timeout)


def _write_secret(path: Path, value: str) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(value + "\n")


def container_name(value: str) -> str:
    """Only names this harness owns: start and stop delete the container and its volume."""
    if not re.fullmatch(r"nzp-perf-[A-Za-z0-9_.-]+", value):
        raise argparse.ArgumentTypeError("must start with nzp-perf-")
    return value


def remove(name: str) -> None:
    _capture(["docker", "rm", "--force", name], timeout=30.0)
    _capture(["docker", "volume", "rm", "--force", name], timeout=30.0)


def cmd_start(args: argparse.Namespace) -> int:
    out = Path(args.out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    remove(args.name)
    image = args.image or candidate.candidate_tag(lanes.ROOT, lanes.source_files(lanes.ROOT))
    if _capture(["docker", "image", "inspect", image]).returncode != 0:
        print(f"Building missing candidate image {image}...", file=sys.stderr)
        res = subprocess.run(["docker", "build", "-t", image, "."], cwd=lanes.ROOT)
        if res.returncode != 0:
            return res.returncode

    player_pw = args.player_password or secrets.token_urlsafe(16)
    owner_pw = secrets.token_urlsafe(20)
    sec_dir = out / "secrets"
    _write_secret(sec_dir / "player", player_pw)
    _write_secret(sec_dir / "owner", owner_pw)

    binds = list(dict.fromkeys(args.bind or ["127.0.0.1"]))
    origins = [f"http://{addr}:{args.player_port}" for addr in binds]
    owner_origin = f"http://127.0.0.1:{args.owner_port}"

    argv = [
        "docker", "run", "--detach", "--name", args.name, "--platform", "linux/amd64",
        "--security-opt", "no-new-privileges:true", "--cap-drop", "ALL",
    ]
    for cap in candidate.CAPABILITIES:
        argv += ["--cap-add", cap]
    for addr in binds:
        argv += ["--publish", f"{addr}:{args.player_port}:8080"]
    argv += [
        "--publish", f"127.0.0.1:{args.owner_port}:8081",
        "--volume", f"{args.name}:/data",
        "--volume", f"{sec_dir}:/run/nzp-perf/secrets:ro",
        "--env", f"NZP_PUBLIC_ORIGIN={' '.join(origins)}",
        "--env", f"NZP_OWNER_ORIGIN={owner_origin}",
        "--env", "NZP_PLAYER_PASSWORD_FILE=/run/nzp-perf/secrets/player",
        "--env", "NZP_OWNER_PASSWORD_FILE=/run/nzp-perf/secrets/owner",
        "--env", "NZP_AUTOSTART=1",
        "--env", f"NZP_MAX_PLAYERS={args.max_players}",
        image,
    ]
    proc = _capture(argv, timeout=30.0)
    if proc.returncode != 0:
        print(proc.stderr or proc.stdout, file=sys.stderr)
        return 1

    deadline = time.monotonic() + 45.0
    ready_record = None
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{args.player_port}/healthz", timeout=2.0) as resp:
                if resp.status == 200:
                    rd = _capture(["docker", "exec", args.name, "cat", "/run/nzp/game/readiness.json"])
                    if rd.returncode == 0 and rd.stdout.strip():
                        parsed = json.loads(rd.stdout)
                        if parsed.get("state") == "ready":
                            ready_record = parsed
                            break
        except Exception:
            pass
        time.sleep(0.5)
    if not ready_record:
        print("Container did not become ready within 45 s", file=sys.stderr)
        return 1

    release = json.loads(_capture(["docker", "exec", args.name, "cat", "/opt/nzp/release.json"]).stdout)
    session = {
        "container": args.name,
        "image": image,
        "release_id": release["release_id"],
        "player_port": args.player_port,
        "owner_port": args.owner_port,
        "origins": origins,
        "initial_readiness": ready_record,
        "started_epoch_ms": int(time.time() * 1000),
    }
    (out / "session.json").write_text(json.dumps(session, indent=2) + "\n")
    print(json.dumps(session, indent=2))
    return 0


def cmd_monitor(args: argparse.Namespace) -> int:
    out_path = Path(args.out).resolve()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    samples = []
    start = time.monotonic()
    while time.monotonic() - start < args.duration:
        t_epoch = int(time.time() * 1000)
        stats_proc = _capture([
            "docker", "stats", "--no-stream",
            "--format", "{{.CPUPerc}}\t{{.MemUsage}}\t{{.NetIO}}\t{{.PIDs}}",
            args.name,
        ])
        ss_proc = _capture(["ss", "-ti", "state", "established", f"( sport = :{args.player_port} or dport = :{args.player_port} )"])
        rd_proc = _capture(["docker", "exec", args.name, "cat", "/run/nzp/game/readiness.json"])
        cpu_pct = None
        mem_usage = ""
        net_io = ""
        pids = None
        if stats_proc.returncode == 0 and stats_proc.stdout.strip():
            parts = stats_proc.stdout.strip().split("\t")
            if len(parts) >= 4:
                try:
                    cpu_pct = float(parts[0].rstrip("%"))
                except ValueError:
                    pass
                mem_usage, net_io = parts[1], parts[2]
                try:
                    pids = int(parts[3])
                except ValueError:
                    pass
        tcp_conns = parse_ss_ti(ss_proc.stdout, port=args.player_port) if ss_proc.returncode == 0 else []
        readiness = None
        if rd_proc.returncode == 0 and rd_proc.stdout.strip():
            try:
                r = json.loads(rd_proc.stdout)
                readiness = {"state": r.get("state"), "map": r.get("map"), "player_count": r.get("player_count")}
            except ValueError:
                pass
        samples.append({
            "epoch_ms": t_epoch,
            "cpu_pct": cpu_pct,
            "mem_usage": mem_usage,
            "net_io": net_io,
            "pids": pids,
            "tcp_conns": tcp_conns,
            "readiness": readiness,
        })
        elapsed = time.monotonic() - start
        next_tick = len(samples) * args.interval
        if next_tick > elapsed and elapsed < args.duration:
            time.sleep(min(next_tick - elapsed, args.duration - elapsed))

    cpus = [s["cpu_pct"] for s in samples if s["cpu_pct"] is not None]
    rtts = [c["rtt_ms"] for s in samples for c in s["tcp_conns"] if "rtt_ms" in c and not c["peer"].startswith("127.")]
    retrans = [c["retrans_total"] for s in samples for c in s["tcp_conns"] if not c["peer"].startswith("127.")]
    lost = [c["lost"] for s in samples for c in s["tcp_conns"] if not c["peer"].startswith("127.")]
    summary = {
        "samples_count": len(samples),
        "cpu_pct_avg": round(sum(cpus) / len(cpus), 2) if cpus else None,
        "cpu_pct_max": round(max(cpus), 2) if cpus else None,
        "remote_tcp_rtt_ms_avg": round(sum(rtts) / len(rtts), 2) if rtts else None,
        "remote_tcp_rtt_ms_max": round(max(rtts), 2) if rtts else None,
        "remote_tcp_retrans_max": max(retrans) if retrans else 0,
        "remote_tcp_lost_max": max(lost) if lost else 0,
    }
    payload = {"summary": summary, "samples": samples}
    out_path.write_text(json.dumps(payload, indent=2) + "\n")
    print(json.dumps(summary, indent=2))
    return 0


def cmd_stop(args: argparse.Namespace) -> int:
    if args.out:
        out = Path(args.out).resolve()
        out.mkdir(parents=True, exist_ok=True)
        logs = _capture(["docker", "logs", "-t", args.name], timeout=20.0)
        (out / "container.log").write_text(logs.stdout + logs.stderr)
        shutil.rmtree(out / "secrets", ignore_errors=True)
    remove(args.name)
    print(f"Stopped and removed {args.name}")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_start = sub.add_parser("start")
    p_start.add_argument("--name", type=container_name, default="nzp-perf-bench")
    p_start.add_argument("--image", default=None)
    p_start.add_argument("--bind", action="append", default=[])
    p_start.add_argument("--player-port", type=int, default=18680)
    p_start.add_argument("--owner-port", type=int, default=18681)
    p_start.add_argument("--max-players", type=int, default=8)
    p_start.add_argument("--player-password", default=None)
    p_start.add_argument("--out", required=True)

    p_mon = sub.add_parser("monitor")
    p_mon.add_argument("--name", type=container_name, default="nzp-perf-bench")
    p_mon.add_argument("--player-port", type=int, default=18680)
    p_mon.add_argument("--duration", type=float, default=60.0)
    p_mon.add_argument("--interval", type=float, default=1.0)
    p_mon.add_argument("--out", required=True)

    p_stop = sub.add_parser("stop")
    p_stop.add_argument("--name", type=container_name, default="nzp-perf-bench")
    p_stop.add_argument("--out", default=None)

    args = ap.parse_args(argv)
    return {"start": cmd_start, "monitor": cmd_monitor, "stop": cmd_stop}[args.cmd](args)


if __name__ == "__main__":
    raise SystemExit(main())
