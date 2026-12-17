"""Readiness probe for the game server (replaces scripts/nzp-readiness).

The probe negotiates the fteqw WebSocket on loopback and sends one Quake
connectionless "status" request. Only a reply naming the map this run started
on counts as ready.

FTE blocks an address for 24 hours after more than 15 status queries in 30
seconds (SV_DetectAmplificationDDOS), and every probe comes from 127.0.0.1, so
all probes go through one ProbeLimiter with a budget well below that. Nothing
else in the container (health checks, the apps, the lobby) queries the game.
"""
from __future__ import annotations

import base64
import collections
import hashlib
import os
import re
import socket
import struct
import threading
import time
from typing import Callable

from .config import GAME_PORT

# One status line per player after the serverinfo line (FTE sv_main.c SVC_Status):
# <userid> <frags> <minutes> <ping> "<name>" "<skin>" <top> <bottom>
_PLAYER = re.compile(r'^(\d+) (-?\d+) (\d+) (-?\d+) "([^"]*)" "([^"]*)" (\d+) (\d+)')
_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


class ProbeLimiter:
    """Allow at most max_probes probes in any rolling window (seconds)."""

    def __init__(self, max_probes: int = 10, window: float = 30.0, clock: Callable[[], float] = time.monotonic):
        self.max_probes = max_probes
        self.window = window
        self._clock = clock
        self._times: collections.deque[float] = collections.deque()
        self._lock = threading.Lock()

    def try_acquire(self) -> bool:
        with self._lock:
            now = self._clock()
            while self._times and now - self._times[0] >= self.window:
                self._times.popleft()
            if len(self._times) >= self.max_probes:
                return False
            self._times.append(now)
            return True

    def release(self) -> None:
        """Return the most recent slot when a local refusal never reached FTE."""
        with self._lock:
            if self._times:
                self._times.pop()


def tcp_listening(port: int = GAME_PORT, host: str = "127.0.0.1", table: str = "/proc/net/tcp") -> bool:
    """True when a loopback TCP socket is listening on host:port (no connect, no packets)."""
    expected = f"{struct.unpack('=I', socket.inet_aton(host))[0]:08X}:{port:04X}"
    try:
        with open(table, encoding="utf-8", errors="replace") as handle:
            next(handle, None)
            for line in handle:
                fields = line.split()
                # sl local_address rem_address st ... ; st 0A = TCP_LISTEN
                if len(fields) >= 4 and fields[1].upper() == expected and fields[3].upper() == "0A":
                    return True
    except OSError:
        return False
    return False


def parse_status_reply(payload: bytes, expected_map: str) -> list[str]:
    """Players from a status reply that names expected_map; ValueError otherwise."""
    raw = payload.decode("utf-8", "replace")
    if not raw.startswith("\xff\xff\xff\xff") and not raw.startswith("\ufffd\ufffd\ufffd\ufffd"):
        raise ValueError("status reply is not a Quake connectionless response")
    lines = raw.split("\n")
    # The map key is read from the serverinfo line only: a player could be named "\map\ndu".
    # Letter case is ignored on both sides: catalogue names never differ only by case.
    if not re.search(r"(?:\\(?:map|mapname)\\|\bmap\s*[=:]\s*)" + re.escape(expected_map.lower()) + r"(?=\\|\s|\x00|$)",
                     lines[0].lower()):
        raise ValueError(f"status reply does not name map {expected_map}")
    players = []
    for line in lines[1:]:
        match = _PLAYER.match(line.strip("\x00\r"))
        if not match:
            continue
        name = "".join(c for c in match.group(5) if c.isprintable()).strip()[:31]
        if name and not name.startswith("BOT:"):
            players.append(name)
    return players[:8]


def _recv_exact(sock: socket.socket, size: int) -> bytes:
    data = bytearray()
    while len(data) < size:
        chunk = sock.recv(size - len(data))
        if not chunk:
            raise ConnectionError("game closed the probe connection")
        data.extend(chunk)
    return bytes(data)


def _send_frame(sock: socket.socket, opcode: int, payload: bytes) -> None:
    mask = os.urandom(4)
    size = len(payload)
    head = bytes([0x80 | opcode, 0x80 | size]) if size < 126 else bytes([0x80 | opcode, 0xFE]) + struct.pack("!H", size)
    sock.sendall(head + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(payload)))


def _recv_binary(sock: socket.socket) -> bytes:
    b0, b1 = _recv_exact(sock, 2)
    opcode, size = b0 & 15, b1 & 127
    if size == 126:
        size = struct.unpack("!H", _recv_exact(sock, 2))[0]
    elif size == 127:
        size = struct.unpack("!Q", _recv_exact(sock, 8))[0]
    if size > 65536:
        raise ValueError("oversized status reply")
    mask = _recv_exact(sock, 4) if b1 & 128 else b""
    payload = _recv_exact(sock, size)
    if mask:
        payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
    if opcode == 8:
        raise ConnectionError("game closed the probe")
    if opcode != 2:
        raise ValueError(f"unexpected WebSocket opcode {opcode}")
    return payload


def probe(expected_map: str, host: str = "127.0.0.1", port: int = GAME_PORT, timeout: float = 2.0) -> list[str]:
    """One fteqw WebSocket status query; returns the players or raises."""
    if host != "127.0.0.1":
        raise ValueError("the game is only ever probed on loopback")
    with socket.create_connection((host, port), timeout=timeout) as sock:
        sock.settimeout(timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        sock.sendall((f"GET /socket HTTP/1.1\r\nHost: {host}:{port}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                      f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\nSec-WebSocket-Protocol: fteqw\r\n\r\n").encode())
        response = bytearray()
        # Read exactly through the terminator so a coalesced first frame stays queued.
        while not response.endswith(b"\r\n\r\n") and len(response) < 8192:
            chunk = sock.recv(1)
            if not chunk:
                raise ConnectionError("game closed the WebSocket upgrade")
            response.extend(chunk)
        lines = bytes(response).split(b"\r\n\r\n", 1)[0].decode("iso-8859-1").split("\r\n")
        if not re.match(r"^HTTP/1\.[01] 101(?: |$)", lines[0]):
            raise ConnectionError("WebSocket upgrade did not return HTTP 101")
        headers = {}
        for line in lines[1:]:
            name, sep, value = line.partition(":")
            if sep:
                headers[name.lower().strip()] = value.strip()
        accept = base64.b64encode(hashlib.sha1((key + _WS_GUID).encode()).digest()).decode()
        if headers.get("sec-websocket-accept") != accept or headers.get("sec-websocket-protocol") != "fteqw":
            raise ConnectionError("fteqw WebSocket negotiation failed")
        _send_frame(sock, 2, b"\xff\xff\xff\xffstatus\n")
        players = parse_status_reply(_recv_binary(sock), expected_map)
        try:
            _send_frame(sock, 8, struct.pack("!H", 1000))
        except OSError:
            pass
    return players
