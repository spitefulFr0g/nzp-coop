"""The game controller: what nzp.service, nzp-start, the readiness timer and the
log reader did on the systemd host, inside one asyncio process.

* The game starts only on request (owner panel Start, a map switch, a
  password rotation, or NZP_AUTOSTART). Boot leaves it stopped.
* Each start gets a new random run id (systemd's InvocationID). Readiness
  evidence is only valid for the run it was probed in.
* A crash is restarted after a short delay, but no more than start_burst
  starts happen in start_window seconds (systemd's StartLimitBurst); past that
  the game stays failed and Start is refused until the window has passed.
* The last 80 lines / 30 KiB of game output are kept for the owner panel.
* state.json (systemd-like properties) and readiness.json are published in
  the state directory, world-readable, for the two web apps.
* prepare (from the player app's Lobby) runs a catalogue map for the next
  Match under a selection and attempt identity, which readiness.json carries
  for the run on that map. The map already running is reused without a
  restart; a stopped game stays stopped. An Owner start, restart or stop goes
  back to the Owner's choice.
"""
from __future__ import annotations

import asyncio
import collections
import json
import os
import re
import secrets
import signal
import tempfile
import time
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .config import MAP_NAME
from .readiness import ProbeLimiter

LOG_LINES = 80
LOG_BYTES = 30 * 1024
LINE_MAX = 1024


@dataclass(frozen=True)
class Timing:
    ready_timeout: float = 100.0      # nzp-readiness wait: the game must answer within this
    starting_interval: float = 3.0    # probe interval while starting
    ready_interval: float = 15.0      # probe interval once ready (the old timer)
    restart_delay: float = 1.0
    stop_timeout: float = 10.0        # SIGTERM, then SIGKILL
    start_burst: int = 6              # StartLimitBurst=6 ...
    start_window: float = 300.0       # ... per StartLimitIntervalSec=300


@dataclass(frozen=True)
class GamePaths:
    state_dir: Path
    pk3: Path
    choice: Path
    default_map: str = "ndu"


def _title(archive: zipfile.ZipFile, name: str) -> str:
    try:
        text = archive.read(f"maps/{name}.txt")[:256].decode("latin-1")
    except KeyError:
        return ""
    lines = text.splitlines()
    return " ".join("".join(c for c in lines[0] if c.isprintable()).split())[:48] if lines else ""


def choose_map(paths: GamePaths, log: Callable[[str], None] = lambda _m: None) -> tuple[str, str]:
    """(map, title): the owner's valid choice, else the default map, else ndu."""
    try:
        name = paths.choice.read_text(encoding="ascii")[:64].strip()
    except FileNotFoundError:
        name = paths.default_map
    except (OSError, UnicodeDecodeError) as exc:
        log(f"cannot read the map choice ({exc.__class__.__name__})")
        name = paths.default_map
    if not MAP_NAME.match(name):
        log("invalid map choice; using the default map")
        name = paths.default_map
    try:
        with zipfile.ZipFile(paths.pk3) as archive:
            names = set(archive.namelist())
            for candidate in (name, paths.default_map, "ndu"):
                if f"maps/{candidate}.bsp" in names:
                    if candidate != name:
                        log(f"map {name} is not in this release; using {candidate}")
                    return candidate, _title(archive, candidate) or candidate
    except (OSError, zipfile.BadZipFile) as exc:
        log(f"cannot read game.pk3 ({exc.__class__.__name__}); using ndu")
    return "ndu", "ndu"


def _atomic_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            os.fchmod(handle.fileno(), 0o644)
            json.dump(data, handle, separators=(",", ":"))
            handle.write("\n")
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


@dataclass
class _Run:
    run_id: str
    map: str
    title: str
    process: asyncio.subprocess.Process | None = None
    outcome: asyncio.Future | None = None
    failure_result: str | None = None
    tasks: list[asyncio.Task] = field(default_factory=list)
    selection: str | None = None      # the Lobby selection and attempt this run was prepared for
    attempt: str | None = None


@dataclass(frozen=True)
class _LobbyMap:
    map: str
    title: str
    selection: str
    attempt: str


def catalogue_title(paths: GamePaths, name: str) -> str | None:
    """The map's title when it is in this release's catalogue, else None."""
    if not isinstance(name, str) or not MAP_NAME.fullmatch(name):
        return None
    try:
        with zipfile.ZipFile(paths.pk3) as archive:
            if f"maps/{name}.bsp" not in set(archive.namelist()):
                return None
            return _title(archive, name) or name
    except (OSError, zipfile.BadZipFile):
        return None


class GameController:
    def __init__(self, *, argv_for: Callable[[str], list[str]], env: dict[str, str], paths: GamePaths,
                 probe: Callable[[str], list[str]], limiter: ProbeLimiter, timing: Timing = Timing(),
                 spawn_options: dict[str, Any] | None = None, clock: Callable[[], float] = time.monotonic,
                 log_sink: Callable[[str], None] | None = None):
        self._argv_for = argv_for
        self._env = dict(env)
        self.paths = paths
        self._probe = probe
        self._limiter = limiter
        self.timing = timing
        self._spawn_options = dict(spawn_options or {})
        self._clock = clock
        self._sink = log_sink
        self._lock = asyncio.Lock()
        self._starts: collections.deque[float] = collections.deque()
        self._logs: collections.deque[str] = collections.deque()
        self._log_bytes = 0
        self._active, self._sub, self._result = "inactive", "dead", "success"
        self._exit_status: int | None = None
        self._run: _Run | None = None
        self._stopping = False
        self._restart_task: asyncio.Task | None = None
        self._lobby: _LobbyMap | None = None        # the Lobby's map, until an Owner start, restart or stop
        self._prepare_task: asyncio.Task | None = None
        self._ready_record: dict[str, Any] | None = None

    # ----- reporting ----------------------------------------------------------
    @property
    def process(self) -> asyncio.subprocess.Process | None:
        process = self._run.process if self._run else None
        return process if process is not None and process.returncode is None else None

    def _prune_starts(self) -> None:
        now = self._clock()
        while self._starts and now - self._starts[0] >= self.timing.start_window:
            self._starts.popleft()

    def status(self) -> dict[str, Any]:
        self._prune_starts()
        return {
            "active_state": self._active, "sub_state": self._sub,
            "run_id": self._run.run_id if self._run else None,
            "result": self._result, "exit_status": self._exit_status,
            "map": self._run.map if self._run and self._active in {"activating", "active"} else None,
            "starts_in_window": len(self._starts),
        }

    def logs(self) -> str:
        return "".join(line + "\n" for line in self._logs)

    def log(self, line: str) -> None:
        line = "".join(ch for ch in line.rstrip("\r\n") if ch.isprintable() or ch == "\t")[:LINE_MAX]
        self._logs.append(line)
        self._log_bytes += len(line.encode()) + 1
        while len(self._logs) > LOG_LINES or self._log_bytes > LOG_BYTES:
            self._log_bytes -= len(self._logs.popleft().encode()) + 1
        if self._sink:
            self._sink(line)

    def _note(self, message: str) -> None:
        self.log(f"nzp-supervisor: {message}")

    def _publish(self) -> None:
        run = self._run
        _atomic_json(self.paths.state_dir / "state.json", {
            "ActiveState": self._active, "SubState": self._sub,
            "InvocationID": run.run_id if run else "", "Result": self._result,
            "ExecMainStatus": "" if self._exit_status is None else str(self._exit_status),
            "updated": int(time.time()),
        })

    def _evidence(self, state: str, reason: str, **extra: Any) -> None:
        run = self._run
        record = {"state": state, "invocation_id": run.run_id if run else None, "updated": int(time.time()),
                  "map_loaded": False, "fteqw_upgrade": False, "reason": reason}
        if run:
            record.update(map=run.map, map_title=run.title)
            if run.selection:
                record.update(selection=run.selection, attempt=run.attempt)
        record.update(extra)
        self._ready_record = record if state == "ready" else None
        _atomic_json(self.paths.state_dir / "readiness.json", record)

    async def publish_initial(self) -> None:
        self._publish()
        self._evidence("stopped", "the game has not been started")

    # ----- start ------------------------------------------------------------
    async def start(self, wait: bool = False, timeout: float | None = None) -> dict[str, Any]:
        async with self._lock:
            if self._run and self._run.process and self._run.process.returncode is None:
                outcome = self._run.outcome
            else:
                self._cancel_restart()
                self._lobby = None
                error = await self._launch()
                if error:
                    return {"ok": False, "error": error, "status": self.status()}
                outcome = self._run.outcome
        return await self._await_outcome(outcome, wait, timeout)

    async def restart(self, wait: bool = False, timeout: float | None = None) -> dict[str, Any]:
        async with self._lock:
            self._lobby = None
            await self._stop_locked()
            error = await self._launch()
            if error:
                return {"ok": False, "error": error, "status": self.status()}
            outcome = self._run.outcome
        return await self._await_outcome(outcome, wait, timeout)

    async def prepare(self, name: str, selection: str, attempt: str) -> dict[str, Any]:
        """Run a catalogue map for the Lobby's next Match. Replies at once; the
        outcome is published in readiness.json for this selection and attempt."""
        title = catalogue_title(self.paths, name)
        if title is None:
            return {"ok": False, "error": "unknown_map"}
        request = _LobbyMap(name, title, selection, attempt)
        async with self._lock:
            run = self._run
            alive = (run is not None and run.process is not None and run.process.returncode is None
                     and self._active in {"activating", "active"} and not self._stopping)
            if not alive:
                return {"ok": False, "error": "not_running", "status": self.status()}
            if run.map == name:
                self._lobby = request
                run.selection, run.attempt = selection, attempt
                if self._ready_record is not None and self._ready_record.get("invocation_id") == run.run_id:
                    # This run's latest probe already found the map: bind it to the selection.
                    self._evidence("ready", self._ready_record["reason"], **{
                        k: v for k, v in self._ready_record.items()
                        if k not in {"state", "invocation_id", "reason", "map", "map_title", "selection", "attempt"}})
                self._note(f"Lobby selection uses the running map {name}")
                return {"ok": True, "outcome": "reused", "status": self.status()}
            self._prune_starts()
            if len(self._starts) >= self.timing.start_burst:
                self._note(f"Lobby map {name} refused: {self.timing.start_burst} starts in {int(self.timing.start_window)} s")
                return {"ok": False, "error": "start-limit-hit", "status": self.status()}
            self._lobby = request
            # An earlier task still waiting for the lock sees it was superseded and does nothing.
            self._prepare_task = asyncio.create_task(self._prepare_run(request))
        return {"ok": True, "outcome": "preparing", "status": self.status()}

    async def _prepare_run(self, request: _LobbyMap) -> None:
        try:
            async with self._lock:
                if self._lobby is not request:
                    return     # an Owner action or a later selection came first
                self._note(f"preparing Lobby map {request.map}")
                await self._stop_locked()
                self._cancel_restart()
                await self._launch()
        except asyncio.CancelledError:
            pass

    async def _await_outcome(self, outcome: asyncio.Future | None, wait: bool, timeout: float | None) -> dict[str, Any]:
        if not wait or outcome is None:
            return {"ok": True, "status": self.status()}
        try:
            ready = await asyncio.wait_for(asyncio.shield(outcome), timeout)
        except asyncio.TimeoutError:
            return {"ok": False, "error": "still_starting", "status": self.status()}
        if ready:
            return {"ok": True, "status": self.status()}
        return {"ok": False, "error": self._result if self._result != "success" else "exited", "status": self.status()}

    async def _launch(self) -> str | None:
        """Start one run (lock held). Returns an error code or None."""
        self._prune_starts()
        if len(self._starts) >= self.timing.start_burst:
            self._active, self._sub, self._result = "failed", "failed", "start-limit-hit"
            self._note(f"start refused: {self.timing.start_burst} starts in {int(self.timing.start_window)} s")
            self._publish()
            self._evidence("failed", "start limit reached")
            return "start-limit-hit"
        self._starts.append(self._clock())
        lobby = self._lobby
        name, title = (lobby.map, lobby.title) if lobby else choose_map(self.paths, self._note)
        run = _Run(run_id=secrets.token_hex(16), map=name, title=title,
                   outcome=asyncio.get_running_loop().create_future(),
                   selection=lobby.selection if lobby else None, attempt=lobby.attempt if lobby else None)
        self._run = run
        self._active, self._sub, self._result, self._exit_status = "activating", "start", "success", None
        _atomic_json(self.paths.state_dir / "map.json", {"map": name, "title": title})
        self._publish()
        self._evidence("starting", "waiting for this run's status probe")
        self._note(f"starting on map {name}")
        try:
            run.process = await asyncio.create_subprocess_exec(
                *self._argv_for(name), env=self._env, stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
                start_new_session=True, **self._spawn_options)
        except OSError as exc:
            self._note(f"could not start the game: {exc.__class__.__name__}")
            self._active, self._sub, self._result = "failed", "failed", "resources"
            self._publish()
            self._evidence("failed", "the game could not be started")
            run.outcome.set_result(False)
            return "resources"
        run.tasks.append(asyncio.create_task(self._pump(run)))
        run.tasks.append(asyncio.create_task(self._probe_loop(run)))
        return None

    # ----- running ------------------------------------------------------------
    async def _pump(self, run: _Run) -> None:
        process = run.process
        assert process is not None and process.stdout is not None
        while True:
            try:
                line = await process.stdout.readline()
            except (ValueError, asyncio.LimitOverrunError):
                continue
            if not line:
                break
            self.log(line.decode("utf-8", "replace"))
        code = await process.wait()
        await self._on_exit(run, code)

    async def _probe_loop(self, run: _Run) -> None:
        started = self._clock()
        try:
            while run is self._run and run.process and run.process.returncode is None:
                starting = self._active == "activating"
                if self._limiter.try_acquire():
                    try:
                        players = await asyncio.to_thread(self._probe, run.map)
                    except Exception as exc:  # any failure only means "not ready yet"
                        if run is self._run and run.process and run.process.returncode is None and not self._stopping:
                            self._evidence("starting", f"waiting for the live status probe: {str(exc)[:160]}")
                    else:
                        if run is self._run and not self._stopping and run.process.returncode is None:
                            self._evidence("ready", f"live fteqw WebSocket status reports map {run.map}",
                                           map_loaded=True, fteqw_upgrade=True, players=players,
                                           player_count=len(players))
                            if self._active == "activating":
                                self._active, self._sub = "active", "running"
                                self._publish()
                                self._note(f"ready on map {run.map}")
                                if not run.outcome.done():
                                    run.outcome.set_result(True)
                if (starting and self._active == "activating" and not self._stopping
                        and self._clock() - started > self.timing.ready_timeout):
                    self._note(f"not ready within {int(self.timing.ready_timeout)} s; stopping it")
                    run.failure_result = "timeout"
                    self._signal(run, signal.SIGKILL)
                    return
                await asyncio.sleep(self.timing.starting_interval if self._active == "activating"
                                    else self.timing.ready_interval)
        except asyncio.CancelledError:
            pass

    def _signal(self, run: _Run, sig: int) -> None:
        if run.process and run.process.returncode is None:
            try:
                os.killpg(run.process.pid, sig)
            except (ProcessLookupError, PermissionError):
                try:
                    run.process.send_signal(sig)
                except ProcessLookupError:
                    pass

    async def _on_exit(self, run: _Run, code: int) -> None:
        if run is not self._run:
            return
        for task in run.tasks:
            if task is not asyncio.current_task() and not task.done():
                task.cancel()
        self._exit_status = code
        if self._stopping:
            return  # _stop_locked reports the outcome
        if not run.outcome.done():
            run.outcome.set_result(False)
        if code == 0 and run.failure_result is None:
            self._note("the game exited normally")
            self._active, self._sub, self._result = "inactive", "dead", "success"
            self._publish()
            self._evidence("stopped", "the game exited")
            return
        self._result = run.failure_result or ("exit-code" if code > 0 else "signal")
        self._note(f"the game stopped unexpectedly ({self._result}, status {code})")
        self._prune_starts()
        if len(self._starts) >= self.timing.start_burst:
            self._active, self._sub, self._result = "failed", "failed", "start-limit-hit"
            self._note("not restarting: start limit reached; wait a few minutes, then press Start")
            self._publish()
            self._evidence("failed", "start limit reached")
            return
        self._active, self._sub = "activating", "auto-restart"
        self._publish()
        self._evidence("starting", "restarting after a failure")
        self._restart_task = asyncio.create_task(self._auto_restart(run))

    async def _auto_restart(self, run: _Run) -> None:
        try:
            await asyncio.sleep(self.timing.restart_delay)
            async with self._lock:
                if self._run is run and not self._stopping and self._sub == "auto-restart":
                    await self._launch()
        except asyncio.CancelledError:
            pass

    def _cancel_restart(self) -> None:
        if self._restart_task and not self._restart_task.done() and self._restart_task is not asyncio.current_task():
            self._restart_task.cancel()
        self._restart_task = None

    # ----- stop -----------------------------------------------------------------
    async def stop(self) -> dict[str, Any]:
        async with self._lock:
            self._lobby = None
            await self._stop_locked()
        return {"ok": True, "status": self.status()}

    async def _stop_locked(self) -> None:
        self._cancel_restart()
        run = self._run
        if self._sub == "auto-restart":
            self._active, self._sub, self._result = "inactive", "dead", "success"
            self._publish()
            self._evidence("stopped", "stopped by the owner")
            return
        if not run or not run.process or run.process.returncode is not None:
            if self._active in {"activating", "active"}:
                self._active, self._sub = "inactive", "dead"
                self._publish()
                self._evidence("stopped", "stopped by the owner")
            return
        self._stopping = True
        try:
            self._active, self._sub = "deactivating", "stop-sigterm"
            self._publish()
            self._evidence("stopping", "stopping")
            self._signal(run, signal.SIGTERM)
            try:
                await asyncio.wait_for(asyncio.shield(run.process.wait()), self.timing.stop_timeout)
            except asyncio.TimeoutError:
                self._note("the game ignored SIGTERM; killing it")
                self._signal(run, signal.SIGKILL)
                await run.process.wait()
            await asyncio.gather(*run.tasks, return_exceptions=True)
            if not run.outcome.done():
                run.outcome.set_result(False)
            self._active, self._sub, self._result = "inactive", "dead", "success"
            run.process = None
            self._publish()
            self._evidence("stopped", "stopped by the owner")
            self._note("stopped")
        finally:
            self._stopping = False

    async def shutdown(self) -> None:
        await self.stop()
        self._cancel_restart()
        if self._prepare_task and not self._prepare_task.done():
            self._prepare_task.cancel()
