#!/usr/bin/env python3
"""Start, list and stop isolated, loopback-only branch preview containers.

    python3 verification/preview.py start [--max-players N]
    python3 verification/preview.py list
    python3 verification/preview.py stop <id> | --all
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from verification import candidate  # noqa: E402

PREFIX = "nzp-preview-run"
LABEL = "nzp.preview.id"
PREVIEWS_ROOT = candidate.OUT_ROOT / "previews"
ID_RE = re.compile(r"^[0-9]{8}-[0-9]{6}-[0-9a-f]{6}$")


def validate_id(preview_id: str) -> str:
    if not isinstance(preview_id, str) or not ID_RE.fullmatch(preview_id):
        raise ValueError(f"invalid preview id: {preview_id!r}")
    return preview_id


def validate_max_players(value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 8:
        raise ValueError(f"--max-players must be between 1 and 8, got {value!r}")
    return value


def preview_dir(preview_id: str) -> Path:
    return PREVIEWS_ROOT / validate_id(preview_id)


def make_run(preview_id: str, image: str, player_port: int, owner_port: int, max_players: int = 8) -> candidate.Run:
    return candidate.Run(
        run_id=validate_id(preview_id), image=image, player_port=player_port, owner_port=owner_port,
        out=preview_dir(preview_id), prefix=PREFIX, label=LABEL,
        env=(("NZP_MAX_PLAYERS", str(validate_max_players(max_players))),),
    )


def _docker(argv: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(argv, cwd=candidate.ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          text=True, errors="replace")


def _rel(path: Path) -> str:
    return str(path.relative_to(candidate.ROOT)) if path.is_relative_to(candidate.ROOT) else str(path)


def list_previews() -> list[dict[str, str]]:
    fmt = f'{{{{.Label "{LABEL}"}}}}\t{{{{.Names}}}}\t{{{{.Status}}}}\t{{{{.Ports}}}}'
    proc = _docker(["docker", "ps", "--all", "--filter", f"label={LABEL}", "--format", fmt])
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or "docker ps failed")
    rows = []
    for line in proc.stdout.splitlines():
        parts = [p.strip() for p in line.split("\t")]
        if len(parts) >= 4 and ID_RE.fullmatch(parts[0]) and parts[1] == f"{PREFIX}-{parts[0]}":
            rows.append({"id": parts[0], "name": parts[1], "status": parts[2], "ports": parts[3]})
    return rows


def start_preview(max_players: int = 8) -> int:
    validate_max_players(max_players)
    preview_id = candidate.new_run_id()
    out = preview_dir(preview_id)
    out.mkdir(parents=True, exist_ok=True)
    h, run = candidate.Harness(out), None
    try:
        image, _ = candidate.ensure_image(h)
        player_port, owner_port = candidate.free_port(), candidate.free_port()
        while owner_port == player_port:
            owner_port = candidate.free_port()
        run = make_run(preview_id, image, player_port, owner_port, max_players=max_players)
        candidate.write_secrets(run)
        if h.run(candidate.container_command(run)).returncode != 0:
            raise RuntimeError("docker run failed; see harness.log")
        candidate.wait_for_container(h, run)
    except Exception as error:  # noqa: BLE001
        if run is not None:
            _docker(["docker", "rm", "--force", run.name])
            _docker(["docker", "volume", "rm", "--force", run.name])
            shutil.rmtree(run.secrets, ignore_errors=True)
        raise RuntimeError(f"start failed: {error}") from error
    finally:
        h.log_file.close()
    print(f"Preview ID:      {run.run_id}\nPlayer URL:      {run.origin}\nOwner URL:       {run.owner_origin}\n"
          f"Player password: {_rel(run.secrets / 'player')}\nOwner password:  {_rel(run.secrets / 'owner')}\n"
          f"Stop command:    python3 verification/preview.py stop {run.run_id}")
    return 0


def stop_preview(preview_id: str) -> int:
    validate_id(preview_id)
    name = f"{PREFIX}-{preview_id}"
    insp = _docker(["docker", "inspect", "--type", "container", "--format", "{{json .Config.Labels}}", name])
    if insp.returncode != 0:
        raise RuntimeError(f"cannot inspect {name}: {insp.stderr.strip() or 'not found'}")
    try:
        labels = json.loads(insp.stdout)
    except ValueError:
        labels = None
    if not isinstance(labels, dict) or labels.get(LABEL) != preview_id:
        raise RuntimeError(f"refusing to remove {name}: missing or mismatched {LABEL} label")
    rm = _docker(["docker", "rm", "--force", name])
    if rm.returncode != 0:
        raise RuntimeError(f"failed to remove {name}: {rm.stderr.strip()}")
    vol = _docker(["docker", "volume", "rm", "--force", name])
    if vol.returncode != 0 and "no such volume" not in vol.stderr.lower():
        raise RuntimeError(f"failed to remove volume {name}: {vol.stderr.strip()}")
    shutil.rmtree(preview_dir(preview_id) / "secrets", ignore_errors=True)
    print(f"Stopped preview {preview_id}")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("start").add_argument("--max-players", type=int, default=8, help="1..8 (default: 8)")
    sub.add_parser("list")
    p_stop = sub.add_parser("stop")
    p_stop.add_argument("preview_id", nargs="?")
    p_stop.add_argument("--all", action="store_true", dest="stop_all")
    args = ap.parse_args(argv)
    try:
        if args.cmd == "start":
            return start_preview(max_players=args.max_players)
        if args.cmd == "list":
            rows = list_previews()
            print("\n".join(f"{r['id']}\t{r['name']}\t{r['status']}\t{r['ports']}" for r in rows) or "No previews.")
            return 0
        if bool(args.preview_id) == bool(args.stop_all):
            p_stop.error("pass either <preview_id> or --all")
        if not args.stop_all:
            return stop_preview(args.preview_id)
        rows = list_previews()
        if not rows:
            print("No previews to stop.")
            return 0
        ok = True
        for row in rows:
            try:
                stop_preview(row["id"])
            except RuntimeError as error:
                print(f"preview: {error}", file=sys.stderr)
                ok = False
        return 0 if ok else 1
    except ValueError as error:
        print(f"preview: {error}", file=sys.stderr)
        return 2
    except RuntimeError as error:
        print(f"preview: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
