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


if __name__ == "__main__":
    unittest.main()
