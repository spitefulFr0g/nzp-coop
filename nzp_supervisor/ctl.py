"""nzp-ctl: operator commands inside the container (docker exec <name> nzp-ctl ...).

  status | start | stop | restart | logs   the game, like the owner panel buttons
  rotate-password                          new player password; signs every player out
  restart-app auth|admin                   restart one web app (the lobby lives in auth)
  owner-password                           print the generated owner password, if one was generated
  health                                   Docker HEALTHCHECK: supervisor, Nginx and both apps; never the game
"""
from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Callable, Mapping, TextIO

from web.control import DEFAULT_SOCKET, ControlError, request


def _http_status(url: str, timeout: float) -> int:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            return response.status
    except urllib.error.HTTPError as error:
        return error.code
    except OSError:
        return 0


def health(env: Mapping[str, str], control: Callable = request, http_status: Callable = _http_status) -> int:
    """0 when the supervisor answers and /healthz works on both ports.

    Each /healthz goes through Nginx to that port's web app, so a broken app or
    an app socket Nginx cannot open makes the container unhealthy. It
    deliberately never looks at the game: FTE bans 127.0.0.1 for 24 hours
    after more than 15 status queries in 30 seconds.
    """
    try:
        if control({"cmd": "ping"}, path=DEFAULT_SOCKET, timeout=3).get("ok") is not True:
            return 1
    except ControlError:
        return 1
    for name, default in (("NZP_PLAYER_PORT", "8080"), ("NZP_OWNER_PORT", "8081")):
        port = env.get(name) or default
        if http_status(f"http://127.0.0.1:{port}/healthz", timeout=3) != 200:
            return 1
    return 0


def owner_password(data: Path, out: TextIO) -> int:
    try:
        secret = (data / "secrets" / "owner-password").read_text(encoding="utf-8").strip()
    except OSError:
        secret = ""
    if not secret:
        out.write("No generated owner password: it comes from NZP_OWNER_PASSWORD or NZP_OWNER_PASSWORD_FILE.\n")
        return 1
    out.write(secret + "\n")
    return 0


def main(argv: list[str]) -> int:
    if not argv or argv[0] in {"-h", "--help", "help"}:
        print(__doc__.strip())
        return 0 if argv else 2
    command, rest = argv[0], argv[1:]
    if command == "health":
        return health(os.environ)
    if command == "owner-password":
        return owner_password(Path(os.environ.get("NZP_DATA_DIR", "/data")), sys.stdout)
    payloads = {
        "status": {"cmd": "status"}, "start": {"cmd": "start", "wait": True, "timeout": 110},
        "stop": {"cmd": "stop"}, "restart": {"cmd": "restart", "wait": True, "timeout": 110},
        "logs": {"cmd": "logs"}, "rotate-password": {"cmd": "rotate-password"}, "ping": {"cmd": "ping"},
    }
    if command == "restart-app" and len(rest) == 1:
        payload = {"cmd": "restart-app", "name": rest[0]}
    elif command in payloads and not rest:
        payload = payloads[command]
    else:
        print(f"unknown command: {' '.join(argv)}", file=sys.stderr)
        return 2
    try:
        reply = request(payload, timeout=130)
    except ControlError as error:
        print(f"nzp-ctl: the supervisor is not reachable ({error})", file=sys.stderr)
        return 1
    if command == "logs" and isinstance(reply.get("logs"), str):
        sys.stdout.write(reply["logs"])
    else:
        print(json.dumps(reply, indent=2))
    return 0 if reply.get("ok") is True else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
