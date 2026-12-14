"""Talk to the container supervisor and read the game state it publishes.

The supervisor (nzp_supervisor) owns the game process. It publishes
state.json (systemd-like properties: ActiveState, SubState, InvocationID,
Result) and readiness.json in a world-readable state directory, which both web
apps read. Only the owner app (and root) may use the control socket to start,
stop or restart the game, read its logs or rotate the player password. The
player app has its own lobby socket, where it may only ask for the Lobby's
next map to be prepared.
"""
from __future__ import annotations

import json
import socket
from typing import Any

DEFAULT_SOCKET = "/run/nzp/control.sock"
DEFAULT_LOBBY_SOCKET = "/run/nzp/lobby.sock"   # the player app's socket: prepare only
DEFAULT_STATE_FILE = "/run/nzp/game/state.json"
_MAX_REPLY = 256 * 1024
_STATE_KEYS = ("ActiveState", "SubState", "InvocationID", "Result")


class ControlError(Exception):
    """The supervisor could not be reached or gave no valid reply."""


def request(payload: dict[str, Any], path: str = DEFAULT_SOCKET, timeout: float = 5.0) -> dict[str, Any]:
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(timeout)
            sock.connect(path)
            sock.sendall((json.dumps(payload, separators=(",", ":")) + "\n").encode())
            data = bytearray()
            while not data.endswith(b"\n"):
                chunk = sock.recv(65536)
                if not chunk:
                    break
                data.extend(chunk)
                if len(data) > _MAX_REPLY:
                    raise ControlError("oversized reply")
    except socket.timeout as exc:
        raise ControlError("timeout") from exc
    except OSError as exc:
        raise ControlError("unavailable") from exc
    try:
        reply = json.loads(bytes(data))
    except ValueError as exc:
        raise ControlError("invalid reply") from exc
    if not isinstance(reply, dict):
        raise ControlError("invalid reply")
    return reply


def read_state(path: str = DEFAULT_STATE_FILE) -> dict[str, str]:
    """The game's systemd-like properties, or {} when unavailable."""
    try:
        with open(path, "rb") as handle:
            data = json.loads(handle.read(4096))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {key: str(data.get(key) or "")[:256] for key in _STATE_KEYS}
