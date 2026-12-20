"""The game controller replaces nzp.service, nzp-start, the readiness timer and the log reader."""
from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import threading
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
        archive.writestr("maps/xmas.bsp", b"bsp")
        archive.writestr("maps/xmas.txt", "Christmas\n")


def make_map_pk3(path: Path) -> None:
    """A community map pk3: a mixed-case map and a name that clashes with stock ndu by case."""
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("maps/TR2_Manor.bsp", b"bsp")
        archive.writestr("maps/TR2_Manor.txt", "Croft Manor\n")
        archive.writestr("maps/NDU.bsp", b"bsp")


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
        await self.controller.publish_initial()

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

    async def prepare(self, name, selection, attempt):
        """The Lobby's request, under the Owner fence it last saw published."""
        return await self.controller.prepare(name, selection, attempt, self.readiness()["owner"]["epoch"])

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
        self.assertEqual(
            set(status),
            {
                "active_state", "sub_state", "run_id", "result", "exit_status", "map", "starts_in_window",
                "max_players", "next_max_players", "saved_player_limit", "max_players_ceiling",
            },
        )


SEL_A, SEL_B, SEL_C, TRY_1, TRY_2 = "a" * 16, "b" * 16, "c" * 16, "1" * 16, "2" * 16


class LobbyPreparationTests(ControllerTestCase):
    """prepare: the Lobby's request to run a catalogue map for the next Match."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.players = []          # between Matches: nobody is on the server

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
        reply = await self.prepare("4all", SEL_A, TRY_1)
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
        probes = len(self.probes)
        reply = await self.prepare("4all", SEL_A, TRY_1)
        self.assertEqual((reply["ok"], reply["outcome"]), (True, "reused"))
        self.assertNotIn("selection", self.readiness())   # earlier evidence is not rebound
        # A probe of this run started after the request publishes it for the selection.
        await self.until(lambda: self.readiness().get("selection") == SEL_A)
        self.assertGreater(len(self.probes), probes)
        evidence = self.readiness()
        self.assertEqual((evidence["state"], evidence["selection"], evidence["attempt"]), ("ready", SEL_A, TRY_1))
        self.assertEqual(evidence["invocation_id"], run_id)
        self.assertEqual(self.controller.status()["run_id"], run_id)
        self.assertEqual(self.controller.status()["starts_in_window"], 1)

    async def test_only_maps_in_the_release_catalogue_are_prepared(self):
        await self.controller.start(wait=True, timeout=5)
        run_id = self.controller.status()["run_id"]
        for name in ("missing_map", "../ndu", "+exec evil"):
            reply = await self.prepare(name, SEL_A, TRY_1)
            self.assertEqual((reply["ok"], reply["error"]), (False, "unknown_map"), name)
        await asyncio.sleep(0.2)
        self.assertEqual(self.controller.status()["run_id"], run_id)
        self.assertNotIn("selection", self.readiness())

    async def test_community_maps_from_map_pk3s_start_and_prepare_by_their_exact_name(self):
        await self.controller.shutdown()
        base = Path(self.temp.name)
        make_map_pk3(base / "map-extra.pk3")
        (base / "map-broken.pk3").write_bytes(b"not a zip")
        self.paths = GamePaths(state_dir=base / "run", pk3=base / "game.pk3", choice=base / "map",
                               map_pk3s=(base / "map-broken.pk3", base / "map-extra.pk3"))
        self.controller = self.make()
        await self.controller.publish_initial()
        self.paths.choice.write_text("TR2_Manor\n")
        result = await self.controller.start(wait=True, timeout=5)
        self.assertTrue(result["ok"], result)
        self.assertEqual(json.loads((self.paths.state_dir / "map.json").read_text()), {"map": "TR2_Manor", "title": "Croft Manor"})
        await self.until(lambda: "fake game argv" in self.controller.logs())
        self.assertIn("'+map', 'TR2_Manor'", self.controller.logs())
        await self.until(lambda: self.readiness()["state"] == "ready")
        self.assertIn("TR2_Manor", self.probes)
        for name in ("NDU", "tr2_manor"):     # shadowed by the stock ndu, or not the exact name
            reply = await self.prepare(name, SEL_A, TRY_1)
            self.assertEqual((reply["ok"], reply["error"]), (False, "unknown_map"), name)
        reply = await self.prepare("ndu", SEL_A, TRY_1)
        self.assertEqual((reply["ok"], reply["outcome"]), (True, "preparing"))
        evidence = await self.prepared("ndu", SEL_A, TRY_1)
        self.assertEqual(evidence["map_title"], "Nacht der Untoten")
        reply = await self.prepare("TR2_Manor", SEL_B, TRY_1)
        self.assertEqual((reply["ok"], reply["outcome"]), (True, "preparing"))
        evidence = await self.prepared("TR2_Manor", SEL_B, TRY_1)
        self.assertEqual(evidence["map_title"], "Croft Manor")

    async def test_a_stopped_game_is_not_started_by_the_lobby(self):
        reply = await self.prepare("4all", SEL_A, TRY_1)
        self.assertEqual((reply["ok"], reply["error"]), (False, "not_running"))
        await asyncio.sleep(0.2)
        self.assertEqual(self.controller.status()["active_state"], "inactive")
        self.assertEqual(self.controller.status()["starts_in_window"], 0)

    async def test_the_start_budget_refuses_preparation_and_keeps_the_running_game(self):
        self.controller = self.make(timing=Timing(ready_timeout=3.0, starting_interval=0.05, ready_interval=0.1,
                                                  restart_delay=0.05, stop_timeout=1.0, start_burst=2, start_window=300.0))
        await self.controller.start(wait=True, timeout=5)
        await self.prepare("4all", SEL_A, TRY_1)
        await self.prepared("4all", SEL_A, TRY_1)
        run_id = self.controller.status()["run_id"]
        reply = await self.prepare("ndu", SEL_B, TRY_2)
        self.assertEqual((reply["ok"], reply["error"]), (False, "start-limit-hit"))
        await asyncio.sleep(0.2)
        status = self.controller.status()
        self.assertEqual((status["run_id"], status["active_state"], status["starts_in_window"]), (run_id, "active", 2))
        self.assertEqual(self.readiness()["selection"], SEL_A)

    async def test_an_owner_restart_returns_to_the_owner_choice(self):
        await self.controller.start(wait=True, timeout=5)
        await self.prepare("4all", SEL_A, TRY_1)
        await self.prepared("4all", SEL_A, TRY_1)
        await self.controller.restart(wait=True, timeout=5)
        await self.until(lambda: self.readiness()["state"] == "ready")
        evidence = self.readiness()
        self.assertEqual(evidence["map"], "ndu")
        self.assertNotIn("selection", evidence)


class PreparationGuardTests(ControllerTestCase):
    """prepare is safe to repeat and to supersede, and never disrupts an occupied server.

    Probes go through the production budget (10 per 30 s) on a limiter clock the
    test advances, and every probe the game receives is checked against it."""
    timing = Timing(ready_timeout=3.0, starting_interval=0.05, ready_interval=60.0, restart_delay=0.05,
                    stop_timeout=1.0, start_burst=6, start_window=300.0)

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.now = 0.0
        self.probe_times: list[float] = []
        self.unready: set[str] = set()
        self.modes: dict[str, str] = {}                  # fake game mode per map
        self.hold: dict[str, threading.Event] = {}       # probes of these maps wait, then succeed
        self.held = threading.Event()
        self.controller = self.make(limiter=ProbeLimiter(max_probes=10, window=30.0, clock=lambda: self.now))

    def make(self, **overrides):
        overrides.setdefault("argv_for", lambda name: [sys.executable, FAKE, self.modes.get(name, self.mode),
                                                       "-dedicated", "+map", name])
        overrides.setdefault("limiter", ProbeLimiter(max_probes=10, window=30.0, clock=lambda: self.now))
        return super().make(**overrides)

    def probe(self, expected):
        self.probe_times.append(self.now)
        gate = self.hold.pop(expected, None)
        if gate is not None:
            self.held.set()
            gate.wait(5)
            self.probes.append(expected)
            return list(self.players)
        if expected in self.unready:
            self.probes.append(expected)
            raise ConnectionError("not ready on that map")
        return super().probe(expected)

    def assertProbesWithinLimiter(self):
        for start in self.probe_times:
            window = [t for t in self.probe_times if start <= t < start + 30.0]
            self.assertLessEqual(len(window), 10, self.probe_times)

    async def asyncTearDown(self):
        for gate in self.hold.values():
            gate.set()
        self.assertProbesWithinLimiter()
        await super().asyncTearDown()

    def advance(self, seconds=30.0):
        """Let the limiter's window pass."""
        self.now += seconds

    async def started(self, players):
        self.players = list(players)
        await self.controller.start(wait=True, timeout=5)
        return self.controller.status()["run_id"]

    def preparation(self):
        return self.readiness().get("preparation")

    async def test_an_occupied_server_keeps_running_until_fresh_evidence_shows_it_empty(self):
        old = await self.started(["Alice"])
        reply = await self.prepare("4all", SEL_A, TRY_1)
        self.assertEqual((reply["ok"], reply["outcome"]), (True, "preparing"))
        await self.until(lambda: len(self.probe_times) >= 10)     # the limiter's budget is spent probing
        await asyncio.sleep(0.2)
        status = self.controller.status()
        self.assertEqual((status["run_id"], status["active_state"], status["map"]), (old, "active", "ndu"))
        self.assertEqual(status["starts_in_window"], 1)
        self.assertEqual(self.preparation(), {"map": "4all", "selection": SEL_A, "attempt": TRY_1, "state": "waiting"})
        self.assertEqual(len(self.probe_times), 10)                # 1 start + 9 while waiting; then the limiter holds
        self.players = []
        await asyncio.sleep(0.2)
        self.assertEqual(self.controller.status()["run_id"], old)  # no probe allowed yet, so no evidence yet
        self.advance()
        await self.until(lambda: self.readiness().get("selection") == SEL_A and self.readiness()["state"] == "ready")
        evidence = self.readiness()
        self.assertEqual((evidence["map"], evidence["attempt"]), ("4all", TRY_1))
        self.assertNotEqual(evidence["invocation_id"], old)
        self.assertEqual(evidence["preparation"]["state"], "ready")
        self.assertEqual(self.controller.status()["starts_in_window"], 2)

    async def test_players_still_leaving_a_finished_match_hold_the_restart_until_none_is_left(self):
        # The Lobby asks only once its Match is over (Game Over shown, pages back, or the last
        # player gone); its own count of who is still in the game is not proof. Only this
        # supervisor's probes are: the old run keeps running while any probe lists a player.
        old = await self.started(["Alice", "Bob"])
        await self.prepare("4all", SEL_A, TRY_1)
        for still_there in (["Alice", "Bob"], ["Bob"], ["Zed"]):
            self.players = still_there
            seen = len(self.probe_times)
            self.advance()
            await self.until(lambda: len(self.probe_times) >= seen + 3)
            status = self.controller.status()
            self.assertEqual((status["run_id"], status["map"], status["starts_in_window"]), (old, "ndu", 1), still_there)
            self.assertEqual(self.preparation()["state"], "waiting")
            self.assertEqual(self.readiness()["players"], still_there)
        self.players = []
        self.advance()
        await self.until(lambda: self.readiness().get("selection") == SEL_A and self.readiness()["state"] == "ready")
        self.assertNotEqual(self.readiness()["invocation_id"], old)
        self.assertEqual(self.controller.status()["starts_in_window"], 2)

    async def test_empty_evidence_from_before_the_request_does_not_count(self):
        old = await self.started([])                    # empty when last probed ...
        self.players = ["Alice"]                        # ... but someone has joined since
        await self.prepare("4all", SEL_A, TRY_1)
        await self.until(lambda: len(self.probe_times) >= 3)
        await asyncio.sleep(0.1)
        self.assertEqual(self.controller.status()["run_id"], old)
        self.assertEqual(self.preparation()["state"], "waiting")


    async def test_repeated_requests_for_the_same_selection_and_attempt_start_one_preparation(self):
        old = await self.started([])
        replies = await asyncio.gather(*(self.prepare("4all", SEL_A, TRY_1) for _ in range(4)))
        self.assertEqual({(r["ok"], r["outcome"]) for r in replies}, {(True, "preparing")})
        await self.until(lambda: self.readiness().get("selection") == SEL_A and self.readiness()["state"] == "ready")
        run_id = self.controller.status()["run_id"]
        self.assertNotEqual(run_id, old)
        again = await self.prepare("4all", SEL_A, TRY_1)      # a later check-in repeats it
        self.assertEqual((again["ok"], again["outcome"]), (True, "preparing"))
        await asyncio.sleep(0.3)
        status = self.controller.status()
        self.assertEqual((status["run_id"], status["starts_in_window"]), (run_id, 2))
        self.assertEqual(self.probes.count("4all"), 1)

    async def test_a_repeat_while_waiting_for_an_empty_server_does_not_start_another_wait(self):
        old = await self.started(["Alice"])
        await self.prepare("4all", SEL_A, TRY_1)
        await self.until(lambda: len(self.probe_times) >= 10)
        reply = await self.prepare("4all", SEL_A, TRY_1)
        self.assertEqual((reply["ok"], reply["outcome"]), (True, "preparing"))
        self.players = []
        self.advance()
        await self.until(lambda: self.readiness().get("selection") == SEL_A and self.readiness()["state"] == "ready")
        await asyncio.sleep(0.3)
        self.assertEqual(self.controller.status()["starts_in_window"], 2)
        self.assertNotEqual(self.controller.status()["run_id"], old)


    async def test_the_latest_selection_wins_through_a_to_b_to_a(self):
        old = await self.started(["Alice"])
        await self.prepare("4all", SEL_A, TRY_1)     # A
        await self.prepare("xmas", SEL_B, TRY_1)     # B
        reply = await self.prepare("4all", SEL_C, TRY_1)   # A again: a new selection
        self.assertEqual((reply["ok"], reply["outcome"]), (True, "preparing"))
        self.assertEqual(self.preparation(), {"map": "4all", "selection": SEL_C, "attempt": TRY_1, "state": "waiting"})
        self.players = []
        self.advance()
        await self.until(lambda: self.readiness().get("selection") == SEL_C and self.readiness()["state"] == "ready")
        evidence = self.readiness()
        self.assertEqual((evidence["map"], evidence["attempt"]), ("4all", TRY_1))
        self.assertNotEqual(evidence["invocation_id"], old)
        await asyncio.sleep(0.3)
        self.assertEqual(self.controller.status()["starts_in_window"], 2)   # one restart, for the latest
        self.assertNotIn("xmas", self.probes)

    async def test_a_selection_superseded_while_its_run_starts_never_reads_ready(self):
        await self.started([])
        self.unready = {"4all"}
        await self.prepare("4all", SEL_A, TRY_1)
        await self.until(lambda: self.controller.status()["map"] == "4all")
        await self.until(lambda: "4all" in self.probes)
        await self.prepare("xmas", SEL_B, TRY_1)
        self.unready = set()
        await self.until(lambda: self.readiness().get("selection") == SEL_B and self.readiness()["state"] == "ready")
        self.assertEqual(self.readiness()["map"], "xmas")
        self.assertEqual(self.preparation()["state"], "ready")
        self.assertEqual(self.controller.status()["starts_in_window"], 3)

    async def test_choosing_the_running_map_again_supersedes_a_waiting_preparation(self):
        old = await self.started(["Alice"])
        await self.prepare("4all", SEL_A, TRY_1)
        reply = await self.prepare("ndu", SEL_B, TRY_1)
        self.assertEqual((reply["ok"], reply["outcome"]), (True, "reused"))
        await self.until(lambda: self.readiness().get("selection") == SEL_B)
        self.players = []
        self.advance()
        await asyncio.sleep(0.3)
        status = self.controller.status()
        self.assertEqual((status["run_id"], status["map"], status["starts_in_window"]), (old, "ndu", 1))
        self.assertEqual(self.preparation(), {"map": "ndu", "selection": SEL_B, "attempt": TRY_1, "state": "ready"})


    async def test_a_prepared_map_that_is_not_ready_in_time_fails_for_its_attempt_and_a_retry_recovers(self):
        self.controller = self.make(timing=Timing(ready_timeout=0.5, starting_interval=0.05, ready_interval=60.0,
                                                  restart_delay=0.05, stop_timeout=1.0, start_burst=6, start_window=300.0))
        await self.started([])
        self.unready = {"4all"}
        await self.prepare("4all", SEL_A, TRY_1)
        await self.until(lambda: self.readiness()["state"] == "failed")
        evidence = self.readiness()
        self.assertEqual((evidence["map"], evidence["selection"], evidence["attempt"]), ("4all", SEL_A, TRY_1))
        self.assertEqual(evidence["preparation"],
                         {"map": "4all", "selection": SEL_A, "attempt": TRY_1, "state": "failed", "reason": "timeout"})
        await asyncio.sleep(0.3)
        status = self.controller.status()
        self.assertEqual((status["active_state"], status["result"], status["starts_in_window"]), ("failed", "timeout", 2))
        # The failed attempt repeated starts nothing; a new attempt does.
        repeat = await self.prepare("4all", SEL_A, TRY_1)
        self.assertEqual((repeat["ok"], repeat["error"]), (False, "timeout"))
        self.assertEqual(self.controller.status()["starts_in_window"], 2)
        self.unready = set()
        self.advance()
        retry = await self.prepare("4all", SEL_A, TRY_2)
        self.assertEqual((retry["ok"], retry["outcome"]), (True, "preparing"))
        await self.until(lambda: self.readiness()["state"] == "ready")
        evidence = self.readiness()
        self.assertEqual((evidence["selection"], evidence["attempt"], evidence["preparation"]["state"]), (SEL_A, TRY_2, "ready"))
        self.assertEqual(self.controller.status()["starts_in_window"], 3)

    async def test_a_prepared_map_that_exits_before_it_is_ready_fails_for_its_attempt(self):
        await self.started([])
        self.modes = {"4all": "crash"}
        self.unready = {"4all"}
        await self.prepare("4all", SEL_A, TRY_1)
        await self.until(lambda: self.readiness()["state"] == "failed")
        self.assertEqual(self.preparation(),
                         {"map": "4all", "selection": SEL_A, "attempt": TRY_1, "state": "failed", "reason": "exit-code"})
        await asyncio.sleep(0.3)
        self.assertEqual(self.controller.status()["starts_in_window"], 2)    # not restarted onto it

    async def test_an_earlier_attempts_late_probe_cannot_complete_the_retry(self):
        await self.started([])
        first = self.hold["4all"] = threading.Event()
        await self.prepare("4all", SEL_A, TRY_1)
        await self.until(self.held.is_set)               # TRY_1's run is being probed ...
        self.held.clear()
        retry = await self.prepare("4all", SEL_A, TRY_2)
        self.assertTrue(retry["ok"])
        second = self.hold["4all"] = threading.Event()
        first.set()                                      # ... and that probe answers after the retry
        await self.until(self.held.is_set)               # the next probe has started
        evidence = self.readiness()
        self.assertEqual((evidence["state"], evidence["selection"], evidence["attempt"]), ("ready", SEL_A, TRY_1))
        self.assertEqual((self.preparation()["attempt"], self.preparation()["state"]), (TRY_2, "preparing"))
        second.set()
        await self.until(lambda: self.readiness().get("attempt") == TRY_2 and self.readiness()["state"] == "ready")
        self.assertEqual(self.preparation()["state"], "ready")
        self.assertEqual(self.controller.status()["starts_in_window"], 2)

    async def test_a_start_budget_refusal_is_published_and_supersedes_a_waiting_preparation(self):
        self.controller = self.make(timing=Timing(ready_timeout=3.0, starting_interval=0.05, ready_interval=60.0,
                                                  restart_delay=0.05, stop_timeout=1.0, start_burst=1, start_window=300.0))
        old = await self.started(["Alice"])
        reply = await self.prepare("4all", SEL_A, TRY_1)
        self.assertEqual((reply["ok"], reply["error"]), (False, "start-limit-hit"))
        self.assertEqual(self.preparation(),
                         {"map": "4all", "selection": SEL_A, "attempt": TRY_1, "state": "failed", "reason": "start-limit-hit"})
        self.players = []
        self.advance()
        await asyncio.sleep(0.3)
        status = self.controller.status()
        self.assertEqual((status["run_id"], status["active_state"], status["starts_in_window"]), (old, "active", 1))
        self.assertEqual(self.readiness()["state"], "ready")



class OwnerPrecedenceTests(ControllerTestCase):
    """Owner start, restart and stop win over outstanding Lobby work. Each Owner action is
    published as a fence (readiness.json "owner": its epoch and the Owner's map choice) that
    a Lobby request must carry, so a request decided before the Owner acted starts nothing."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.players = []          # between Matches: nobody is on the server
        self.broken: set[str] = set()   # maps whose prepared run exits before it is ready

    def make(self, **overrides):
        overrides.setdefault("argv_for", lambda name: [sys.executable, FAKE, "crash" if name in self.broken else self.mode,
                                                       "-dedicated", "+map", name])
        return super().make(**overrides)

    def probe(self, expected):
        if expected in self.broken:
            self.probes.append(expected)
            raise ConnectionError("not ready on that map")
        return super().probe(expected)

    def fence(self):
        return self.readiness()["owner"]

    async def failed_preparation(self):
        """The Lobby's preparation of 4all fails: the game is left failed, and the Lobby may retry."""
        await self.controller.start(wait=True, timeout=5)
        self.broken.add("4all")
        await self.prepare("4all", SEL_A, TRY_1)
        await self.until(lambda: (self.readiness().get("preparation") or {}).get("state") == "failed")
        self.assertEqual(self.controller.status()["active_state"], "failed")
        self.broken.clear()

    async def test_every_owner_action_publishes_a_new_fence_with_the_owner_choice(self):
        boot = self.fence()
        self.assertIsNone(boot["choice"])
        self.paths.choice.write_text("4all\n")
        await self.controller.start(wait=True, timeout=5)
        started = self.fence()
        self.assertEqual(started["choice"], "4all")
        await self.controller.start(wait=True, timeout=5)              # already running: nothing happens
        self.assertEqual(self.fence(), started)
        self.paths.choice.write_text("xmas\n")
        await self.controller.restart(wait=True, timeout=5)
        restarted = self.fence()
        await self.until(lambda: self.readiness()["state"] == "ready")
        self.assertEqual(self.fence(), restarted)                      # probes keep it
        await self.controller.stop()
        stopped = self.fence()
        epochs = [boot["epoch"], started["epoch"], restarted["epoch"], stopped["epoch"]]
        self.assertEqual(epochs, sorted(set(epochs)))
        self.assertEqual((restarted["choice"], stopped["choice"]), ("xmas", "xmas"))


    async def test_a_lobby_request_decided_before_an_owner_restart_starts_nothing(self):
        await self.controller.start(wait=True, timeout=5)
        before = self.fence()["epoch"]
        self.paths.choice.write_text("xmas\n")
        await self.controller.restart(wait=True, timeout=5)          # the Owner picks a map
        owner_run = self.controller.status()["run_id"]
        for name in ("4all", "xmas"):                                  # a different map, or a reuse
            late = await self.controller.prepare(name, SEL_A, TRY_1, before)
            self.assertEqual((late["ok"], late["error"]), (False, "owner_action"), name)
        await asyncio.sleep(0.2)
        status = self.controller.status()
        self.assertEqual((status["run_id"], status["map"], status["starts_in_window"]), (owner_run, "xmas", 2))
        self.assertNotIn("preparation", self.readiness())
        self.assertNotIn("selection", self.readiness())
        current = await self.controller.prepare("4all", SEL_B, TRY_1, self.fence()["epoch"])
        self.assertEqual((current["ok"], current["outcome"]), (True, "preparing"))


    async def test_after_an_owner_stop_only_an_owner_start_runs_the_game_again(self):
        await self.failed_preparation()
        await self.controller.stop()                                   # the Owner stops it deliberately
        self.assertNotIn("preparation", self.readiness())
        starts = self.controller.status()["starts_in_window"]
        for attempt, selection, name in ((TRY_2, SEL_A, "4all"), (TRY_1, SEL_B, "xmas")):   # Retry, another map
            refused = await self.prepare(name, selection, attempt)
            self.assertEqual((refused["ok"], refused["error"]), (False, "not_running"), name)
        await asyncio.sleep(0.3)
        status = self.controller.status()
        self.assertNotIn(status["active_state"], ("active", "activating"))
        self.assertEqual(status["starts_in_window"], starts)
        await self.controller.start(wait=True, timeout=5)              # the Owner's Start
        self.assertEqual(self.controller.status()["active_state"], "active")

    async def test_an_owner_start_after_a_failed_preparation_drops_the_lobby_work(self):
        await self.failed_preparation()
        before = self.fence()["epoch"]
        await self.controller.start(wait=True, timeout=5)
        await self.until(lambda: self.readiness()["state"] == "ready")
        evidence = self.readiness()
        self.assertEqual(evidence["map"], "ndu")                       # the Owner's choice
        self.assertNotIn("preparation", evidence)
        self.assertNotIn("selection", evidence)
        owner_run = self.controller.status()["run_id"]
        late = await self.controller.prepare("4all", SEL_A, TRY_2, before)   # a Retry decided earlier
        self.assertEqual((late["ok"], late["error"]), (False, "owner_action"))
        await asyncio.sleep(0.2)
        self.assertEqual(self.controller.status()["run_id"], owner_run)

    async def test_an_owner_stop_while_a_preparation_waits_for_an_empty_server_cancels_it(self):
        self.players = ["Alice"]
        await self.controller.start(wait=True, timeout=5)
        await self.prepare("4all", SEL_A, TRY_1)
        await self.until(lambda: (self.readiness().get("preparation") or {}).get("state") == "waiting")
        await self.controller.stop()
        self.players = []
        await asyncio.sleep(0.3)
        status = self.controller.status()
        self.assertEqual((status["active_state"], status["starts_in_window"]), ("inactive", 1))
        self.assertNotIn("preparation", self.readiness())


class StartupReadinessTests(ControllerTestCase):
    """Startup waits for the game to initialize instead of burning Probe #1 and sleeping 3 s."""

    timing = Timing(ready_timeout=5.0, starting_interval=3.0, ready_interval=15.0, restart_delay=0.05,
                    stop_timeout=1.0, start_burst=6, start_window=300.0)

    async def test_startup_waits_for_initialized_marker_without_sleeping_starting_interval(self):
        self.mode = "delayed_init"
        self.controller = self.make(tcp_listening=lambda: False)
        began = time.monotonic()
        result = await self.controller.start(wait=True, timeout=2.0)
        elapsed = time.monotonic() - began
        self.assertTrue(result["ok"], result)
        self.assertLess(elapsed, 1.0)
        self.assertEqual(len(self.probes), 1)
        self.assertIn("Nazi Zombies Portable Initialized", self.controller.logs())

    async def test_startup_wakes_when_tcp_listener_appears_without_marker(self):
        self.mode = "serve"
        listening_at = time.monotonic() + 0.08
        self.controller = self.make(tcp_listening=lambda: time.monotonic() >= listening_at)
        began = time.monotonic()
        result = await self.controller.start(wait=True, timeout=2.0)
        elapsed = time.monotonic() - began
        self.assertTrue(result["ok"], result)
        self.assertLess(elapsed, 1.0)
        self.assertEqual(len(self.probes), 1)

    async def test_connection_refused_during_startup_neither_burns_limiter_nor_sleeps_starting_interval(self):
        self.mode = "delayed_init"
        refusals_left = [2]

        def flaky_probe(expected):
            self.probes.append(expected)
            if refusals_left[0] > 0:
                refusals_left[0] -= 1
                raise ConnectionRefusedError(111, "Connection refused")
            return list(self.players)

        now = [0.0]
        limiter = ProbeLimiter(max_probes=2, window=30.0, clock=lambda: now[0])
        self.controller = self.make(probe=flaky_probe, limiter=limiter, tcp_listening=lambda: False)
        began = time.monotonic()
        result = await self.controller.start(wait=True, timeout=2.0)
        elapsed = time.monotonic() - began
        self.assertTrue(result["ok"], result)
        self.assertLess(elapsed, 1.0)
        self.assertEqual(len(self.probes), 3)
        # Only the successful probe consumed a budget slot: 1 slot remains of max_probes=2.
        self.assertTrue(limiter.try_acquire())
        self.assertFalse(limiter.try_acquire())

    async def test_non_refused_probe_failure_still_consumes_limiter_slot(self):
        self.mode = "delayed_init"
        now = [0.0]
        limiter = ProbeLimiter(max_probes=1, window=30.0, clock=lambda: now[0])

        def failing_probe(expected):
            self.probes.append(expected)
            raise ConnectionError("game closed the WebSocket upgrade")

        self.controller = self.make(probe=failing_probe, limiter=limiter, tcp_listening=lambda: False)
        await self.controller.start(wait=False)
        await self.until(lambda: len(self.probes) == 1)
        self.assertFalse(limiter.try_acquire())


class PlayerLimitControllerTests(ControllerTestCase):
    """Owner player-limit toggles persist, never kick active matches, and apply at next match."""

    async def test_toggle_defers_while_running_and_applies_on_next_match_even_same_map(self):
        saved: list[int] = []
        rendered: list[int] = []
        self.controller = self.make(
            max_players=8,
            max_players_ceiling=8,
            saved_player_limit=8,
            save_player_limit=saved.append,
            on_before_launch=rendered.append,
        )
        await self.controller.publish_initial()
        self.assertEqual(self.readiness()["max_players"], 8)
        self.assertEqual(self.readiness()["next_max_players"], 8)

        # Start on ndu with 8 players; active player Alice is playing.
        self.players = ["Alice"]
        self.assertTrue((await self.controller.start(wait=True, timeout=5))["ok"])
        first_run = self.controller.status()["run_id"]
        self.assertEqual(rendered, [8])
        self.assertEqual(self.readiness()["max_players"], 8)
        self.assertEqual(self.readiness()["next_max_players"], 8)

        # Owner toggles to classic 4 while Alice is playing: no restart, no kick, pending shown.
        reply = await self.controller.set_player_limit(4)
        self.assertTrue(reply["ok"])
        self.assertEqual(saved, [4])
        self.assertEqual(reply["max_players"], 8)
        self.assertEqual(reply["running_max_players"], 8)
        self.assertEqual(reply["next_max_players"], 4)
        self.assertTrue(reply["pending"])
        self.assertEqual(self.controller.status()["run_id"], first_run)
        self.assertEqual(self.controller.status()["starts_in_window"], 1)
        self.assertEqual(self.readiness()["max_players"], 8)
        self.assertEqual(self.readiness()["next_max_players"], 4)
        self.assertEqual(self.readiness()["saved_player_limit"], 4)

        # Reversing back to 8 before next match clears pending with zero restarts.
        reply = await self.controller.set_player_limit(8)
        self.assertTrue(reply["ok"])
        self.assertFalse(reply["pending"])
        self.assertEqual(self.controller.status()["run_id"], first_run)
        self.assertEqual(self.controller.status()["starts_in_window"], 1)

        # Toggle to 4 again; Lobby prepares the SAME running map (ndu) for the next match.
        reply = await self.controller.set_player_limit(4)
        self.assertTrue(reply["pending"])
        prep = await self.prepare("ndu", SEL_A, TRY_1)
        self.assertEqual((prep["ok"], prep["outcome"]), (True, "preparing"))
        await self.until(lambda: (self.readiness().get("preparation") or {}).get("state") == "waiting")
        # Still running old 8-player server while Alice is on it!
        self.assertEqual(self.controller.status()["run_id"], first_run)
        self.assertEqual(self.readiness()["max_players"], 8)

        # Alice leaves: server empties and restarts on ndu with 4 slots.
        self.players = []
        await self.until(lambda: self.readiness().get("max_players") == 4 and self.readiness().get("state") == "ready")
        self.assertNotEqual(self.controller.status()["run_id"], first_run)
        self.assertEqual(rendered, [8, 4])
        self.assertEqual(self.readiness()["next_max_players"], 4)
        self.assertEqual(self.readiness()["selection"], SEL_A)
        self.assertEqual(self.readiness()["attempt"], TRY_1)

    async def test_ceiling_constrains_toggle_and_stopped_toggle_applies_on_start(self):
        saved: list[int] = []
        rendered: list[int] = []
        self.controller = self.make(
            max_players=6,
            max_players_ceiling=6,
            saved_player_limit=8,
            save_player_limit=saved.append,
            on_before_launch=rendered.append,
        )
        await self.controller.publish_initial()
        self.assertEqual(self.readiness()["max_players"], 6)
        self.assertEqual(self.readiness()["next_max_players"], 6)
        self.assertEqual(self.readiness()["max_players_ceiling"], 6)

        reply = await self.controller.set_player_limit(4)
        self.assertTrue(reply["ok"])
        self.assertEqual((reply["max_players"], reply["next_max_players"], reply["pending"]), (4, 4, False))
        self.assertEqual(rendered, [4])

        # Re-enabling 8-player mode is still capped by NZP_MAX_PLAYERS=6.
        reply = await self.controller.set_player_limit(8)
        self.assertTrue(reply["ok"])
        self.assertTrue(reply["constrained"])
        self.assertEqual((reply["saved_limit"], reply["max_players"], reply["next_max_players"]), (8, 6, 6))
        self.assertTrue((await self.controller.start(wait=True, timeout=5))["ok"])
        self.assertEqual(rendered[-1], 6)
        self.assertEqual(self.readiness()["max_players"], 6)


if __name__ == "__main__":
    unittest.main()
