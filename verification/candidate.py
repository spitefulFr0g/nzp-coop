#!/usr/bin/env python3
"""Run integration checks against an isolated candidate container, with one command.

    python3 verification/lanes.py integration --candidate --steps s5 [--fixtures FILE]
    python3 verification/candidate.py --steps s5 [--fixtures FILE]          # the same

It checks the tools it needs, provisions the pinned browser runtime into an ignored
directory, builds the candidate image (or reuses the one built from the same inputs),
starts it in its own container with its own ports, volume and generated passwords, runs
the named steps (browser scenarios, check_gateway.py, check_owner.py) through
`lanes.py integration` (which waits for the start budget),
keeps the evidence and tears the container and volume down. Everything it writes goes
under verification/out/candidate/<run>/ (ignored by git). See "Choosing checks" in
docs/verification.md.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import secrets
import shlex
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Mapping

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from verification import lanes  # noqa: E402

ROOT = lanes.ROOT
IMAGE_REPOSITORY = "nzp-coop"
source_files = lanes.source_files


# ---- the candidate image -------------------------------------------------------------
def _ignore_regex(pattern: str) -> re.Pattern:
    """A .dockerignore pattern: `*` and `?` stay within one path element, `**` crosses them."""
    text = pattern.strip().lstrip("/").rstrip("/")
    out, i = [], 0
    while i < len(text):
        if text.startswith("**/", i):
            out.append("(?:.*/)?"); i += 3
        elif text.startswith("**", i):
            out.append(".*"); i += 2
        elif text[i] == "*":
            out.append("[^/]*"); i += 1
        elif text[i] == "?":
            out.append("[^/]"); i += 1
        else:
            out.append(re.escape(text[i])); i += 1
    return re.compile("".join(out) + r"\Z")


def build_context(dockerignore: str, files: list[str]) -> list[str]:
    """The files `docker build` sends from `files`: the last matching pattern decides, and a
    pattern that matches a directory decides for everything in it."""
    rules = []
    for line in dockerignore.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        include = line.startswith("!")
        rules.append((include, _ignore_regex(line[1:] if include else line)))
    kept = []
    for name in files:
        parts = name.split("/")
        prefixes = ["/".join(parts[:n]) for n in range(1, len(parts) + 1)]
        sent = True
        for include, regex in rules:
            if any(regex.match(prefix) for prefix in prefixes):
                sent = include
        if sent:
            kept.append(name)
    return sorted(kept)


def candidate_tag(root: Path, files: list[str]) -> str:
    """A tag named after the image's inputs: the Dockerfile and the build context's contents.
    The same inputs reuse the image; a change anywhere in them builds a new one."""
    root = Path(root)
    digest = hashlib.sha256()
    inputs = ["Dockerfile", *build_context((root / ".dockerignore").read_text(), files)]
    for name in sorted(set(inputs)):
        digest.update(name.encode() + b"\0" + lanes.sha256_file(root / name).encode() + b"\n")
    return f"{IMAGE_REPOSITORY}:candidate-{digest.hexdigest()[:12]}"


# ---- the isolated container ----------------------------------------------------------
IN_CONTAINER = "/run/nzp-verification"
# The same reduced capability set and options as compose.yaml.
CAPABILITIES = ("CHOWN", "DAC_OVERRIDE", "FOWNER", "SETUID", "SETGID", "KILL")


@dataclass(frozen=True)
class Run:
    run_id: str
    image: str
    player_port: int
    owner_port: int
    out: Path
    fixtures: Path | None = None

    @property
    def name(self) -> str:
        """The container's and its volume's name."""
        return f"nzp-candidate-{self.run_id}"

    @property
    def origin(self) -> str:
        return f"http://127.0.0.1:{self.player_port}"

    @property
    def owner_origin(self) -> str:
        return f"http://127.0.0.1:{self.owner_port}"

    @property
    def secrets(self) -> Path:
        return self.out / "secrets"

    @property
    def manifest(self) -> Path:
        """The image manifest, copied out of this candidate (manifest_command)."""
        return self.out / "manifest.json"


def container_command(run: Run) -> list[str]:
    """`docker run` for the candidate: its own name, loopback ports, volume and password files."""
    argv = ["docker", "run", "--detach", "--name", run.name, "--platform", "linux/amd64",
            "--label", f"nzp.verification.run={run.run_id}",
            "--security-opt", "no-new-privileges:true", "--cap-drop", "ALL"]
    for capability in CAPABILITIES:
        argv += ["--cap-add", capability]
    argv += ["--publish", f"127.0.0.1:{run.player_port}:8080", "--publish", f"127.0.0.1:{run.owner_port}:8081",
             "--volume", f"{run.name}:/data",
             "--volume", f"{run.secrets}:{IN_CONTAINER}/secrets:ro",
             "--env", f"NZP_PUBLIC_ORIGIN={run.origin}", "--env", f"NZP_OWNER_ORIGIN={run.owner_origin}",
             "--env", f"NZP_PLAYER_PASSWORD_FILE={IN_CONTAINER}/secrets/player",
             "--env", f"NZP_OWNER_PASSWORD_FILE={IN_CONTAINER}/secrets/owner"]
    if run.fixtures is not None:
        argv += ["--volume", f"{run.fixtures}:{IN_CONTAINER}/fixtures.json:ro",
                 "--env", f"NZP_VERIFICATION_FIXTURES={IN_CONTAINER}/fixtures.json"]
    return [*argv, run.image]


# The checks that take command-line arguments rather than the browser environment.
CHECKS = ("gateway", "owner")


def manifest_command(run: Run) -> list[str]:
    """Copy the image manifest the gateway and owner checks compare against out of this candidate."""
    return ["docker", "cp", f"{run.name}:/opt/nzp/manifest.json", str(run.manifest)]


def check_arguments(run: Run) -> dict[str, list[str]]:
    """check_gateway.py's and check_owner.py's arguments for this run: its own loopback ports
    and origins (their defaults would reach another container), its password files, the
    manifest from this candidate, and records in the run directory. No --map or --rotate:
    rotating would leave the player password file stale for the steps after it."""
    player, owner = f"127.0.0.1:{run.player_port}", f"127.0.0.1:{run.owner_port}"
    return {
        "gateway": ["--connect", player, "--origin", run.origin, "--manifest", str(run.manifest),
                    "--password-file", str(run.secrets / "player"), "--output", str(run.out / "gateway.json")],
        "owner": ["--owner-connect", owner, "--owner-origin", run.owner_origin,
                  "--player-connect", player, "--player-origin", run.origin,
                  "--owner-password-file", str(run.secrets / "owner"), "--manifest", str(run.manifest),
                  "--output", str(run.out / "owner.json")],
    }


# ---- results ---------------------------------------------------------------------------
def scenario_result(out: Path, scenario: str) -> dict:
    """What `<out>/<scenario>.json` says: {results: [{name, ok}], elapsed_s}. A record that is
    missing, empty or malformed is a failure, never a pass."""
    base = {"scenario": scenario, "ok": False, "passed": 0, "total": 0, "failed": []}
    try:
        body = json.loads((Path(out) / f"{scenario}.json").read_text())
    except FileNotFoundError:
        return {**base, "error": "the scenario wrote no record"}
    except (OSError, ValueError) as error:
        return {**base, "error": f"unreadable record: {error}"}
    results = body.get("results") if isinstance(body, dict) else None
    if not isinstance(results, list) or not all(
            isinstance(r, dict) and isinstance(r.get("name"), str) and isinstance(r.get("ok"), bool) for r in results):
        return {**base, "error": "malformed record: expected results [{name, ok}]"}
    failed = [r["name"] for r in results if not r["ok"]]
    failed_details = {r["name"]: str(r["detail"]) for r in results if not r["ok"] and r.get("detail") not in (None, "")}
    result = {**base, "ok": bool(results) and not failed, "passed": len(results) - len(failed),
              "total": len(results), "failed": failed}
    if failed_details:
        result["failed_details"] = failed_details
    if not results:
        result["error"] = "the scenario recorded no checks"
    if isinstance(body.get("elapsed_s"), (int, float)):
        result["elapsed_s"] = body["elapsed_s"]
    return result


def check_result(out: Path, step: str) -> dict:
    """What check_gateway.py / check_owner.py wrote to `<out>/<step>.json`:
    {checks: [{check, ...}], passed: true}, written only when every assertion held. A failed
    assertion writes no record; its traceback (the failing check) is in scenarios.log."""
    base = {"scenario": step, "ok": False, "passed": 0, "total": 0, "failed": []}
    try:
        body = json.loads((Path(out) / f"{step}.json").read_text())
    except FileNotFoundError:
        return {**base, "error": "the check wrote no record: an assertion failed; see scenarios.log"}
    except (OSError, ValueError) as error:
        return {**base, "error": f"unreadable record: {error}"}
    checks = body.get("checks") if isinstance(body, dict) else None
    if not isinstance(checks, list) or not all(isinstance(c, dict) and isinstance(c.get("check"), str)
                                               for c in checks):
        return {**base, "error": "malformed record: expected checks [{check}]"}
    if not checks:
        return {**base, "error": "the check recorded no checks"}
    if body.get("passed") is not True:
        return {**base, "total": len(checks), "error": "the record does not say passed"}
    return {**base, "ok": True, "passed": len(checks), "total": len(checks)}


def step_result(out: Path, step: str) -> dict:
    return check_result(out, step) if step in CHECKS else scenario_result(out, step)


def run_summary(steps: list[dict], scenarios: list[dict], *, lanes_exit: int = 0) -> dict:
    """Pass only when the runner exited 0, every step exited 0, every scenario ran and passed, and something ran."""
    ran = {s.get("step") for s in steps}
    ok = (lanes_exit == 0 and bool(steps) and bool(scenarios) and all(s.get("exit") == 0 for s in steps)
          and all(s["ok"] for s in scenarios) and all(s["scenario"] in ran for s in scenarios))
    return {"ok": ok, "lanes_exit": lanes_exit,
            "budget_wait_s": round(sum(float(s.get("budget_wait_s") or 0) for s in steps), 3),
            "steps": steps, "scenarios": scenarios}


_HARNESS_ERROR_PATTERNS = (
    "browser runtime:",
    "missing prerequisites",
    "start budget:",
    "docker build failed",
    "docker run failed",
    "docker cp of",
    "nzp_container is",
    "wrote no record",
    "unreadable record",
    "malformed record",
    "recorded no checks",
    "target page, context or browser has been closed",
    "browsertype.launch",
    "typeerror:",
    "referenceerror:",
    "syntaxerror:",
    "rangeerror:",
)
_APP_ERROR_PATTERNS = (
    "an assertion failed; see scenarios.log",
    "stopped while starting",
    "was not ready within",
)


def classify_failure(summary: dict, *, log_text: str = "") -> dict:
    """Classify a candidate run outcome into none, harness, app, or unknown with explicit reasons."""
    if summary.get("ok"):
        return {"category": "none", "reasons": []}
    harness_reasons: list[str] = []
    app_reasons: list[str] = []
    unknown_reasons: list[str] = []

    top_error = str(summary.get("error") or "")
    low_error = top_error.lower()
    if top_error:
        if any(p in low_error for p in _APP_ERROR_PATTERNS):
            app_reasons.append(top_error)
        elif any(p in low_error for p in _HARNESS_ERROR_PATTERNS):
            harness_reasons.append(top_error)

    for scen in summary.get("scenarios", []):
        if scen.get("ok"):
            continue
        name = scen.get("scenario", "?")
        err = str(scen.get("error") or "")
        low = err.lower()
        failed_checks = [str(f) for f in scen.get("failed") or []]
        failed_details = scen.get("failed_details") if isinstance(scen.get("failed_details"), dict) else {}
        if err:
            if any(p in low for p in _APP_ERROR_PATTERNS):
                app_reasons.append(f"{name}: {err}")
            elif any(p in low for p in _HARNESS_ERROR_PATTERNS):
                harness_reasons.append(f"{name}: {err}")
        for check_name in failed_checks:
            detail = str(failed_details.get(check_name) or "")
            label = f"{name}: {check_name}" + (f" ({detail})" if detail else "")
            if check_name in ("scenario error", "scenario finished"):
                combined = f"{detail}\n{log_text}".lower()
                if any(p in combined for p in _HARNESS_ERROR_PATTERNS):
                    harness_reasons.append(label)
                elif any(p in combined for p in _APP_ERROR_PATTERNS):
                    app_reasons.append(label)
                else:
                    unknown_reasons.append(label)
            else:
                app_reasons.append(label)

    if app_reasons:
        return {"category": "app", "reasons": app_reasons + harness_reasons + unknown_reasons}
    if harness_reasons:
        return {"category": "harness", "reasons": harness_reasons + unknown_reasons}
    lanes_exit = summary.get("lanes_exit")
    reasons = list(unknown_reasons)
    if lanes_exit not in (0, None):
        reasons.append(f"lanes_exit={lanes_exit}")
    if top_error:
        reasons.append(top_error)
    return {"category": "unknown", "reasons": reasons or ["unclassified failure"]}


def collect_provenance(root: Path, image_tag: str | None, image_id: str | None) -> dict:
    """Record commit, dirty status, image identity, pinned browser runtime, and host CPU count."""
    root = Path(root)
    def cmd(*argv: str) -> str | None:
        proc = subprocess.run(argv, cwd=root, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        return proc.stdout.strip() if proc.returncode == 0 else None

    commit = cmd("git", "rev-parse", "HEAD")
    dirty = bool(cmd("git", "status", "--porcelain"))
    pw_version = None
    lock_path = root / "verification" / "browser-runtime" / "package-lock.json"
    if lock_path.exists():
        try:
            lock = json.loads(lock_path.read_text())
            pw_version = (lock.get("packages", {}).get("node_modules/playwright-core", {}).get("version")
                          or lock.get("dependencies", {}).get("playwright-core", {}).get("version"))
        except (OSError, ValueError):
            pw_version = None
    return {
        "git_commit": commit,
        "git_dirty": dirty,
        "image_tag": image_tag,
        "image_id": image_id,
        "playwright_version": pw_version,
        "node_version": cmd("node", "--version"),
        "python_version": sys.version.split()[0],
        "host_cpus": os.cpu_count() or 1,
    }


def summary_text(summary: dict) -> str:
    lines = [f"candidate run: {'PASS' if summary['ok'] else 'FAIL'}"]
    fc = summary.get("failure_classification")
    if not summary.get("ok") and isinstance(fc, dict) and fc.get("category") not in (None, "none"):
        lines.append(f"failure classification: {fc['category']}" + (f" ({'; '.join(fc['reasons'])})" if fc.get("reasons") else ""))
    if summary.get("budget_wait_s"):
        lines.append(f"waited {summary['budget_wait_s']:.0f} s for start budget (the game allows 6 starts per 300 s)")
    for step in summary["steps"]:
        lines.append(f"step {step.get('step')}: exit {step.get('exit')}, {step.get('elapsed_s', 0)} s")
    for s in summary["scenarios"]:
        line = f"{s['scenario']}: {s['passed']}/{s['total']} {'passed' if s['ok'] else 'FAILED'}"
        if s["failed"]:
            line += f"; failed: {'; '.join(s['failed'])}"
        if s.get("error"):
            line += f"; {s['error']}"
        lines.append(line)
    for note in summary.get("notes", []):
        lines.append(note)
    return "\n".join(lines) + "\n"


# ---- prerequisites, paths and the browser runtime ---------------------------------------
PREREQUISITES = {
    "docker": "builds the candidate image and runs its container",
    "git": "lists the files that make up the candidate image",
    "node": "runs the browser scenarios (verification/lobby-browsers)",
    "npm": "installs the pinned browser runtime from verification/browser-runtime",
}
OUT_ROOT = ROOT / "verification" / "out"
# The committed pin, and where it is installed (ignored by git, reused across runs).
PIN_DIR = ROOT / "verification" / "browser-runtime"
RUNTIME_DIR = OUT_ROOT / "browser-runtime"


def missing_prerequisites(which: Callable[[str], str | None] = shutil.which) -> list[str]:
    return [f"{tool}: not found on PATH; it {why}" for tool, why in PREREQUISITES.items() if not which(tool)]


def run_directory(run_id: str) -> Path:
    return OUT_ROOT / "candidate" / run_id


def new_run_id() -> str:
    return time.strftime("%Y%m%d-%H%M%S") + "-" + secrets.token_hex(3)


def runtime_steps(runtime: Path) -> list[dict]:
    """Install the locked playwright-core and the headless Chromium it pins, both inside `runtime`."""
    runtime = Path(runtime)
    return [
        {"argv": ["npm", "ci", "--prefix", str(runtime), "--ignore-scripts", "--no-audit", "--no-fund"], "env": {}},
        {"argv": ["node", str(runtime / "node_modules/playwright-core/cli.js"), "install", "chromium-headless-shell"],
         "env": {"PLAYWRIGHT_BROWSERS_PATH": str(runtime / "browsers")}},
    ]


def scenario_environment(environ: Mapping[str, str], run: Run, runtime: Path) -> dict[str, str]:
    """The scenarios' environment: this run's origin, password file, output and the provisioned
    runtime. Inherited browser paths, another container or a launcher override are dropped."""
    env = {k: v for k, v in environ.items()
           if k not in ("CHROME", "PLAYWRIGHT_CORE", "PLAYWRIGHT_BROWSERS_PATH", "NZP_CONTAINER", "LAUNCHER_JS",
                        "NZP_ORIGIN", "NZP_PASSWORD_FILE", "NZP_OUT", "NZP_FIXTURES_FILE",
                        "NZP_OWNER_ORIGIN", "NZP_OWNER_PASSWORD_FILE", "NZP_GATEWAY_ARGS", "NZP_OWNER_ARGS")}
    env.update({
        "NZP_ORIGIN": run.origin,
        "NZP_OWNER_ORIGIN": run.owner_origin,
        "NZP_PASSWORD_FILE": str(run.secrets / "player"),
        "NZP_OWNER_PASSWORD_FILE": str(run.secrets / "owner"),
        "NZP_OUT": str(run.out),
        "PLAYWRIGHT_CORE": str(Path(runtime) / "node_modules/playwright-core/index.mjs"),
        "PLAYWRIGHT_BROWSERS_PATH": str(Path(runtime) / "browsers"),
    })
    for name, args in check_arguments(run).items():
        env[f"NZP_{name.upper()}_ARGS"] = shlex.join(args)   # lanes.py integration reads these
    if run.fixtures is not None:
        env["NZP_FIXTURES_FILE"] = str(run.fixtures)   # a scripted scenario checks it runs with its script
    return env


def fixtures_for(steps: list[str], given: Path | None) -> Path | None:
    """The fixture file for this run: the one given, or a scripted scenario's own. A scripted
    scenario runs alone, since its script would steer another scenario's map choices."""
    scripted = [s for s in steps if s in lanes.SCRIPTED]
    if scripted and len(set(steps)) > 1:
        raise ValueError(f"{scripted[0]} is scripted (web/fixtures.py); run it on its own")
    if given is not None or not scripted:
        return given
    return ROOT / lanes.SCRIPTED[scripted[0]]


def check_steps(steps: list[str]) -> list[str]:
    """The browser scenarios and the gateway and owner checks (given this run's arguments by
    check_arguments) run against a candidate."""
    if not steps:
        raise ValueError("name at least one step")
    allowed = [*CHECKS, *lanes.BROWSER]
    wrong = [s for s in steps if s not in allowed]
    if wrong:
        raise ValueError(f"only these steps run against a candidate ({', '.join(allowed)}), not {wrong}")
    return list(dict.fromkeys(steps))


# ---- the run (containers, processes; not unit-tested) ------------------------------------
class Harness:
    def __init__(self, out: Path):
        self.out = out
        self.log_file = open(out / "harness.log", "a", encoding="utf-8")
        self.notes: list[str] = []

    def say(self, message: str, note: bool = False) -> None:
        line = f"[candidate {time.strftime('%H:%M:%S')}] {message}"
        print(line, file=sys.stderr, flush=True)
        self.log_file.write(line + "\n"); self.log_file.flush()
        if note:
            self.notes.append(message)

    def run(self, argv: list[str], *, log: Path | None = None, env: dict | None = None,
            echo: bool = False) -> subprocess.CompletedProcess:
        """Run a command from the repository root; its output goes to `log` (and the terminal with echo)."""
        self.say("$ " + " ".join(argv))
        with open(log or self.out / "harness.log", "a", encoding="utf-8") as sink:
            proc = subprocess.Popen(argv, cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                    text=True, errors="replace")
            output = []
            for line in proc.stdout:
                output.append(line); sink.write(line)
                if echo:
                    sys.stderr.write(line)
            code = proc.wait()
        return subprocess.CompletedProcess(argv, code, stdout="".join(output))

    def capture(self, argv: list[str]) -> subprocess.CompletedProcess:
        return subprocess.run(argv, cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                              errors="replace")


def provision_runtime(h: Harness, runtime: Path = RUNTIME_DIR) -> None:
    """Install the pinned playwright-core and its headless Chromium into `runtime` (reused while
    the pin is unchanged). Nothing outside `runtime` is looked at or used."""
    runtime.mkdir(parents=True, exist_ok=True)
    pin = hashlib.sha256(b"".join((PIN_DIR / n).read_bytes() for n in ("package.json", "package-lock.json"))).hexdigest()
    stamp = runtime / ".pin-sha256"
    installed = stamp.exists() and stamp.read_text() == pin and (runtime / "node_modules/playwright-core/cli.js").exists()
    npm, browser = runtime_steps(runtime)
    log = h.out / "runtime.log"
    if not installed:
        for name in ("package.json", "package-lock.json"):
            shutil.copyfile(PIN_DIR / name, runtime / name)
        if h.run(npm["argv"], log=log).returncode != 0:
            raise RuntimeError(f"browser runtime: `npm ci` from verification/browser-runtime failed; see {log}")
        stamp.write_text(pin)
    else:
        h.say(f"browser runtime: reusing {runtime.relative_to(ROOT)} (pin unchanged)")
    if h.run(browser["argv"], log=log, env={**os.environ, **browser["env"]}).returncode != 0:
        raise RuntimeError(f"browser runtime: installing the pinned headless Chromium failed; see {log}")


def ensure_image(h: Harness) -> tuple[str, str]:
    tag = candidate_tag(ROOT, source_files(ROOT))
    if h.capture(["docker", "image", "inspect", tag]).returncode == 0:
        h.say(f"image: reusing {tag} (built from the same inputs)", note=True)
        return tag, "reused"
    h.say(f"image: building {tag}")
    log = h.out / "build.log"
    record = lanes.measure("image", ["docker", "build", "--progress=plain", "-t", tag, "."],
                           runner=lambda argv: h.run(argv, log=log).returncode)
    if record["exit"] != 0:
        raise RuntimeError(f"image: docker build failed (exit {record['exit']}); see {log}")
    record["cache"] = lanes.build_cache_stats(log.read_text(errors="replace"))
    (h.out / "build.json").write_text(json.dumps(record, indent=1) + "\n")
    h.say(f"image: built {tag} in {record['elapsed_s']} s ({record['cache']['cached']} of "
          f"{record['cache']['steps']} steps cached)", note=True)
    return tag, "built"


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def write_secrets(run: Run) -> None:
    run.secrets.mkdir(mode=0o700, parents=True, exist_ok=True)
    for name, length in (("player", 18), ("owner", 24)):
        path = run.secrets / name
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as handle:
            handle.write(secrets.token_urlsafe(length) + "\n")


def http_status(url: str, timeout: float = 3.0) -> int | None:
    """An HTTP status from the player port (the web gateway; never a game status query)."""
    try:
        with urllib.request.urlopen(url, timeout=timeout) as answer:
            return answer.status
    except urllib.error.HTTPError as error:
        return error.code
    except (OSError, ValueError):
        return None


def wait_for_container(h: Harness, run: Run, timeout: float = 180.0) -> None:
    """Until the supervisor answers `nzp-ctl status` and the player port answers /healthz."""
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        state = h.capture(["docker", "inspect", "-f", "{{.State.Running}}", run.name]).stdout.strip()
        if state != "true":
            raise RuntimeError(f"container {run.name} stopped while starting; see container.log")
        reply = h.capture(["docker", "exec", run.name, "nzp-ctl", "status"])
        try:
            lanes.parse_ctl_status(reply.stdout)
            if http_status(run.origin + "/healthz") == 200:
                return
        except ValueError:
            pass
        time.sleep(2)
    raise RuntimeError(f"container {run.name} was not ready within {timeout:.0f} s")


def keep_evidence(h: Harness, run: Run) -> None:
    """The supervisor's published records, resource snapshot, and the container log, before teardown.
    These are files the supervisor writes and its own status reply, never a query to the game."""
    folder = run.out / "supervisor"
    folder.mkdir(exist_ok=True)
    (folder / "status.json").write_text(h.capture(["docker", "exec", run.name, "nzp-ctl", "status"]).stdout)
    for name in ("readiness.json", "state.json", "map.json"):
        (folder / name).write_text(h.capture(["docker", "exec", run.name, "cat", f"/run/nzp/game/{name}"]).stdout)
    stats = h.capture(["docker", "stats", "--no-stream", "--format", "{{.CPUPerc}} {{.MemUsage}} {{.PIDs}}", run.name])
    if stats.returncode == 0 and stats.stdout.strip():
        (folder / "resources.txt").write_text(stats.stdout)
    logs = h.capture(["docker", "logs", run.name])
    (run.out / "container.log").write_text(logs.stdout + logs.stderr)


def teardown(h: Harness, run: Run, keep_profiles: bool) -> None:
    h.capture(["docker", "rm", "--force", run.name])
    h.capture(["docker", "volume", "rm", "--force", run.name])
    shutil.rmtree(run.secrets, ignore_errors=True)
    if not keep_profiles:
        shutil.rmtree(run.out / "profiles", ignore_errors=True)
    h.say(f"removed container and volume {run.name}; passwords deleted"
          + ("" if keep_profiles else "; browser profiles deleted"))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--steps", nargs="+", default=["s5"], help="browser scenarios, gateway, owner (default: s5, Game Over -> Lobby)")
    ap.add_argument("--fixtures", type=Path, help="a verification fixture file (web/fixtures.py) for this run only")
    ap.add_argument("--budget-timeout", type=float, default=600.0, help="longest wait for start budget, seconds")
    ap.add_argument("--summary", type=Path, help="also write summary.json here")
    ap.add_argument("--keep-profiles", action="store_true", help="keep the browser profiles in the run directory")
    args = ap.parse_args(argv)
    try:
        steps = check_steps(args.steps)
        args.fixtures = fixtures_for(steps, args.fixtures)
    except ValueError as error:
        print(f"candidate: {error}", file=sys.stderr)
        return 2
    problems = missing_prerequisites()
    if not problems and subprocess.run(["docker", "version"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode:
        problems.append("docker: the Docker daemon is not reachable (`docker version` failed)")
    fixture_body = None
    if args.fixtures is not None:
        from web import fixtures as fixture_rules
        try:
            fixture_body = args.fixtures.read_text()
            fixture_rules.parse(json.loads(fixture_body))
        except (OSError, ValueError) as error:
            problems.append(f"--fixtures {args.fixtures}: {error}")
    if problems:
        print("candidate: missing prerequisites:\n  - " + "\n  - ".join(problems), file=sys.stderr)
        return 2

    run_id = new_run_id()
    out = run_directory(run_id)
    out.mkdir(parents=True)
    h = Harness(out)
    h.say(f"run {run_id}: output in {out.relative_to(ROOT)}")
    summary: dict = {"ok": False, "steps": [], "scenarios": []}
    run = None
    image: str | None = None
    image_id: str | None = None
    started = time.monotonic()
    try:
        provision_runtime(h)
        image, how = ensure_image(h)
        insp = h.capture(["docker", "image", "inspect", "--format", "{{.Id}}", image])
        image_id = insp.stdout.strip() if insp.returncode == 0 else None
        fixtures = None
        if fixture_body is not None:
            fixtures = out / "fixtures.json"
            fixtures.write_text(fixture_body)
            h.say("fixtures: " + " ".join(fixture_body.split()), note=True)
        run = Run(run_id=run_id, image=image, player_port=free_port(), owner_port=free_port(), out=out,
                  fixtures=fixtures)
        write_secrets(run)
        if h.run(container_command(run)).returncode != 0:
            raise RuntimeError("docker run failed; see harness.log")
        wait_for_container(h, run)
        h.say(f"container {run.name} ready at {run.origin}")
        if any(s in CHECKS for s in steps) and h.run(manifest_command(run)).returncode != 0:
            raise RuntimeError("docker cp of /opt/nzp/manifest.json failed; see harness.log")
        lanes_summary = out / "lanes.json"
        lanes_proc = h.run([sys.executable, "-B", "verification/lanes.py", "integration", "--container", run.name,
                            "--steps", *steps, "--summary", str(lanes_summary), "--budget-timeout", str(args.budget_timeout)],
                           log=out / "scenarios.log", env=scenario_environment(os.environ, run, RUNTIME_DIR), echo=True)
        records = json.loads(lanes_summary.read_text())["records"] if lanes_summary.exists() else []
        step_records = [{k: r.get(k) for k in ("step", "exit", "elapsed_s", "budget_wait_s", "note") if k in r}
                        for r in records]
        summary = run_summary(step_records, [step_result(out, s) for s in steps], lanes_exit=lanes_proc.returncode)
        summary["image"] = {"tag": image, "id": image_id, "how": how}
    except Exception as error:  # noqa: BLE001 - every failure ends in a summary and teardown
        h.say(f"ERROR: {error}", note=True)
        summary["error"] = str(error)
    finally:
        if run is not None:
            try:
                keep_evidence(h, run)
            except Exception as error:  # noqa: BLE001
                h.say(f"evidence: {error}", note=True)
            teardown(h, run, args.keep_profiles)
        scenarios_log = (out / "scenarios.log").read_text(errors="replace") if (out / "scenarios.log").exists() else ""
        summary["failure_classification"] = classify_failure(summary, log_text=scenarios_log)
        summary["provenance"] = collect_provenance(ROOT, image, image_id)
        res_file = out / "supervisor" / "resources.txt"
        if res_file.exists():
            summary["provenance"]["container_resources"] = res_file.read_text().strip()
        summary.update(run_id=run_id, output=str(out.relative_to(ROOT)), elapsed_s=round(time.monotonic() - started, 1),
                       notes=h.notes)
        if run is not None:
            summary["container"] = {"name": run.name, "origin": run.origin, "fixtures": run.fixtures is not None}
        (out / "summary.json").write_text(json.dumps(summary, indent=1) + "\n")
        if args.summary:
            args.summary.write_text(json.dumps(summary, indent=1) + "\n")
        text = summary_text(summary) if "budget_wait_s" in summary else \
            f"candidate run: FAIL\n{summary.get('error', 'did not finish')}\n"
        (out / "summary.txt").write_text(text)
        print(text + f"(evidence in {out.relative_to(ROOT)})")
        h.log_file.close()
    return 0 if summary.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
