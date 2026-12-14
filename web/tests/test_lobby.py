from __future__ import annotations

import hashlib
import json
import tempfile
import time
import unittest
from pathlib import Path

from nzp_supervisor.readiness import parse_status_reply
from web.auth import create_app
from web.lobby import CHAIN_GAP, COUNTDOWN, DROP_AFTER, FIRST_TIMEOUT, RESUME_TIMEOUT, Lobby, LobbyError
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
        self.wait(3, alice, bob)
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

    def test_drop_in_queues_behind_a_release_and_match_full_at_four(self):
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
    seen through the authenticated Lobby API with a controlled clock and supervisor files."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.readiness = Path(self.temp.name) / "readiness.json"
        self.state: dict[str, str] = {}
        self.clock = Clock()
        self.app = create_app({
            "TESTING": True, "SECRET_KEY": "lobby-test", "PLAYER_PASSWORD_HASH": fixture_hash("pw"),
            "PUBLIC_ORIGINS": ("https://nzp.example",), "READINESS_FILE": str(self.readiness), "READINESS_MAX_AGE": 1e12,
            "GAME_STATE": lambda: dict(self.state), "STATUS_CACHE_SECONDS": 0.0,
            "LOBBY_CLOCK": self.clock, "MAPS_PK3": str(Path(self.temp.name) / "missing.pk3"),
        })
        self.client = self.app.test_client()
        with self.client.session_transaction() as sess:
            sess["authenticated"] = True
            sess.permanent = True
        self.server("ready", "inv-1")
        self.tokens: dict[str, str] = {}

    def tearDown(self):
        self.temp.cleanup()

    def server(self, state: str, invocation: str) -> None:
        """What the supervisor publishes: ready, stopping, stopped, starting (a new run) or failed."""
        active = {"ready": "active", "stopping": "deactivating", "stopped": "inactive",
                  "starting": "activating", "failed": "failed"}[state]
        self.state = {"ActiveState": active, "SubState": "running", "InvocationID": invocation,
                      "Result": "start-limit-hit" if state == "failed" else "success"}
        self.readiness.write_text(json.dumps({
            "state": "ready" if state == "ready" else "starting", "invocation_id": invocation, "updated": 4102444800,
            "map_loaded": state == "ready", "fteqw_upgrade": state == "ready", "map": "ndu",
            "map_title": "Nacht der Untoten", "players": [], "player_count": 0,
        }))

    def post(self, body):
        return self.client.post("/api/lobby", json=body, headers={"Origin": "https://nzp.example"}).get_json()

    def join(self, name):
        reply = self.post({"op": "join", "name": name, "report": {"files": "done", "state": "gathering"}})
        self.tokens[name] = reply["token"]
        return reply["lobby"]

    def say(self, name, op="checkin"):
        return self.post({"op": op, "token": self.tokens[name], "report": {"files": "done", "state": "gathering"}})["lobby"]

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
        self.say("Alice", "ready")
        started = self.say("Bob", "ready")
        self.assertEqual(started["countdown"], COUNTDOWN)
        before = self.roster(started)
        self.everyone_checks_in(2)

        self.lobby_restarts_the_game()
        for state, invocation in (("stopping", "inv-1"), ("starting", "inv-2")):
            self.server(state, invocation)
            seen = self.everyone_checks_in(1)
            for view in seen.values():
                self.assertEqual(self.roster(view), before)
                self.assertIsNone(view["notice"])
                self.assertIsNotNone(view["countdown"])
        self.server("ready", "inv-2")
        back = self.everyone_checks_in(0.5)["Alice"]
        self.assertEqual(self.roster(back), before)
        self.assertIsNone(back["notice"])
        self.assertEqual(back["countdown"], 0.5)          # the original deadline, not a fresh Countdown
        released = self.everyone_checks_in(0.5)
        self.assertTrue(released["Alice"]["you"]["go"])
        self.assertEqual(released["Bob"]["you"]["phase"], "line")

    def test_a_restart_finished_between_check_ins_still_counts_as_requested(self):
        self.join("Alice")
        self.say("Alice", "ready")
        self.lobby_restarts_the_game()
        self.server("ready", "inv-2")
        view = self.everyone_checks_in(1)["Alice"]
        self.assertIsNone(view["notice"])
        self.assertEqual(view["countdown"], COUNTDOWN - 1)

    def test_host_start_now_survives_a_requested_restart(self):
        self.join("Alice"); self.join("Bob"); self.join("Cara")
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
        self.say("Alice", "ready")
        self.lobby_restarts_the_game()
        self.server("stopping", "inv-1")
        self.everyone_checks_in(1)
        self.server("failed", "inv-1")          # a start-limit refusal makes no new run
        failed = self.everyone_checks_in(1)["Alice"]
        self.assertIsNone(failed["countdown"])
        self.assertIn("Countdown called off: the server stopped", failed["notice"])
        self.assertTrue(failed["you"]["ready"])


class MapEndpointCase(unittest.TestCase):
    """The authenticated Lobby API with a controlled clock, published supervisor files and a
    fake preparation boundary (the player app's lobby socket)."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        base = Path(self.temp.name)
        make_pk3(base / "game.pk3")
        self.readiness = base / "readiness.json"
        self.state: dict[str, str] = {}
        self.clock = Clock()
        self.requests: list[dict] = []
        self.outcome = "preparing"
        self.app = create_app({
            "TESTING": True, "SECRET_KEY": "lobby-test", "PLAYER_PASSWORD_HASH": fixture_hash("pw"),
            "PUBLIC_ORIGINS": ("https://nzp.example",), "READINESS_FILE": str(self.readiness), "READINESS_MAX_AGE": 1e12,
            "GAME_STATE": lambda: dict(self.state), "STATUS_CACHE_SECONDS": 0.0,
            "LOBBY_CLOCK": self.clock, "MAPS_PK3": str(base / "game.pk3"), "PREPARE_MAP": self.prepare,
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


class LobbyMapChoiceEndpoint(MapEndpointCase):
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
        for name in ("Alice", "Bob"):
            self.say(name, "ready")
        self.say("Cara", "ready", files="downloading")
        started = self.everyone_checks_in(0)["Alice"]
        self.assertEqual(started["countdown"], COUNTDOWN)
        before = self.roster(started)
        self.clock.now += 2
        chosen = self.choose("Alice", "4all")["lobby"]
        self.assertEqual(chosen["countdown"], COUNTDOWN - 2)     # the original deadline
        self.assertEqual(chosen["selection"]["state"], "preparing")
        self.server("stopping", "inv-1", "ndu")
        self.clock.now += 1
        self.say("Cara", files="downloading")
        self.server("starting", "inv-2", "4all")
        self.clock.now += 1
        held = self.say("Cara", files="downloading")["lobby"]
        self.assertEqual(held["countdown"], COUNTDOWN - 4)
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
        self.prepared("inv-4", third)
        for name, view in self.everyone_checks_in(1).items():
            self.assertEqual(view["countdown"], COUNTDOWN, name)
            self.assertEqual(self.roster(view), before, name)
        self.assertEqual(len(self.requests), 3)

    def test_a_superseding_choice_after_the_deadline_shows_waiting_for_the_latest_map(self):
        self.join("Alice"); self.join("Bob")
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
        self.assertEqual(len(self.requests), 3)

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


class LobbyStagedMapEndpoint(MapEndpointCase):
    """A Host choice during a live Match is staged for the next one; preparation waits until
    the Match is over (Game Over shown and every returning page back, or the last player
    gone) and the supervisor then needs its own fresh evidence that the server is empty."""

    def setUp(self):
        super().setUp()
        self.invocation = "inv-1"
        self.on_server: list[str] = []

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
        """Everyone Ready, the Countdown, then the Join line lets each player in and they play."""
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


if __name__ == "__main__":
    unittest.main()
