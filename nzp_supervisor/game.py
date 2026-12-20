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
  for the run on that map, bound by a probe of that run started after the
  request. The map already running is reused without a restart; a stopped game
  stays stopped. A server that has been ready is restarted only once a probe
  started after the request finds it empty. One preparation is outstanding at
  a time: the latest request supersedes the rest, and a repeat of the current
  one does nothing new. Its progress ("preparation" in readiness.json) is
  waiting, preparing, ready or failed. A prepared run that is not ready in
  time, or exits first, fails for that selection and attempt and is not
  restarted; the Lobby may try again under a new attempt. An Owner start,
  restart or stop goes back to the Owner's choice and drops Lobby work, and
  first publishes a new Owner fence ("owner" in readiness.json): a prepare
  decided under an earlier fence is refused, so it cannot undo the Owner.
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

from .config import (
    DEFAULT_MAX_PLAYERS,
    GAME_PORT,
    MAP_NAME,
    MAX_PLAYERS,
    PLAYER_LIMIT_MODES,
    effective_max_players,
)
from .readiness import ProbeLimiter, tcp_listening

LOG_LINES = 80
LOG_BYTES = 30 * 1024
LINE_MAX = 1024
READY_MARKER = "Nazi Zombies Portable Initialized"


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
    pk3: Path                         # the stock game.pk3
    choice: Path
    default_map: str = "ndu"
    map_pk3s: tuple[Path, ...] = ()   # the release's community map pk3s, after the stock one


def _catalogue_archive(paths: GamePaths, name: str) -> Path | None:
    """The pk3 that offers map `name` in this release's catalogue, else None.

    Same rule as web/maps.py: pk3s are read stock first, an unreadable one is
    skipped, and a name an earlier pk3 offers in any letter case shadows it."""
    if not isinstance(name, str) or not MAP_NAME.fullmatch(name):
        return None
    wanted = f"maps/{name}.bsp"
    for pk3 in (paths.pk3, *paths.map_pk3s):
        try:
            with zipfile.ZipFile(pk3) as archive:
                names = archive.namelist()
        except (OSError, zipfile.BadZipFile):
            continue
        if wanted in names:
            return pk3
        if wanted.lower() in (n.lower() for n in names):
            return None
    return None


def _catalogue_title(paths: GamePaths, name: str) -> str | None:
    pk3 = _catalogue_archive(paths, name)
    if pk3 is None:
        return None
    try:
        with zipfile.ZipFile(pk3) as archive:
            return _title(archive, name) or name
    except (OSError, zipfile.BadZipFile):
        return None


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
    for candidate in dict.fromkeys((name, paths.default_map, "ndu")):
        title = _catalogue_title(paths, candidate)
        if title is not None:
            if candidate != name:
                log(f"map {name} is not in this release; using {candidate}")
            return candidate, title
    log("no usable map in this release; using ndu")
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
    max_players: int = DEFAULT_MAX_PLAYERS
    process: asyncio.subprocess.Process | None = None
    outcome: asyncio.Future | None = None
    failure_result: str | None = None
    tasks: list[asyncio.Task] = field(default_factory=list)
    selection: str | None = None      # the Lobby selection and attempt this run was prepared for
    attempt: str | None = None
    prepared: bool = False            # started by a Lobby preparation (its failure is not restarted)
    was_ready: bool = False           # a probe has found it ready, so players may be on it
    initialized: asyncio.Event = field(default_factory=asyncio.Event)


@dataclass(frozen=True)
class _LobbyMap:
    map: str
    title: str
    selection: str
    attempt: str


def catalogue_title(paths: GamePaths, name: str) -> str | None:
    """The map's title when it is in this release's catalogue, else None."""
    return _catalogue_title(paths, name)


class GameController:
    def __init__(self, *, argv_for: Callable[[str], list[str]], env: dict[str, str], paths: GamePaths,
                 probe: Callable[[str], list[str]], limiter: ProbeLimiter, timing: Timing = Timing(),
                 spawn_options: dict[str, Any] | None = None, clock: Callable[[], float] = time.monotonic,
                 log_sink: Callable[[str], None] | None = None,
                 tcp_listening: Callable[[], bool] | None = None,
                 max_players: int = DEFAULT_MAX_PLAYERS,
                 max_players_ceiling: int = MAX_PLAYERS,
                 saved_player_limit: int = DEFAULT_MAX_PLAYERS,
                 on_before_launch: Callable[[int], None] | None = None,
                 save_player_limit: Callable[[int], None] | None = None):
        self._argv_for = argv_for
        self._env = dict(env)
        self.paths = paths
        self._probe = probe
        self._limiter = limiter
        self.timing = timing
        self._spawn_options = dict(spawn_options or {})
        self._clock = clock
        self._sink = log_sink
        self._tcp_listening = tcp_listening if tcp_listening is not None else (lambda: globals()["tcp_listening"](GAME_PORT))
        self._max_players_ceiling = max(1, min(MAX_PLAYERS, max_players_ceiling))
        self._saved_player_limit = saved_player_limit if saved_player_limit in PLAYER_LIMIT_MODES else DEFAULT_MAX_PLAYERS
        self._target_max_players = max(1, min(self._max_players_ceiling, max_players))
        self._on_before_launch = on_before_launch
        self._save_player_limit = save_player_limit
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
        self._pending: _LobbyMap | None = None      # the preparation waiting to restart the game
        self._prep: dict[str, Any] | None = None    # the latest preparation's published progress
        self._prep_outcome = "preparing"            # what that request was answered
        self._lobby_down = False                    # stopped by a failed preparation: the Lobby may retry
        self._prepare_task: asyncio.Task | None = None
        # The Owner's fence: bumped by every Owner start, restart and stop, with the Owner's map
        # choice then. A Lobby request carries the epoch it was decided under (see prepare).
        self._owner: dict[str, Any] = {"epoch": 0, "choice": None}
        self._record: dict[str, Any] | None = None  # the last readiness.json written
        self._probe_seq = 0                         # probes started so far
        self._last_probe: tuple[_Run, int, list[str] | None] | None = None
        self._changed = asyncio.Event()             # set (and replaced) whenever a waiter should look again
        self._wake = asyncio.Event()                # asks the probe loop to probe now

    # ----- reporting ----------------------------------------------------------
    @property
    def process(self) -> asyncio.subprocess.Process | None:
        process = self._run.process if self._run else None
        return process if process is not None and process.returncode is None else None

    def _prune_starts(self) -> None:
        now = self._clock()
        while self._starts and now - self._starts[0] >= self.timing.start_window:
            self._starts.popleft()

    def player_limit_info(self) -> dict[str, Any]:
        running = self._run.max_players if (self._run and self._active in {"activating", "active", "deactivating"}) else None
        target = self._target_max_players
        return {
            "saved_limit": self._saved_player_limit,
            "ceiling": self._max_players_ceiling,
            "max_players": running if running is not None else target,
            "running_max_players": running,
            "next_max_players": target,
            "pending": running is not None and running != target,
            "constrained": self._max_players_ceiling < self._saved_player_limit,
        }

    def status(self) -> dict[str, Any]:
        self._prune_starts()
        info = self.player_limit_info()
        return {
            "active_state": self._active, "sub_state": self._sub,
            "run_id": self._run.run_id if self._run else None,
            "result": self._result, "exit_status": self._exit_status,
            "map": self._run.map if self._run and self._active in {"activating", "active"} else None,
            "starts_in_window": len(self._starts),
            "max_players": info["max_players"],
            "next_max_players": info["next_max_players"],
            "saved_player_limit": info["saved_limit"],
            "max_players_ceiling": info["ceiling"],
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

    def _evidence(self, state: str, reason: str, binding: tuple[str | None, str | None] | None = None,
                  **extra: Any) -> None:
        run = self._run
        record = {"state": state, "invocation_id": run.run_id if run else None, "updated": int(time.time()),
                  "map_loaded": False, "fteqw_upgrade": False, "reason": reason}
        if run:
            record.update(map=run.map, map_title=run.title)
            selection, attempt = binding if binding is not None else (run.selection, run.attempt)
            if selection:
                record.update(selection=selection, attempt=attempt)
        record.update(extra)
        self._record = record
        self._write_record()

    def _write_record(self) -> None:
        record = dict(self._record or {})
        record.pop("preparation", None)
        if self._prep is not None:
            record["preparation"] = dict(self._prep)
        record["owner"] = dict(self._owner)
        info = self.player_limit_info()
        record["max_players"] = info["max_players"]
        record["next_max_players"] = info["next_max_players"]
        record["saved_player_limit"] = info["saved_limit"]
        record["max_players_ceiling"] = info["ceiling"]
        _atomic_json(self.paths.state_dir / "readiness.json", record)

    def _set_prep(self, request: _LobbyMap, state: str, reason: str | None = None) -> None:
        self._prep = {"map": request.map, "selection": request.selection, "attempt": request.attempt, "state": state}
        if reason:
            self._prep["reason"] = reason
        if self._record is not None:
            self._write_record()

    def _prep_is(self, selection: str | None, attempt: str | None) -> bool:
        return self._prep is not None and (self._prep["selection"], self._prep["attempt"]) == (selection, attempt)

    def _notify(self) -> None:
        self._changed.set()
        self._changed = asyncio.Event()

    def _drop_lobby_work(self) -> None:
        """An Owner action: the Owner's choice again, and no Lobby work left. A new fence
        is published at once, before the game changes."""
        self._lobby = None
        self._pending = None
        self._prep = None
        self._lobby_down = False
        self._owner = {"epoch": self._owner["epoch"] + 1, "choice": choose_map(self.paths)[0]}
        self._write_record()
        self._notify()

    async def publish_initial(self) -> None:
        self._publish()
        self._evidence("stopped", "the game has not been started")

    async def set_player_limit(self, limit: int) -> dict[str, Any]:
        """Persist the owner's 8 vs classic 4 choice without disrupting a running match."""
        if type(limit) is not int or limit not in PLAYER_LIMIT_MODES:
            return {"ok": False, "error": "invalid_limit"}
        async with self._lock:
            if self._save_player_limit is not None:
                try:
                    await asyncio.to_thread(self._save_player_limit, limit)
                except (OSError, ValueError):
                    return {"ok": False, "error": "save_failed"}
            self._saved_player_limit = limit
            self._target_max_players = effective_max_players(limit, self._max_players_ceiling)
            if not self._alive() and self._on_before_launch is not None:
                try:
                    self._on_before_launch(self._target_max_players)
                except OSError:
                    pass
            info = self.player_limit_info()
            if self._record is not None:
                self._write_record()
            self._notify()
            mode_label = "8-player co-op" if limit == MAX_PLAYERS else "classic 4-player"
            if info["pending"]:
                self._note(f"player limit saved as {mode_label} (effective {info['next_max_players']}; "
                           f"running server stays at {info['running_max_players']} until next match or restart)")
            elif info["running_max_players"] is not None:
                self._note(f"player limit saved as {mode_label} (effective {info['next_max_players']}; matches running server)")
            else:
                self._note(f"player limit saved as {mode_label} (effective {info['next_max_players']}; applies on next Start)")
            return {"ok": True, **info, "status": self.status()}

    # ----- start ------------------------------------------------------------
    async def start(self, wait: bool = False, timeout: float | None = None) -> dict[str, Any]:
        async with self._lock:
            if self._run and self._run.process and self._run.process.returncode is None:
                outcome = self._run.outcome
            else:
                self._cancel_restart()
                self._drop_lobby_work()
                error = await self._launch()
                if error:
                    return {"ok": False, "error": error, "status": self.status()}
                outcome = self._run.outcome
        return await self._await_outcome(outcome, wait, timeout)

    async def restart(self, wait: bool = False, timeout: float | None = None) -> dict[str, Any]:
        async with self._lock:
            self._drop_lobby_work()
            await self._stop_locked()
            error = await self._launch()
            if error:
                return {"ok": False, "error": error, "status": self.status()}
            outcome = self._run.outcome
        return await self._await_outcome(outcome, wait, timeout)

    async def prepare(self, name: str, selection: str, attempt: str, owner: int) -> dict[str, Any]:
        """Run a catalogue map for the Lobby's next Match. Replies at once; the
        outcome is published in readiness.json for this selection and attempt.
        owner is the fence epoch the Lobby decided under: a request from before the
        latest Owner action is refused, so it cannot undo that action."""
        title = catalogue_title(self.paths, name)
        if title is None:
            return {"ok": False, "error": "unknown_map"}
        request = _LobbyMap(name, title, selection, attempt)
        async with self._lock:
            if isinstance(owner, bool) or owner != self._owner["epoch"]:
                return {"ok": False, "error": "owner_action", "status": self.status()}
            run = self._run
            if self._prep is not None and self._prep_is(selection, attempt) and self._prep["map"] == name:
                # A repeat of the current request: nothing new is started.
                if self._prep["state"] == "failed":
                    return {"ok": False, "error": self._prep.get("reason", "failed"), "status": self.status()}
                return {"ok": True, "outcome": self._prep_outcome, "status": self.status()}
            alive = self._alive()
            if not alive and not self._lobby_down:
                return {"ok": False, "error": "not_running", "status": self.status()}
            if alive and run.map == name and run.max_players == self._target_max_players:
                # The map and player limit are already running: bind this run to the selection.
                # Only a probe of it started from now on publishes it ready for this request.
                self._pending = None
                self._lobby = request
                run.selection, run.attempt = selection, attempt
                self._prep_outcome = "reused"
                self._set_prep(request, "preparing")
                self._notify()
                self._wake.set()
                self._note(f"Lobby selection uses the running map {name}")
                return {"ok": True, "outcome": "reused", "status": self.status()}
            self._prune_starts()
            if len(self._starts) >= self.timing.start_burst:
                self._note(f"Lobby map {name} refused: {self.timing.start_burst} starts in {int(self.timing.start_window)} s")
                self._pending = None          # the latest selection wins, even when refused
                self._set_prep(request, "failed", "start-limit-hit")
                self._notify()
                return {"ok": False, "error": "start-limit-hit", "status": self.status()}
            self._pending = request
            self._prep_outcome = "preparing"
            self._set_prep(request, "waiting" if self._occupiable(run) else "preparing")
            self._notify()
            self._wake.set()
            if self._prepare_task is None or self._prepare_task.done():
                self._prepare_task = asyncio.create_task(self._prepare_loop())
        return {"ok": True, "outcome": "preparing", "status": self.status()}

    def _alive(self) -> bool:
        run = self._run
        return (run is not None and run.process is not None and run.process.returncode is None
                and self._active in {"activating", "active"} and not self._stopping)

    def _occupiable(self, run: _Run | None) -> bool:
        """Players may be on this run: it is up and a probe has found it ready."""
        return run is not None and run is self._run and self._alive() and run.was_ready

    async def _prepare_loop(self) -> None:
        """Carry out the latest preparation request, one at a time."""
        try:
            while self._pending is not None:
                request, run = self._pending, self._run
                if self._occupiable(run) and not await self._await_empty(request, run):
                    continue      # superseded, or the run changed: look again
                async with self._lock:
                    if self._pending is not request or self._run is not run:
                        continue
                    self._pending = None
                    if not self._alive() and not self._lobby_down and self._sub != "auto-restart":
                        self._set_prep(request, "failed", "not_running")
                        continue
                    if self._alive() and self._run is run and run.map == request.map and run.max_players == self._target_max_players:
                        self._lobby = request
                        run.selection, run.attempt = request.selection, request.attempt
                        self._prep_outcome = "reused"
                        self._set_prep(request, "preparing")
                        self._notify()
                        self._wake.set()
                        self._note(f"Lobby selection reuses running map {request.map} at {run.max_players} players")
                        continue
                    self._prune_starts()
                    if len(self._starts) >= self.timing.start_burst:
                        self._note(f"Lobby map {request.map} refused: start limit reached")
                        self._set_prep(request, "failed", "start-limit-hit")
                        continue
                    self._note(f"preparing Lobby map {request.map}")
                    self._lobby = request
                    self._set_prep(request, "preparing")
                    await self._stop_locked()
                    self._cancel_restart()
                    error = await self._launch(prepared=True)
                    if error:
                        self._lobby_down = True
                        self._set_prep(request, "failed", error)
        except asyncio.CancelledError:
            pass

    async def _await_empty(self, request: _LobbyMap, run: _Run) -> bool:
        """Wait for a probe of this run, started after now, that finds no players."""
        since = self._probe_seq
        self._wake.set()
        while self._pending is request and self._occupiable(run):
            changed = self._changed
            last = self._last_probe
            if last is not None and last[0] is run and last[1] > since and last[2] == []:
                return True
            await changed.wait()
        return False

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

    async def _launch(self, prepared: bool = False) -> str | None:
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
        target_max = self._target_max_players
        if self._on_before_launch is not None:
            try:
                self._on_before_launch(target_max)
            except OSError as exc:
                self._note(f"could not render game config: {exc.__class__.__name__}")
                self._active, self._sub, self._result = "failed", "failed", "resources"
                self._publish()
                self._evidence("failed", "the game config could not be written")
                return "resources"
        run = _Run(run_id=secrets.token_hex(16), map=name, title=title, max_players=target_max,
                   outcome=asyncio.get_running_loop().create_future(),
                   selection=lobby.selection if lobby else None, attempt=lobby.attempt if lobby else None,
                   prepared=prepared)
        self._run = run
        self._lobby_down = False
        self._notify()
        self._active, self._sub, self._result, self._exit_status = "activating", "start", "success", None
        _atomic_json(self.paths.state_dir / "map.json", {"map": name, "title": title})
        self._publish()
        self._evidence("starting", "waiting for this run's status probe")
        self._note(f"starting on map {name} (max {target_max} players)")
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
            text = line.decode("utf-8", "replace")
            if READY_MARKER in text:
                run.initialized.set()
            self.log(text)
        code = await process.wait()
        await self._on_exit(run, code)

    async def _await_startup(self, run: _Run) -> None:
        """Wait for the game's Initialized banner or local TCP listener before Probe #1,
        capped at starting_interval so a hung or silent binary still enters the probe loop."""
        deadline = self._clock() + self.timing.starting_interval
        poll = min(0.025, self.timing.starting_interval)
        while (run is self._run and run.process and run.process.returncode is None
               and not self._stopping and not run.initialized.is_set() and not self._tcp_listening()):
            remaining = deadline - self._clock()
            if remaining <= 0:
                return
            try:
                await asyncio.wait_for(run.initialized.wait(), min(poll, remaining))
            except asyncio.TimeoutError:
                pass

    async def _probe_loop(self, run: _Run) -> None:
        started = self._clock()
        try:
            await self._await_startup(run)
            while run is self._run and run.process and run.process.returncode is None:
                starting = self._active == "activating"
                refused_at_startup = False
                if self._limiter.try_acquire():
                    # The selection this probe can confirm is the one bound when it started.
                    binding = (run.selection, run.attempt)
                    self._probe_seq += 1
                    seq = self._probe_seq
                    try:
                        players = await asyncio.to_thread(self._probe, run.map)
                    except ConnectionRefusedError as exc:
                        # Loopback refused SYN before FTE saw anything: refund the limiter slot.
                        self._limiter.release()
                        if starting:
                            refused_at_startup = True
                        if run is self._run and run.process and run.process.returncode is None and not self._stopping:
                            self._evidence("starting", f"waiting for the live status probe: {str(exc)[:160]}")
                        self._last_probe = (run, seq, None)
                        self._notify()
                    except Exception as exc:  # any failure only means "not ready yet"
                        if run is self._run and run.process and run.process.returncode is None and not self._stopping:
                            self._evidence("starting", f"waiting for the live status probe: {str(exc)[:160]}")
                        self._last_probe = (run, seq, None)
                        self._notify()
                    else:
                        if run is self._run and not self._stopping and run.process.returncode is None:
                            run.was_ready = True
                            if self._prep_is(*binding) and self._prep["map"] == run.map:
                                self._prep["state"] = "ready"
                            self._evidence("ready", f"live fteqw WebSocket status reports map {run.map}",
                                           binding=binding, map_loaded=True, fteqw_upgrade=True, players=players,
                                           player_count=len(players))
                            self._last_probe = (run, seq, players)
                            self._notify()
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
                # A preparation waiting for an empty server or for its confirmation
                # is probed as often as a start; the limiter bounds both.
                awaiting = self._prep is not None and self._prep["state"] in {"waiting", "preparing"}
                if refused_at_startup:
                    delay = min(0.05, self.timing.starting_interval)
                elif self._active == "activating" or awaiting:
                    delay = self.timing.starting_interval
                else:
                    delay = self.timing.ready_interval
                await self._nap(delay)
        except asyncio.CancelledError:
            pass

    async def _nap(self, interval: float) -> None:
        """Sleep until the next probe is due, or until a preparation asks for one."""
        try:
            await asyncio.wait_for(self._wake.wait(), interval)
        except asyncio.TimeoutError:
            pass
        self._wake.clear()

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
        self._notify()
        if run.prepared and not run.was_ready:
            # The selected map never became ready: fail this selection and attempt;
            # the Lobby may try again under a new attempt.
            self._result = run.failure_result or ("exit-code" if code > 0 else "signal" if code < 0 else "exited")
            self._note(f"Lobby map {run.map} did not become ready ({self._result}, status {code})")
            self._active, self._sub = "failed", "failed"
            self._lobby_down = True
            if self._prep_is(run.selection, run.attempt):
                self._prep.update(state="failed", reason=self._result)
            self._publish()
            self._evidence("failed", "the selected map did not become ready")
            return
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
            self._drop_lobby_work()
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
