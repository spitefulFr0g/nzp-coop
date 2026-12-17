"""The readiness probe: what counts as ready, and the status-query budget."""
from __future__ import annotations

import base64
import hashlib
import socket
import struct
import threading
import unittest

from nzp_supervisor.readiness import ProbeLimiter, parse_status_reply, probe, tcp_listening

PLAYER_LINE = '3 120 5 48 "{name}" "" 0 0'


def reply(map_name="ndu", players=()):
    lines = ["\xff\xff\xff\xffn\\hostname\\NZP Co-op\\map\\" + map_name + "\\maxclients\\4"]
    lines += [PLAYER_LINE.format(name=n) for n in players]
    return ("\n".join(lines) + "\n").encode("latin-1")


class ParseTests(unittest.TestCase):
    def test_reply_naming_the_started_map_lists_real_players(self):
        players = parse_status_reply(reply("ndu", ["Alice", "BOT:Zed", "Bob\x07"]), "ndu")
        self.assertEqual(players, ["Alice", "Bob"])

    def test_a_mixed_case_map_is_recognised_in_any_letter_case(self):
        self.assertEqual(parse_status_reply(reply("TR2_Manor", ["Alice"]), "TR2_Manor"), ["Alice"])
        self.assertEqual(parse_status_reply(reply("tr2_manor", ["Alice"]), "TR2_Manor"), ["Alice"])
        with self.assertRaises(ValueError):
            parse_status_reply(reply("TR2_Manor2"), "TR2_Manor")

    def test_other_map_or_non_connectionless_reply_is_not_ready(self):
        with self.assertRaises(ValueError):
            parse_status_reply(reply("nzp_xmas"), "ndu")
        with self.assertRaises(ValueError):
            parse_status_reply(b"hello\\map\\ndu\n", "ndu")

    def test_a_player_named_like_the_map_key_cannot_fake_readiness(self):
        data = ("\xff\xff\xff\xffn\\hostname\\x\\map\\other\n" + PLAYER_LINE.format(name="\\map\\ndu") + "\n").encode("latin-1")
        with self.assertRaises(ValueError):
            parse_status_reply(data, "ndu")


class LimiterTests(unittest.TestCase):
    def test_never_more_than_the_budget_in_any_window(self):
        # FTE blocks 127.0.0.1 for 24 h after more than 15 status queries in 30 s.
        now = [0.0]
        limiter = ProbeLimiter(max_probes=10, window=30.0, clock=lambda: now[0])
        allowed = []
        for step in range(400):     # one attempt every 0.5 s for 200 s
            now[0] = step * 0.5
            if limiter.try_acquire():
                allowed.append(now[0])
        for start in allowed:
            self.assertLessEqual(len([t for t in allowed if start <= t < start + 30.0]), 10)
        self.assertGreater(len(allowed), 50)

    def test_default_budget_is_well_under_the_engine_limit(self):
        self.assertLessEqual(ProbeLimiter().max_probes, 10)
        self.assertEqual(ProbeLimiter().window, 30.0)

    def test_release_returns_an_unused_slot_without_exceeding_budget(self):
        now = [0.0]
        limiter = ProbeLimiter(max_probes=2, window=30.0, clock=lambda: now[0])
        limiter.release()  # safe when empty
        self.assertTrue(limiter.try_acquire())
        limiter.release()  # local ConnectionRefusedError: never reached FTE
        self.assertTrue(limiter.try_acquire())
        self.assertTrue(limiter.try_acquire())
        self.assertFalse(limiter.try_acquire())


class TcpListeningTests(unittest.TestCase):
    def test_detects_loopback_listen_socket_and_ignores_other_states_or_ports(self):
        import tempfile
        from pathlib import Path
        header = "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode\n"
        # 127.0.0.1 in host byte order (x86_64 little-endian: 0100007F); 27500 = 0x6B6C
        import struct
        addr = f"{struct.unpack('=I', socket.inet_aton('127.0.0.1'))[0]:08X}"
        with tempfile.TemporaryDirectory() as tmp:
            table = Path(tmp) / "tcp"
            # Non-listening state (01 = ESTABLISHED) and wrong port (0x1F90 = 8080)
            table.write_text(header + f"   0: {addr}:6B6C 00000000:0000 01 0:0 0:0 0 0 0 1\n"
                                      f"   1: {addr}:1F90 00000000:0000 0A 0:0 0:0 0 0 0 2\n")
            self.assertFalse(tcp_listening(27500, table=str(table)))
            # Listening on 127.0.0.1:27500 (state 0A = TCP_LISTEN)
            table.write_text(header + f"   0: {addr}:6B6C 00000000:0000 0A 0:0 0:0 0 0 0 1\n")
            self.assertTrue(tcp_listening(27500, table=str(table)))
            self.assertFalse(tcp_listening(27500, table=str(Path(tmp) / "missing")))


class FakeFte(threading.Thread):
    """A loopback server speaking just enough of the fteqw WebSocket protocol."""

    def __init__(self, payload: bytes):
        super().__init__(daemon=True)
        self.payload = payload
        self.server = socket.socket()
        self.server.bind(("127.0.0.1", 0))
        self.server.listen(1)
        self.port = self.server.getsockname()[1]
        self.request = b""

    def run(self):
        conn, _ = self.server.accept()
        with conn:
            data = b""
            while b"\r\n\r\n" not in data:
                data += conn.recv(1024)
            self.request = data
            key = [l.split(b":", 1)[1].strip() for l in data.split(b"\r\n") if l.lower().startswith(b"sec-websocket-key")][0]
            accept = base64.b64encode(hashlib.sha1(key + b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11").digest())
            conn.sendall(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                         b"Sec-WebSocket-Accept: " + accept + b"\r\nSec-WebSocket-Protocol: fteqw\r\n\r\n")
            head = conn.recv(2)
            size = head[1] & 127
            conn.recv(4 + size)
            conn.sendall(bytes([0x82, 126]) + struct.pack("!H", len(self.payload)) + self.payload)
            try:
                conn.recv(64)
            except OSError:
                pass
        self.server.close()


class ProbeTests(unittest.TestCase):
    def test_probe_negotiates_fteqw_and_reads_players(self):
        fake = FakeFte(reply("ndu", ["Alice"]))
        fake.start()
        players = probe("ndu", port=fake.port, timeout=2)
        fake.join(2)
        self.assertEqual(players, ["Alice"])
        self.assertIn(b"Sec-WebSocket-Protocol: fteqw", fake.request)
        self.assertIn(b"GET /socket HTTP/1.1", fake.request)

    def test_probe_only_targets_loopback(self):
        with self.assertRaises(ValueError):
            probe("ndu", host="10.0.0.1", port=27500)


if __name__ == "__main__":
    unittest.main()
