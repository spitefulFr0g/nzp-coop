"""Deterministic fixtures for isolated verification instances only.

Off unless the container is started with NZP_VERIFICATION_FIXTURES naming a JSON file.
Only the candidate harness (verification/candidate.py) does that; compose.yaml, the
Dockerfile and .env.example never set it, and the supervisor passes it to the player
app only when it is set. A named file that is missing or invalid stops the app instead
of being ignored, so a verification run never silently tests the real timings.

The file may set the Countdown and ballot durations and script the results of map
preparation attempts in order, each with a delay, so a later attempt can finish before
an earlier one. Past the script, the real preparation runs. Different-map playback
always uses the real game. The Countdown is applied by the Lobby; the ballot and
preparation features read their settings from here.

A scripted attempt (ScriptedPreparation) is not sent to the supervisor. Its result is
published, once its delay has passed, the way the supervisor publishes progress: "ok"
marks the running game ready for that selection and attempt (the game itself keeps its
map), "failed" and "start_limit" publish a failed preparation. As with the supervisor,
the result that arrived last is the one published. A failure with no delay is the
supervisor's immediate refusal instead.
"""
from __future__ import annotations

import json
import os
import threading
from dataclasses import dataclass, field
from typing import Callable, Mapping

ENV = "NZP_VERIFICATION_FIXTURES"
RESULTS = ("ok", "failed", "start_limit")
_DURATION = (0.5, 60.0)
_DELAY = (0.0, 120.0)
_MAX_STEPS = 32
_SETTINGS = {"countdown_seconds", "ballot_seconds", "preparation"}


class FixtureError(ValueError):
    """The named fixture file is missing or invalid."""


@dataclass(frozen=True)
class PreparationStep:
    delay_s: float
    result: str


class PreparationScript:
    """Hands out the scripted preparation steps in order, then None (the real preparation)."""

    def __init__(self, steps: tuple[PreparationStep, ...]):
        self._steps = list(steps)
        self._lock = threading.Lock()

    def next(self) -> PreparationStep | None:
        with self._lock:
            return self._steps.pop(0) if self._steps else None


class ScriptedPreparation:
    """Stands in for the supervisor's preparation while scripted steps remain."""

    def __init__(self, script: PreparationScript):
        self._script = script
        self._lock = threading.Lock()
        self._arrivals: list[tuple[float, int, dict, str]] = []   # (at, order, request, result)
        self._scripted = True          # the latest request was scripted

    def request(self, payload: dict, now: float) -> dict | None:
        """The reply to a preparation request, or None: past the script, send it for real."""
        step = self._script.next()
        with self._lock:
            self._scripted = step is not None
            if step is None:
                return None
            if step.delay_s == 0 and step.result != "ok":
                return {"ok": False, "error": "start-limit-hit" if step.result == "start_limit" else "fixture"}
            self._arrivals.append((now + step.delay_s, len(self._arrivals), dict(payload), step.result))
        return {"ok": True, "outcome": "preparing"}

    def overlay(self, status: dict, now: float) -> dict:
        """The game status with the last scripted result to arrive published on it."""
        with self._lock:
            arrived = [a for a in self._arrivals if a[0] <= now] if self._scripted else []
        if not arrived:
            return status
        _, _, request, result = max(arrived)
        status = dict(status)
        progress = {k: request[k] for k in ("map", "selection", "attempt")}
        if result == "ok":
            progress["state"] = "ready"
            if status.get("ready") is True:
                status.update(map=request["map"], selection=request["selection"], attempt=request["attempt"])
                status.pop("map_title", None)
        else:
            progress.update(state="failed", reason="start-limit-hit" if result == "start_limit" else "fixture")
        status["preparation"] = progress
        return status


@dataclass(frozen=True)
class Fixtures:
    countdown_seconds: float = 5.0
    ballot_seconds: float = 7.0
    preparation: tuple[PreparationStep, ...] = field(default_factory=tuple)

    def preparation_script(self) -> PreparationScript:
        return PreparationScript(self.preparation)


def _number(value, name: str, bounds: tuple[float, float]) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not bounds[0] <= value <= bounds[1]:
        raise FixtureError(f"{name} must be a number from {bounds[0]} to {bounds[1]}")
    return float(value)


def parse(body) -> Fixtures:
    if not isinstance(body, dict):
        raise FixtureError("the fixture file must hold a JSON object")
    unknown = set(body) - _SETTINGS
    if unknown:
        raise FixtureError(f"unknown fixture settings: {sorted(unknown)}")
    steps = body.get("preparation", [])
    if not isinstance(steps, list) or len(steps) > _MAX_STEPS:
        raise FixtureError(f"preparation must be a list of at most {_MAX_STEPS} steps")
    parsed = []
    for step in steps:
        if not isinstance(step, dict) or set(step) - {"delay_s", "result"} or step.get("result") not in RESULTS:
            raise FixtureError(f"each preparation step is {{delay_s, result}} with result one of {RESULTS}")
        parsed.append(PreparationStep(_number(step.get("delay_s", 0), "delay_s", _DELAY), step["result"]))
    return Fixtures(
        countdown_seconds=_number(body.get("countdown_seconds", 5.0), "countdown_seconds", _DURATION),
        ballot_seconds=_number(body.get("ballot_seconds", 7.0), "ballot_seconds", _DURATION),
        preparation=tuple(parsed),
    )


def _read(path: str) -> str:
    with open(path, encoding="utf-8") as handle:
        return handle.read(16384)


def from_environ(environ: Mapping[str, str], read_file: Callable[[str], str] = _read) -> Fixtures | None:
    """None unless `environ` names a fixture file; then that file's settings, or FixtureError."""
    path = environ.get(ENV, "")
    if not path:
        return None
    if not os.path.isabs(path):
        raise FixtureError(f"{ENV} must be an absolute path")
    try:
        body = json.loads(read_file(path))
    except OSError:
        raise FixtureError(f"{ENV}: cannot read the file it names") from None
    except ValueError:
        raise FixtureError(f"{ENV}: the file is not JSON") from None
    return parse(body)
