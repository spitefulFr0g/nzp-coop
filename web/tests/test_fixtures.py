"""Verification fixtures: off unless an isolated verification instance names a fixture file.

Seen through the authenticated Lobby API: the Countdown and ballot a fixture file sets are
the ones players get, and without the switch the real five- and seven-second ones apply.
"""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from web import fixtures
from web.auth import create_app
from web.tests.test_apps import fixture_hash
from web.tests.test_lobby import Clock
from web.tests.test_maps import make_pk3

ORIGIN = "https://nzp.example"


class FixtureSwitchEndpoint(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        make_pk3(Path(self.temp.name) / "game.pk3")
        self.readiness = Path(self.temp.name) / "readiness.json"
        self.publish()

    def publish(self, **bound):
        """The supervisor's evidence for the running map, bound to a Lobby selection if given."""
        self.readiness.write_text(json.dumps({
            "state": "ready", "invocation_id": "inv-1", "updated": 4102444800, "map_loaded": True,
            "fteqw_upgrade": True, "map": "ndu", "map_title": "Nacht der Untoten", "players": [], "player_count": 0,
            **bound,
        }))

    def reuse(self, payload):
        """The supervisor keeps the running map for the Lobby's selection."""
        self.publish(selection=payload["selection"], attempt=payload["attempt"])
        return {"ok": True, "outcome": "reused"}

    def write(self, body) -> str:
        path = Path(self.temp.name) / "fixtures.json"
        path.write_text(json.dumps(body))
        return str(path)

    def app_with(self, environ: dict[str, str]):
        """The player app as the supervisor starts it, with `environ` on top of a clean environment."""
        clean = {k: v for k, v in os.environ.items() if k != fixtures.ENV}
        self.clock = Clock()
        with mock.patch.dict(os.environ, {**clean, **environ}, clear=True):
            app = create_app({
                "TESTING": True, "SECRET_KEY": "fixtures", "PLAYER_PASSWORD_HASH": fixture_hash("pw"),
                "PUBLIC_ORIGINS": (ORIGIN,), "READINESS_FILE": str(self.readiness), "READINESS_MAX_AGE": 1e12,
                "GAME_STATE": lambda: {"ActiveState": "active", "SubState": "running", "InvocationID": "inv-1",
                                       "Result": "success"},
                "STATUS_CACHE_SECONDS": 0.0, "LOBBY_CLOCK": self.clock,
                "MAPS_PK3": str(Path(self.temp.name) / "game.pk3"), "PREPARE_MAP": self.reuse,
            })
        self.client = app.test_client()
        with self.client.session_transaction() as sess:
            sess["authenticated"] = True
            sess.permanent = True

    def post(self, body):
        return self.client.post("/api/lobby", json=body, headers={"Origin": ORIGIN}).get_json()

    def alice_ready_then(self, seconds: float) -> tuple[dict, dict]:
        """Alice joins, keeps the running map and marks Ready; returns the Lobby at once and
        `seconds` later."""
        report = {"files": "done", "state": "gathering"}
        token = self.post({"op": "join", "name": "Alice", "report": report})["token"]
        self.post({"op": "choose", "map": "ndu", "token": token, "report": report})
        started = self.post({"op": "ready", "token": token, "report": report})["lobby"]
        self.clock.now += seconds
        later = self.post({"op": "checkin", "token": token, "report": report})["lobby"]
        return started, later

    def test_without_the_switch_players_get_the_real_five_second_countdown(self):
        self.assertIsNone(fixtures.from_environ({}))
        self.app_with({})
        started, later = self.alice_ready_then(2.5)
        self.assertEqual((started["countdown"], started["countdown_total"]), (5.0, 5.0))
        self.assertEqual(later["countdown"], 2.5)
        self.assertEqual(later["you"]["phase"], "gathering")

    def test_a_named_fixture_file_sets_the_countdown_players_get(self):
        self.app_with({fixtures.ENV: self.write({"countdown_seconds": 2})})
        started, later = self.alice_ready_then(2.5)
        self.assertEqual((started["countdown"], started["countdown_total"]), (2.0, 2.0))
        self.assertIsNone(later["countdown"])
        self.assertNotEqual(later["you"]["phase"], "gathering", "the shortened Countdown released Alice")

    def ballot_opened_then(self, seconds: float) -> tuple[dict, dict]:
        """Alice joins and marks Ready on an unsettled map; the Lobby at once and `seconds` later."""
        report = {"files": "done", "state": "gathering"}
        token = self.post({"op": "join", "name": "Alice", "report": report})["token"]
        opened = self.post({"op": "ready", "token": token, "report": report})["lobby"]
        self.clock.now += seconds
        return opened, self.post({"op": "checkin", "token": token, "report": report})["lobby"]

    def test_without_the_switch_players_get_the_real_seven_second_ballot(self):
        self.app_with({})
        opened, later = self.ballot_opened_then(3.5)
        self.assertEqual((opened["ballot"]["left"], opened["ballot"]["total"]), (7.0, 7.0))
        self.assertEqual(later["ballot"]["left"], 3.5)

    def test_a_named_fixture_file_sets_the_ballot_players_get(self):
        self.app_with({fixtures.ENV: self.write({"ballot_seconds": 3})})
        opened, later = self.ballot_opened_then(3.5)
        self.assertEqual((opened["ballot"]["left"], opened["ballot"]["total"]), (3.0, 3.0))
        self.assertIsNone(later["ballot"])
        self.assertIsNotNone(later["selection"], "the shortened ballot closed with a winner")

    def test_a_named_but_unusable_fixture_file_stops_the_app_instead_of_being_ignored(self):
        with self.assertRaises(fixtures.FixtureError):
            self.app_with({fixtures.ENV: self.write({"countdown_seconds": "fast"})})
        with self.assertRaises(fixtures.FixtureError):
            self.app_with({fixtures.ENV: str(Path(self.temp.name) / "absent.json")})


class ScriptedPreparationEndpoint(unittest.TestCase):
    """Scripted preparation results (verification instances only) stand in for the
    supervisor's published progress, so browser scenarios can stage a failure, a retry and
    a stale completion deterministically. Past the script, the real preparation runs."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        base = Path(self.temp.name)
        make_pk3(base / "game.pk3")
        self.readiness = base / "readiness.json"
        self.readiness.write_text(json.dumps({
            "state": "ready", "invocation_id": "inv-1", "updated": 4102444800, "map_loaded": True,
            "fteqw_upgrade": True, "map": "ndu", "map_title": "Nacht der Untoten", "players": [], "player_count": 0,
        }))
        self.real: list[dict] = []

    def app_with(self, steps):
        self.clock = Clock()
        app = create_app({
            "TESTING": True, "SECRET_KEY": "fixtures", "PLAYER_PASSWORD_HASH": fixture_hash("pw"),
            "PUBLIC_ORIGINS": (ORIGIN,), "READINESS_FILE": str(self.readiness), "READINESS_MAX_AGE": 1e12,
            "GAME_STATE": lambda: {"ActiveState": "active", "SubState": "running", "InvocationID": "inv-1",
                                   "Result": "success"},
            "STATUS_CACHE_SECONDS": 0.0, "LOBBY_CLOCK": self.clock, "MAPS_PK3": str(Path(self.temp.name) / "game.pk3"),
            "FIXTURES": fixtures.parse({"preparation": steps}),
            "PREPARE_MAP": lambda payload: self.real.append(payload) or {"ok": False, "error": "start-limit-hit"},
        })
        self.client = app.test_client()
        with self.client.session_transaction() as sess:
            sess["authenticated"] = True
            sess.permanent = True
        report = {"files": "done", "state": "gathering"}
        self.token = self.post({"op": "join", "name": "Alice", "report": report})["token"]

    def post(self, body):
        return self.client.post("/api/lobby", json=body, headers={"Origin": ORIGIN}).get_json()

    def say(self, op="checkin", after=0.0, **extra):
        self.clock.now += after
        return self.post({"op": op, "token": self.token, "report": {"files": "done", "state": "gathering"}, **extra})["lobby"]

    def test_a_scripted_failure_then_a_scripted_success_after_retry(self):
        self.app_with([{"delay_s": 1, "result": "failed"}, {"delay_s": 2, "result": "ok"}])
        self.assertEqual(self.say("choose", map="4all")["selection"]["state"], "preparing")
        self.say("ready")
        self.assertEqual(self.say(after=1)["selection"]["state"], "failed")
        self.assertEqual(self.say("retry")["selection"]["state"], "preparing")
        held = self.say(after=1)
        self.assertEqual((held["selection"]["state"], held["countdown"]), ("preparing", None))
        started = self.say(after=1)
        self.assertEqual(started["selection"]["state"], "ready")
        self.assertEqual(started["countdown"], 5.0)
        self.assertEqual(self.real, [])

    def test_a_stale_completion_after_a_newer_choice_starts_nothing(self):
        self.app_with([{"delay_s": 4, "result": "ok"}, {"delay_s": 8, "result": "ok"}])
        self.say("choose", map="4all")
        self.say("ready")
        newer = self.say("choose", after=0.5, map="fake")
        self.assertEqual(newer["selection"], {"map": "fake", "title": "fake", "state": "preparing"})
        stale = self.say(after=4)                       # the first choice's completion arrives
        self.assertEqual((stale["selection"]["map"], stale["selection"]["state"], stale["countdown"]), ("fake", "preparing", None))
        started = self.say(after=4.5)
        self.assertEqual((started["selection"]["state"], started["countdown"]), ("ready", 5.0))

    def test_a_scripted_start_limit_then_the_real_preparation_past_the_script(self):
        self.app_with([{"result": "start_limit"}])
        self.assertEqual(self.say("choose", map="4all")["selection"]["state"], "start_limit")
        self.assertEqual(self.real, [])
        self.say("retry")
        self.assertEqual([r["map"] for r in self.real], ["4all"])


class FixtureFileTests(unittest.TestCase):
    """The file format the ballot and preparation features read their scripted timing from."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)

    def load(self, body):
        path = Path(self.temp.name) / "fixtures.json"
        path.write_text(json.dumps(body))
        return fixtures.from_environ({fixtures.ENV: str(path)})

    def test_defaults_are_the_real_timings_with_no_scripted_preparation(self):
        found = self.load({})
        self.assertEqual((found.countdown_seconds, found.ballot_seconds), (5.0, 7.0))
        self.assertIsNone(found.preparation_script().next())

    def test_scripted_preparation_results_are_handed_out_in_order_then_the_real_preparation_runs(self):
        found = self.load({"ballot_seconds": 3, "preparation": [
            {"delay_s": 4, "result": "ok"}, {"delay_s": 0.5, "result": "failed"}, {"result": "start_limit"}]})
        self.assertEqual(found.ballot_seconds, 3.0)
        script = found.preparation_script()
        # A long first delay and a short second one let the second attempt finish first:
        # a reordered, stale completion.
        self.assertEqual(script.next(), fixtures.PreparationStep(delay_s=4.0, result="ok"))
        self.assertEqual(script.next(), fixtures.PreparationStep(delay_s=0.5, result="failed"))
        self.assertEqual(script.next(), fixtures.PreparationStep(delay_s=0.0, result="start_limit"))
        self.assertIsNone(script.next())

    def test_invalid_settings_are_refused(self):
        for body in ({"countdown_seconds": 0}, {"countdown_seconds": True}, {"ballot_seconds": 999},
                     {"surprise": 1}, {"preparation": [{"result": "maybe"}]},
                     {"preparation": [{"delay_s": -1, "result": "ok"}]}, {"preparation": {"result": "ok"}}, [1, 2]):
            with self.assertRaises(fixtures.FixtureError, msg=body):
                self.load(body)
        with self.assertRaises(fixtures.FixtureError):
            fixtures.from_environ({fixtures.ENV: "relative/fixtures.json"})


if __name__ == "__main__":
    unittest.main()
