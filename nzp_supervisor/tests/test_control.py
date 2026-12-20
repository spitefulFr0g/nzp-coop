"""The control socket replaces polkit + systemctl for the owner panel."""
from __future__ import annotations

import asyncio
import json
import os
import socket
import tempfile
import unittest
from pathlib import Path

from nzp_supervisor.control import ControlServer
from web.control import ControlError, request as client_request


class FakeGame:
    def __init__(self):
        self.calls = []

    def status(self):
        return {"active_state": "inactive"}

    async def start(self, wait=False, timeout=None):
        self.calls.append(("start", wait))
        return {"ok": True}

    async def stop(self):
        self.calls.append(("stop",))
        return {"ok": True}

    async def restart(self, wait=False, timeout=None):
        self.calls.append(("restart", wait))
        return {"ok": True}

    def logs(self):
        return "line one\nline two\n"

    async def prepare(self, name, selection, attempt, owner):
        self.calls.append(("prepare", name, selection, attempt, owner))
        return {"ok": True, "outcome": "preparing"}

    async def set_player_limit(self, limit):
        self.calls.append(("set-player-limit", limit))
        return {"ok": True, "saved_limit": limit, "next_max_players": limit}


class ControlTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = str(Path(self.temp.name) / "control.sock")
        self.game = FakeGame()
        self.rotations = 0
        self.app_restarts = []

        async def rotate():
            self.rotations += 1
            return {"ok": True, "outcome": "done"}

        async def restart_app(name):
            self.app_restarts.append(name)
            return {"ok": True}

        me = os.getuid()
        self.server = ControlServer(self.path, game=self.game, rotate=rotate, restart_app=restart_app,
                                    owner_uids={me}, root_uids={me})
        await self.server.start()

    async def asyncTearDown(self):
        await self.server.close()
        self.temp.cleanup()

    async def call(self, payload, raw=None):
        def run():
            with socket.socket(socket.AF_UNIX) as s:
                s.settimeout(5)
                s.connect(self.path)
                s.sendall(raw if raw is not None else (json.dumps(payload) + "\n").encode())
                data = b""
                while not data.endswith(b"\n"):
                    chunk = s.recv(65536)
                    if not chunk:
                        break
                    data += chunk
                return json.loads(data) if data else None
        return await asyncio.to_thread(run)

    async def test_fixed_commands(self):
        self.assertEqual((await self.call({"cmd": "ping"}))["ok"], True)
        self.assertEqual((await self.call({"cmd": "status"}))["status"]["active_state"], "inactive")
        await self.call({"cmd": "start", "wait": True})
        await self.call({"cmd": "restart"})
        await self.call({"cmd": "stop"})
        self.assertEqual(self.game.calls, [("start", True), ("restart", False), ("stop",)])
        self.assertEqual((await self.call({"cmd": "logs"}))["logs"], "line one\nline two\n")
        self.assertEqual((await self.call({"cmd": "rotate-password"}))["outcome"], "done")
        self.assertEqual(self.rotations, 1)
        self.assertEqual((await self.call({"cmd": "restart-app", "name": "auth"}))["ok"], True)
        self.assertEqual(self.app_restarts, ["auth"])
        reply = await self.call({"cmd": "set-player-limit", "limit": 4})
        self.assertEqual((reply["ok"], reply["saved_limit"]), (True, 4))
        reply = await self.call({"cmd": "set-player-limit", "limit": 8})
        self.assertEqual((reply["ok"], reply["saved_limit"]), (True, 8))
        self.assertEqual(self.game.calls[-2:], [("set-player-limit", 4), ("set-player-limit", 8)])

    async def test_set_player_limit_validates_limit(self):
        for bad in (None, 0, 2, 5, 6, 9, "4", "8", True, False, 4.0):
            reply = await self.call({"cmd": "set-player-limit", "limit": bad})
            self.assertEqual(reply["error"], "bad_request", repr(bad))
        self.assertEqual(self.game.calls, [])

    async def test_unknown_malformed_or_oversized_requests_are_refused(self):
        self.assertEqual((await self.call({"cmd": "daemon-reload"}))["error"], "unknown_command")
        self.assertEqual((await self.call(None, raw=b"not json\n"))["error"], "bad_request")
        self.assertEqual((await self.call(None, raw=b"[1,2]\n"))["error"], "bad_request")
        self.assertEqual((await self.call({"cmd": "restart-app", "name": "nginx; rm"}))["error"], "bad_request")
        reply = await self.call(None, raw=b"{" + b" " * 10000 + b"\n")
        self.assertEqual(reply["error"], "bad_request")
        self.assertEqual(self.game.calls, [])

    async def test_callers_other_than_the_owner_app_are_refused(self):
        await self.server.close()
        self.server = ControlServer(self.path, game=self.game, rotate=None, restart_app=None,
                                    owner_uids={os.getuid() + 12345}, root_uids={os.getuid() + 12345})
        await self.server.start()
        self.assertEqual((await self.call({"cmd": "start"}))["error"], "forbidden")
        self.assertEqual(self.game.calls, [])

    async def test_restart_app_is_root_only(self):
        await self.server.close()
        self.server = ControlServer(self.path, game=self.game, rotate=None, restart_app=None,
                                    owner_uids={os.getuid()}, root_uids={os.getuid() + 12345})
        await self.server.start()
        self.assertEqual((await self.call({"cmd": "restart-app", "name": "auth"}))["error"], "forbidden")
        self.assertEqual((await self.call({"cmd": "status"}))["ok"], True)

    async def test_client_helper_round_trip_and_errors(self):
        reply = await asyncio.to_thread(client_request, {"cmd": "status"}, path=self.path, timeout=5)
        self.assertEqual(reply["status"]["active_state"], "inactive")
        with self.assertRaises(ControlError):
            await asyncio.to_thread(client_request, {"cmd": "status"}, path=self.path + ".missing", timeout=1)


SELECTION, ATTEMPT = "0123456789abcdef", "fedcba9876543210"


class LobbySocketTests(ControlTests):
    """The player app's own socket: its peer may only ask for Lobby map preparation."""

    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = str(Path(self.temp.name) / "lobby.sock")
        self.game = FakeGame()
        self.server = ControlServer(self.path, game=self.game, rotate=None, restart_app=None,
                                    owner_uids=set(), root_uids={os.getuid() + 12345}, lobby_uids={os.getuid()})
        await self.server.start()

    def prepare(self, **overrides):
        return {"cmd": "prepare", "map": "4all", "selection": SELECTION, "attempt": ATTEMPT, "owner": 3, **overrides}

    async def test_fixed_commands(self):
        reply = await self.call(self.prepare())
        self.assertEqual(reply, {"ok": True, "outcome": "preparing"})
        self.assertEqual(self.game.calls, [("prepare", "4all", SELECTION, ATTEMPT, 3)])   # under the Owner fence it carries

    async def test_a_mixed_case_map_name_may_be_prepared(self):
        reply = await self.call(self.prepare(map="TR2_Manor"))
        self.assertEqual(reply, {"ok": True, "outcome": "preparing"})
        self.assertEqual(self.game.calls, [("prepare", "TR2_Manor", SELECTION, ATTEMPT, 3)])

    async def test_the_player_app_may_use_only_prepare(self):
        for cmd in ("ping", "status", "start", "stop", "restart", "logs", "rotate-password", "set-player-limit", "restart-app"):
            self.assertEqual((await self.call({"cmd": cmd, "name": "auth", "limit": 4}))["error"], "forbidden", cmd)
        self.assertEqual(self.game.calls, [])

    async def test_prepare_arguments_are_validated_before_any_process_work(self):
        for bad in ({"map": "../x"}, {"map": "+exec evil"}, {"map": 4}, {"map": "a" * 33},
                    {"map": "4all\n"}, {"selection": "short"}, {"selection": SELECTION + "\n"}, {"selection": None}, {"attempt": "G" * 16}, {"attempt": SELECTION.upper()},
                    {"owner": None}, {"owner": "3"}, {"owner": True}, {"owner": -1}, {"owner": 2 ** 63}, {"owner": 3.0}):
            reply = await self.call(self.prepare(**bad))
            self.assertEqual(reply["error"], "bad_request", bad)
        self.assertEqual(self.game.calls, [])

    async def test_owner_peers_may_not_prepare(self):
        await self.server.close()
        self.server = ControlServer(self.path, game=self.game, rotate=None, restart_app=None,
                                    owner_uids={os.getuid()}, root_uids={os.getuid() + 12345})
        await self.server.start()
        self.assertEqual((await self.call(self.prepare()))["error"], "forbidden")
        self.assertEqual(self.game.calls, [])

    async def test_callers_other_than_the_owner_app_are_refused(self):
        await self.server.close()
        self.server = ControlServer(self.path, game=self.game, rotate=None, restart_app=None,
                                    owner_uids=set(), root_uids=set(), lobby_uids={os.getuid() + 12345})
        await self.server.start()
        self.assertEqual((await self.call(self.prepare()))["error"], "forbidden")
        self.assertEqual(self.game.calls, [])

    test_restart_app_is_root_only = None
    test_client_helper_round_trip_and_errors = None
    test_unknown_malformed_or_oversized_requests_are_refused = None
    test_set_player_limit_validates_limit = None


if __name__ == "__main__":
    unittest.main()
