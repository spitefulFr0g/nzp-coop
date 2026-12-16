"""The entrypoint module: importable, and children never inherit secrets."""
from __future__ import annotations

import asyncio
import socket
import tempfile
import unittest
from pathlib import Path

from nzp_supervisor import main
from nzp_supervisor.config import load_config


class AppEnvironmentTests(unittest.TestCase):
    def test_apps_get_options_but_never_the_passwords(self):
        supervisor = main.Supervisor.__new__(main.Supervisor)
        supervisor.config = load_config({"NZP_OWNER_PASSWORD": "owner-secret-123", "NZP_PLAYER_PASSWORD": "player-secret-1",
                                         "NZP_PUBLIC_ORIGIN": "http://10.0.0.5:8080 https://play.example.com"})
        supervisor.release = {"release_id": "rid", "game_pk3": "/opt/nzp/releases/rid/client/nzp/game.pk3"}
        env = supervisor.app_env({})
        self.assertEqual(env["NZP_PUBLIC_ORIGINS"], "http://10.0.0.5:8080 https://play.example.com")
        self.assertEqual(env["NZP_RELEASE_ID"], "rid")
        for value in env.values():
            self.assertNotIn("owner-secret-123", value)
            self.assertNotIn("player-secret-1", value)
        self.assertFalse(any("PASSWORD" in key and key != "NZP_PLAYER_PASSWORD_FILE" for key in env))


class ReleaseMapTests(unittest.TestCase):
    def supervisor(self, release):
        supervisor = main.Supervisor.__new__(main.Supervisor)
        supervisor.config = load_config({"NZP_DEFAULT_MAP": "town"})
        supervisor.release = release
        return supervisor

    def test_the_apps_and_the_game_read_the_stock_pk3_then_the_release_map_pk3s(self):
        root = "/opt/nzp/releases/rid/client/nzp/"
        supervisor = self.supervisor({"release_id": "rid", "game_pk3": root + "game.pk3",
                                      "map_pk3s": [root + "map-town.pk3", root + "map-tr2_manor.pk3"]})
        self.assertEqual(supervisor.app_env({})["NZP_MAPS_PK3"],
                         f"{root}game.pk3:{root}map-town.pk3:{root}map-tr2_manor.pk3")
        paths = supervisor.game_paths()
        self.assertEqual(paths.pk3, Path(root + "game.pk3"))
        self.assertEqual(paths.map_pk3s, (Path(root + "map-town.pk3"), Path(root + "map-tr2_manor.pk3")))
        self.assertEqual(paths.default_map, "town")

    def test_a_release_without_map_pk3s_offers_the_stock_pk3_alone(self):
        supervisor = self.supervisor({"release_id": "rid", "game_pk3": "/opt/game.pk3"})
        self.assertEqual(supervisor.app_env({})["NZP_MAPS_PK3"], "/opt/game.pk3")
        self.assertEqual(supervisor.game_paths().map_pk3s, ())


class SocketHandoverTests(unittest.TestCase):
    def test_an_app_socket_is_given_to_the_gateway_group_once_it_appears(self):
        # A setgid directory is not enough: without CAP_FSETID (cap_drop: ALL)
        # the kernel silently drops the setgid bit, and Nginx gets EACCES.
        calls = []
        with tempfile.TemporaryDirectory() as temp, socket.socket(socket.AF_UNIX) as server:
            path = str(Path(temp) / "http.sock")
            server.bind(path)
            self.assertFalse(main.listening(path))  # bound only: gunicorn may still chown it
            server.listen()
            self.assertTrue(main.listening(path))
            ok = asyncio.run(main.wait_for_socket(path, 1, gid=10004, chown=lambda p, u, g: calls.append((p, u, g))))
            self.assertTrue(ok)
            self.assertEqual(calls, [(path, -1, 10004)])

    def test_a_socket_that_never_listens_times_out_untouched(self):
        calls = []
        with tempfile.TemporaryDirectory() as temp, socket.socket(socket.AF_UNIX) as server:
            path = str(Path(temp) / "http.sock")
            server.bind(path)
            ok = asyncio.run(main.wait_for_socket(path, 0.3, gid=1, chown=lambda *a: calls.append(a)))
            self.assertFalse(ok)
            self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()


class FakeGame:
    def __init__(self, state="active", start_reply=None):
        self.state, self.calls, self.process = state, [], None
        self.start_reply = start_reply or {"ok": True}

    def status(self):
        return {"active_state": self.state}

    async def stop(self):
        self.calls.append("stop")
        self.state = "inactive"

    async def start(self, wait=False):
        self.calls.append("start")
        return self.start_reply


class RotationTests(unittest.TestCase):
    """Rotation replaces the password, then restarts a running game to drop its connections."""

    def rotate(self, game, change=lambda: None):
        return asyncio.run(main.rotate_and_disconnect(change, game))

    def test_a_running_game_is_restarted(self):
        game = FakeGame()
        self.assertEqual(self.rotate(game), {"ok": True, "outcome": "done"})
        self.assertEqual(game.calls, ["stop", "start"])

    def test_a_stopped_game_stays_stopped(self):
        game = FakeGame(state="inactive")
        self.assertEqual(self.rotate(game), {"ok": True, "outcome": "done"})
        self.assertEqual(game.calls, [])

    def test_a_refused_restart_is_reported_not_hidden(self):
        game = FakeGame(start_reply={"ok": False, "error": "start-limit-hit"})
        self.assertEqual(self.rotate(game), {"ok": True, "outcome": "done", "restart_error": "start-limit-hit"})

    def test_a_failed_change_still_disconnects_and_reports_unchanged(self):
        def broken():
            raise OSError("simulated")
        game = FakeGame(start_reply={"ok": False, "error": "start-limit-hit"})
        self.assertEqual(self.rotate(game, broken), {"ok": False, "outcome": "unchanged", "restart_error": "start-limit-hit"})
        self.assertEqual(game.calls, ["stop", "start"])


class VerificationFixtureSwitchTests(unittest.TestCase):
    """The player app's verification fixtures (web/fixtures.py) are unreachable by default.

    That the image and Compose files never set the switch is checked in
    verification/tests/test_candidate.py (they are not in the image's test stage)."""

    def env_for(self, environ: dict[str, str]) -> dict[str, str]:
        supervisor = main.Supervisor.__new__(main.Supervisor)
        supervisor.config = load_config(environ)
        supervisor.release = {"release_id": "rid", "game_pk3": "/opt/nzp/releases/rid/client/nzp/game.pk3"}
        return supervisor.app_env({})

    def test_a_default_configuration_gives_the_apps_no_fixture_file(self):
        self.assertNotIn("NZP_VERIFICATION_FIXTURES", self.env_for({}))

    def test_an_isolated_verification_instance_passes_its_fixture_file_to_the_apps(self):
        env = self.env_for({"NZP_VERIFICATION_FIXTURES": "/run/nzp-verification/fixtures.json"})
        self.assertEqual(env["NZP_VERIFICATION_FIXTURES"], "/run/nzp-verification/fixtures.json")

    def test_a_relative_fixture_path_stops_the_container(self):
        from nzp_supervisor.config import ConfigError
        with self.assertRaises(ConfigError):
            load_config({"NZP_VERIFICATION_FIXTURES": "fixtures.json"})
