"""The game controller replaces nzp.service, nzp-start, the readiness timer and the log reader."""
from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import time
import unittest
import zipfile
from pathlib import Path

from nzp_supervisor.game import GameController, GamePaths, Timing
from nzp_supervisor.readiness import ProbeLimiter

FAKE = str(Path(__file__).with_name("fake_game.py"))


def make_pk3(path: Path) -> None:
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("maps/ndu.bsp", b"bsp")
        archive.writestr("maps/ndu.txt", "Nacht der Untoten\n")
        archive.writestr("maps/4all.bsp", b"bsp")
        archive.writestr("maps/4all.txt", "F4ll\n")


class ControllerTestCase(unittest.IsolatedAsyncioTestCase):
    mode = "serve"
    timing = Timing(ready_timeout=3.0, starting_interval=0.05, ready_interval=0.1, restart_delay=0.05,
                    stop_timeout=1.0, start_burst=6, start_window=300.0)

    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        base = Path(self.temp.name)
        make_pk3(base / "game.pk3")
        self.paths = GamePaths(state_dir=base / "run", pk3=base / "game.pk3", choice=base / "map")
        self.probes: list[str] = []
        self.ready = True
        self.players = ["Alice"]
        self.controller = self.make()

    def make(self, **overrides):
        options = dict(
            argv_for=lambda name: [sys.executable, FAKE, self.mode, "-dedicated", "+map", name],
            env={"LD_PRELOAD": "/opt/nzp/lib/nzp-reuseaddr.so", "PATH": "/usr/bin:/bin"},
            paths=self.paths, probe=self.probe, limiter=ProbeLimiter(max_probes=1000, window=30.0),
            timing=self.timing,
        )
        options.update(overrides)
        return GameController(**options)

    def probe(self, expected):
        self.probes.append(expected)
        if not self.ready:
            raise ConnectionError("not listening yet")
        return list(self.players)

    async def asyncTearDown(self):
        await self.controller.shutdown()
        self.temp.cleanup()

    def state_file(self):
        return json.loads((self.paths.state_dir / "state.json").read_text())

    def readiness(self):
        return json.loads((self.paths.state_dir / "readiness.json").read_text())

    async def until(self, predicate, timeout=5.0):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if predicate():
                return
            await asyncio.sleep(0.02)
        self.fail(f"timed out; status {self.controller.status()}")


class BootAndStartTests(ControllerTestCase):
    async def test_boot_leaves_the_game_stopped_and_says_so(self):
        await self.controller.publish_initial()
        status = self.controller.status()
        self.assertEqual((status["active_state"], status["result"]), ("inactive", "success"))
        self.assertEqual(self.state_file()["ActiveState"], "inactive")
        self.assertEqual(self.readiness()["state"], "stopped")
        self.assertEqual(self.probes, [])

    async def test_start_runs_the_chosen_map_with_the_shim_and_reports_ready(self):
        self.paths.choice.write_text("4all\n")
        result = await self.controller.start(wait=True, timeout=5)
        self.assertTrue(result["ok"], result)
        status = self.controller.status()
        self.assertEqual(status["active_state"], "active")
        run_id = status["run_id"]
        self.assertRegex(run_id, r"^[0-9a-f]{32}$")
        self.assertEqual(json.loads((self.paths.state_dir / "map.json").read_text()), {"map": "4all", "title": "F4ll"})
        await self.until(lambda: "fake game argv" in self.controller.logs())
        logs = self.controller.logs()
        self.assertIn("'+map', '4all'", logs)
        self.assertIn("preload=/opt/nzp/lib/nzp-reuseaddr.so", logs)
        evidence = self.readiness()
        self.assertEqual((evidence["state"], evidence["invocation_id"], evidence["map"]), ("ready", run_id, "4all"))
        self.assertTrue(evidence["map_loaded"] and evidence["fteqw_upgrade"])
        self.assertEqual(evidence["players"], ["Alice"])
        self.assertEqual(self.state_file()["InvocationID"], run_id)
        self.assertIn("4all", self.probes)

    async def test_invalid_or_unknown_choice_starts_ndu(self):
        for value in ("+exec evil", "missing_map", "../x"):
            self.paths.choice.write_text(value)
            await self.controller.start(wait=True, timeout=5)
            self.assertEqual(json.loads((self.paths.state_dir / "map.json").read_text())["map"], "ndu", value)
            await self.controller.stop()

    async def test_each_start_gets_a_new_run_id(self):
        await self.controller.start(wait=True, timeout=5)
        first = self.controller.status()["run_id"]
        await self.controller.restart(wait=True, timeout=5)
        second = self.controller.status()["run_id"]
        self.assertNotEqual(first, second)
        self.assertEqual(self.readiness()["invocation_id"], second)

    async def test_start_while_running_is_a_no_op(self):
        await self.controller.start(wait=True, timeout=5)
        run_id = self.controller.status()["run_id"]
        result = await self.controller.start(wait=True, timeout=5)
        self.assertTrue(result["ok"])
        self.assertEqual(self.controller.status()["run_id"], run_id)


class StopTests(ControllerTestCase):
    async def test_stop_ends_the_process_and_reports_stopped(self):
        await self.controller.start(wait=True, timeout=5)
        process = self.controller.process
        await self.controller.stop()
        self.assertIsNotNone(process.returncode)
        status = self.controller.status()
        self.assertEqual((status["active_state"], status["result"]), ("inactive", "success"))
        self.assertEqual(self.readiness()["state"], "stopped")
        self.assertEqual(self.state_file()["ActiveState"], "inactive")

    async def test_a_game_ignoring_sigterm_is_killed(self):
        self.mode = "stubborn"
        await self.controller.start(wait=True, timeout=5)
        process = self.controller.process
        began = time.monotonic()
        await self.controller.stop()
        self.assertIsNotNone(process.returncode)
        self.assertLess(time.monotonic() - began, 3.0)
        self.assertEqual(self.controller.status()["active_state"], "inactive")


class FailureTests(ControllerTestCase):
    async def test_a_crash_restarts_with_a_new_run_until_the_start_limit(self):
        self.mode = "crash"
        self.controller = self.make(timing=Timing(ready_timeout=3.0, starting_interval=0.05, ready_interval=0.1,
                                                  restart_delay=0.05, stop_timeout=1.0, start_burst=3, start_window=300.0))
        self.ready = False
        await self.controller.start(wait=False)
        await self.until(lambda: self.controller.status()["active_state"] == "failed", timeout=8)
        status = self.controller.status()
        self.assertEqual(status["result"], "start-limit-hit")
        self.assertEqual(status["starts_in_window"], 3)
        self.assertEqual(self.state_file()["ActiveState"], "failed")
        self.assertEqual(self.readiness()["state"], "failed")
        # A manual Start is refused too until the window has passed (as systemd did).
        result = await self.controller.start(wait=True, timeout=2)
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "start-limit-hit")

    async def test_a_clean_exit_is_not_restarted(self):
        self.mode = "clean"
        self.ready = False
        await self.controller.start(wait=False)
        await self.until(lambda: self.controller.status()["active_state"] == "inactive")
        await asyncio.sleep(0.3)
        self.assertEqual(self.controller.status()["starts_in_window"], 1)
        self.assertEqual(self.controller.status()["result"], "success")

    async def test_a_game_that_never_becomes_ready_fails_and_is_stopped(self):
        self.ready = False
        self.controller = self.make(timing=Timing(ready_timeout=0.5, starting_interval=0.05, ready_interval=0.1,
                                                  restart_delay=0.05, stop_timeout=1.0, start_burst=1, start_window=300.0))
        result = await self.controller.start(wait=True, timeout=5)
        self.assertFalse(result["ok"])
        await self.until(lambda: self.controller.status()["active_state"] == "failed")
        self.assertIsNone(self.controller.process)

    async def test_a_lost_listener_turns_ready_back_into_starting(self):
        await self.controller.start(wait=True, timeout=5)
        self.ready = False
        await self.until(lambda: self.readiness()["state"] == "starting")
        self.assertEqual(self.controller.status()["active_state"], "active")


class LogAndBudgetTests(ControllerTestCase):
    async def test_logs_keep_only_the_last_80_lines_and_30_kib(self):
        self.mode = "spam"
        await self.controller.start(wait=True, timeout=5)
        await self.until(lambda: "line 0499" in self.controller.logs())
        logs = self.controller.logs()
        self.assertLessEqual(len(logs.encode()), 30 * 1024)
        self.assertLessEqual(len(logs.splitlines()), 80)
        self.assertNotIn("line 0001 ", logs)

    async def test_probes_never_exceed_the_limiter(self):
        now = [0.0]
        limiter = ProbeLimiter(max_probes=3, window=30.0, clock=lambda: now[0])
        self.ready = False
        self.controller = self.make(limiter=limiter)
        await self.controller.start(wait=False)
        await asyncio.sleep(0.6)    # a dozen probe intervals
        self.assertEqual(len(self.probes), 3)
        await self.controller.stop()

    async def test_status_payload_is_the_documented_shape(self):
        status = self.controller.status()
        self.assertEqual(set(status), {"active_state", "sub_state", "run_id", "result", "exit_status", "map", "starts_in_window"})


SEL_A, SEL_B, TRY_1, TRY_2 = "a" * 16, "b" * 16, "1" * 16, "2" * 16


class LobbyPreparationTests(ControllerTestCase):
    """prepare: the Lobby's request to run a catalogue map for the next Match."""

    async def prepared(self, name, selection, attempt):
        await self.until(lambda: self.readiness().get("selection") == selection and self.readiness()["state"] == "ready")
        evidence = self.readiness()
        self.assertEqual((evidence["map"], evidence["attempt"]), (name, attempt))
        self.assertEqual(evidence["invocation_id"], self.controller.status()["run_id"])
        self.assertEqual(self.state_file()["InvocationID"], evidence["invocation_id"])
        return evidence

    async def test_a_different_map_restarts_the_game_on_it_and_publishes_the_selection(self):
        await self.controller.start(wait=True, timeout=5)
        before = self.controller.status()["run_id"]
        reply = await self.controller.prepare("4all", SEL_A, TRY_1)
        self.assertEqual((reply["ok"], reply["outcome"]), (True, "preparing"))
        evidence = await self.prepared("4all", SEL_A, TRY_1)
        self.assertNotEqual(evidence["invocation_id"], before)
        self.assertEqual(evidence["map_title"], "F4ll")
        self.assertEqual(json.loads((self.paths.state_dir / "map.json").read_text())["map"], "4all")
        self.assertIn("4all", self.probes)
        self.assertEqual(self.controller.status()["starts_in_window"], 2)

    async def test_the_map_already_running_is_reused_without_a_restart(self):
        self.paths.choice.write_text("4all\n")
        await self.controller.start(wait=True, timeout=5)
        await self.until(lambda: self.readiness()["state"] == "ready")
        run_id = self.controller.status()["run_id"]
        reply = await self.controller.prepare("4all", SEL_A, TRY_1)
        self.assertEqual((reply["ok"], reply["outcome"]), (True, "reused"))
        evidence = self.readiness()          # published at once, from this run's own probe
        self.assertEqual((evidence["state"], evidence["selection"], evidence["attempt"]), ("ready", SEL_A, TRY_1))
        self.assertEqual(evidence["invocation_id"], run_id)
        self.assertEqual(self.controller.status()["run_id"], run_id)
        self.assertEqual(self.controller.status()["starts_in_window"], 1)

    async def test_only_maps_in_the_release_catalogue_are_prepared(self):
        await self.controller.start(wait=True, timeout=5)
        run_id = self.controller.status()["run_id"]
        for name in ("missing_map", "../ndu", "+exec evil"):
            reply = await self.controller.prepare(name, SEL_A, TRY_1)
            self.assertEqual((reply["ok"], reply["error"]), (False, "unknown_map"), name)
        await asyncio.sleep(0.2)
        self.assertEqual(self.controller.status()["run_id"], run_id)
        self.assertNotIn("selection", self.readiness())

    async def test_a_stopped_game_is_not_started_by_the_lobby(self):
        reply = await self.controller.prepare("4all", SEL_A, TRY_1)
        self.assertEqual((reply["ok"], reply["error"]), (False, "not_running"))
        await asyncio.sleep(0.2)
        self.assertEqual(self.controller.status()["active_state"], "inactive")
        self.assertEqual(self.controller.status()["starts_in_window"], 0)

    async def test_the_start_budget_refuses_preparation_and_keeps_the_running_game(self):
        self.controller = self.make(timing=Timing(ready_timeout=3.0, starting_interval=0.05, ready_interval=0.1,
                                                  restart_delay=0.05, stop_timeout=1.0, start_burst=2, start_window=300.0))
        await self.controller.start(wait=True, timeout=5)
        await self.controller.prepare("4all", SEL_A, TRY_1)
        await self.prepared("4all", SEL_A, TRY_1)
        run_id = self.controller.status()["run_id"]
        reply = await self.controller.prepare("ndu", SEL_B, TRY_2)
        self.assertEqual((reply["ok"], reply["error"]), (False, "start-limit-hit"))
        await asyncio.sleep(0.2)
        status = self.controller.status()
        self.assertEqual((status["run_id"], status["active_state"], status["starts_in_window"]), (run_id, "active", 2))
        self.assertEqual(self.readiness()["selection"], SEL_A)

    async def test_an_owner_restart_returns_to_the_owner_choice(self):
        await self.controller.start(wait=True, timeout=5)
        await self.controller.prepare("4all", SEL_A, TRY_1)
        await self.prepared("4all", SEL_A, TRY_1)
        await self.controller.restart(wait=True, timeout=5)
        await self.until(lambda: self.readiness()["state"] == "ready")
        evidence = self.readiness()
        self.assertEqual(evidence["map"], "ndu")
        self.assertNotIn("selection", evidence)


if __name__ == "__main__":
    unittest.main()
