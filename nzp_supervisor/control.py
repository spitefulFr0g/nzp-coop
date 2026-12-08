"""The supervisor's control socket (replaces polkit + systemctl for the owner panel).

One JSON object per line in each direction, one request per connection.
Commands: ping, status, start, stop, restart, logs, rotate-password, and
restart-app (root only, for operators and tests). Only the owner app's user
and root may connect (checked with SO_PEERCRED as well as file permissions).
"""
from __future__ import annotations

import asyncio
import json
import os
import socket
import struct
from typing import Any, Awaitable, Callable

MAX_REQUEST = 4096
READ_TIMEOUT = 5.0
APPS = frozenset({"auth", "admin"})
OWNER_COMMANDS = frozenset({"ping", "status", "start", "stop", "restart", "logs", "rotate-password"})
ROOT_COMMANDS = frozenset({"restart-app"})


def peer_uid(sock: socket.socket) -> int | None:
    try:
        creds = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    except OSError:
        return None
    _pid, uid, _gid = struct.unpack("3i", creds)
    return uid


class ControlServer:
    def __init__(self, path: str, *, game: Any, rotate: Callable[[], Awaitable[dict]] | None,
                 restart_app: Callable[[str], Awaitable[dict]] | None, owner_uids: set[int], root_uids: set[int],
                 mode: int = 0o660, gid: int | None = None):
        self.path = path
        self.game = game
        self.rotate = rotate
        self.restart_app = restart_app
        self.owner_uids = set(owner_uids)
        self.root_uids = set(root_uids)
        self.mode = mode
        self.gid = gid
        self._server: asyncio.base_events.Server | None = None

    async def start(self) -> None:
        try:
            os.unlink(self.path)
        except FileNotFoundError:
            pass
        old = os.umask(0o177)
        try:
            self._server = await asyncio.start_unix_server(self._handle, self.path, limit=MAX_REQUEST)
        finally:
            os.umask(old)
        if self.gid is not None:
            os.chown(self.path, 0, self.gid)
        os.chmod(self.path, self.mode)

    async def close(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            reply = await self._reply(reader, writer.get_extra_info("socket"))
            writer.write((json.dumps(reply, separators=(",", ":")) + "\n").encode())
            await writer.drain()
        except (ConnectionError, asyncio.CancelledError):
            pass
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except (ConnectionError, asyncio.CancelledError):
                pass

    async def _reply(self, reader: asyncio.StreamReader, sock: socket.socket) -> dict[str, Any]:
        uid = peer_uid(sock)
        try:
            line = await asyncio.wait_for(reader.readline(), READ_TIMEOUT)
            request = json.loads(line)
        except (ValueError, asyncio.LimitOverrunError, asyncio.TimeoutError):
            return {"ok": False, "error": "bad_request"}
        if not isinstance(request, dict) or not isinstance(request.get("cmd"), str):
            return {"ok": False, "error": "bad_request"}
        cmd = request["cmd"]
        if cmd not in OWNER_COMMANDS and cmd not in ROOT_COMMANDS:
            return {"ok": False, "error": "unknown_command"}
        allowed = self.root_uids if cmd in ROOT_COMMANDS else self.owner_uids | self.root_uids
        if uid is None or uid not in allowed:
            return {"ok": False, "error": "forbidden"}
        wait = request.get("wait") is True
        timeout = request.get("timeout")
        timeout = float(timeout) if isinstance(timeout, (int, float)) and not isinstance(timeout, bool) and 0 < timeout <= 120 else 60.0
        if cmd == "ping":
            return {"ok": True}
        if cmd == "status":
            return {"ok": True, "status": self.game.status()}
        if cmd == "logs":
            return {"ok": True, "logs": self.game.logs()}
        if cmd == "start":
            return await self.game.start(wait=wait, timeout=timeout)
        if cmd == "restart":
            return await self.game.restart(wait=wait, timeout=timeout)
        if cmd == "stop":
            return await self.game.stop()
        if cmd == "rotate-password":
            if self.rotate is None:
                return {"ok": False, "error": "unavailable"}
            return await self.rotate()
        name = request.get("name")
        if name not in APPS:
            return {"ok": False, "error": "bad_request"}
        if self.restart_app is None:
            return {"ok": False, "error": "unavailable"}
        return await self.restart_app(name)
