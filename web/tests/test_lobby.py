from __future__ import annotations

import hashlib
import json
import os
import tempfile
import time
import unittest
import zipfile
from pathlib import Path

from nzp_supervisor.readiness import parse_status_reply
from web.auth import create_app
from web.control import ControlError
from web.lobby import (BALLOT, CHAIN_GAP, COUNTDOWN, DROP_AFTER, DROP_CONNECTING, FIRST_TIMEOUT, NO_MAP, RESUME_TIMEOUT, START_TIMEOUT,
                       Lobby, LobbyError)
from web.tests.test_apps import fixture_hash
from web.tests.test_maps import make_pk3

READY = {"state": "ready", "ready": True, "run": "run-a", "players": [], "player_count": 0}
STARTING = {"state": "starting", "ready": False, "run": "run-b"}
STOPPING = {"state": "stopping", "ready": False, "run": "run-a"}


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class LobbyRules(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.lobby = Lobby(self.clock)
        self.status = dict(READY)
        self.tick()

    def tick(self, seconds: float = 0.0, status: dict | None = None):
        self.clock.now += seconds
        if status is not None:
            self.status = dict(status)
        self.lobby.tick(self.status, self.clock.now)

    def join(self, name, files="done"):
        member = self.lobby.join(name, self.clock.now)
        self.lobby.report(member, {"files": files, "state": "gathering"}, self.clock.now)
        return member

    def say(self, member, op="checkin", **report):
        report.setdefault("run", member.run or self.status.get("run"))
        self.lobby.report(member, report, self.clock.now)
        self.lobby.act(member, op, self.clock.now)
        self.lobby.tick(self.status, self.clock.now)

    def keep_alive(self, *members):
        for member in members:
            member.last_seen = self.clock.now

    def wait(self, seconds, *members):
        while seconds > 0:
            step = min(1.0, seconds)
            self.keep_alive(*members)
            self.tick(step)
            seconds -= step

    def countdown_to_release(self, *members):
        self.assertIsNotNone(self.lobby.countdown_end)
        for step in range(int(COUNTDOWN)):
            self.keep_alive(*members)
            self.tick(1.0)
        self.keep_alive(*members)
        self.tick(0.1)

    def test_names_are_validated_and_unique_ignoring_case(self):
        self.join("Alice")
        with self.assertRaises(LobbyError) as caught:
            self.lobby.join("alice", self.clock.now)
        self.assertEqual(caught.exception.code, "name_taken")
        for bad in ("A", "x" * 21, "bad;name", "", None):
            with self.assertRaises(LobbyError):
                self.lobby.join(bad, self.clock.now)

    def test_host_is_longest_in_lobby_and_passes_on(self):
        alice, bob = self.join("Alice"), self.join("Bob")
        self.assertIs(self.lobby.host(), alice)
        self.tick(DROP_AFTER - 1)
        self.keep_alive(bob)
        self.tick(2)
        self.assertNotIn(alice.token, self.lobby.members)
        self.assertIs(self.lobby.host(), bob)

    def test_everyone_ready_starts_countdown_and_first_player_goes_alone(self):
        alice, bob, cara = self.join("Alice"), self.join("Bob"), self.join("Cara")
        for m in (alice, bob):
            self.say(m, "ready")
        self.assertIsNone(self.lobby.countdown_end)
        self.say(cara, "ready")
        self.assertAlmostEqual(self.lobby.countdown_end - self.clock.now, COUNTDOWN)
        self.countdown_to_release(alice, bob, cara)
        self.assertEqual((alice.phase, bob.phase, cara.phase), ("connecting", "line", "line"))
        self.assertTrue(alice.first)
        view = self.lobby.view(bob, self.clock.now)
        self.assertEqual(view["you"]["pos"], 2)
        self.assertEqual(view["you"]["ahead"], "Alice")
        # Alice connects but hasn't spawned: Bob keeps waiting.
        self.tick(5)
        self.say(alice, state="connecting", connected=True)
        self.keep_alive(bob, cara)
        self.tick(3)
        self.assertEqual(bob.phase, "line")
        # Alice's spawn signal releases Bob; Cara waits for Bob's "Connected" + 1.5 s.
        self.say(alice, state="playing", connected=True)
        self.assertEqual(bob.phase, "connecting")
        self.assertFalse(bob.first)
        self.keep_alive(cara)
        self.tick(5)
        self.assertEqual(cara.phase, "line")
        self.say(bob, state="connecting", connected=True)
        self.tick(CHAIN_GAP - 0.5)
        self.assertEqual(cara.phase, "line")
        self.keep_alive(alice, bob, cara)
        self.tick(1.0)
        self.assertEqual(cara.phase, "connecting")
        self.assertTrue(self.lobby.match_running())

    def test_unready_and_newcomer_cancel_the_countdown(self):
        alice, bob = self.join("Alice"), self.join("Bob")
        self.say(alice, "ready"); self.say(bob, "ready")
        self.assertIsNotNone(self.lobby.countdown_end)
        self.say(bob, "unready")
        self.assertIsNone(self.lobby.countdown_end)
        self.say(bob, "ready")
        self.assertIsNotNone(self.lobby.countdown_end)
        self.join("Cara")
        self.tick()
        self.assertIsNone(self.lobby.countdown_end)

    def test_start_now_is_host_only_and_leaves_unready_players_gathering(self):
        alice, bob = self.join("Alice"), self.join("Bob")
        with self.assertRaises(LobbyError):
            self.say(bob, "start")
        self.say(alice, "start")
        self.assertTrue(alice.ready)
        self.assertTrue(self.lobby.countdown_forced)
        self.join("Cara")          # a newcomer doesn't cancel a Start now countdown
        self.tick()
        self.assertIsNotNone(self.lobby.countdown_end)
        self.say(alice, "start")   # pressing again skips the rest
        self.assertEqual(alice.phase, "connecting")
        self.assertEqual(bob.phase, "gathering")
        view = self.lobby.view(bob, self.clock.now)
        self.assertTrue(view["match_running"])

    def test_start_now_needs_ready_server(self):
        alice = self.join("Alice")
        self.tick(status=STARTING)
        with self.assertRaises(LobbyError):
            self.say(alice, "start")

    def test_waits_for_server_then_counts_down_by_itself(self):
        self.tick(status=STARTING)
        alice = self.join("Alice")
        self.say(alice, "ready")
        self.assertIsNone(self.lobby.countdown_end)
        self.assertTrue(self.lobby.view(alice, self.clock.now)["waiting_for_server"])
        self.tick(1, status={**READY, "run": "run-b"})
        self.assertIsNotNone(self.lobby.countdown_end)

    def test_server_leaving_ready_cancels_countdown_and_line_keeping_ready(self):
        alice, bob = self.join("Alice"), self.join("Bob")
        self.say(alice, "ready"); self.say(bob, "ready")
        self.tick(1, status=STOPPING)
        self.assertIsNone(self.lobby.countdown_end)
        self.assertTrue(alice.ready and bob.ready)
        self.assertIn("Countdown called off", self.lobby.notice)
        self.keep_alive(alice, bob)
        self.tick(1, status={**READY, "run": "run-b"})
        self.assertIsNotNone(self.lobby.countdown_end)
        self.assertIsNone(self.lobby.notice)
        self.countdown_to_release(alice, bob)
        self.assertEqual(bob.phase, "line")
        self.tick(0.5, status=STOPPING)
        self.assertEqual(bob.phase, "gathering")
        self.assertTrue(bob.ready)

    def test_a_restart_between_check_ins_still_calls_off_the_countdown(self):
        alice, bob = self.join("Alice"), self.join("Bob")
        self.say(alice, "ready"); self.say(bob, "ready")
        first_end = self.lobby.countdown_end
        self.wait(COUNTDOWN - 1.5, alice, bob)
        self.tick(0.5, status={**READY, "run": "run-b"})
        self.assertTrue(alice.ready and bob.ready)
        self.assertGreater(self.lobby.countdown_end, first_end)   # cancelled, then began again by itself

    def test_members_survive_an_outage_with_no_check_ins(self):
        alice, bob = self.join("Alice"), self.join("Bob")
        self.say(alice, "ready"); self.say(bob, "ready")
        self.wait(1, alice, bob)
        self.tick(60, status={**READY, "run": "run-b"})   # first request after the link reopened
        self.assertIn(alice.token, self.lobby.members)
        self.assertTrue(alice.ready and bob.ready)
        self.assertIsNotNone(self.lobby.countdown_end)

    def test_ready_player_still_downloading_joins_automatically(self):
        alice, bob = self.join("Alice"), self.join("Bob", files="downloading")
        self.say(alice, "ready"); self.say(bob, "ready")
        self.countdown_to_release(alice, bob)
        self.assertTrue(bob.autojoin)
        self.assertEqual(bob.phase, "gathering")
        self.say(alice, state="playing", connected=True)
        self.say(bob, files="done", state="gathering")
        self.assertEqual(bob.phase, "line")
        self.wait(CHAIN_GAP, alice, bob)
        self.assertEqual(bob.phase, "connecting")
        self.assertEqual(bob.via, "auto")

    def test_unready_cancels_automatic_join_and_failed_download_clears_ready(self):
        alice, bob = self.join("Alice"), self.join("Bob", files="downloading")
        self.say(alice, "ready"); self.say(bob, "ready")
        self.countdown_to_release(alice, bob)
        self.say(bob, "unready")
        self.assertFalse(bob.autojoin)
        cara = self.join("Cara", files="downloading")
        self.say(cara, "ready")
        self.say(cara, files="failed", state="gathering")
        self.assertFalse(cara.ready)

    def test_first_player_failing_makes_the_next_one_go_alone(self):
        alice, bob, cara = self.join("Alice"), self.join("Bob"), self.join("Cara")
        for m in (alice, bob, cara):
            self.say(m, "ready")
        self.countdown_to_release(alice, bob, cara)
        self.tick(2)
        self.say(alice, state="gathering")       # hasn't seen its release yet
        self.assertEqual(alice.phase, "connecting")
        self.say(alice, state="gathering", left=True)       # Host_EndGame / connect error
        self.assertEqual(alice.phase, "gathering")
        self.assertFalse(alice.ready)
        self.assertEqual(bob.phase, "connecting")
        self.assertTrue(bob.first)
        self.say(bob, state="connecting", connected=True)
        self.keep_alive(cara)
        self.tick(5)
        self.assertEqual(cara.phase, "line")

    def test_slow_first_player_releases_the_rest_after_timeout(self):
        alice, bob = self.join("Alice"), self.join("Bob")
        self.say(alice, "ready"); self.say(bob, "ready")
        self.countdown_to_release(alice, bob)
        self.wait(FIRST_TIMEOUT - 1, alice, bob)
        self.assertEqual(self.lobby.view(bob, self.clock.now)["you"].get("first_wait"), int(FIRST_TIMEOUT - 1))
        self.keep_alive(alice, bob)
        self.tick(1.5)
        self.assertEqual(bob.phase, "connecting")

    def test_dont_join_moves_the_next_player_up(self):
        alice, bob, cara = self.join("Alice"), self.join("Bob"), self.join("Cara")
        for m in (alice, bob, cara):
            self.say(m, "ready")
        self.countdown_to_release(alice, bob, cara)
        self.say(bob, "dontjoin")
        self.assertEqual(bob.phase, "gathering")
        self.assertFalse(bob.ready)
        self.assertEqual(self.lobby.view(cara, self.clock.now)["you"]["pos"], 2)

    def test_disconnected_client_learns_its_match_ended_after_the_card_clears(self):
        alice, bob = self.join("Alice"), self.join("Bob")
        match = "aaaaaaaaaaaaaaaa"
        release = "1111111111111111"
        self.say(alice, state="playing", game_match=match, game_release=release)
        self.say(bob, state="playing", game_match=match)
        left = {"state": "gathering", "left": True, "game_match": match}
        self.say(bob, **left)
        self.assertFalse(bob.ended)
        self.say(alice, state="playing", game_match=match, game_release=release,
                 game_over=GAME_OVER, game_over_release=release)
        self.assertEqual(self.lobby.last_match["id"], match)
        self.say(alice, state="gathering", fresh=True)
        self.say(alice, "start", state="gathering")
        self.assertIsNotNone(self.lobby.countdown_end)
        self.assertIsNone(self.lobby.last_match)
        self.say(bob, **left)
        self.assertTrue(self.lobby.view(bob, self.clock.now)["you"]["ended"])
        self.say(bob, state="gathering", fresh=True)
        self.assertFalse(bob.ended)

    def test_disconnected_client_learns_a_restarted_server_cannot_resume_its_match(self):
        alice, bob = self.join("Alice"), self.join("Bob")
        match = "aaaaaaaaaaaaaaaa"
        self.say(alice, state="playing", game_match=match)
        self.say(bob, state="playing", game_match=match)
        left = {"state": "gathering", "left": True, "game_match": match, "run": READY["run"]}
        self.say(bob, **left)
        self.assertFalse(bob.ended)

        self.tick(status={"state": "failed", "reason": "status_unavailable"})
        self.say(bob, **left)
        self.assertFalse(bob.ended, "a missing run does not confirm the match ended")
        self.tick(status=READY)
        self.say(bob, **left)
        self.assertFalse(bob.ended)

        self.tick(status={**READY, "run": "run-b"})
        self.assertIsNone(self.lobby.last_match)
        self.say(bob, **left)
        self.assertTrue(self.lobby.view(bob, self.clock.now)["you"]["ended"])

    def test_disconnected_client_learns_same_run_match_ended_when_the_server_empties(self):
        alice, bob = self.join("Alice"), self.join("Bob")
        match = "aaaaaaaaaaaaaaaa"
        self.say(alice, state="playing", game_match=match)
        self.say(bob, state="playing", game_match=match)
        left = {"state": "gathering", "left": True, "game_match": match}
        self.say(bob, **left)
        self.assertFalse(bob.ended)

        self.tick(status={**READY, "players": ["Alice", "Bob"], "player_count": 2})
        self.say(alice, state="gathering", left=True)
        self.say(bob, **left)
        self.assertFalse(bob.ended, "published server occupants may still be playing")
        self.tick(status={"state": "failed", "reason": "status_unavailable"})
        self.say(bob, **left)
        self.assertFalse(bob.ended, "an unavailable status cannot confirm the server is empty")

        self.tick(status={**READY, "probed": self.lobby.wall() - 1})
        self.say(bob, **left)
        self.assertFalse(bob.ended, "an empty probe from before the match cannot confirm its end")
        self.tick(status={**READY, "probed": self.lobby.wall() + 1})
        self.assertIsNone(self.lobby.match_id)
        self.say(bob, **left)
        self.assertTrue(bob.ended)
        self.assertFalse(self.lobby.match_running())
        self.assertIsNone(self.lobby.last_match, "an empty server does not produce a Game Over card")

    def test_drop_in_queues_behind_a_release_and_match_full_at_four(self):
        self.lobby = Lobby(self.clock, max_players=4)
        self.tick()
        players = [self.join(n) for n in ("Alice", "Bob", "Cara")]
        late, later = self.join("Dana"), self.join("Eve")
        for m in players:
            self.say(m, "ready")
        self.say(players[0], "start")
        self.say(players[0], "start")
        self.assertEqual(players[0].phase, "connecting")
        self.say(late, "dropin")
        self.assertEqual(late.phase, "line")
        self.assertEqual(self.lobby.line[-1], late.token)
        self.assertEqual(self.lobby.view(late, self.clock.now)["you"]["via"], "dropin")
        # The four in-match slots include the line, so a 5th is refused.
        self.assertTrue(self.lobby.view(later, self.clock.now)["full"])
        with self.assertRaises(LobbyError) as caught:
            self.say(later, "dropin")
        self.assertEqual(caught.exception.code, "match_full")

    def test_a_closed_tab_frees_its_slot_once_the_server_drops_the_player(self):
        self.lobby = Lobby(self.clock, max_players=4)
        self.tick()
        alice, *others = players = [self.join(n) for n in ("Alice", "Bob", "Cara", "Dana")]
        eve, dana = self.join("Eve"), players[-1]
        for m in others:
            self.say(m, "ready")
        self.say(alice, "start"); self.say(alice, "start")
        for m in players:
            self.tick(CHAIN_GAP)
            self.assertEqual(m.phase, "connecting")
            self.say(m, state="playing", connected=True)
        self.status = {**READY, "players": [m.name for m in players], "player_count": 4}
        rest = [alice, *others[:-1], eve]
        self.wait(DROP_AFTER, *rest)
        self.assertIn(dana.token, self.lobby.members)
        self.wait(1, *rest)                                       # Dana's tab has been silent too long
        self.assertNotIn(dana.token, self.lobby.members)
        view = self.lobby.view(eve, self.clock.now)               # ... but her player is still on the server
        self.assertEqual((view["outside"], view["playing"], view["full"]), (["Dana"], 4, True))
        self.status = {**self.status, "players": ["Alice", "Bob", "Cara"], "player_count": 3}
        self.tick()
        view = self.lobby.view(eve, self.clock.now)
        self.assertEqual((view["outside"], view["playing"], view["full"]), ([], 3, False))
        self.say(eve, "dropin")
        self.assertEqual(eve.phase, "connecting")

    def test_a_smaller_server_is_full_sooner(self):
        self.lobby = Lobby(self.clock, max_players=2)
        self.tick()
        alice, bob, cara = self.join("Alice"), self.join("Bob"), self.join("Cara")
        self.say(alice, "ready"); self.say(bob, "ready")
        self.say(alice, "start"); self.say(alice, "start")
        self.assertEqual(self.lobby.view(cara, self.clock.now)["max_players"], 2)
        self.assertTrue(self.lobby.view(cara, self.clock.now)["full"])
        with self.assertRaises(LobbyError) as caught:
            self.say(cara, "dropin")
        self.assertEqual(caught.exception.code, "match_full")

        self.lobby = Lobby(self.clock, max_players=1)
        self.tick()
        solo, other = self.join("Solo"), self.join("Other")
        self.say(solo, "start"); self.say(solo, "start")
        self.assertEqual(self.lobby.view(other, self.clock.now)["max_players"], 1)
        self.assertTrue(self.lobby.view(other, self.clock.now)["full"])
        with self.assertRaises(LobbyError) as caught:
            self.say(other, "dropin")
        self.assertEqual(caught.exception.code, "match_full")

    def test_eight_player_lobby_default_and_dynamic_capacity_switch_at_next_match(self):
        self.assertEqual(self.lobby.max_players, 8)
        players = [self.join(f"P{i}") for i in range(1, 10)]
        for member in players[:8]:
            self.say(member, "ready")
        self.say(players[0], "start")
        self.say(players[0], "start")
        # Owner toggles to 4 while match is running on an 8-player server: active match stays 8.
        self.status = {**READY, "max_players": 8, "next_max_players": 4}
        self.tick()
        view_ninth = self.lobby.view(players[8], self.clock.now)
        self.assertEqual(view_ninth["max_players"], 8)
        self.assertEqual(view_ninth["next_max_players"], 4)
        self.assertTrue(view_ninth["full"])
        # Once everyone leaves, gathering shows the upcoming 4-player cap.
        for member in players[:8]:
            self.say(member, fresh=True, state="gathering")
        view_idle = self.lobby.view(players[0], self.clock.now)
        self.assertFalse(view_idle["match_running"])
        self.assertEqual(view_idle["max_players"], 4)
        self.assertEqual(view_idle["next_max_players"], 4)

    def test_eight_player_lobby_admits_eight_refuses_ninth_and_reopens_on_disconnect(self):
        self.lobby = Lobby(self.clock, max_players=8)
        self.tick()
        players = [self.join(f"Player{i}") for i in range(1, 10)]
        for member in players[:8]:
            self.say(member, "ready")
        self.say(players[0], "start")
        self.say(players[0], "start")
        self.assertEqual(players[0].phase, "connecting")
        self.assertEqual([m.phase for m in players[1:8]], ["line"] * 7)
        view_ninth = self.lobby.view(players[8], self.clock.now)
        self.assertEqual(view_ninth["max_players"], 8)
        self.assertTrue(view_ninth["full"])
        with self.assertRaises(LobbyError) as caught:
            self.say(players[8], "dropin")
        self.assertEqual(caught.exception.code, "match_full")
        # Release all 8 into playing, then disconnect Player8 so Player9 can drop in.
        for member in players[:8]:
            self.say(member, state="playing", connected=True)
            self.tick(1)
            self.keep_alive(*players)
        self.assertEqual(self.lobby.view(players[8], self.clock.now)["playing"], 8)
        self.assertTrue(self.lobby.view(players[8], self.clock.now)["full"])
        self.say(players[7], fresh=True, state="gathering")
        self.assertFalse(self.lobby.view(players[8], self.clock.now)["full"])
        self.say(players[8], "dropin")
        self.assertEqual(players[8].phase, "connecting")

    def test_eight_player_game_over_stats_card_accepts_all_eight_players(self):
        self.lobby = Lobby(self.clock, max_players=8)
        self.tick()
        players = [self.join(f"P{i}") for i in range(1, 9)]
        for member in players[1:]:
            self.say(member, "ready")
        self.say(players[0], "start")
        self.say(players[0], "start")
        for member in players:
            self.keep_alive(*players)
            self.wait(CHAIN_GAP + 0.5, *players)
            if member.phase == "connecting":
                self.say(member, state="playing", connected=True)
        self.assertTrue(all(member.phase == "playing" for member in players))
        stats = [
            {"name": f"P{i}", "rounds": 3, "kills": 10 + i, "downs": i % 2, "revives": 1, "points": 1000 * i}
            for i in range(1, 9)
        ]
        self.say(players[0], state="playing", connected=True,
                 game_over={"kind": "over", "round": 3, "stats": stats, "expected": 8})
        last = self.lobby.view(players[0], self.clock.now)["last_match"]
        self.assertIsNotNone(last)
        self.assertEqual(len(last["players"]), 8)
        self.assertEqual(last["players"][0]["name"], "P8")
        self.assertEqual(last["players"][-1]["name"], "P1")

    def test_drop_in_with_no_release_connects_straight_away(self):
        alice, bob = self.join("Alice"), self.join("Bob")
        self.say(alice, "start"); self.say(alice, "start")
        self.say(alice, state="playing", connected=True)
        self.tick(10)
        self.keep_alive(alice, bob)
        self.say(bob, "dropin")
        self.assertEqual(bob.phase, "connecting")
        self.assertFalse(bob.first)

    def test_outsiders_on_the_server_mean_a_match_is_running(self):
        alice = self.join("Alice")
        self.tick(status={**READY, "players": ["Zed"], "player_count": 1})
        view = self.lobby.view(alice, self.clock.now)
        self.assertTrue(view["match_running"])
        self.assertEqual(view["outside"], ["Zed"])
        self.say(alice, "dropin")
        self.assertEqual(alice.phase, "connecting")
        self.assertFalse(alice.first)

    def test_reload_and_disconnect_return_to_gathering_with_ready_cleared(self):
        alice = self.join("Alice")
        self.say(alice, "start"); self.say(alice, "start")
        self.say(alice, state="playing", connected=True)
        self.say(alice, fresh=True, state="gathering")
        self.assertEqual((alice.phase, alice.ready), ("gathering", False))
        self.assertFalse(self.lobby.match_running())

    def test_game_from_before_a_server_restart_counts_as_disconnected(self):
        alice = self.join("Alice")
        self.say(alice, "start"); self.say(alice, "start")
        self.say(alice, state="playing", connected=True)
        self.tick(1, status={**READY, "run": "run-b"})
        self.say(alice, state="playing", connected=True, run="run-a")
        self.assertEqual(alice.phase, "gathering")

    def test_released_browser_that_never_starts_goes_back_to_gathering(self):
        alice = self.join("Alice")
        self.say(alice, "start"); self.say(alice, "start")
        self.wait(5, alice)
        self.say(alice, state="gathering")
        self.assertEqual(alice.phase, "connecting")
        self.wait(6, alice)
        self.say(alice, state="gathering")
        self.assertEqual(alice.phase, "gathering")

    def test_rejoin_after_auth_restart_keeps_a_player_in_the_game(self):
        alice = self.join("Alice")
        self.say(alice, state="playing", connected=True, run="run-a", fresh=True)
        self.assertEqual(alice.phase, "playing")
        self.assertTrue(self.lobby.match_running())




GAME_OVER = {"kind": "over", "round": 7, "stats": [
    {"name": "Alice", "rounds": 7, "kills": 40, "downs": 2, "revives": 1, "points": 5200},
    {"name": "Bob", "rounds": 6, "kills": 55, "downs": 3, "revives": 0, "points": 6100},
]}


class GameOverRules(unittest.TestCase):
    """.scratch/game-over/issues/0[5-7]*.md"""

    def setUp(self):
        self.wall = Clock()
        self.clock = Clock()
        self.lobby = Lobby(self.clock, wall=self.wall)
        self.status = {**READY, "probed": self.wall.now}
        self.tick()

    def tick(self, seconds: float = 0.0, status: dict | None = None):
        self.wall.now += seconds
        LobbyRules.tick(self, seconds, status)

    join, say, keep_alive, wait = LobbyRules.join, LobbyRules.say, LobbyRules.keep_alive, LobbyRules.wait

    def start_match(self, *members):
        for m in members[1:]:
            self.say(m, "ready")
        self.say(members[0], "start")
        self.say(members[0], "start")          # skip the countdown
        for m in members:
            self.keep_alive(*members)
            self.wait(CHAIN_GAP + 0.5, *members)
            if m.phase == "connecting":
                self.say(m, state="playing", connected=True)
        self.assertTrue(all(m.phase == "playing" for m in members))
        # The server now lists them (probed before Game Over).
        self.tick(status={**READY, "players": [m.name for m in members], "player_count": len(members), "probed": self.wall.now})

    def test_game_over_ends_the_match_at_once_despite_the_stale_list(self):
        alice, bob = self.join("Alice"), self.join("Bob")
        self.start_match(alice, bob)
        self.wait(60, alice, bob)
        self.say(alice, state="playing", connected=True, game_over=GAME_OVER)
        self.assertEqual((alice.phase, bob.phase), ("gathering", "gathering"))
        self.assertFalse(alice.ready or bob.ready)
        view = self.lobby.view(alice, self.clock.now)
        self.assertFalse(view["match_running"])          # the stale list (2 players) is ignored
        self.assertTrue(view["you"]["ended"])
        card = view["last_match"]
        self.assertEqual((card["kind"], card["round"]), ("over", 7))
        self.assertAlmostEqual(card["length"], 60, delta=5)
        self.assertEqual([p["name"] for p in card["players"]], ["Bob", "Alice"])   # by points
        # Bob's own (late) game over check-in and old in-game check-ins change nothing.
        self.say(bob, state="playing", connected=True, game_over={**GAME_OVER, "round": 99})
        self.assertEqual(self.lobby.last_match["round"], 7)
        self.assertEqual(bob.phase, "gathering")
        # Pages reload (fresh); Start now works right away; the card goes with the countdown.
        self.say(alice, fresh=True, state="gathering")
        self.say(bob, fresh=True, state="gathering")
        self.assertFalse(alice.ended)
        self.say(alice, "start")
        self.assertIsNotNone(self.lobby.countdown_end)
        self.assertIsNone(self.lobby.view(alice, self.clock.now)["last_match"])

    def test_server_list_counts_again_once_probed_after_the_players_left(self):
        alice = self.join("Alice")
        self.start_match(alice)
        self.say(alice, state="playing", connected=True, game_over=GAME_OVER)
        self.tick(2, status={**READY, "players": ["Alice", "Zed"], "player_count": 2, "probed": self.wall.now})
        self.assertFalse(self.lobby.match_running())     # probed only 2 s after Game Over
        # A slow page: still in the game (listed) 12 s after Game Over, then reloads.
        self.tick(10)
        self.tick(status={**READY, "players": ["Alice", "Zed"], "player_count": 2, "probed": self.wall.now})
        self.assertFalse(self.lobby.match_running())
        self.say(alice, fresh=True, state="gathering")
        self.tick(1)
        self.tick(status={**READY, "players": ["Alice", "Zed"], "player_count": 2, "probed": self.wall.now})
        self.assertFalse(self.lobby.match_running())     # probed before she could have left
        self.tick(7)
        self.tick(status={**READY, "players": ["Zed"], "player_count": 1, "probed": self.wall.now})
        self.assertTrue(self.lobby.match_running())      # a direct-connect player is still there
        self.assertEqual(self.lobby.outsiders(), ["Zed"])

    def test_delayed_game_over_can_arrive_with_the_fresh_checkin(self):
        alice = self.join("Alice")
        self.start_match(alice)
        release = alice.game_release
        self.say(alice, state="gathering", fresh=True, game_over=GAME_OVER, game_over_release=release)
        self.assertEqual(self.lobby.last_match["round"], 7)
        self.assertFalse(self.lobby.match_running() or alice.ended or alice.ready)
        self.say(alice, state="playing", game_over=GAME_OVER, game_over_release=release)
        self.assertFalse(self.lobby.match_running())
        self.say(alice, "start")
        self.say(alice, "start")
        self.assertEqual(alice.phase, "connecting")
        self.say(alice, state="gathering", fresh=True, game_over=GAME_OVER, game_over_release=release)
        self.assertIsNone(self.lobby.last_match)
        self.assertEqual(alice.phase, "connecting")

    def test_a_complete_report_fills_the_current_partial_card(self):
        alice, bob = self.join("Alice"), self.join("Bob")
        self.start_match(alice, bob)
        released = (alice.game_release, bob.game_release)
        partial = {**GAME_OVER, "expected": 2, "stats": GAME_OVER["stats"][:1]}
        self.say(alice, state="playing", game_over=partial, game_over_release=released[0])
        card_id = self.lobby.last_match["id"]
        self.assertEqual(len(self.lobby.last_match["players"]), 1)
        self.assertFalse(self.lobby.match_running())
        self.say(bob, state="gathering", fresh=True, game_over={**partial, "stats": GAME_OVER["stats"][1:]},
                 game_over_release=released[1])
        self.assertEqual(self.lobby.last_match["id"], card_id)
        self.assertEqual([p["name"] for p in self.lobby.last_match["players"]], ["Bob", "Alice"])

    def test_a_stalled_resume_releases_its_slot(self):
        alice = self.join("Alice")
        self.say(alice, "start")
        self.say(alice, "start")
        self.assertEqual(alice.phase, "connecting")
        for _ in range(int(RESUME_TIMEOUT)):
            self.tick(1)
            self.say(alice, state="resuming", files="downloading")
        self.assertEqual(alice.phase, "gathering")
        self.assertFalse(self.lobby.match_running() or alice.ready)

    def test_a_queued_page_may_take_15_s_to_load_once_released(self):
        self.lobby = Lobby(self.clock, max_players=2)
        self.tick()
        alice, bob = self.join("Alice"), self.join("Bob")
        self.say(bob, "ready")
        self.say(alice, "start")
        self.say(alice, "start")
        self.assertEqual((alice.phase, bob.phase), ("connecting", "line"))
        self.say(bob, state="resuming", files="downloading")      # Bob's page reloads while he is queued
        self.say(alice, state="playing", connected=True)
        self.tick(CHAIN_GAP)
        self.assertEqual(bob.phase, "connecting")
        for _ in range(15):
            self.tick(1)
            self.keep_alive(alice)
            self.say(bob, state="resuming", files="downloading")
        self.assertEqual(bob.phase, "connecting")
        self.say(bob, state="playing", files="done", connected=True)
        self.assertEqual(bob.phase, "playing")

    def test_a_queued_page_that_freezes_while_reloading_keeps_its_place(self):
        alice, bob, cara = self.join("Alice"), self.join("Bob"), self.join("Cara")
        for member in (bob, cara):
            self.say(member, "ready")
        self.say(alice, "start")
        self.say(alice, "start")
        self.assertEqual((alice.phase, bob.phase, cara.phase), ("connecting", "line", "line"))
        self.say(bob, state="resuming")                           # Bob's page reloads, then can't check in
        self.say(cara, state="gathering")                         # Cara's page didn't have to: her tab closes
        self.tick(DROP_AFTER + 3)
        self.keep_alive(alice)
        self.assertNotIn(cara.token, self.lobby.members)
        self.assertEqual((bob.phase, self.lobby.line), ("line", [bob.token]))
        self.say(alice, state="playing", connected=True)
        self.assertEqual(bob.phase, "connecting")
        self.tick(START_TIMEOUT + 1)                              # released while still frozen
        self.say(bob, state="resuming")
        self.assertEqual(bob.phase, "connecting")
        self.say(bob, state="playing", connected=True)
        self.assertEqual(bob.phase, "playing")

    def test_a_queued_page_that_never_returns_from_its_reload_is_dropped(self):
        alice, bob = self.join("Alice"), self.join("Bob")
        self.say(bob, "ready")
        self.say(alice, "start")
        self.say(alice, "start")
        self.say(bob, state="resuming")
        self.say(alice, state="connecting", connected=True)
        self.wait(DROP_CONNECTING - 1, alice)
        self.assertIn(bob.token, self.lobby.members)
        self.wait(2, alice)
        self.assertNotIn(bob.token, self.lobby.members)
        self.assertEqual(self.lobby.line, [])

    def test_failed_files_give_up_a_place_in_the_line_or_an_unstarted_game(self):
        alice, bob, cara = self.join("Alice"), self.join("Bob"), self.join("Cara")
        for member in (bob, cara):
            self.say(member, "ready")
        self.say(alice, "start")
        self.say(alice, "start")
        self.assertEqual((alice.phase, bob.phase, cara.phase), ("connecting", "line", "line"))
        self.say(bob, state="gathering", files="failed")
        self.assertEqual((bob.phase, bob.ready, self.lobby.line), ("gathering", False, [cara.token]))
        self.say(alice, state="resuming", files="failed")
        self.assertEqual((alice.phase, alice.ready), ("gathering", False))
        self.tick(CHAIN_GAP)
        self.assertEqual(cara.phase, "connecting")                # nobody waits for them
        self.say(cara, state="playing", files="failed", connected=True)
        self.assertEqual(cara.phase, "playing")                   # a game that runs has its files

    def test_late_reattachment_cannot_reopen_an_ended_match(self):
        match = "ab0123456789abcd"
        alice, bob = self.join("Alice"), self.join("Bob")
        left, right = "1111111111111111", "2222222222222222"
        self.say(alice, state="playing", game_match=match, game_release=left)
        self.say(alice, state="playing", game_over={**GAME_OVER, "expected": 2, "stats": GAME_OVER["stats"][:1]},
                 game_match=match, game_over_release=left)
        self.say(bob, state="playing", fresh=True, game_match=match, game_release=right)
        self.assertFalse(self.lobby.match_running())
        self.say(bob, state="gathering", fresh=True,
                 game_over={**GAME_OVER, "expected": 2, "stats": GAME_OVER["stats"][1:]},
                 game_match=match, game_over_release=right)
        self.assertEqual(self.lobby.last_match["id"], match)
        self.assertEqual(len(self.lobby.last_match["players"]), 2)
        self.say(alice, state="gathering", fresh=True)
        self.start_match(alice)
        new_match = alice.match_id
        self.say(bob, state="playing", fresh=True, game_match=match, game_release=right)
        self.say(bob, state="gathering", fresh=True, game_over=GAME_OVER,
                 game_match=match, game_over_release=right)
        self.assertEqual(alice.match_id, new_match)
        self.assertEqual(alice.phase, "playing")
        self.assertIsNone(self.lobby.last_match)

    def test_legacy_reconnect_is_kept_out_of_the_next_match(self):
        alice, bob = self.join("Alice"), self.join("Bob")
        self.start_match(alice)
        self.say(alice, state="playing", game_over={**GAME_OVER, "expected": 2, "stats": GAME_OVER["stats"][:1]})
        card_id = self.lobby.last_match["id"]
        self.say(bob, state="playing", fresh=True, game_release="2222222222222222")
        self.assertFalse(self.lobby.match_running())
        self.say(bob, state="gathering", fresh=True, game_over=GAME_OVER, game_over_release="2222222222222222")
        self.assertEqual(self.lobby.last_match["id"], card_id)
        self.assertEqual(len(self.lobby.last_match["players"]), 1)
        self.say(alice, state="gathering", fresh=True)
        self.start_match(alice)
        self.say(bob, state="playing", fresh=True, game_release="2222222222222222")
        self.say(bob, state="gathering", fresh=True, game_over=GAME_OVER, game_over_release="2222222222222222")
        self.assertEqual(alice.phase, "playing")
        self.assertIsNone(self.lobby.last_match)

    def test_legacy_reconnect_after_a_new_server_run_can_play(self):
        alice = self.join("Alice")
        self.start_match(alice)
        self.say(alice, state="playing", game_over=GAME_OVER)
        self.tick(status={**READY, "run": "new-run"})
        self.say(alice, state="playing", fresh=True, run="new-run", game_release="1111111111111111")
        self.assertEqual(alice.phase, "playing")
        self.assertFalse(alice.ended)

    def test_legacy_retry_keeps_a_known_card_association(self):
        alice = self.join("Alice")
        self.say(alice, state="playing", game_release="1111111111111111")
        self.say(alice, state="playing", game_over={**GAME_OVER, "expected": 2, "stats": GAME_OVER["stats"][:1]})
        association = alice.ended_card
        self.say(alice, state="playing", fresh=True, game_release="1111111111111111")
        self.assertEqual(alice.ended_card, association)

    def test_line_and_automatic_joins_at_game_over(self):
        alice, bob, cara, dana = self.join("Alice"), self.join("Bob"), self.join("Cara"), self.join("Dana", files="downloading")
        self.start_match(alice)
        self.keep_alive(alice, bob, cara, dana)
        self.say(bob, "dropin")
        self.say(dana, "ready")
        self.lobby.members[dana.token].autojoin = True
        cara.ready = True
        cara.phase, cara.via = "line", "auto"
        self.lobby.line.append(cara.token)
        self.say(alice, state="playing", connected=True, game_over=GAME_OVER)
        self.assertEqual([m.phase for m in (alice, bob, cara, dana)], ["gathering"] * 4)
        self.assertEqual([m.ready for m in (alice, bob, cara, dana)], [False, False, True, True])
        self.assertFalse(dana.autojoin)
        self.assertEqual(self.lobby.line, [])
        self.assertFalse(self.lobby.match_running())

    def test_a_malformed_or_stale_game_over_is_ignored(self):
        alice = self.join("Alice")
        self.start_match(alice)
        for bad in ({"kind": "won", "round": 3, "stats": []}, {"kind": "over", "round": -1, "stats": []}, "x"):
            self.say(alice, state="playing", connected=True, game_over=bad)
            self.assertEqual(alice.phase, "playing")
        self.say(alice, state="playing", connected=True, run="old-run", game_over=GAME_OVER)
        self.assertIsNone(self.lobby.last_match)

    def test_a_bad_stats_row_is_left_off_the_card(self):
        alice = self.join("Alice")
        self.start_match(alice)
        rows = [{"name": "A", "rounds": "x"}, {"name": "\x07"}, *GAME_OVER["stats"]]
        self.say(alice, state="playing", connected=True, game_over={**GAME_OVER, "stats": rows})
        self.assertEqual(alice.phase, "gathering")
        self.assertEqual([p["name"] for p in self.lobby.last_match["players"]], ["Bob", "Alice"])

    def test_a_player_released_but_not_started_at_game_over_is_not_stuck(self):
        alice, bob = self.join("Alice"), self.join("Bob")
        self.start_match(alice)
        self.keep_alive(alice, bob)
        self.wait(CHAIN_GAP + 0.5, alice, bob)
        self.say(bob, "dropin")
        self.assertEqual(bob.phase, "connecting")       # released, browser hasn't started yet
        self.say(alice, state="playing", connected=True, game_over=GAME_OVER)
        self.assertTrue(bob.ended)
        self.say(bob, state="gathering", run="")         # its next poll: never started a game
        self.assertFalse(bob.ended)
        self.say(alice, fresh=True, state="gathering")
        self.tick(9)
        self.keep_alive(alice, bob)
        self.tick(status={**READY, "players": ["Zed"], "player_count": 1, "probed": self.wall.now})
        self.assertEqual(self.lobby.outsiders(), ["Zed"])  # the list counts again


class ReadinessPlayers(unittest.TestCase):
    def test_player_lines_parse_and_map_only_from_serverinfo(self):
        reply = ('����n\\maxclients\\8\\map\\dung3on\\mapname_pretty\\Dung3on\n'
                 '3 0 4 61 "Alice" "" 0 0\n12 0 0 9999 "map=ndu" "" 0 0\n\x00')
        self.assertEqual(parse_status_reply(reply.encode(), "dung3on"), ["Alice", "map=ndu"])


class LobbyEndpoint(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.readiness = Path(self.temp.name) / "readiness.json"
        self.readiness.write_text(json.dumps({
            "state": "ready", "invocation_id": "inv-1", "updated": 4102444800, "map_loaded": True,
            "fteqw_upgrade": True, "map": "ndu", "map_title": "Nacht der Untoten", "players": ["Zed"], "player_count": 1,
        }))
        self.clock = Clock()
        self.app = create_app({
            "TESTING": True, "SECRET_KEY": "lobby-test", "PLAYER_PASSWORD_HASH": fixture_hash("pw"),
            "PUBLIC_ORIGINS": ("https://nzp.example",), "READINESS_FILE": str(self.readiness), "READINESS_MAX_AGE": 1e12,
            "GAME_STATE": lambda: {"ActiveState": "active", "SubState": "running", "InvocationID": "inv-1", "Result": "success"},
            "LOBBY_CLOCK": self.clock, "MAPS_PK3": str(Path(self.temp.name) / "missing.pk3"),
        })
        self.client = self.app.test_client()
        with self.client.session_transaction() as sess:
            sess["authenticated"] = True
            sess.permanent = True

    def tearDown(self):
        self.temp.cleanup()

    def post(self, body, origin="https://nzp.example"):
        headers = {"Origin": origin} if origin else {}
        return self.client.post("/api/lobby", json=body, headers=headers)

    def test_requires_session_and_exact_origin(self):
        self.assertEqual(self.post({"op": "peek"}, origin=None).status_code, 403)
        self.assertEqual(self.post({"op": "peek"}, origin="https://evil.example").status_code, 403)
        anon = self.app.test_client()
        self.assertEqual(anon.post("/api/lobby", json={"op": "peek"}, headers={"Origin": "https://nzp.example"}).status_code, 401)

    def test_join_checkin_and_unknown_member(self):
        joined = self.post({"op": "join", "name": "Alice", "report": {"files": "downloading", "state": "gathering"}}).get_json()
        token = joined["token"]
        self.assertEqual(joined["lobby"]["you"]["name"], "Alice")
        self.assertEqual(joined["lobby"]["outside"], ["Zed"])
        self.assertTrue(joined["lobby"]["match_running"])
        self.assertNotIn("run", joined["status"])
        self.assertEqual(joined["status"]["player_count"], 1)
        self.assertEqual(joined["map"]["name"], "ndu")
        taken = self.post({"op": "join", "name": "ALICE"}).get_json()
        self.assertEqual(taken["error"], "name_taken")
        self.assertNotIn("token", taken)
        checked = self.post({"op": "checkin", "token": token, "report": {"files": "done", "state": "gathering"}}).get_json()
        self.assertEqual(checked["lobby"]["members"][0]["files"], "done")
        gone = self.post({"op": "checkin", "token": "nope"})
        self.assertEqual(gone.status_code, 409)
        self.assertEqual(gone.get_json()["error"], "unknown_member")

    def test_targeted_drop_in_can_only_rejoin_the_same_match(self):
        run = hashlib.sha256(b"inv-1").hexdigest()[:12]
        match = "aaaaaaaaaaaaaaaa"
        release = "1111111111111111"

        def playing(name, match_id):
            return self.post({"op": "join", "name": name, "report": {
                "state": "playing", "run": run, "game_match": match_id,
                "game_release": release, "files": "done",
            }}).get_json()

        host = playing("Alice", match)
        remote = playing("Bob", match)

        def reconnect(match_id):
            return self.post({"op": "dropin", "token": remote["token"], "match": match_id,
                              "report": {"state": "gathering", "fresh": True, "files": "done"}}).get_json()

        rejoined = reconnect(match)
        self.assertIsNone(rejoined["error"])
        self.assertEqual(rejoined["lobby"]["you"]["match"], match)

        ended = self.post({"op": "checkin", "token": host["token"], "report": {
            "state": "playing", "run": run, "game_match": match, "game_release": release,
            "game_over": GAME_OVER, "game_over_release": release,
        }}).get_json()
        self.assertTrue(ended["game_over_ack"])
        self.assertEqual(reconnect(match)["error"], "match_ended")
        playing("Cara", "bbbbbbbbbbbbbbbb")
        stale = reconnect(match)
        self.assertEqual(stale["error"], "match_ended")
        self.assertEqual(stale["lobby"]["you"]["phase"], "gathering")
        self.assertTrue(stale["lobby"]["match_running"])

    def test_targeted_drop_in_does_not_count_its_own_stale_server_presence(self):
        readiness = json.loads(self.readiness.read_text())
        self.readiness.write_text(json.dumps({**readiness, "players": ["Bob"]}))
        run = hashlib.sha256(b"inv-1").hexdigest()[:12]
        match = "aaaaaaaaaaaaaaaa"
        remote = self.post({"op": "join", "name": "Bob", "report": {
            "state": "playing", "run": run, "game_match": match,
            "game_release": "1111111111111111", "files": "done",
        }}).get_json()
        attempted = self.post({"op": "dropin", "token": remote["token"], "match": match,
                               "report": {"state": "gathering", "fresh": True, "files": "done"}}).get_json()
        self.assertEqual(attempted["error"], "match_ended")
        self.assertEqual(attempted["lobby"]["you"]["phase"], "gathering")


    def test_status_endpoint_passes_players_through(self):
        status = self.client.get("/api/status").get_json()
        self.assertEqual(status["players"], ["Zed"])
        self.assertNotIn("run", status)

    def test_lost_join_response_can_retry_even_when_reattachment_is_refused(self):
        run = hashlib.sha256(b"inv-1").hexdigest()[:12]
        def join(name, match, release):
            return self.post({"op": "join", "name": name, "report": {
                "fresh": True, "state": "playing", "run": run, "game_match": match,
                "game_release": release, "files": "done",
            }}).get_json()

        join("Alice", "aaaaaaaaaaaaaaaa", "1111111111111111")
        first = join("Bob", "bbbbbbbbbbbbbbbb", "2222222222222222")
        self.assertEqual(first["lobby"]["you"]["phase"], "gathering")
        retry = join("Bob", "bbbbbbbbbbbbbbbb", "2222222222222222")
        self.assertEqual(retry["token"], first["token"])
        old = {"op": "join", "name": "Cara", "report": {"run": "old-run", "state": "playing",
               "game_match": "cccccccccccccccc", "game_release": "3333333333333333"}}
        first_old = self.post(old).get_json()
        self.assertEqual(first_old["lobby"]["you"]["phase"], "gathering")
        self.assertEqual(self.post(old).get_json()["token"], first_old["token"])

    def test_game_over_from_reattached_member_survives_a_delayed_checkin(self):
        readiness = json.loads(self.readiness.read_text())
        self.readiness.write_text(json.dumps({**readiness, "updated": int(time.time())}))
        run = hashlib.sha256(b"inv-1").hexdigest()[:12]
        release = "1234567890abcdef"
        joined = self.post({"op": "join", "name": "Alice", "report": {
            "fresh": True, "state": "playing", "run": run, "game_release": release, "files": "done",
        }}).get_json()
        self.assertEqual(joined["lobby"]["you"]["release"], release)
        self.assertEqual(joined["lobby"]["you"]["phase"], "playing")
        retry = self.post({"op": "join", "name": "Alice", "report": {
            "state": "playing", "run": run, "game_release": release, "files": "done",
        }}).get_json()
        self.assertEqual(retry["token"], joined["token"])
        self.clock.now += DROP_AFTER + 1
        ended = self.post({"op": "checkin", "token": joined["token"], "report": {
            "fresh": True, "state": "gathering", "run": run, "game_over": GAME_OVER, "game_over_release": release,
        }}).get_json()
        self.assertTrue(ended["game_over_ack"])
        self.assertFalse(ended["lobby"]["match_running"])
        self.assertEqual(ended["lobby"]["last_match"]["round"], 7)
        self.assertTrue(ended["lobby"]["you"]["host"])

    def test_map_picture_needs_session_and_known_map(self):
        self.assertEqual(self.client.get("/api/lobby/map/ndu.png").status_code, 404)
        self.assertEqual(self.client.get("/api/lobby/map/..%2fx.png").status_code, 404)
        anon = self.app.test_client()
        self.assertEqual(anon.get("/api/lobby/map/ndu.png").status_code, 401)


class LobbyRestartEndpoint(unittest.TestCase):
    """A game restart the Lobby asked for (map preparation) versus an Owner stop or a crash,
    seen through the authenticated Lobby API with a controlled clock and supervisor files.
    Each test first settles the upcoming map (the Host picks the map already running and the
    supervisor confirms it), so a start signal leads straight to the Countdown."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.readiness = Path(self.temp.name) / "readiness.json"
        self.state: dict[str, str] = {}
        self.clock = Clock()
        self.app = create_app({
            "TESTING": True, "SECRET_KEY": "lobby-test", "PLAYER_PASSWORD_HASH": fixture_hash("pw"),
            "PUBLIC_ORIGINS": ("https://nzp.example",), "READINESS_FILE": str(self.readiness), "READINESS_MAX_AGE": 1e12,
            "GAME_STATE": lambda: dict(self.state), "STATUS_CACHE_SECONDS": 0.0,
            "LOBBY_CLOCK": self.clock, "MAPS_PK3": str(Path(self.temp.name) / "game.pk3"),
            "PREPARE_MAP": self.prepare,
        })
        make_pk3(Path(self.temp.name) / "game.pk3")
        self.requests: list[dict] = []
        self.client = self.app.test_client()
        with self.client.session_transaction() as sess:
            sess["authenticated"] = True
            sess.permanent = True
        self.server("ready", "inv-1")
        self.tokens: dict[str, str] = {}

    def tearDown(self):
        self.temp.cleanup()

    def prepare(self, payload):
        self.requests.append(dict(payload))
        return {"ok": True, "outcome": "reused"}

    def map_settled(self):
        """The Host picks the running map for the upcoming Match and the supervisor confirms it."""
        self.say(next(iter(self.tokens)), "choose", map="ndu")
        self.server("ready", "inv-1")

    def server(self, state: str, invocation: str) -> None:
        """What the supervisor publishes: ready, stopping, stopped, starting (a new run) or failed,
        bound to the latest preparation request."""
        active = {"ready": "active", "stopping": "deactivating", "stopped": "inactive",
                  "starting": "activating", "failed": "failed"}[state]
        self.state = {"ActiveState": active, "SubState": "running", "InvocationID": invocation,
                      "Result": "start-limit-hit" if state == "failed" else "success"}
        self.readiness.write_text(json.dumps({
            "state": "ready" if state == "ready" else "starting", "invocation_id": invocation, "updated": 4102444800,
            "map_loaded": state == "ready", "fteqw_upgrade": state == "ready", "map": "ndu",
            "map_title": "Nacht der Untoten", "players": [], "player_count": 0,
            **({"selection": self.requests[-1]["selection"], "attempt": self.requests[-1]["attempt"]} if self.requests else {}),
        }))

    def post(self, body):
        return self.client.post("/api/lobby", json=body, headers={"Origin": "https://nzp.example"}).get_json()

    def join(self, name):
        reply = self.post({"op": "join", "name": name, "report": {"files": "done", "state": "gathering"}})
        self.tokens[name] = reply["token"]
        return reply["lobby"]

    def say(self, name, op="checkin", **extra):
        return self.post({"op": op, "token": self.tokens[name], "report": {"files": "done", "state": "gathering"},
                          **extra})["lobby"]

    def everyone_checks_in(self, seconds=0.0):
        self.clock.now += seconds
        return {name: self.say(name) for name in self.tokens}

    def lobby_restarts_the_game(self):
        lobby = self.app.extensions["nzp_lobby"]
        with lobby.lock:
            lobby.expect_restart()

    def roster(self, view):
        return [(m["name"], m["host"], m["ready"], m["phase"]) for m in view["members"]]


    def test_a_restart_the_lobby_asked_for_keeps_places_ready_and_the_countdown(self):
        self.join("Alice"); self.join("Bob")
        self.map_settled()
        self.say("Alice", "ready")
        started = self.say("Bob", "ready")
        self.assertEqual(started["countdown"], COUNTDOWN)
        before = self.roster(started)
        self.everyone_checks_in(1)

        self.lobby_restarts_the_game()
        for state, invocation in (("stopping", "inv-1"), ("starting", "inv-2")):
            self.server(state, invocation)
            seen = self.everyone_checks_in(0.5)
            for view in seen.values():
                self.assertEqual(self.roster(view), before)
                self.assertIsNone(view["notice"])
                self.assertIsNotNone(view["countdown"])
        self.server("ready", "inv-2")
        back = self.everyone_checks_in(0.5)["Alice"]
        self.assertEqual(self.roster(back), before)
        self.assertIsNone(back["notice"])
        self.assertEqual(back["countdown"], COUNTDOWN - 2.5)   # the original deadline, not a fresh Countdown
        released = self.everyone_checks_in(COUNTDOWN - 2.5)
        self.assertTrue(released["Alice"]["you"]["go"])
        self.assertEqual(released["Bob"]["you"]["phase"], "line")

    def test_a_restart_finished_between_check_ins_still_counts_as_requested(self):
        self.join("Alice")
        self.map_settled()
        self.say("Alice", "ready")
        self.lobby_restarts_the_game()
        self.server("ready", "inv-2")
        view = self.everyone_checks_in(1)["Alice"]
        self.assertIsNone(view["notice"])
        self.assertEqual(view["countdown"], COUNTDOWN - 1)

    def test_host_start_now_survives_a_requested_restart(self):
        self.join("Alice"); self.join("Bob"); self.join("Cara")
        self.map_settled()
        self.say("Bob", "ready")
        started = self.say("Alice", "start")
        self.assertEqual(started["countdown"], COUNTDOWN)
        before = self.roster(started)
        self.lobby_restarts_the_game()
        self.server("stopping", "inv-1")
        self.everyone_checks_in(1)
        self.server("starting", "inv-2")
        held = self.everyone_checks_in(1)["Cara"]
        self.assertEqual(self.roster(held), before)
        self.assertEqual(held["countdown"], COUNTDOWN - 2)
        self.server("ready", "inv-2")
        released = self.everyone_checks_in(COUNTDOWN)
        self.assertTrue(released["Alice"]["you"]["go"])
        self.assertEqual(released["Bob"]["you"]["phase"], "line")
        self.assertEqual(released["Cara"]["you"]["phase"], "gathering")
        self.assertFalse(released["Cara"]["you"]["ready"])

    def test_turning_ready_off_during_a_requested_restart_cancels_the_start(self):
        for start in ("ready", "start"):
            with self.subTest(start=start):
                self.setUp()
                self.join("Alice"); self.join("Bob")
                self.map_settled()
                self.say("Bob", "ready")
                self.say("Alice", start)
                self.lobby_restarts_the_game()
                self.server("starting", "inv-2")
                self.everyone_checks_in(1)
                cancelled = self.say("Bob", "unready")
                self.assertIsNone(cancelled["countdown"])
                self.server("ready", "inv-2")
                after = self.everyone_checks_in(COUNTDOWN + 1)["Alice"]
                self.assertIsNone(after["countdown"])
                self.assertEqual(after["you"]["phase"], "gathering")
                self.assertEqual(self.roster(after), [("Alice", True, True, "gathering"), ("Bob", False, False, "gathering")])
                self.tearDown()

    def test_a_ready_player_turning_ready_off_cancels_a_host_start_now(self):
        self.join("Alice"); self.join("Bob"); self.join("Cara")
        self.map_settled()
        self.say("Bob", "ready")
        self.assertEqual(self.say("Alice", "start")["countdown"], COUNTDOWN)
        self.assertEqual(self.join("Dan")["countdown"], COUNTDOWN)   # a newcomer doesn't cancel Start now
        self.assertIsNone(self.say("Bob", "unready")["countdown"])
        self.assertIsNone(self.everyone_checks_in(COUNTDOWN + 1)["Alice"]["countdown"])

    def test_a_newcomer_during_a_requested_restart_cancels_only_an_everyone_ready_start(self):
        for start, kept in (("ready", False), ("start", True)):
            with self.subTest(start=start):
                self.setUp()
                self.join("Alice"); self.join("Bob")
                self.map_settled()
                self.say("Bob", "ready")
                self.say("Alice", start)
                self.lobby_restarts_the_game()
                self.server("starting", "inv-2")
                self.everyone_checks_in(1)
                arrived = self.join("Cara")
                self.assertEqual(arrived["countdown"] is not None, kept)
                self.tearDown()

    def test_an_owner_stop_or_a_crash_still_calls_off_the_countdown(self):
        stops = {
            "owner stop": [("stopping", "inv-1"), ("stopped", "inv-1"), ("starting", "inv-2")],
            "crash": [("starting", "inv-1"), ("starting", "inv-2")],
            "restart between check-ins": [("ready", "inv-2")],
        }
        for requested in (False, True):
            for kind, states in stops.items():
                if requested and kind != "owner stop":
                    continue
                with self.subTest(kind=kind, requested=requested):
                    self.setUp()
                    self.join("Alice"); self.join("Bob"); self.join("Cara")
                    self.map_settled()
                    self.say("Bob", "ready")
                    started = self.say("Alice", "start")
                    before = self.roster(started)
                    if requested:
                        self.lobby_restarts_the_game()
                    for state, invocation in states:
                        self.server(state, invocation)
                        seen = self.everyone_checks_in(1)["Bob"]
                    self.assertIsNone(seen["countdown"])
                    self.assertIn("Countdown called off", seen["notice"])
                    self.assertEqual(self.roster(seen), before)
                    self.server("ready", "inv-2")
                    back = self.everyone_checks_in(COUNTDOWN + 1)["Bob"]
                    self.assertIsNone(back["countdown"])          # the Host's Start now was called off
                    self.assertEqual(back["you"]["phase"], "gathering")
                    self.assertEqual(self.roster(back), before)
                    self.tearDown()

    def test_a_failed_requested_restart_calls_off_the_countdown(self):
        self.join("Alice")
        self.map_settled()
        self.say("Alice", "ready")
        self.lobby_restarts_the_game()
        self.server("stopping", "inv-1")
        self.everyone_checks_in(1)
        self.server("failed", "inv-1")          # a start-limit refusal makes no new run
        failed = self.everyone_checks_in(1)["Alice"]
        self.assertIsNone(failed["countdown"])
        self.assertIn("Countdown called off: the server stopped", failed["notice"])
        self.assertTrue(failed["you"]["ready"])


class Picks:
    """The Lobby's randomness, scripted: which two maps a ballot offers and how a tie breaks.
    Unscripted, a ballot offers the first two catalogue maps and a tie goes to the first."""

    def __init__(self):
        self.pairs: list[tuple[str, str]] = []
        self.ties: list[str] = []
        self.tied: list[list[str]] = []    # every tie the Lobby broke, as offered

    def sample(self, population, k):
        population = list(population)
        pick = list(self.pairs.pop(0)) if self.pairs else population[:k]
        assert len(pick) == k and all(name in population for name in pick), (pick, population)
        return pick

    def choice(self, seq):
        seq = list(seq)
        self.tied.append(seq)
        pick = self.ties.pop(0) if self.ties else seq[0]
        assert pick in seq, (pick, seq)
        return pick


class MapLobbyFixture:
    """The authenticated Lobby API with a controlled clock, scripted randomness, published
    supervisor files and a fake preparation boundary (the player app's lobby socket)."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        base = Path(self.temp.name)
        make_pk3(base / "game.pk3")
        self.readiness = base / "readiness.json"
        self.state: dict[str, str] = {}
        self.clock = Clock()
        self.requests: list[dict] = []
        self.outcome = "preparing"
        self.picks = Picks()
        self.owner = {"epoch": 4, "choice": "ndu"}   # the supervisor's Owner fence (readiness.json)
        self.app = create_app({
            "TESTING": True, "SECRET_KEY": "lobby-test", "PLAYER_PASSWORD_HASH": fixture_hash("pw"),
            "PUBLIC_ORIGINS": ("https://nzp.example",), "READINESS_FILE": str(self.readiness), "READINESS_MAX_AGE": 1e12,
            "GAME_STATE": lambda: dict(self.state), "STATUS_CACHE_SECONDS": 0.0,
            "LOBBY_CLOCK": self.clock, "MAPS_PK3": str(base / "game.pk3"), "PREPARE_MAP": self.prepare,
            "LOBBY_RANDOM": self.picks,
        })
        self.client = self.app.test_client()
        with self.client.session_transaction() as sess:
            sess["authenticated"] = True
            sess.permanent = True
        self.server("ready", "inv-1", "ndu")
        self.tokens: dict[str, str] = {}

    def tearDown(self):
        self.temp.cleanup()

    def prepare(self, payload):
        """The fake preparation boundary: records the request, answers like the supervisor."""
        self.requests.append(dict(payload))
        if self.outcome == "no-reply":
            raise ControlError("timeout")       # the socket call timed out: delivered or not, nobody knows
        if self.outcome in ("preparing", "reused"):
            return {"ok": True, "outcome": self.outcome}
        return {"ok": False, "error": self.outcome}

    def server(self, state, invocation, name="ndu", selection=None, attempt=None, players=()):
        """What the supervisor publishes for one run: its state, map and the selection it was prepared for."""
        active = {"ready": "active", "stopping": "deactivating", "stopped": "inactive",
                  "starting": "activating", "failed": "failed"}[state]
        self.state = {"ActiveState": active, "SubState": "running", "InvocationID": invocation,
                      "Result": "start-limit-hit" if state == "failed" else "success"}
        evidence = {
            "state": "ready" if state == "ready" else "starting", "invocation_id": invocation, "updated": 4102444800,
            "map_loaded": state == "ready", "fteqw_upgrade": state == "ready", "map": name,
            "map_title": {"ndu": "Nacht der Untoten", "4all": "F4ll"}.get(name, name),
            "players": list(players), "player_count": len(players),
        }
        if selection is not None:
            evidence.update(selection=selection, attempt=attempt)
        evidence["owner"] = dict(self.owner)
        self.readiness.write_text(json.dumps(evidence))

    def prepared(self, invocation, request=None):
        """The supervisor's run on the requested map, bound to the request's selection and attempt."""
        request = request or self.requests[-1]
        self.server("ready", invocation, request["map"], request["selection"], request["attempt"])

    def progress(self, request, state, reason=None):
        """The supervisor's published progress of one preparation request (readiness.json)."""
        evidence = json.loads(self.readiness.read_text())
        evidence["preparation"] = {"map": request["map"], "selection": request["selection"],
                                   "attempt": request["attempt"], "state": state}
        if reason:
            evidence["preparation"]["reason"] = reason
        self.readiness.write_text(json.dumps(evidence))

    def owner_acts(self, choice=None):
        """An Owner start, restart or stop: the supervisor publishes a new fence at once,
        with the Owner's map choice then."""
        self.owner = {"epoch": self.owner["epoch"] + 1, "choice": choice or self.owner["choice"]}
        evidence = json.loads(self.readiness.read_text())
        evidence["owner"] = dict(self.owner)
        evidence.pop("preparation", None)                 # Lobby work is dropped
        self.readiness.write_text(json.dumps(evidence))

    def run_failed(self, invocation, request=None, reason="timeout"):
        """A prepared run that never became ready: the game is failed, the attempt too."""
        request = request or self.requests[-1]
        self.server("failed", invocation, request["map"])
        self.progress(request, "failed", reason)

    def post(self, body):
        return self.client.post("/api/lobby", json=body, headers={"Origin": "https://nzp.example"}).get_json()

    def join(self, name, files="done"):
        reply = self.post({"op": "join", "name": name, "report": {"files": files, "state": "gathering"}})
        self.tokens[name] = reply["token"]
        return reply["lobby"]

    def say(self, name, op="checkin", files="done", **extra):
        return self.post({"op": op, "token": self.tokens[name], "report": {"files": files, "state": "gathering"}, **extra})

    def everyone_checks_in(self, seconds=0.0):
        self.clock.now += seconds
        return {name: self.say(name)["lobby"] for name in self.tokens}

    def choose(self, name, map_name):
        return self.say(name, "choose", map=map_name)

    def roster(self, view):
        return [(m["name"], m["host"], m["ready"], m["phase"]) for m in view["members"]]


class LobbyMapChoiceEndpoint(MapLobbyFixture, unittest.TestCase):
    """The Host picks the next map between Matches; the Countdown waits until the supervisor
    confirms that map for the latest selection on the current server run."""

    def test_the_host_chooses_a_catalogue_map_and_everyone_sees_it_preparing(self):
        self.join("Alice"); self.join("Bob")
        before = self.roster(self.say("Bob", "ready")["lobby"])
        reply = self.choose("Alice", "4all")
        self.assertIsNone(reply["error"])
        self.assertEqual(len(self.requests), 1)
        request = self.requests[0]
        self.assertEqual((request["cmd"], request["map"]), ("prepare", "4all"))
        self.assertRegex(request["selection"], r"^[0-9a-f]{16}$")
        self.assertRegex(request["attempt"], r"^[0-9a-f]{16}$")
        for name, view in self.everyone_checks_in().items():
            self.assertEqual(view["selection"], {"map": "4all", "title": "F4ll", "state": "preparing"}, name)
            self.assertEqual(self.roster(view), before)
        self.assertEqual(len(self.requests), 1)       # check-ins don't send it again

    def test_a_preparation_request_carries_the_owner_fence_it_was_decided_under(self):
        self.join("Alice")
        self.choose("Alice", "4all")
        self.assertEqual(self.requests[-1]["owner"], 4)
        self.assertNotIn("owner", self.say("Alice")["status"])          # the Lobby's own evidence

    def test_only_the_host_chooses_and_the_host_sees_the_catalogue(self):
        alice = self.join("Alice"); bob = self.join("Bob")
        self.assertIsNone(bob.get("maps"))
        host_view = self.say("Alice")["lobby"]
        self.assertEqual({m["name"] for m in host_view["maps"]}, {"ndu", "4all", "fake"})
        self.assertIn({"name": "4all", "title": "F4ll"}, host_view["maps"])
        self.assertEqual(self.choose("Bob", "4all")["error"], "not_allowed")
        self.assertEqual(self.requests, [])
        self.assertIsNone(self.say("Bob")["lobby"]["selection"])

    def test_only_maps_in_the_release_catalogue_can_be_chosen(self):
        self.join("Alice")
        for name in ("missing", "Bad Name", "../ndu", "4all\n", "", None, 4, ["4all"]):
            reply = self.choose("Alice", name)
            self.assertEqual(reply["error"], "unknown_map", name)
            self.assertIsNone(reply["lobby"]["selection"])
        self.assertEqual(self.requests, [])

    def test_the_countdown_waits_for_the_selected_map_on_the_current_run(self):
        self.join("Alice"); self.join("Bob")
        self.choose("Alice", "4all")
        request = self.requests[-1]
        self.say("Alice", "ready")
        before = self.roster(self.say("Bob", "ready")["lobby"])
        not_yet = [
            ("the old map on the old run", lambda: self.server("ready", "inv-1", "ndu")),
            ("the server going down", lambda: self.server("stopping", "inv-1", "ndu")),
            ("the new run still starting", lambda: self.server("starting", "inv-2", "4all")),
            ("the new run on the old map", lambda: self.server("ready", "inv-2", "ndu")),
            ("the right map, no selection", lambda: self.server("ready", "inv-2", "4all")),
            ("the right map for another selection", lambda: self.server("ready", "inv-2", "4all", "0" * 16, request["attempt"])),
            ("the right selection, another attempt", lambda: self.server("ready", "inv-2", "4all", request["selection"], "0" * 16)),
            ("the selection's map, evidence of an old run", lambda: (self.prepared("inv-1"), self.state.update(InvocationID="inv-2"))),
        ]
        for label, publish in not_yet:
            publish()
            for name, view in self.everyone_checks_in(2).items():
                self.assertIsNone(view["countdown"], f"{label} ({name})")
                self.assertEqual((view["selection"] or {}).get("state"), "preparing", label)
                self.assertEqual(self.roster(view), before, label)
                self.assertIsNone(view["notice"], label)
        self.prepared("inv-2")
        started = self.everyone_checks_in(2)
        for view in started.values():
            self.assertEqual(view["countdown"], COUNTDOWN)       # a full Countdown, from confirmation
            self.assertEqual(view["selection"]["state"], "ready")
        released = self.everyone_checks_in(COUNTDOWN)
        self.assertTrue(released["Alice"]["you"]["go"])
        self.assertEqual(released["Bob"]["you"]["phase"], "line")
        self.assertIsNone(released["Bob"]["selection"])           # used by this Match
        self.assertEqual(len(self.requests), 1)

    def test_a_start_acknowledgement_alone_never_starts_the_countdown(self):
        self.join("Alice")
        self.choose("Alice", "4all")
        self.say("Alice", "ready")
        view = self.everyone_checks_in(COUNTDOWN * 3)["Alice"]
        self.assertIsNone(view["countdown"])
        self.assertEqual(view["selection"]["state"], "preparing")
        self.assertFalse(view["waiting_for_server"])

    def test_the_map_already_running_is_reused_without_a_restart(self):
        self.server("ready", "inv-1", "4all")
        self.outcome = "reused"
        self.join("Alice"); self.join("Bob")
        self.say("Bob", "ready")
        self.choose("Alice", "4all")
        self.assertEqual(self.say("Alice", "ready")["lobby"]["countdown"], None)   # not confirmed yet
        self.prepared("inv-1")                                    # the supervisor binds its running map
        started = self.everyone_checks_in(1)["Bob"]
        self.assertEqual(started["countdown"], COUNTDOWN)
        self.assertEqual(started["selection"]["state"], "ready")
        # A later, unrelated restart is not taken for one the Lobby asked for.
        self.server("starting", "inv-2", "4all")
        off = self.everyone_checks_in(1)["Bob"]
        self.assertIsNone(off["countdown"])
        self.assertIn("Countdown called off", off["notice"])

    def test_host_start_now_waits_for_preparation(self):
        self.join("Alice"); self.join("Bob")
        self.choose("Alice", "4all")
        self.server("starting", "inv-2", "4all")
        self.everyone_checks_in(1)
        reply = self.say("Alice", "start")
        self.assertIsNone(reply["error"])
        self.assertIsNone(reply["lobby"]["countdown"])
        self.prepared("inv-2")
        self.assertEqual(self.everyone_checks_in(1)["Bob"]["countdown"], COUNTDOWN)
        released = self.everyone_checks_in(COUNTDOWN)
        self.assertTrue(released["Alice"]["you"]["go"])
        self.assertEqual(released["Bob"]["you"]["phase"], "gathering")

    def test_a_choice_during_the_countdown_keeps_its_deadline_and_waits_when_it_passes(self):
        self.join("Alice"); self.join("Bob"); self.join("Cara", files="downloading")
        self.choose("Alice", "ndu")                             # settled on the map already running
        self.prepared("inv-1")
        for name in ("Alice", "Bob"):
            self.say(name, "ready")
        self.say("Cara", "ready", files="downloading")
        started = self.everyone_checks_in(0)["Alice"]
        self.assertEqual(started["countdown"], COUNTDOWN)
        before = self.roster(started)
        self.clock.now += 1
        chosen = self.choose("Alice", "4all")["lobby"]
        self.assertEqual(chosen["countdown"], COUNTDOWN - 1)     # the original deadline
        self.assertEqual(chosen["selection"]["state"], "preparing")
        self.server("stopping", "inv-1", "ndu")
        self.clock.now += 0.5
        self.say("Cara", files="downloading")
        self.server("starting", "inv-2", "4all")
        self.clock.now += 0.5
        held = self.say("Cara", files="downloading")["lobby"]
        self.assertEqual(held["countdown"], COUNTDOWN - 2)
        self.clock.now += 2                                     # the deadline passes during preparation
        for name in self.tokens:
            waiting = self.say(name, files="downloading" if name == "Cara" else "done")["lobby"]
            self.assertIsNone(waiting["countdown"])
            self.assertEqual(waiting["selection"], {"map": "4all", "title": "F4ll", "state": "waiting"})
            self.assertEqual(self.roster(waiting), before)
            self.assertFalse(waiting["you"]["go"])
            self.assertIsNone(waiting["notice"])
        self.clock.now += 10
        self.prepared("inv-2")
        self.clock.now += 0.5
        alice = self.say("Alice")["lobby"]
        self.assertTrue(alice["you"]["go"])                       # first in the Join line, alone
        self.assertEqual(alice["you"]["phase"], "connecting")
        bob = self.say("Bob")["lobby"]
        self.assertEqual(bob["you"]["phase"], "line")
        cara = self.say("Cara", files="downloading")["lobby"]
        self.assertTrue(cara["you"]["autojoin"])                 # joins by itself once the download finishes
        self.assertEqual([m["host"] for m in alice["members"]], [True, False, False])

    def test_a_refused_preparation_says_why_and_holds_the_start_without_a_new_ballot(self):
        self.join("Alice"); self.join("Bob")
        self.outcome = "start-limit-hit"
        refused = self.choose("Alice", "4all")["lobby"]
        self.assertEqual(refused["selection"], {"map": "4all", "title": "F4ll", "state": "start_limit"})  # Dispatch's start-limit message
        self.say("Alice", "ready"); self.say("Bob", "ready")
        for view in self.everyone_checks_in(COUNTDOWN).values():
            self.assertIsNone(view["countdown"])
            self.assertIsNone(view["ballot"])                    # the upcoming map stays settled
            self.assertEqual(view["selection"]["state"], "start_limit")
        self.assertEqual(len(self.requests), 1)
        self.outcome = "reused"                                  # the Host picks again once a start is free
        self.choose("Alice", "ndu")
        self.prepared("inv-1")
        self.assertEqual(self.everyone_checks_in(1)["Bob"]["countdown"], COUNTDOWN)

    def test_a_start_limit_refusal_keeps_the_choice_and_holds_the_countdown(self):
        self.join("Alice"); self.join("Bob")
        self.say("Bob", "ready")
        self.outcome = "start-limit-hit"
        refused = self.choose("Alice", "4all")["lobby"]
        self.assertEqual(refused["selection"], {"map": "4all", "title": "F4ll", "state": "start_limit"})
        before = self.roster(self.say("Alice", "ready")["lobby"])
        for name, view in self.everyone_checks_in(COUNTDOWN * 2).items():
            self.assertIsNone(view["countdown"], name)              # never on the map still running
            self.assertEqual(view["selection"]["state"], "start_limit", name)
            self.assertEqual(self.roster(view), before, name)
            self.assertFalse(view["you"]["go"], name)
        self.assertEqual(len(self.requests), 1)                     # check-ins don't send it again

    def test_a_failed_preparation_holds_the_join_line_and_keeps_everyone_in_place(self):
        self.join("Alice"); self.join("Bob")
        self.say("Bob", "ready")
        self.choose("Alice", "4all")
        before = self.roster(self.say("Alice", "start")["lobby"])
        self.server("stopping", "inv-1", "ndu")
        self.everyone_checks_in(1)
        self.server("starting", "inv-2", "4all")
        self.everyone_checks_in(1)
        self.run_failed("inv-2")
        for name, view in self.everyone_checks_in(COUNTDOWN * 2).items():
            self.assertEqual(view["selection"], {"map": "4all", "title": "F4ll", "state": "failed"}, name)
            self.assertIsNone(view["countdown"], name)
            self.assertIsNone(view["notice"], name)                  # not an Owner stop or a crash
            self.assertEqual(self.roster(view), before, name)
            self.assertFalse(view["you"]["go"], name)
        self.assertEqual(len(self.requests), 1)                     # no retry by itself

    def test_the_host_retries_a_failed_map_and_a_still_valid_start_signal_is_honoured(self):
        self.join("Alice"); self.join("Bob")
        self.say("Bob", "ready")
        self.choose("Alice", "4all")
        before = self.roster(self.say("Alice", "start")["lobby"])
        self.server("starting", "inv-2", "4all")
        self.everyone_checks_in(1)
        self.run_failed("inv-2")
        failed = self.everyone_checks_in(1)
        first = self.requests[-1]
        self.assertEqual(self.say("Bob", "retry")["error"], "not_allowed")   # the Host's action only
        self.assertEqual(len(self.requests), 1)
        retried = self.say("Alice", "retry")
        self.assertIsNone(retried["error"])
        self.assertEqual(len(self.requests), 2)
        again = self.requests[-1]
        self.assertEqual((again["map"], again["selection"]), (first["map"], first["selection"]))
        self.assertNotEqual(again["attempt"], first["attempt"])              # a distinguishable attempt
        self.server("starting", "inv-3", "4all")
        self.progress(again, "preparing")
        for name, view in self.everyone_checks_in(1).items():
            self.assertEqual(view["selection"]["state"], "preparing", name)
            self.assertEqual(self.roster(view), before, name)
        # The failed attempt's late success cannot complete the retry.
        self.prepared("inv-3", first)
        for name, view in self.everyone_checks_in(2).items():
            self.assertIsNone(view["countdown"], name)
            self.assertEqual(view["selection"]["state"], "preparing", name)
        self.prepared("inv-3", again)
        started = self.everyone_checks_in(1)
        for name, view in started.items():
            self.assertEqual(view["countdown"], COUNTDOWN, name)
            self.assertEqual(view["selection"]["state"], "ready", name)
            self.assertEqual(self.roster(view), before, name)
        released = self.everyone_checks_in(COUNTDOWN)
        self.assertTrue(released["Alice"]["you"]["go"])
        self.assertEqual(released["Bob"]["you"]["phase"], "line")
        self.assertEqual(len(self.requests), 2)

    def test_retry_is_only_for_a_failed_choice(self):
        self.join("Alice")
        self.assertEqual(self.say("Alice", "retry")["error"], "not_allowed")     # nothing chosen
        self.choose("Alice", "4all")
        self.assertEqual(self.say("Alice", "retry")["error"], "not_allowed")     # still preparing
        self.assertEqual(len(self.requests), 1)

    def test_the_latest_choice_wins_even_from_a_to_b_to_a(self):
        self.join("Alice"); self.join("Bob")
        self.choose("Alice", "4all")
        first = self.requests[-1]
        superseded = self.choose("Alice", "fake")["lobby"]
        self.assertEqual(superseded["selection"], {"map": "fake", "title": "fake", "state": "preparing"})
        second = self.requests[-1]
        latest = self.choose("Alice", "4all")["lobby"]
        third = self.requests[-1]
        self.assertEqual(len({first["selection"], second["selection"], third["selection"]}), 3)
        self.assertEqual(latest["selection"], {"map": "4all", "title": "F4ll", "state": "preparing"})
        self.say("Bob", "ready")
        before = self.roster(self.say("Alice", "ready")["lobby"])
        stale = [
            ("the first choice of the same map ready", lambda: self.prepared("inv-3", first)),
            ("the second choice ready", lambda: self.prepared("inv-3", second)),
            ("the second choice failing", lambda: self.run_failed("inv-3", second)),
            ("the first choice failing", lambda: self.run_failed("inv-3", first, "start-limit-hit")),
        ]
        for label, publish in stale:
            publish()
            for name, view in self.everyone_checks_in(2).items():
                self.assertIsNone(view["countdown"], f"{label} ({name})")
                self.assertEqual(view["selection"], {"map": "4all", "title": "F4ll", "state": "preparing"}, label)
                self.assertEqual(self.roster(view), before, label)
                self.assertIsNone(view["notice"], label)
        self.prepared("inv-4", third)            # the latest choice's own run, after the stale ones
        for name, view in self.everyone_checks_in(1).items():
            self.assertEqual(view["countdown"], COUNTDOWN, name)
            self.assertEqual(view["selection"], {"map": "4all", "title": "F4ll", "state": "ready"}, name)
            self.assertIsNone(view["ballot"], name)          # the settled map is kept: no fresh ballot
            self.assertEqual(self.roster(view), before, name)
        self.assertEqual(len(self.requests), 3)

    def test_a_superseding_choice_after_the_deadline_shows_waiting_for_the_latest_map(self):
        self.join("Alice"); self.join("Bob")
        self.choose("Alice", "ndu")                             # settled on the map already running
        self.prepared("inv-1")
        self.say("Bob", "ready")
        started = self.say("Alice", "ready")["lobby"]
        self.assertEqual(started["countdown"], COUNTDOWN)
        self.clock.now += COUNTDOWN - 1
        self.choose("Alice", "4all")
        self.clock.now += 2                                   # the deadline passes during preparation
        self.assertEqual(self.say("Bob")["lobby"]["selection"]["state"], "waiting")
        superseded = self.choose("Alice", "fake")["lobby"]
        self.assertEqual(superseded["selection"], {"map": "fake", "title": "fake", "state": "waiting"})
        # The superseded choice's run fails late: the supervisor is already on the latest.
        self.server("failed", "inv-2", "4all")
        self.progress(self.requests[-1], "preparing")
        view = self.everyone_checks_in(1)["Bob"]
        self.assertEqual(view["selection"], {"map": "fake", "title": "fake", "state": "waiting"})
        self.prepared("inv-3")
        alice = self.everyone_checks_in(0.5)["Alice"]
        self.assertTrue(alice["you"]["go"])                   # admitted without another Countdown

    def test_the_host_chooses_another_map_after_a_failure(self):
        self.join("Alice"); self.join("Bob")
        self.choose("Alice", "4all")
        self.say("Bob", "ready")
        before = self.roster(self.say("Alice", "ready")["lobby"])
        self.server("starting", "inv-2", "4all")
        self.everyone_checks_in(1)
        self.run_failed("inv-2")
        self.assertEqual(self.everyone_checks_in(1)["Bob"]["selection"]["state"], "failed")
        other = self.choose("Alice", "fake")
        self.assertIsNone(other["error"])
        self.assertEqual(other["lobby"]["selection"], {"map": "fake", "title": "fake", "state": "preparing"})
        self.assertEqual(self.requests[-1]["map"], "fake")
        self.server("starting", "inv-3", "fake")
        self.progress(self.requests[-1], "preparing")
        held = self.everyone_checks_in(1)
        for name, view in held.items():
            self.assertEqual(view["selection"]["state"], "preparing", name)
            self.assertEqual(self.roster(view), before, name)
        self.prepared("inv-3")
        for name, view in self.everyone_checks_in(1).items():
            self.assertEqual(view["countdown"], COUNTDOWN, name)
            self.assertEqual(self.roster(view), before, name)

    def test_after_a_start_limit_the_host_changes_the_choice_and_retries_it(self):
        self.join("Alice"); self.join("Bob")
        self.choose("Alice", "ndu")                             # settled on the map already running
        self.prepared("inv-1")
        self.say("Bob", "ready")
        before = self.roster(self.say("Alice", "ready")["lobby"])
        self.clock.now += 1
        self.outcome = "start-limit-hit"
        self.choose("Alice", "4all")                 # during the Countdown: its deadline is kept
        changed = self.choose("Alice", "fake")["lobby"]
        self.assertEqual(changed["selection"], {"map": "fake", "title": "fake", "state": "start_limit"})
        self.assertIsNone(changed["countdown"])
        for name, view in self.everyone_checks_in(COUNTDOWN).items():
            self.assertEqual(view["selection"]["state"], "start_limit", name)
            self.assertEqual(self.roster(view), before, name)
            self.assertFalse(view["you"]["go"], name)
        self.outcome = "preparing"                   # a start is available again
        self.assertIsNone(self.say("Alice", "retry")["error"])
        latest = self.requests[-1]
        self.assertEqual(latest["map"], "fake")
        self.assertEqual(self.say("Bob")["lobby"]["selection"]["state"], "waiting")   # the deadline has passed
        self.prepared("inv-2", latest)
        alice = self.everyone_checks_in(0.5)["Alice"]
        self.assertTrue(alice["you"]["go"])         # the still-valid start signal is honoured
        self.assertEqual(self.roster(self.say("Bob")["lobby"])[0][:2], ("Alice", True))
        self.assertEqual(len(self.requests), 4)     # settling, two refused choices, the retry

    def test_a_start_limit_found_while_waiting_for_an_empty_server_is_published_and_shown(self):
        self.join("Alice")
        self.choose("Alice", "4all")
        self.progress(self.requests[-1], "waiting")
        self.assertEqual(self.say("Alice")["lobby"]["selection"]["state"], "preparing")
        self.progress(self.requests[-1], "failed", "start-limit-hit")     # the old map keeps running
        view = self.say("Alice", "ready")["lobby"]
        self.assertEqual(view["selection"]["state"], "start_limit")
        self.assertIsNone(view["countdown"])
        self.assertNotIn("preparation", self.say("Alice")["status"])      # the Lobby's own evidence

    def test_an_unanswered_preparation_is_not_a_failure_and_its_later_confirmation_starts_the_countdown(self):
        # The supervisor is still stopping the previous game: the reply to the next
        # selection times out, but the selection is taken up and confirmed later.
        self.join("Alice"); self.join("Bob")
        self.say("Bob", "ready")
        self.outcome = "no-reply"
        chosen = self.choose("Alice", "4all")
        self.assertIsNone(chosen["error"])
        self.assertEqual(chosen["lobby"]["selection"], {"map": "4all", "title": "F4ll", "state": "preparing"})
        before = self.roster(self.say("Alice", "ready")["lobby"])
        request = self.requests[-1]
        self.server("stopping", "inv-1", "ndu")
        self.progress(request, "preparing")
        for name, view in self.everyone_checks_in(1).items():
            self.assertEqual(view["selection"]["state"], "preparing", name)
            self.assertIsNone(view["countdown"], name)
            self.assertIsNone(view["notice"], name)                  # the restart the Lobby asked for
        self.server("starting", "inv-2", "4all")
        self.progress(request, "preparing")
        self.everyone_checks_in(1)
        self.prepared("inv-2")
        for name, view in self.everyone_checks_in(1).items():
            self.assertEqual(view["selection"]["state"], "ready", name)
            self.assertEqual(view["countdown"], COUNTDOWN, name)
            self.assertEqual(self.roster(view), before, name)
        released = self.everyone_checks_in(COUNTDOWN)
        self.assertTrue(released["Alice"]["you"]["go"])
        self.assertEqual(released["Bob"]["you"]["phase"], "line")
        self.assertEqual(len(self.requests), 1)                      # taken up: never asked again

    def test_an_unanswered_preparation_the_supervisor_never_took_up_is_asked_again(self):
        self.join("Alice")
        self.outcome = "no-reply"                 # the supervisor's socket is not answering
        self.choose("Alice", "4all")
        first = self.requests[-1]
        for seconds in (5, 14):                   # still waiting at 5 and 19 seconds
            view = self.everyone_checks_in(seconds)["Alice"]
            self.assertEqual(view["selection"]["state"], "preparing")
            self.assertEqual(self.requests, [first])
        self.everyone_checks_in(1)
        self.assertEqual(self.requests, [first, first])       # the same selection and attempt
        for seconds in (10, 9):                   # another timeout starts a fresh wait
            self.everyone_checks_in(seconds)
            self.assertEqual(len(self.requests), 2)
        self.outcome = "not_running"              # it answers again: the game is stopped
        view = self.everyone_checks_in(1)["Alice"]
        self.assertEqual(self.requests, [first, first, first])
        self.assertEqual(view["selection"]["state"], "failed")
        self.everyone_checks_in(10)
        self.everyone_checks_in(10)
        self.assertEqual(len(self.requests), 3)               # answered: never again

    def test_published_preparation_or_run_keeps_an_unanswered_request_from_being_resent(self):
        self.join("Alice")
        self.outcome = "no-reply"
        self.choose("Alice", "4all")
        request = self.requests[-1]
        self.progress(request, "waiting")
        for _ in range(2):
            self.everyone_checks_in(10)
        self.assertEqual(self.requests, [request])
        self.prepared("inv-2", request)            # only the run now names this attempt
        for _ in range(2):
            self.everyone_checks_in(10)
        self.assertEqual(self.requests, [request])

    def test_resending_waits_twenty_seconds_after_the_last_matching_progress(self):
        self.join("Alice")
        self.outcome = "no-reply"
        self.choose("Alice", "4all")
        request = self.requests[-1]
        self.server("ready", "inv-1", players=["Zed"])  # waiting for the old game to empty
        self.progress(request, "waiting")
        self.everyone_checks_in(10)
        self.server("ready", "inv-1")
        self.progress(dict(request, attempt="0" * 16), "waiting")
        self.everyone_checks_in(10)
        self.everyone_checks_in(9)
        self.assertEqual(self.requests, [request])
        self.everyone_checks_in(1)
        self.assertEqual(self.requests, [request, request])

    def test_a_recorded_failure_holds_the_countdown_even_if_that_attempt_is_confirmed_later(self):
        # The view holds the Join line while a failure is shown; the rules must agree, or
        # players would be released under "Couldn't prepare".
        self.join("Alice"); self.join("Bob")
        self.say("Bob", "ready")
        self.choose("Alice", "4all")
        request = self.requests[-1]
        before = self.roster(self.say("Alice", "ready")["lobby"])
        self.progress(request, "failed", "timeout")
        self.everyone_checks_in(1)
        self.prepared("inv-2", request)                       # a late run for the failed attempt
        for seconds in (1, COUNTDOWN, COUNTDOWN):
            for name, view in self.everyone_checks_in(seconds).items():
                self.assertEqual(view["selection"]["state"], "failed", name)
                self.assertIsNone(view["countdown"], name)
                self.assertEqual(self.roster(view), before, name)
                self.assertFalse(view["you"]["go"], name)
        self.assertIsNone(self.say("Alice", "retry")["error"])     # the Host's retry is the way on
        self.prepared("inv-3", self.requests[-1])
        self.assertEqual(self.everyone_checks_in(1)["Bob"]["selection"]["state"], "ready")

    def test_malformed_preparation_progress_is_ignored(self):
        self.join("Alice")
        self.choose("Alice", "4all")
        request = self.requests[-1]
        failed = {"map": request["map"], "selection": request["selection"], "attempt": request["attempt"], "state": "failed"}
        bad = [
            {**failed, "state": "exploded"}, {**failed, "attempt": request["attempt"].upper()},
            {**failed, "selection": None}, {**failed, "map": "../4all"}, "failed", ["failed"],
        ]
        for progress in bad:
            evidence = json.loads(self.readiness.read_text())
            evidence["preparation"] = progress
            self.readiness.write_text(json.dumps(evidence))
            view = self.say("Alice")["lobby"]
            self.assertEqual(view["selection"]["state"], "preparing", progress)



class LobbyOwnerPrecedenceEndpoint(MapLobbyFixture, unittest.TestCase):
    """Owner start, restart, stop and map choice win over outstanding Lobby work: ballots,
    staged picks, preparation in flight and its late results."""

    def failed_preparation(self):
        """Bob is Ready, the Host chose 4all and pressed Start now, and 4all failed to prepare."""
        self.join("Alice"); self.join("Bob")
        self.say("Bob", "ready")
        self.choose("Alice", "4all")
        before = self.roster(self.say("Alice", "start")["lobby"])
        self.server("starting", "inv-2", "4all")
        self.everyone_checks_in(1)
        self.run_failed("inv-2")
        self.assertEqual(self.everyone_checks_in(1)["Bob"]["selection"]["state"], "failed")
        return before

    def test_an_owner_start_after_a_failed_preparation_drops_the_failed_choice_and_start(self):
        before = self.failed_preparation()
        self.owner_acts()                                  # the Owner presses Start
        self.server("starting", "inv-3", "ndu")
        for name, view in self.everyone_checks_in(1).items():
            self.assertIsNone(view["selection"], name)
            self.assertIsNone(view["countdown"], name)
            self.assertEqual(self.roster(view), before, name)
        self.assertEqual(self.say("Alice", "retry")["error"], "not_allowed")   # nothing left to retry
        self.say("Bob", "unready")
        self.server("ready", "inv-3", "ndu")
        for name, view in self.everyone_checks_in(1).items():
            self.assertIsNone(view["countdown"], name)        # the Host's Start now was called off
            self.assertIsNone(view["ballot"], name)
            self.assertIsNone(view["selection"], name)
        self.assertEqual(len(self.requests), 1)

    def test_an_owner_stop_calls_off_the_countdown_and_preparation_and_only_an_owner_start_resumes(self):
        self.join("Alice"); self.join("Bob")
        self.choose("Alice", "ndu")                               # settled on the running map
        self.prepared("inv-1")
        self.say("Bob", "ready")
        before = self.roster(self.say("Alice", "ready")["lobby"])
        self.assertIsNotNone(self.everyone_checks_in(1)["Bob"]["countdown"])
        self.choose("Alice", "4all")                              # preparation in flight
        sent = len(self.requests)
        self.owner_acts()                                         # the Owner presses Stop
        self.server("stopping", "inv-1", "ndu")
        for name, view in self.everyone_checks_in(1).items():
            self.assertIsNone(view["countdown"], name)
            self.assertIsNone(view["selection"], name)
            self.assertIn("Countdown called off", view["notice"], name)
            self.assertEqual(self.roster(view), before, name)
        self.server("stopped", "inv-1", "ndu")
        self.assertEqual(self.choose("Alice", "fake")["lobby"]["selection"], None)
        self.assertEqual(self.say("Alice", "start")["error"], "not_allowed")
        for name, view in self.everyone_checks_in(BALLOT + COUNTDOWN).items():
            self.assertIsNone(view["ballot"], name)
            self.assertIsNone(view["selection"], name)
            self.assertFalse(view["you"]["go"], name)
        self.assertEqual(len(self.requests), sent)                # nothing asks the supervisor to start it
        self.owner_acts()                                         # the Owner presses Start
        self.server("ready", "inv-2", "ndu")
        again = self.everyone_checks_in(1)["Bob"]                 # everyone still Ready: a fresh ballot
        self.assertIsNotNone(again["ballot"])
        self.assertIsNone(again["selection"])

    def test_an_owner_map_choice_supersedes_preparation_and_its_late_results(self):
        self.join("Alice"); self.join("Bob")
        self.choose("Alice", "4all")
        hosts = self.requests[-1]
        self.say("Bob", "ready")
        before = self.roster(self.say("Alice", "ready")["lobby"])
        self.owner_acts("fake")                                 # the Owner picks fake: an immediate restart
        self.server("starting", "inv-2", "fake")
        self.progress(hosts, "preparing")                       # late progress of the Host's request
        for name, view in self.everyone_checks_in(1).items():
            self.assertIsNone(view["selection"], name)
            self.assertIsNone(view["countdown"], name)
        self.server("ready", "inv-2", "fake")
        self.progress(hosts, "failed", "timeout")                # ... and its late failure
        for name, view in self.everyone_checks_in(1).items():
            self.assertEqual(view["selection"], {"map": "fake", "title": "fake", "state": "ready"}, name)
            self.assertEqual(view["countdown"], COUNTDOWN, name)      # everyone is still Ready
            self.assertIsNone(view["ballot"], name)
            self.assertEqual(self.roster(view), before, name)
        self.assertEqual(self.say("Alice", "retry")["error"], "not_allowed")
        self.assertEqual(self.requests, [hosts])
        self.owner_acts()                                       # an Owner Restart that keeps fake
        self.server("ready", "inv-3", "fake")
        again = self.everyone_checks_in(1)["Bob"]
        self.assertIsNone(again["selection"])                   # nothing newly chosen by the Owner:
        self.assertIsNotNone(again["ballot"])                   # the Lobby votes again

    def test_an_owner_action_seen_before_the_game_changes_still_closes_the_ballot(self):
        self.join("Alice"); self.join("Bob")
        self.say("Alice", "ready")
        opened = self.say("Bob", "ready")["lobby"]
        self.assertIsNotNone(opened["ballot"])
        self.owner_acts()                         # the fence is published before the game stops
        for seconds in (1, BALLOT):
            for name, view in self.everyone_checks_in(seconds).items():
                self.assertIsNone(view["ballot"], (name, seconds))
                self.assertIsNone(view["selection"], (name, seconds))
        self.assertEqual(self.requests, [])       # the called-off ballot settles nothing

    def test_a_malformed_owner_fence_is_ignored(self):
        self.join("Alice"); self.join("Bob")
        self.say("Alice", "ready")
        self.assertIsNotNone(self.say("Bob", "ready")["lobby"]["ballot"])
        for bad in ({"epoch": "5", "choice": "ndu"}, {"epoch": True, "choice": "ndu"}, {"epoch": -1, "choice": "ndu"},
                    {"epoch": 5, "choice": "../ndu"}, {"epoch": 5.0, "choice": "ndu"}, {"epoch": 2 ** 60, "choice": "ndu"},
                    "5", [5], None):
            evidence = json.loads(self.readiness.read_text())
            evidence["owner"] = bad
            self.readiness.write_text(json.dumps(evidence))
            self.assertIsNotNone(self.say("Alice")["lobby"]["ballot"], bad)    # not taken for an Owner action
        self.choose("Alice", "4all")
        self.assertEqual(self.requests[-1]["owner"], 4)                       # the last valid fence

    def test_a_request_decided_before_an_owner_action_is_not_shown_as_a_failure(self):
        self.join("Alice"); self.join("Bob")
        self.outcome = "owner_action"           # the supervisor fenced it: the Owner acted first
        refused = self.choose("Alice", "4all")["lobby"]
        self.assertEqual(refused["selection"]["state"], "preparing")
        self.assertEqual(self.say("Alice", "retry")["error"], "not_allowed")
        self.owner_acts("4all")                 # ... the Owner chose 4all and restarted
        self.server("ready", "inv-2", "4all")
        view = self.everyone_checks_in(1)["Bob"]
        self.assertNotEqual((view["selection"] or {}).get("state"), "failed")


class LobbyBallotEndpoint(MapLobbyFixture, unittest.TestCase):
    """A start signal on an unsettled upcoming map opens a seven-second, two-map ballot that
    every gathering player can vote in; the server owns its deadline and result."""

    def ballot(self, view):
        ballot = view["ballot"]
        return ballot and [(c["map"], c["title"]) for c in ballot["candidates"]]

    def test_everyone_ready_opens_a_ballot_of_two_distinct_catalogue_maps(self):
        self.picks.pairs.append(("fake", "4all"))
        self.join("Alice"); self.join("Bob")
        self.say("Alice", "ready")
        before = self.roster(self.say("Bob", "ready")["lobby"])
        for name, view in self.everyone_checks_in().items():
            self.assertEqual(self.ballot(view), [("fake", "fake"), ("4all", "F4ll")], name)
            self.assertEqual(view["ballot"]["left"], BALLOT, name)
            self.assertEqual(view["ballot"]["total"], BALLOT, name)
            self.assertIsNone(view["countdown"], name)
            self.assertIsNone(view["selection"], name)
            self.assertEqual(self.roster(view), before, name)
        self.assertEqual(self.requests, [])


    def open_ballot(self, *names, ready=None):
        """Everyone named joins and those in ready (default all) mark Ready. That opens the
        ballot when everyone is Ready; otherwise the Host (the first name) presses Start now."""
        for name in names:
            self.join(name)
        for name in names if ready is None else ready:
            self.say(name, "ready")
        view = self.say(names[0], "checkin" if ready is None else "start")["lobby"]
        self.assertIsNotNone(view["ballot"])
        return view["ballot"]["id"]

    def vote(self, name, map_name, ballot):
        return self.say(name, "vote", map=map_name, ballot=ballot)

    def votes(self, view):
        return {c["map"]: c["votes"] for c in view["ballot"]["candidates"]}

    def test_every_gathering_player_has_one_changeable_vote_ready_or_not(self):
        self.picks.pairs.append(("ndu", "4all"))
        # Four gathering members (Dan stays undecided) so 1-2 leaves a tie possible and keeps the ballot open.
        ballot = self.open_ballot("Alice", "Bob", "Cara", "Dan", ready=["Bob"])     # the Host's Start now
        self.assertIsNone(self.vote("Cara", "4all", ballot)["error"])          # not Ready, still votes
        self.assertIsNone(self.vote("Alice", "ndu", ballot)["error"])
        self.assertIsNone(self.vote("Bob", "ndu", ballot)["error"])
        self.assertIsNone(self.vote("Bob", "4all", ballot)["error"])           # changed, not added
        self.assertIsNone(self.vote("Bob", "4all", ballot)["error"])           # the same again counts once
        views = self.everyone_checks_in(1)
        for name, view in views.items():
            self.assertEqual(self.votes(view), {"ndu": 1, "4all": 2}, name)
        self.assertEqual([views[n]["you"]["vote"] for n in ("Alice", "Bob", "Cara")], ["ndu", "4all", "4all"])

    def test_votes_outside_the_current_ballot_or_its_candidates_are_rejected(self):
        self.join("Alice")
        self.assertEqual(self.vote("Alice", "ndu", "0" * 16)["error"], "ballot_closed")   # none open yet
        self.picks.pairs.append(("ndu", "4all"))
        self.say("Alice", "ready")
        ballot = self.say("Alice")["lobby"]["ballot"]["id"]
        refused = [
            ("ndu", "0" * 16, "ballot_closed"), ("ndu", None, "ballot_closed"), ("ndu", ["x"], "ballot_closed"),
            ("fake", ballot, "unknown_map"),          # in the catalogue, not on this ballot
            ("missing", ballot, "unknown_map"), (None, ballot, "unknown_map"), (["ndu"], ballot, "unknown_map"),
        ]
        for map_name, ballot_id, code in refused:
            self.assertEqual(self.vote("Alice", map_name, ballot_id)["error"], code, (map_name, ballot_id))
        view = self.say("Alice")["lobby"]
        self.assertEqual(self.votes(view), {"ndu": 0, "4all": 0})
        self.assertIsNone(view["you"]["vote"])
        self.clock.now += BALLOT
        self.assertEqual(self.vote("Alice", "4all", ballot)["error"], "ballot_closed")   # past its deadline

    def test_the_ballot_closes_after_its_original_seven_seconds_and_the_most_votes_win(self):
        self.picks.pairs.append(("ndu", "4all"))
        # Eve abstains so not all gathering members vote and no candidate holds an unbeatable majority.
        ballot = self.open_ballot("Alice", "Bob", "Cara", "Eve")
        before = self.roster(self.say("Alice")["lobby"])
        self.vote("Alice", "ndu", ballot)
        self.clock.now += 2
        self.vote("Bob", "4all", ballot)
        self.clock.now += 2
        self.vote("Cara", "4all", ballot)
        self.say("Bob", "unready"); self.say("Bob", "ready")        # Ready changes keep the deadline
        self.join("Dan"); self.say("Dan", "ready")                   # so does a newcomer
        self.vote("Bob", "ndu", ballot); self.vote("Bob", "4all", ballot)
        self.clock.now += BALLOT - 4 - 0.1
        for view in self.everyone_checks_in().values():
            self.assertEqual(view["ballot"]["left"], 0.1)
            self.assertIsNone(view["selection"])
        self.assertEqual(self.requests, [])
        closed = self.everyone_checks_in(0.1)
        for name, view in closed.items():
            self.assertIsNone(view["ballot"], name)
            self.assertEqual(view["selection"], {"map": "4all", "title": "F4ll", "state": "preparing"}, name)
            self.assertIsNone(view["countdown"], name)
            self.assertEqual(self.roster(view)[:4], [(n, h, True, "gathering") for n, h, _, _ in before], name)
        self.assertEqual(self.picks.tied, [])                       # a clear win needs no random pick
        self.assertEqual([(r["cmd"], r["map"]) for r in self.requests], [("prepare", "4all")])
        self.prepared("inv-2")
        self.assertEqual(self.everyone_checks_in(1)["Alice"]["countdown"], COUNTDOWN)
        released = self.everyone_checks_in(COUNTDOWN)
        self.assertTrue(released["Alice"]["you"]["go"])
        self.assertEqual([released[n]["you"]["phase"] for n in ("Bob", "Cara", "Eve", "Dan")], ["line", "line", "line", "line"])
        self.assertEqual(released["Dan"]["max_players"], 8)
        for view in released.values():                              # the next Match chooses afresh
            self.assertIsNone(view["selection"])
            self.assertIsNone(view["ballot"])

    def test_a_tie_including_no_votes_picks_a_candidate_at_random(self):
        for votes, pick in (({}, "4all"), ({}, "ndu"), ({"Alice": "ndu", "Bob": "4all"}, "4all")):
            with self.subTest(votes=votes, pick=pick):
                self.setUp()
                self.picks.pairs.append(("ndu", "4all"))
                self.picks.ties.append(pick)
                ballot = self.open_ballot("Alice", "Bob")
                for name, map_name in votes.items():
                    self.vote(name, map_name, ballot)
                view = self.everyone_checks_in(BALLOT)["Bob"]
                self.assertEqual(self.picks.tied, [["ndu", "4all"]])
                self.assertEqual(view["selection"]["map"], pick)
                self.assertEqual(self.requests[-1]["map"], pick)
                self.tearDown()


    def test_a_late_arrival_votes_in_the_time_left(self):
        self.picks.pairs.append(("ndu", "4all"))
        ballot = self.open_ballot("Alice", "Bob")
        self.vote("Alice", "ndu", ballot)
        self.clock.now += 5
        arrived = self.join("Dan")
        self.assertEqual(arrived["ballot"]["id"], ballot)
        self.assertEqual(arrived["ballot"]["left"], BALLOT - 5)
        self.assertIsNone(self.vote("Dan", "4all", ballot)["error"])
        self.assertIsNone(self.vote("Bob", "4all", ballot)["error"])
        self.assertEqual(self.everyone_checks_in(2)["Dan"]["selection"]["map"], "4all")

    def test_a_departed_players_vote_is_removed(self):
        self.picks.pairs.append(("ndu", "4all"))
        ballot = self.open_ballot("Alice", "Bob", "Cara")
        self.vote("Cara", "4all", ballot)                   # then Cara's tab is gone
        self.vote("Alice", "ndu", ballot)
        self.clock.now += 6
        self.say("Alice"); self.say("Bob")
        # No check-in reaches the Lobby again until Cara has been silent for longer than DROP_AFTER.
        self.clock.now += DROP_AFTER - 6 + 0.5
        view = self.say("Bob")["lobby"]
        self.assertEqual([m["name"] for m in view["members"]], ["Alice", "Bob"])
        self.assertEqual(view["selection"]["map"], "ndu")   # 1-0, not a 1-1 tie
        self.assertEqual(self.picks.tied, [])


    def test_turning_ready_off_finishes_the_ballot_and_a_later_start_signal_reuses_the_winner(self):
        self.picks.pairs.append(("ndu", "4all"))
        ballot = self.open_ballot("Alice", "Bob")
        self.vote("Bob", "4all", ballot)
        self.clock.now += 2
        paused = self.say("Bob", "unready")["lobby"]
        self.assertEqual(paused["ballot"]["id"], ballot)             # voting goes on
        self.assertEqual(paused["ballot"]["left"], BALLOT - 2)
        closed = self.everyone_checks_in(BALLOT - 2)["Alice"]
        self.assertIsNone(closed["ballot"])
        self.assertEqual(closed["selection"]["map"], "4all")         # the winner is prepared anyway
        self.assertEqual([r["map"] for r in self.requests], ["4all"])
        self.prepared("inv-2")
        idle = self.everyone_checks_in(COUNTDOWN)["Alice"]
        self.assertIsNone(idle["countdown"])                         # no start signal, no Countdown
        self.assertEqual(idle["selection"]["state"], "ready")
        again = self.say("Bob", "ready")["lobby"]                    # a fresh start signal
        self.assertIsNone(again["ballot"])
        self.assertEqual(again["countdown"], COUNTDOWN)
        self.assertEqual(again["selection"]["map"], "4all")
        self.assertEqual(self.picks.pairs, [])
        self.assertEqual(len(self.requests), 1)

    def test_turning_ready_off_cancels_the_start_and_keeps_the_selected_map(self):
        self.picks.pairs.append(("ndu", "4all"))
        ballot = self.open_ballot("Alice", "Bob")
        self.vote("Alice", "4all", ballot)
        self.everyone_checks_in(BALLOT)
        self.prepared("inv-2")
        self.assertEqual(self.everyone_checks_in(1)["Bob"]["countdown"], COUNTDOWN)
        stopped = self.say("Bob", "unready")["lobby"]
        self.assertIsNone(stopped["countdown"])
        self.assertIsNone(stopped["ballot"])
        self.assertEqual(stopped["selection"], {"map": "4all", "title": "F4ll", "state": "ready"})
        self.assertEqual(self.say("Alice", "start")["lobby"]["countdown"], COUNTDOWN)   # Start now reuses it too
        self.assertEqual(len(self.requests), 1)


    def release_maps(self, *names):
        """Replace the Release's catalogue with just these maps (none: no readable catalogue)."""
        pk3 = Path(self.app.config["MAPS_PK3"])
        pk3.unlink()
        if names:
            with zipfile.ZipFile(pk3, "w") as archive:
                for name in names:
                    archive.writestr(f"maps/{name}.bsp", b"bsp")

    def test_a_single_eligible_map_is_selected_without_a_ballot(self):
        self.release_maps("4all")
        self.join("Alice"); self.join("Bob")
        self.say("Alice", "ready")
        view = self.say("Bob", "ready")["lobby"]
        self.assertIsNone(view["ballot"])
        self.assertEqual(view["selection"], {"map": "4all", "title": "4all", "state": "preparing"})
        self.assertEqual([r["map"] for r in self.requests], ["4all"])
        self.prepared("inv-2")
        self.assertEqual(self.everyone_checks_in(1)["Alice"]["countdown"], COUNTDOWN)

    def test_no_eligible_map_explains_why_the_match_cannot_start(self):
        self.release_maps()
        self.join("Alice"); self.join("Bob")
        self.say("Bob", "ready")
        for start in ("start", "ready"):
            self.say("Alice", start)
            for name, view in self.everyone_checks_in(COUNTDOWN + BALLOT).items():
                self.assertIsNone(view["ballot"], name)
                self.assertIsNone(view["selection"], name)
                self.assertIsNone(view["countdown"], name)
                self.assertEqual(view["notice"], NO_MAP, name)
                self.assertEqual([m["phase"] for m in view["members"]], ["gathering", "gathering"], name)
        self.assertEqual(self.requests, [])
        self.assertIsNone(self.say("Bob", "unready")["lobby"]["notice"])   # nothing is starting


    def test_a_host_choice_before_voting_settles_the_map(self):
        self.join("Alice"); self.join("Bob")
        self.choose("Alice", "fake")
        self.say("Alice", "ready")
        view = self.say("Bob", "ready")["lobby"]
        self.assertIsNone(view["ballot"])
        self.assertEqual(view["selection"]["map"], "fake")
        self.assertEqual([r["map"] for r in self.requests], ["fake"])

    def test_a_host_choice_during_voting_closes_the_ballot_at_once(self):
        self.picks.pairs.append(("ndu", "4all"))
        ballot = self.open_ballot("Alice", "Bob")
        self.vote("Bob", "4all", ballot)
        self.clock.now += 2
        chosen = self.choose("Alice", "fake")["lobby"]             # not even a candidate
        self.assertIsNone(chosen["ballot"])
        self.assertEqual(chosen["selection"], {"map": "fake", "title": "fake", "state": "preparing"})
        self.assertEqual(self.vote("Bob", "ndu", ballot)["error"], "ballot_closed")
        self.clock.now += BALLOT
        self.assertEqual(self.say("Bob")["lobby"]["selection"]["map"], "fake")   # no late result
        self.assertEqual([r["map"] for r in self.requests], ["fake"])
        self.assertEqual(self.picks.tied, [])

    def test_a_host_choice_after_voting_replaces_the_winner(self):
        self.picks.pairs.append(("ndu", "4all"))
        ballot = self.open_ballot("Alice", "Bob")
        self.vote("Bob", "4all", ballot)
        self.everyone_checks_in(BALLOT)
        replaced = self.choose("Alice", "ndu")["lobby"]
        self.assertEqual(replaced["selection"]["map"], "ndu")
        self.assertIsNone(replaced["ballot"])
        self.assertEqual([r["map"] for r in self.requests], ["4all", "ndu"])
        self.prepared("inv-3")
        self.assertEqual(self.everyone_checks_in(1)["Bob"]["countdown"], COUNTDOWN)


    def test_candidates_carry_their_picture_where_the_release_has_one(self):
        self.picks.pairs.append(("4all", "ndu"))
        self.open_ballot("Alice")
        view = self.say("Alice")["lobby"]
        self.assertEqual([(c["map"], c["image"]) for c in view["ballot"]["candidates"]], [("4all", False), ("ndu", True)])
        self.assertEqual(self.client.get("/api/lobby/map/ndu.png").status_code, 200)

    def test_a_mixed_case_community_map_is_prepared_and_reported_by_its_exact_name(self):
        from web.tests.test_maps import make_map_pk3
        extra = Path(self.temp.name) / "map-extra.pk3"
        make_map_pk3(extra)
        self.app.config["MAPS_PK3"] = os.pathsep.join([self.app.config["MAPS_PK3"], str(extra)])
        self.join("Alice"); self.join("Bob")
        view = self.choose("Alice", "TR2_Manor")["lobby"]
        self.assertEqual(view["selection"]["map"], "TR2_Manor")
        self.assertEqual(view["selection"]["title"], "Croft Manor")
        self.assertEqual([r["map"] for r in self.requests], ["TR2_Manor"])
        self.progress(self.requests[-1], "preparing")
        self.prepared("inv-2")
        self.say("Alice", "ready")
        view = self.say("Bob", "ready")["lobby"]
        self.assertEqual(view["countdown"], COUNTDOWN)
        self.assertEqual(self.client.get("/api/lobby/map/TR2_Manor.png").status_code, 200)
        self.assertEqual(self.client.get("/api/lobby/map/tr2_manor.png").status_code, 404)
        self.assertEqual(self.client.get("/api/status").get_json()["map"], "TR2_Manor")

    def test_a_new_host_inherits_an_open_ballot_and_can_settle_it(self):
        self.picks.pairs.append(("ndu", "4all"))
        self.join("Alice"); self.join("Bob"); self.join("Cara")
        self.say("Alice", "ready")                                  # then Alice's tab is gone
        self.clock.now += 9
        self.say("Bob", "ready"); self.say("Cara", "ready")
        ballot = self.say("Cara")["lobby"]["ballot"]["id"]
        self.vote("Cara", "4all", ballot)
        self.clock.now += DROP_AFTER - 9 + 0.5                        # Alice leaves mid-ballot
        bob = self.say("Bob")["lobby"]
        self.assertEqual([(m["name"], m["host"]) for m in bob["members"]], [("Bob", True), ("Cara", False)])
        self.assertEqual(bob["ballot"]["id"], ballot)                # the ballot goes on
        self.assertEqual(self.votes(bob), {"ndu": 0, "4all": 1})
        self.assertTrue(bob["maps"])                                  # the new Host sees the catalogue
        chosen = self.choose("Bob", "fake")["lobby"]
        self.assertIsNone(chosen["ballot"])
        self.assertEqual(chosen["selection"]["map"], "fake")
        self.assertEqual(self.choose("Cara", "ndu")["error"], "not_allowed")

    def test_a_new_host_inherits_the_selection_and_countdown_and_can_change_the_map(self):
        self.picks.pairs.append(("ndu", "4all"))
        self.join("Alice"); self.join("Bob"); self.join("Cara")
        self.say("Alice", "ready"); self.say("Bob", "ready")
        ballot = self.say("Cara", "ready")["lobby"]["ballot"]["id"]
        self.vote("Alice", "4all", ballot)                          # then Alice's tab is gone
        self.clock.now += BALLOT
        self.say("Bob"); self.say("Cara")
        self.clock.now += 7
        self.prepared("inv-1")                                       # the running game, now on 4all for it
        self.assertEqual(self.say("Bob")["lobby"]["countdown"], COUNTDOWN)
        self.clock.now += 1.5                                        # Alice silent for DROP_AFTER + 0.5
        bob = self.say("Bob")["lobby"]
        self.assertEqual([(m["name"], m["host"], m["ready"]) for m in bob["members"]],
                         [("Bob", True, True), ("Cara", False, True)])
        self.assertEqual(bob["countdown"], COUNTDOWN - 1.5)          # the Countdown goes on
        self.assertEqual(bob["selection"]["map"], "4all")
        changed = self.choose("Bob", "ndu")["lobby"]
        self.assertEqual(changed["countdown"], COUNTDOWN - 1.5)      # its original deadline stays
        self.assertEqual(changed["selection"]["map"], "ndu")
        self.assertEqual([r["map"] for r in self.requests], ["4all", "ndu"])
        self.clock.now += 2
        self.assertEqual(self.say("Cara")["lobby"]["selection"]["state"], "waiting")
        self.prepared("inv-2")
        self.clock.now += 0.5
        self.assertTrue(self.say("Bob")["lobby"]["you"]["go"])
        self.assertEqual(self.say("Cara")["lobby"]["you"]["phase"], "line")


    def test_an_owner_stop_calls_off_an_open_ballot(self):
        self.picks.pairs.append(("ndu", "4all"))
        ballot = self.open_ballot("Alice", "Bob")
        self.vote("Bob", "4all", ballot)
        self.server("stopped", "inv-1")
        for seconds in (1, BALLOT):
            for name, view in self.everyone_checks_in(seconds).items():
                self.assertIsNone(view["ballot"], (name, seconds))
                self.assertIsNone(view["selection"], (name, seconds))
        for name, view in self.everyone_checks_in().items():
            self.assertIsNone(view["selection"], name)
            self.assertEqual(self.roster(view), [("Alice", True, True, "gathering"), ("Bob", False, True, "gathering")])
        self.assertEqual(self.requests, [])
        self.server("ready", "inv-2")                                # the Owner starts it again
        again = self.everyone_checks_in(1)["Bob"]                    # everyone still Ready: a fresh ballot
        self.assertEqual(again["ballot"]["id"] != ballot, True)
        self.assertEqual(sorted(self.votes(again).values()), [0, 0])
        self.assertIsNone(again["you"]["vote"])

    def test_ballot_closes_early_once_all_gathering_members_have_voted(self):
        self.picks.pairs.append(("ndu", "4all"))
        ballot = self.open_ballot("Alice", "Bob")
        self.vote("Alice", "ndu", ballot)
        # Only 1 of 2 has voted: stays open.
        self.assertIsNotNone(self.say("Alice")["lobby"]["ballot"])
        self.assertEqual(self.requests, [])
        # Second (final) gathering member votes: ballot closes at once before BALLOT deadline.
        closed = self.vote("Bob", "4all", ballot)["lobby"]
        self.assertIsNone(closed["ballot"])
        self.assertIsNotNone(closed["selection"])
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(self.picks.tied, [["ndu", "4all"]])

    def test_ballot_closes_early_on_unbeatable_majority_and_stays_open_when_tie_still_possible(self):
        self.picks.pairs.append(("ndu", "4all"))
        ballot = self.open_ballot("Alice", "Bob", "Cara", "Dan")
        self.vote("Alice", "4all", ballot)
        self.vote("Bob", "4all", ballot)
        # 2 of 4 is NOT an unbeatable majority (Cara and Dan could still tie 2-2): stays open.
        still = self.say("Cara")["lobby"]
        self.assertIsNotNone(still["ballot"])
        self.assertEqual(self.requests, [])
        # 3 of 4 IS an unbeatable majority: closes immediately even without Dan's vote.
        closed = self.vote("Cara", "4all", ballot)["lobby"]
        self.assertIsNone(closed["ballot"])
        self.assertEqual(closed["selection"]["map"], "4all")
        self.assertEqual([r["map"] for r in self.requests], ["4all"])
        self.assertEqual(self.picks.tied, [])

    def test_ballot_closes_early_when_non_voter_departs(self):
        self.picks.pairs.append(("ndu", "4all"))
        ballot = self.open_ballot("Alice", "Bob", "Cara")
        self.vote("Alice", "4all", ballot)
        self.clock.now += 2
        self.say("Alice"); self.say("Bob")
        # Cara hasn't voted and stops checking in; when Alice+Bob are still 1-0 it stays open
        # until Bob votes (2-0) or Cara drops. Let Bob vote ndu (1-1), then Cara departs.
        self.vote("Bob", "ndu", ballot)
        self.assertIsNotNone(self.say("Alice")["lobby"]["ballot"])
        # Advance past Cara's DROP_AFTER while Alice and Bob keep checking in (keep ballot deadline far enough).
        self.app.extensions["nzp_lobby"].ballot.ends = self.clock.now + 60.0
        for _ in range(int(DROP_AFTER)):
            self.clock.now += 1
            self.say("Alice"); self.say("Bob")
        self.clock.now += 1
        closed = self.say("Alice")["lobby"]
        self.assertIsNone(closed["ballot"])
        self.assertIsNotNone(closed["selection"])

    def test_poll_interval_is_fast_while_active_and_idle_otherwise(self):
        self.picks.pairs.append(("ndu", "4all"))
        self.join("Alice"); self.join("Bob")
        idle = self.say("Alice")["lobby"]
        self.assertEqual(idle["poll"], 2)
        self.say("Alice", "ready")
        # Open ballot -> active fast poll (< 0.5 s).
        ballot_view = self.say("Bob", "ready")["lobby"]
        self.assertLess(ballot_view["poll"], 0.5)
        self.assertGreaterEqual(ballot_view["poll"], 0.3)
        # Preparing -> active fast poll.
        prep = self.choose("Alice", "4all")["lobby"]
        self.assertLess(prep["poll"], 0.5)
        # Countdown -> active fast poll.
        self.prepared("inv-2")
        cd = self.everyone_checks_in(0)["Alice"]
        self.assertEqual(cd["countdown"], COUNTDOWN)
        self.assertEqual(COUNTDOWN, 3.0)
        self.assertLess(cd["poll"], 0.5)
        # Line / connecting -> active fast poll.
        rel = self.everyone_checks_in(COUNTDOWN)
        self.assertLess(rel["Bob"]["poll"], 0.5)


class LobbyStagedMapEndpoint(MapLobbyFixture, unittest.TestCase):
    """A Host choice during a live Match is staged for the next one; preparation waits until
    the Match is over (Game Over shown and every returning page back, or the last player
    gone) and the supervisor then needs its own fresh evidence that the server is empty."""

    def setUp(self):
        super().setUp()
        self.invocation = "inv-1"
        self.on_server: list[str] = []
        self.settled: list[dict] = []          # preparations that only bound the running map

    def live(self, *players):
        """The supervisor's latest probe of the running game lists these players."""
        self.on_server = list(players)
        self.server("ready", self.invocation, self.current_map, players=players)

    current_map = "ndu"

    def run_tag(self):
        return hashlib.sha256(self.invocation.encode()).hexdigest()[:12]

    def report(self, name, op="checkin", **report):
        body = {"files": "done", "state": "gathering", "run": self.run_tag(), **report}
        return self.post({"op": op, "token": self.tokens[name], "report": body})

    def start_match(self, *names):
        """Everyone Ready, the Countdown, then the Join line lets each player in and they play.
        An unsettled upcoming map is settled first on the running one (no ballot): the Host
        picks it and the supervisor binds the current run to it. That binding is kept apart
        from self.requests, which records only the staged choices these tests are about."""
        if self.say(names[0])["lobby"]["selection"] is None:
            outcome, self.outcome = self.outcome, "reused"
            self.choose(names[0], self.current_map)
            self.settled.append(self.requests.pop())
            self.outcome = outcome
            self.prepared(self.invocation, self.settled[-1])
        for name in names:
            self.say(name, "ready")
        self.say(names[0], "start")                # the Host's Start now: others may be here, not Ready
        self.clock.now += COUNTDOWN + 0.1
        for name in names:
            self.clock.now += CHAIN_GAP + 0.1
            self.assertEqual(self.report(name)["lobby"]["you"]["phase"], "connecting", name)
            self.report(name, state="playing", connected=True)
        self.live(*names)
        view = self.report(names[0], state="playing", connected=True)["lobby"]
        self.assertTrue(view["match_running"])
        return view

    def playing(self, name, **extra):
        return self.report(name, state="playing", connected=True, **extra)["lobby"]

    def game_over(self, name):
        return self.report(name, state="playing", connected=True, game_over=GAME_OVER)

    def back_in_lobby(self, name):
        """The page has shown Game Over, stopped its game and checks in fresh."""
        return self.report(name, fresh=True)["lobby"]

    def test_a_host_choice_during_a_live_match_is_staged_for_the_next_one(self):
        self.join("Alice"); self.join("Bob"); self.join("Cara")
        self.start_match("Alice", "Bob")
        reply = self.choose("Alice", "4all")
        self.assertIsNone(reply["error"])
        self.assertEqual(self.requests, [])                   # nothing disturbs the running Match
        for name in ("Alice", "Bob", "Cara"):
            view = self.report(name, state="playing" if name != "Cara" else "gathering", connected=name != "Cara")
            lobby = view["lobby"]
            self.assertEqual(lobby["selection"], {"map": "4all", "title": "F4ll", "state": "staged"}, name)
            self.assertTrue(lobby["match_running"])
            self.assertEqual(view["map"]["name"], "ndu")           # the running Match keeps its map
        self.assertEqual(self.requests, [])

    def test_an_owner_map_choice_restarts_the_live_match_and_replaces_the_staged_pick(self):
        self.join("Alice"); self.join("Bob"); self.join("Cara")
        self.start_match("Alice", "Bob")
        self.choose("Alice", "4all")                           # staged for the next Match
        self.owner_acts("fake")                                # the Owner's picker restarts the game at once
        self.invocation, self.current_map = "inv-2", "fake"
        self.server("starting", "inv-2", "fake")
        for name in ("Alice", "Bob"):
            view = self.report(name, left=True)["lobby"]      # their game went down with the old run
            self.assertIsNone(view["selection"], name)         # the staged pick is gone
        self.live()
        for name, view in self.everyone_checks_in(1).items():
            self.assertEqual(view["selection"], {"map": "fake", "title": "fake", "state": "ready"}, name)
            self.assertIsNone(view["ballot"], name)
        for name in ("Alice", "Bob", "Cara"):
            self.say(name, "ready")
        started = self.everyone_checks_in(1)["Cara"]
        self.assertIsNotNone(started["countdown"])            # on the Owner's map, no ballot
        self.assertIsNone(started["ballot"])
        self.assertEqual(self.requests, [])                    # no preparation: the Owner's run is it

    def test_drop_in_joins_the_running_match_while_a_different_map_is_staged(self):
        self.join("Alice"); self.join("Bob"); self.join("Cara")
        self.start_match("Alice", "Bob")
        self.choose("Alice", "4all")
        self.clock.now += CHAIN_GAP + 0.1
        dropped = self.report("Cara", "dropin")
        self.assertIsNone(dropped["error"])
        self.clock.now += CHAIN_GAP + 0.1
        cara = self.report("Cara")["lobby"]
        self.assertTrue(cara["you"]["go"])                     # connects to the running Match ...
        self.assertEqual(cara["you"]["phase"], "connecting")
        self.assertEqual(cara["you"]["run"], self.run_tag())   # ... on its current server run
        self.report("Cara", state="playing", connected=True)
        self.live("Alice", "Bob", "Cara")
        view = self.playing("Cara")
        self.assertEqual(view["selection"]["state"], "staged")  # still for the next Match
        self.assertEqual(self.requests, [])

    def test_after_game_over_preparation_waits_for_every_returning_page(self):
        self.join("Alice"); self.join("Bob"); self.join("Cara")
        self.start_match("Alice", "Bob")
        self.choose("Alice", "4all")
        self.say("Cara", "ready")
        before = [(m[0], m[1]) for m in self.roster(self.say("Cara")["lobby"])]
        self.clock.now += 1
        over = self.game_over("Alice")
        self.assertTrue(over["game_over_ack"])
        self.assertFalse(over["lobby"]["match_running"])
        self.live()                                   # the server list alone would allow it now
        # Both pages are still showing Game Over: nothing is prepared yet.
        for _ in range(3):
            self.clock.now += 1
            self.say("Cara")
            self.playing("Bob")                      # Bob's game hasn't seen its Game Over line yet
        self.assertEqual(self.requests, [])
        self.assertEqual(self.say("Cara")["lobby"]["selection"]["state"], "staged")
        self.clock.now += 1
        self.back_in_lobby("Alice")
        self.say("Cara")
        self.assertEqual(self.requests, [])          # Bob is still on his result
        self.clock.now += 1
        self.back_in_lobby("Bob")
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(self.requests[0]["map"], "4all")
        for name in self.tokens:
            view = self.say(name)["lobby"]
            self.assertEqual(view["selection"]["state"], "preparing", name)
            self.assertEqual([(m[0], m[1]) for m in self.roster(view)], before)
        self.assertEqual(len(self.requests), 1)

    def test_after_game_over_preparation_also_waits_for_the_server_list_to_clear(self):
        self.join("Alice"); self.join("Bob")
        self.start_match("Alice", "Bob")
        self.choose("Alice", "4all")
        self.game_over("Alice")
        self.back_in_lobby("Alice"); self.back_in_lobby("Bob")
        self.live("Bob")                              # probed after they left: Bob's game is still on it
        self.clock.now += 1
        self.say("Alice"); self.say("Bob")
        self.assertEqual(self.requests, [])
        self.live()
        self.clock.now += 1
        self.say("Alice")
        self.assertEqual([r["map"] for r in self.requests], ["4all"])

    def test_a_match_ended_by_its_last_player_leaving_prepares_once_the_server_list_is_empty(self):
        self.join("Alice"); self.join("Bob")
        self.start_match("Alice")
        self.choose("Alice", "4all")
        self.clock.now += 1
        left = self.report("Alice", left=True)["lobby"]           # her game disconnected
        self.assertEqual(left["you"]["phase"], "gathering")
        self.assertTrue(left["match_running"])                    # the last probe still lists her
        self.assertEqual(left["selection"]["state"], "staged")
        self.clock.now += 1
        self.say("Bob")
        self.assertEqual(self.requests, [])
        self.live()                                                # a later probe finds nobody
        self.clock.now += 1
        view = self.say("Bob")["lobby"]
        self.assertEqual([r["map"] for r in self.requests], ["4all"])
        self.assertEqual(view["selection"]["state"], "preparing")
        self.assertEqual([m[0:2] for m in self.roster(view)], [("Alice", True), ("Bob", False)])

    def finish_match(self, *names):
        self.game_over(names[0])
        self.live()
        for name in names:
            self.clock.now += 1
            self.back_in_lobby(name)

    def test_a_map_staged_during_the_match_settles_the_next_one_without_a_ballot(self):
        self.join("Alice"); self.join("Bob")
        self.start_match("Alice", "Bob")
        self.choose("Alice", "4all")
        self.finish_match("Alice", "Bob")
        self.say("Alice", "ready"); self.say("Bob", "ready")
        for name, view in self.everyone_checks_in(1).items():
            self.assertIsNone(view["ballot"], name)                  # the staged choice is the next map
            self.assertEqual(view["selection"]["map"], "4all", name)
        self.assertEqual([r["map"] for r in self.requests], ["4all"])

    def test_each_match_uses_up_its_selection_and_the_next_gets_its_own(self):
        self.join("Alice"); self.join("Bob")
        self.start_match("Alice", "Bob")
        self.choose("Alice", "4all")
        self.finish_match("Alice", "Bob")
        first = self.requests[-1]
        self.invocation, self.current_map = "inv-2", "4all"
        self.prepared("inv-2", first)
        self.everyone_checks_in(1)
        self.start_match("Alice", "Bob")                          # the staged map's Match
        view = self.playing("Alice")
        self.assertIsNone(view["selection"])                      # used up by this Match
        self.finish_match("Alice", "Bob")
        after = self.say("Alice")["lobby"]
        self.assertIsNone(after["selection"])                      # the following Match has no choice yet
        self.assertEqual(len(self.requests), 1)
        # A Host choice staged during the following Match is that Match's own.
        self.start_match("Alice", "Bob")
        self.choose("Alice", "ndu")
        self.assertEqual(self.playing("Bob")["selection"]["state"], "staged")
        self.finish_match("Alice", "Bob")
        self.assertEqual([r["map"] for r in self.requests], ["4all", "ndu"])
        self.assertNotEqual(self.requests[1]["selection"], first["selection"])

    def test_pending_capacity_change_reprepares_confirmed_selection_on_next_match(self):
        self.join("Alice"); self.join("Bob")
        self.choose("Alice", "ndu")
        first = self.requests[-1]
        self.server("ready", self.invocation, "ndu", first["selection"], first["attempt"])
        evidence = json.loads(self.readiness.read_text())
        evidence.update(max_players=8, next_max_players=8)
        self.readiness.write_text(json.dumps(evidence))
        self.assertEqual(self.say("Alice")["lobby"]["selection"]["state"], "ready")
        # Owner switches to classic 4 before match starts: no prepare sent while nobody starts yet,
        # and idle browsers stay quiet (no "preparing" banner, steady idle poll interval).
        evidence["next_max_players"] = 4
        self.readiness.write_text(json.dumps(evidence))
        self.clock.now += 2
        idle_view = self.say("Alice")["lobby"]
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(idle_view["selection"]["state"], "ready")
        self.assertEqual(idle_view["poll"], 2)
        # Players Ready up: confirmed selection on old capacity is re-prepared under a new attempt.
        self.say("Alice", "ready"); self.say("Bob", "ready")
        self.assertEqual(len(self.requests), 2)
        second = self.requests[-1]
        self.assertEqual(second["map"], "ndu")
        self.assertNotEqual(second["attempt"], first["attempt"])
        # Countdown waits until new 4-player run confirms.
        self.assertIsNone(self.say("Alice")["lobby"]["countdown"])
        # If the owner reverses back to 8 and the supervisor reuses the same run, restart_from clears.
        evidence.update(selection=second["selection"], attempt=second["attempt"], max_players=8, next_max_players=8)
        self.readiness.write_text(json.dumps(evidence))
        self.clock.now += 2
        reused_view = self.say("Alice")["lobby"]
        self.assertEqual(reused_view["countdown"], COUNTDOWN)
        self.assertIsNone(self.app.extensions["nzp_lobby"].restart_from)
        # Switching back to 4 again after unready still re-prepares cleanly to a new 4-player run.
        self.say("Alice", "unready")
        evidence["next_max_players"] = 4
        self.readiness.write_text(json.dumps(evidence))
        self.clock.now += 2
        self.say("Alice", "ready")
        self.assertEqual(len(self.requests), 3)
        third = self.requests[-1]
        self.invocation = "inv-cap4"
        self.server("ready", self.invocation, "ndu", third["selection"], third["attempt"])
        evidence = json.loads(self.readiness.read_text())
        evidence.update(max_players=4, next_max_players=4)
        self.readiness.write_text(json.dumps(evidence))
        self.clock.now += 2
        view = self.say("Alice")["lobby"]
        self.assertEqual(view["max_players"], 4)
        self.assertEqual(view["countdown"], COUNTDOWN)


if __name__ == "__main__":
    unittest.main()
