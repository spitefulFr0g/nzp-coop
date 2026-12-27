"""The launcher lobby: who is here, the countdown, and the join line.

Everything lives in memory inside the player app (one gunicorn worker), so a restart
empties it and browsers rejoin by themselves with Ready cleared. Time only
moves on requests: every browser checks in every 1-2 s and each request runs
tick() first, so countdowns and the join line advance without a background
thread. Vocabulary (Lobby, Match, Host, Ready, Countdown, Drop in, Join line)
is in GLOSSARY.md; the rules come from .scratch/lobby/issues/0[1-8]*.md and,
for Game Over and the last-match card, .scratch/game-over/issues/0[4-9]*.md.

The start signal (everyone gathering Ready, or the Host's Start now) is kept
apart from the Countdown deadline it leads to. A game restart the Lobby asked
for itself (expect_restart) keeps membership, order, Host, Ready, the start
signal and its deadline; an Owner stop or a failure calls them off as before.

A start signal on an unsettled upcoming map opens a seven-second ballot between
two random catalogue maps (or selects the only one, or explains that there is none).
Every gathering member has one vote, replaceable until the fixed deadline; the most
votes win and a tie is drawn at random. The winner stays the selection through later
Ready changes, until its Match starts.

The Host can also choose the next map (choose), which settles it before voting,
ends an open ballot or replaces its winner. The Lobby gives the choice a
selection and an attempt identity and asks the supervisor to prepare it
(preparation, prepared), but only between Matches: a choice made during a live
Match is staged, and sent once that Match is over (match_over: Game Over shown
and every returning page back, or the last player gone). The running Match keeps
its map, and Drop in and the Join line work as before. Each Match uses up its
selection when its Countdown releases its players. The Countdown starts, and an expired one releases
its players, only once the supervisor's published evidence shows that map
running for that selection and attempt on the current server run.
A refused or failed preparation (published progress for that exact selection and
attempt) keeps the selection, the start signal and everyone's place and holds the
Join line; the Host retries it under a new attempt, or chooses another map.

Owner actions win over all of that. Every Owner start, restart and stop moves the
supervisor's published Owner fence on (owner); a new fence drops the Lobby's restart
expectation, its requested preparations, ballot and selection, and calls off the start
signal and Countdown. Preparation requests carry the fence they were decided under, so the
supervisor refuses one that is older than the Owner's action. A different Owner map choice
becomes the selection once the Owner's run of it is ready.

Each member's own browser is the authority on whether it is connecting,
connected or playing (it reads the engine console). The lobby is the authority
on the roster, the countdown and when each player may connect.
"""

from __future__ import annotations

import random
import re
import secrets
import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import Any, Callable, Sequence

NAME = re.compile(r"^[A-Za-z0-9 _-]{2,20}$")
COUNTDOWN = 3.0
BALLOT = 7.0           # the map ballot's maximum length (closes early once decided)
POLL_ACTIVE = 0.4      # fast check-ins while ballot, preparation, countdown or join line is active
POLL_IDLE = 2          # steady check-ins while idle
NO_MAP = "No map is available in this release, so the match can't start."
DROP_AFTER = 15.0      # no check-in for this long: the tab is gone
DROP_CONNECTING = 30.0 # reloading for a match or starting the engine can block a slow page's check-ins for a while
CHAIN_GAP = 1.5        # at least this long between two releases (handshakes need >= 1 s)
FIRST_TIMEOUT = 30.0   # first player gave no spawn signal: release the rest anyway
START_TIMEOUT = 10.0   # a released browser that never starts its game goes back to gathering
RESUME_TIMEOUT = 30.0  # allow the spent page to unload and its replacement to start
STEP_TIMEOUT = 30.0    # a later player never reported "Connected": move on
DEFAULT_MAX_PLAYERS = 8  # default session size (8-player co-op; classic 4 via owner toggle or NZP_MAX_PLAYERS)
MAX_PLAYERS = 8          # maximum active players supported (sv_playerslots / maxclients)
MAX_MEMBERS = 16
LIST_QUIET = 8.0       # after Game Over, ignore server player lists probed earlier than this
LIST_LEAVE = 2.0       # ... and earlier than this after the last returning page checked back in (fresh)
REASK = 20.0           # seconds without published progress before resending an unanswered request
STAT_KEYS = ("rounds", "kills", "downs", "revives", "points")
GAME_RELEASE = re.compile(r"[0-9a-f]{16}")

GATHERING, LINE, CONNECTING, PLAYING = "gathering", "line", "connecting", "playing"
READY_SIGNAL, HOST_SIGNAL = "ready", "host"
FAILED, START_LIMIT = "failed", "start_limit"   # why the latest attempt will not run
IN_MATCH = (LINE, CONNECTING, PLAYING)
FILES = ("downloading", "done", "failed")
REPORTED = (GATHERING, CONNECTING, PLAYING)


class LobbyError(Exception):
    """A refused request; the code is shown to the player by the launcher."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass
class Selection:
    """The Host's choice of map for the next Match."""
    map: str
    title: str
    id: str = ""
    attempt: str = ""
    dispatched: bool = False
    failure: str | None = None       # None, FAILED or START_LIMIT: this attempt will not run
    owner: int | None = None         # the Owner's map choice, run under this fence epoch (never prepared)
    sent: dict[str, Any] | None = None   # the preparation request for this attempt, as sent
    reask_at: float | None = None    # earliest resend time for an unanswered request

    def __post_init__(self):
        self.id = self.id or secrets.token_hex(8)
        self.attempt = self.attempt or secrets.token_hex(8)


@dataclass
class Ballot:
    """The vote between two catalogue maps for the upcoming Match. Its deadline is fixed."""
    candidates: list[dict[str, Any]]   # {"map", "title", "image"}
    ends: float
    id: str = ""
    votes: dict[str, str] | None = None   # member token -> map

    def __post_init__(self):
        self.id = self.id or secrets.token_hex(8)
        self.votes = {} if self.votes is None else self.votes


@dataclass
class Member:
    token: str
    name: str
    order: int
    last_seen: float
    ready: bool = False
    files: str = "downloading"
    progress: int = 0
    phase: str = GATHERING
    via: str = "release"           # how they got into the line: release | dropin | auto
    autojoin: bool = False         # Ready but still downloading when the match started
    released_at: float | None = None
    connected_at: float | None = None
    first: bool = False            # released into an empty match: the others wait for its spawn
    run: str = ""                  # game invocation this member connected to
    ended: bool = False            # sent back by Game Over; its old game's check-ins don't count
    ended_card: str | None = None
    ended_release: str | None = None
    game_release: str | None = None
    match_id: str | None = None
    recovery_release: str | None = None
    recovery_run: str | None = None
    resuming: bool = False         # last heard from while its page was reloading for the match


class Lobby:
    def __init__(self, clock: Callable[[], float] = time.monotonic, wall: Callable[[], float] = time.time,
                 max_players: int = DEFAULT_MAX_PLAYERS, countdown: float = COUNTDOWN, ballot: float = BALLOT,
                 catalogue: Callable[[], Sequence[dict[str, Any]]] | None = None, rng: Any = None):
        self.clock = clock
        self.countdown = countdown         # COUNTDOWN except under verification fixtures (web/fixtures.py)
        self.ballot_length = ballot        # BALLOT except under verification fixtures
        # The maps a ballot may offer ({"map", "title", "image"}): the Release's co-op catalogue.
        # Without one (the rules tests) the Lobby never settles a map: a Match starts on
        # whatever the server runs.
        self.catalogue = catalogue
        self.rng = rng or random.SystemRandom()
        self.ballot: Ballot | None = None
        self.no_map = False                # the last start signal found no map to choose from
        self.max_players = max(1, min(MAX_PLAYERS, max_players))
        self.next_max_players = self.max_players
        self.wall = wall
        self.lock = threading.Lock()
        self.members: dict[str, Member] = {}
        self.counter = 0
        # The start signal (everyone gathering Ready, or the Host's Start now) is
        # the intent to start; the Countdown is the deadline it leads to.
        self.start_signal: str | None = None     # None | READY_SIGNAL | HOST_SIGNAL
        self.countdown_end: float | None = None
        self.restart_from: str | None = None     # the run a restart the Lobby asked for replaces
        self.restart_state: Any = None           # ... and its state then (failed, when retrying a failure)
        self.line: list[str] = []
        self.gate: str | None = None       # the member released most recently
        self.last_release = float("-inf")
        self.force_first = False           # the first player failed: the next one goes alone too
        self.notice: str | None = None
        self.status: dict[str, Any] = {"state": "failed", "ready": False}
        self.seen_run = ""
        self.match_start: float | None = None   # first spawn of the running match
        self.list_after: float | None = None    # ignore server player lists probed before this (wall clock)
        self.last_match: dict[str, Any] | None = None
        self.match_id: str | None = None
        self.finished_matches: deque[str] = deque(maxlen=32)
        self.selection: Selection | None = None  # the Host's map for the next Match, until it starts
        self.requested: deque[str] = deque(maxlen=16)   # selections this Lobby asked the supervisor to prepare
        self.owner: dict[str, Any] | None = None   # the supervisor's Owner fence last seen ({"epoch", "choice"})
        self.owner_map: str | None = None          # a new Owner map choice, the selection once its run is ready
        self.owner_hold: str | None = None         # the run still up when an Owner action was seen

    # ----- derived facts -------------------------------------------------
    @property
    def countdown_forced(self) -> bool:
        return self.start_signal == HOST_SIGNAL

    def ordered(self) -> list[Member]:
        return sorted(self.members.values(), key=lambda m: m.order)

    def host(self) -> Member | None:
        members = self.ordered()
        return members[0] if members else None

    def server_ready(self) -> bool:
        return self.status.get("state") == "ready" and self.status.get("ready") is True

    def _capacity_pending(self) -> bool:
        """The running server has a different player cap than the saved next-match cap."""
        return self.server_ready() and self.next_max_players != self.max_players

    def _confirmed_on_old_capacity(self, chosen: Selection) -> bool:
        """Selection was already confirmed on the currently running server before a capacity toggle."""
        return (
            chosen.owner is not None
            or (chosen.dispatched and chosen.failure is None
                and (self.status.get("selection"), self.status.get("attempt")) == (chosen.id, chosen.attempt))
        )

    def selection_confirmed(self) -> bool:
        """The supervisor's current run is ready on the selected map, prepared for this
        exact selection and attempt. Nothing else (a start acknowledgement, the map
        alone, a run prepared for another selection) counts."""
        if self._capacity_pending():
            return False
        chosen = self.selection
        if chosen is None:
            return self.catalogue is None    # with a catalogue, the upcoming map is settled first
        if chosen.owner is not None:         # the Owner's own run on that map, under that fence
            return (self.server_ready() and self.status.get("map") == chosen.map and "selection" not in self.status
                    and isinstance(self.owner, dict) and self.owner["epoch"] == chosen.owner)
        return (self.server_ready() and self.status.get("map") == chosen.map
                and self.status.get("selection") == chosen.id
                and self.status.get("attempt") == chosen.attempt)

    def run(self) -> str:
        return str(self.status.get("run") or "")

    def list_trusted(self) -> bool:
        """After Game Over the server's player list lags (probed every ~15 s);
        until a probe newer than the players' departure arrives, ignore it.
        Departure: 8 s after Game Over, and every returning page has checked back
        in fresh (it stops its game in place, or reloads)."""
        if self.list_after is None:
            return True
        if any(m.ended for m in self.members.values()):
            return False
        probed = self.status.get("probed")
        if isinstance(probed, (int, float)) and not isinstance(probed, bool) and probed >= self.list_after:
            self.list_after = None
            return True
        return False

    def outsiders(self) -> list[str]:
        """Names on the game server that aren't anyone in the lobby."""
        names = self.status.get("players") if self.server_ready() and self.list_trusted() else None
        if not isinstance(names, list):
            return []
        known = {m.name.casefold() for m in self.members.values()}
        return [n for n in names if isinstance(n, str) and n.casefold() not in known][:MAX_PLAYERS * 2]

    def server_count(self) -> int:
        count = self.status.get("player_count") if self.server_ready() and self.list_trusted() else 0
        return count if isinstance(count, int) and not isinstance(count, bool) else 0

    def match_running(self) -> bool:
        if any(m.phase in IN_MATCH or m.autojoin for m in self.members.values()):
            return True
        return self.server_count() > 0

    def taken_slots(self) -> int:
        return sum(1 for m in self.members.values() if m.phase in IN_MATCH) + len(self.outsiders())

    def everyone_ready(self) -> bool:
        gathering = [m for m in self.members.values() if m.phase == GATHERING]
        return bool(gathering) and all(m.ready for m in gathering)

    # ----- transitions ---------------------------------------------------
    def _leave_match(self, member: Member) -> None:
        """Back to gathering (a failed connect, a disconnect, Don't join, a reload)."""
        if member.token in self.line:
            self.line.remove(member.token)
        if self.gate == member.token and member.first and member.phase != PLAYING:
            # The first player failed before spawning: the next one goes in alone.
            self.force_first = True
        if self.gate == member.token:
            self.gate = None
        member.phase = GATHERING
        member.released_at = member.connected_at = None
        member.first = False
        member.autojoin = False
        member.game_release = None
        member.match_id = None

    def _game_over(self, card: dict[str, Any], now: float) -> None:
        """The first "game over" check-in of a match: the match ends at once."""
        card["id"] = self.match_id or secrets.token_hex(8)
        self.finished_matches.append(card["id"])
        self.match_id = None
        card["map"] = self.status.get("map_title") or self.status.get("map") or ""
        card["length"] = int(now - self.match_start) if self.match_start is not None else None
        self.last_match = card
        self.list_after = self.wall() + LIST_QUIET
        self.match_start = None
        for member in self.members.values():
            if member.phase in (CONNECTING, PLAYING):
                member.ended_card = card["id"]
                member.ended_release = member.game_release
                self._leave_match(member)
                member.ready = False
                member.ended = True        # its browser leaves its game and checks back in fresh
            elif member.phase == LINE:
                dropped_in = member.via == "dropin"
                self._leave_match(member)
                if dropped_in:
                    member.ready = False   # Drop in was for that match, not the next
            member.autojoin = False        # Ready kept: counted for the next countdown
        self.line.clear()
        self.gate = None
        self.force_first = False

    def _complete_card(self, member: Member, release: Any, card: dict[str, Any]) -> None:
        current = self.last_match
        if not current or member.ended_card != current["id"] or release not in (None, member.ended_release):
            return
        if (card["kind"], card["round"]) != (current["kind"], current["round"]):
            return
        expected = current["expected"] or card["expected"]
        if expected and len(current["players"]) >= expected:
            return
        if expected and len(card["players"]) >= expected:
            current["players"] = card["players"]
        else:
            players = {row["name"].casefold(): row for row in current["players"]}
            for row in card["players"]:
                players.setdefault(row["name"].casefold(), row)
            current["players"] = sorted(players.values(), key=lambda row: -row["points"])[:expected or MAX_PLAYERS * 2]
        current["expected"] = expected

    def accepts_ending(self, member: Member, report: dict[str, Any], run: str) -> bool:
        return bool(run and report.get("run") == run and member.phase in (CONNECTING, PLAYING)
                    and report.get("game_over_release") in (None, member.game_release)
                    and report.get("game_match") in (None, member.match_id)
                    and _card(report.get("game_over")) is not None)

    def _cancel_start(self) -> None:
        self.start_signal = None
        self.countdown_end = None

    def expect_restart(self) -> None:
        """The Lobby asked for a game restart (map preparation): the next server run
        keeps membership, order, Host, Ready and a still-valid start signal. An Owner
        stop or a failure before that run is ready ends the expectation."""
        self.restart_from = self.seen_run
        self.restart_state = self.status.get("state")

    def _owner_intervened(self, before: str | None, choice: str | None) -> None:
        """An Owner action: none of the Lobby's restarts, preparations (or their late
        results), ballot or selection outlive it. The start signal and Countdown are
        called off with the server change, as for any restart the Lobby didn't ask for.
        A different Owner map choice becomes the selection once the Owner's run of it is
        ready; an action that keeps the choice leaves the next map to the Lobby again."""
        self.restart_from = None
        self.requested.clear()
        self.selection = None
        self.ballot = None
        if before is not None and choice is not None and choice != before:
            self.owner_map = choice
        elif choice != self.owner_map:
            self.owner_map = None          # (one not taken up yet, by a failed start say, is kept)

    def _retire_match(self) -> None:
        if self.match_id is not None:
            self.finished_matches.append(self.match_id)
        self.match_start = None
        self.match_id = None

    def _release(self, now: float) -> None:
        """The countdown ended: Ready players with their files go into the join line."""
        if not self.match_running():
            self._retire_match()
        self._cancel_start()
        self.restart_from = None
        self.selection = None              # used by this Match
        self.owner_map = None
        self.notice = None
        self.force_first = False
        free = self.max_players - self.taken_slots()
        for member in self.ordered():
            if member.phase != GATHERING or not member.ready:
                continue
            if member.files != "done":
                member.autojoin = True     # joins by itself once the download finishes
            elif free > 0:
                member.phase, member.via = LINE, "release"
                self.line.append(member.token)
                free -= 1

    def _gate_open(self, now: float) -> bool:
        if now - self.last_release < CHAIN_GAP:
            return False
        gate = self.members.get(self.gate) if self.gate else None
        if gate is None or gate.phase not in (CONNECTING, PLAYING):
            return True
        if gate.phase == PLAYING:
            return True
        waited = now - (gate.released_at or now)
        if gate.first:
            return waited >= FIRST_TIMEOUT
        if gate.connected_at is not None:
            return now - gate.connected_at >= CHAIN_GAP
        return waited >= STEP_TIMEOUT

    def _release_next(self, now: float) -> None:
        self.last_match = None             # a new match begins
        member = self.members[self.line.pop(0)]
        someone_in = any(m.phase in (CONNECTING, PLAYING) for m in self.members.values() if m is not member)
        member.first = self.force_first or (not someone_in and not self.outsiders())
        self.force_first = False
        member.phase = CONNECTING
        member.released_at = now
        member.game_release = secrets.token_hex(8)
        if self.match_id is None:
            self.match_id = secrets.token_hex(8)
        member.match_id = self.match_id
        member.connected_at = None
        member.run = self.run()
        self.gate = member.token
        self.last_release = now

    def tick(self, status: dict[str, Any], now: float) -> None:
        was_ready = self.server_ready()
        was_confirmed = self.selection is not None and self.selection_confirmed()
        self.status = status
        status_max = status.get("max_players")
        if type(status_max) is int and 1 <= status_max <= MAX_PLAYERS:
            self.max_players = status_max
        status_next = status.get("next_max_players")
        if type(status_next) is int and 1 <= status_next <= MAX_PLAYERS:
            self.next_max_players = status_next
        else:
            self.next_max_players = self.max_players
        # A new Owner fence: the Owner started, restarted or stopped the game. That wins over
        # all of the Lobby's own map work, however far it got.
        owner = status.get("owner")
        previous = self.owner
        intervened = isinstance(owner, dict) and previous is not None and owner["epoch"] != previous["epoch"]
        if isinstance(owner, dict):
            self.owner = owner
        if intervened:
            self._owner_intervened(previous["choice"], owner["choice"])
        # A restart can finish between two check-ins; a new game run means it happened.
        run = self.run()
        restarted = bool(self.seen_run and run and run != self.seen_run)
        if intervened and self.server_ready() and not restarted:
            self.owner_hold = run              # the fence comes first: that run is being stopped
        held = self.owner_hold is not None and self.owner_hold == run and self.server_ready()
        if not held:
            self.owner_hold = None
        progress = status.get("preparation")
        self._preparation_failed(progress)
        chosen = self.selection
        if chosen is not None and chosen.reask_at is not None and self._taken_up(chosen):
            chosen.reask_at = now + REASK
        # The game down while the supervisor works on (or failed) one of this Lobby's own
        # preparations, the latest or one it superseded, is not an Owner stop or a crash.
        lobby_work = (isinstance(progress, dict) and progress.get("selection") in self.requested
                      and progress.get("state") in ("waiting", "preparing", "failed"))
        # So is a new run for the latest selection's exact attempt that was still unconfirmed:
        # dropping that selection would reopen the ballot. A crash or Owner restart of a run
        # already confirmed for it is still an ordinary restart.
        if (restarted and not lobby_work and not was_confirmed and chosen is not None and chosen.dispatched
                and (status.get("map"), status.get("selection"), status.get("attempt")) == (chosen.map, chosen.id, chosen.attempt)):
            lobby_work = True
        expected = self.restart_from is not None
        if (expected and not lobby_work and status.get("state") in ("stopped", "failed")
                and (run != self.restart_from or status.get("state") != self.restart_state)):
            # An Owner stop or a failure, not the restart the Lobby asked for (a retry
            # starts from a failed run, which stays failed until the supervisor restarts it).
            expected = False
            self.restart_from = None
        if restarted:
            self.finished_matches.clear()
            self.match_id = None
            self.match_start = None
        if run:
            self.seen_run = run
        if restarted or (not was_ready and self.server_ready()):
            # Check-ins can stop while the game is down (a proxy or tunnel in
            # front may close with it), so silence during the outage isn't
            # leaving: everyone keeps their place and Ready.
            for member in self.members.values():
                member.last_seen = max(member.last_seen, now)
        for member in list(self.members.values()):
            loading = member.phase == CONNECTING or (member.phase == LINE and member.resuming)
            limit = DROP_CONNECTING if loading else DROP_AFTER
            if now - member.last_seen > limit:
                self._leave_match(member)
                del self.members[member.token]
        if self.ballot is not None:
            for token in [t for t in self.ballot.votes if t not in self.members]:
                del self.ballot.votes[token]   # a departed player's vote no longer counts
            if now >= self.ballot.ends or self._ballot_decided():
                self._close_ballot()       # early once all voted / majority decided, or at deadline

        if not self.server_ready() or restarted or intervened or held:
            if expected or lobby_work:
                # The restart the Lobby asked for: a still-valid start signal and its deadline stay.
                if self.start_signal == READY_SIGNAL and not self.everyone_ready():
                    self._cancel_start()
            else:
                if restarted or status.get("state") in ("stopping", "stopped", "failed"):
                    self.selection = None  # the server it was prepared on is gone
                    self.ballot = None     # and the start signal that opened the ballot
                if self.countdown_end is not None or self.line:
                    state = "starting" if restarted or self.server_ready() else status.get("state")
                    why = {"stopping": "the server is shutting down", "starting": "the server is restarting",
                           "stopped": "the server went offline", "failed": "the server stopped"}.get(state, "the server isn't ready")
                    self.notice = f"Countdown called off: {why}. It starts again by itself once the server is back." \
                        if self.countdown_end is not None else f"Joining called off: {why}. You keep your Ready."
                self._cancel_start()
            # Players still waiting in the line go back to gathering, Ready kept.
            for token in list(self.line):
                member = self.members[token]
                self.line.remove(token)
                member.phase = GATHERING
            self.gate = None
            for member in self.members.values():
                member.autojoin = False
            if not self.server_ready() or held:
                return
        elif not was_ready:
            self.notice = None     # the server is back
        if expected and (run != self.restart_from or (self.selection is not None and self.selection_confirmed())):
            self.restart_from = None   # the requested restart is up (or reused on the same run)
        if (self.owner_map is not None and self.selection is None and self.status.get("map") == self.owner_map
                and "selection" not in self.status):
            # The Owner's newly chosen map is running for the Owner: it is the Lobby's selection.
            name, self.owner_map = self.owner_map, None
            title = self.status.get("map_title") or name
            self.selection = Selection(name, title, dispatched=True, owner=self.owner["epoch"])

        # Automatic joins: a Ready player whose download finished after the start.
        for member in self.ordered():
            if member.autojoin and member.files == "done" and member.phase == GATHERING:
                member.autojoin = False
                if self.taken_slots() < self.max_players:
                    member.phase, member.via = LINE, "auto"
                    self.line.append(member.token)

        if self.start_signal == READY_SIGNAL and not self.everyone_ready():
            self._cancel_start()           # ordinary automatic cancellation
        elif self.start_signal is None and self.everyone_ready() and not self.match_running():
            self.start_signal = READY_SIGNAL
        if self.start_signal is not None and self.selection is None and self.ballot is None:
            self._settle(now)
        # If the owner changed the player limit while a selection was already confirmed on
        # the old capacity, re-prepare it under a new attempt once a match is starting.
        if (self.start_signal is not None and self.selection is not None and self.match_over()
                and self._capacity_pending() and self._confirmed_on_old_capacity(self.selection)):
            chosen = self.selection
            chosen.owner = None
            chosen.attempt = secrets.token_hex(8)
            chosen.dispatched = False
            chosen.sent = None
            chosen.reask_at = None
            chosen.failure = None
        # A failure the view shows holds the Join line here too, even should that attempt's
        # run turn up ready later: only the Host's retry (a new attempt) clears it.
        confirmed = self.selection_confirmed() and (self.selection is None or self.selection.failure is None)
        if self.start_signal is not None and self.countdown_end is None:
            if confirmed:
                self.countdown_end = now + self.countdown
                self.notice = None
                self.last_match = None
        elif self.countdown_end is not None and now >= self.countdown_end and confirmed:
            self._release(now)
        if not self.match_running() and run and status.get("player_count") == 0:
            # A cached empty probe from before the first spawn cannot retire
            # this match. Wait for the next published probe on this run.
            probed = status.get("probed")
            if self.match_start is None or probed is None or probed >= self.wall() - (now - self.match_start):
                self._retire_match()

        if self.line and self._gate_open(now):
            self._release_next(now)

    # ----- the next map ----------------------------------------------------
    def _settle(self, now: float) -> None:
        """A start signal on an unsettled upcoming map: open a ballot between two catalogue
        maps, or select the only one. With none, the view explains why nothing starts."""
        if self.catalogue is None:
            return
        maps = {m["map"]: m for m in self.catalogue()}
        self.no_map = not maps
        if len(maps) == 1:
            only = next(iter(maps.values()))
            self.selection = Selection(only["map"], only["title"])
        elif len(maps) >= 2:
            names = self.rng.sample(list(maps), 2)
            self.ballot = Ballot([dict(maps[name]) for name in names], now + self.ballot_length)

    def vote(self, member: Member, ballot: Any, name: Any) -> None:
        """A gathering member's one vote in the open ballot; a new vote replaces theirs."""
        current = self.ballot
        if current is None or not isinstance(ballot, str) or ballot != current.id:
            raise LobbyError("ballot_closed")
        if member.phase != GATHERING:
            raise LobbyError("not_allowed")
        if not isinstance(name, str) or name not in {c["map"] for c in current.candidates}:
            raise LobbyError("unknown_map")
        current.votes[member.token] = name

    def _ballot_decided(self) -> bool:
        """True once every gathering member has voted, or one candidate has an unbeatable majority."""
        ballot = self.ballot
        if ballot is None:
            return False
        gathering = {m.token for m in self.members.values() if m.phase == GATHERING}
        total = len(gathering)
        if total == 0:
            return False
        counts = {c["map"]: 0 for c in ballot.candidates}
        voted = 0
        for token, name in ballot.votes.items():
            if token in gathering and name in counts:
                counts[name] += 1
                voted += 1
        return voted >= total or max(counts.values()) * 2 > total

    def _close_ballot(self) -> None:
        """Most votes wins; a tie, no votes included, goes to a random tied candidate."""
        ballot, self.ballot = self.ballot, None
        counts = {c["map"]: 0 for c in ballot.candidates}
        for name in ballot.votes.values():
            counts[name] += 1
        top = max(counts.values())
        tied = [name for name, count in counts.items() if count == top]
        winner = tied[0] if len(tied) == 1 else self.rng.choice(tied)
        chosen = next(c for c in ballot.candidates if c["map"] == winner)
        self.selection = Selection(chosen["map"], chosen["title"])

    def _preparation_failed(self, progress: Any) -> bool:
        """Published progress says the latest selection's current attempt failed; it is
        recorded on the selection. Progress for any other selection or attempt is ignored."""
        chosen = self.selection
        if (chosen is None or not isinstance(progress, dict) or progress.get("state") != "failed"
                or (progress.get("map"), progress.get("selection"), progress.get("attempt")) != (chosen.map, chosen.id, chosen.attempt)):
            return False
        if chosen.failure is None:
            chosen.failure = START_LIMIT if progress.get("reason") == "start-limit-hit" else FAILED
        return True

    def choose(self, member: Member, name: str, title: str) -> None:
        """The Host's choice of a catalogue map (validated by the caller) for the next Match.
        During a live Match it is staged: the running Match keeps its map."""
        if self.host() is not member:
            raise LobbyError("not_allowed")
        self.ballot = None                 # a direct choice ends any vote at once
        self.owner_map = None              # and is later than any Owner choice not taken up yet
        self.selection = Selection(name, title)

    def match_over(self) -> bool:
        """Nothing of a Match is left in the Lobby: nobody in it or on the server, and every
        page sent back by Game Over has shown its result and checked in fresh. Whether the
        old server is really empty is the supervisor's to establish with its own probe."""
        return not self.match_running() and not any(m.ended for m in self.members.values())

    def preparation(self, now: float) -> dict[str, str] | None:
        """Send the latest selection once the previous Match is over. Resend an
        unanswered request unchanged after REASK seconds without published progress."""
        chosen = self.selection
        if chosen is None or not self.match_over():
            return None
        if chosen.dispatched:
            if chosen.reask_at is None or now < chosen.reask_at:
                return None
            chosen.reask_at = None
            return chosen.sent
        chosen.dispatched, chosen.reask_at = True, None
        if chosen.id not in self.requested:
            self.requested.append(chosen.id)
        self.expect_restart()
        chosen.sent = {"cmd": "prepare", "map": chosen.map, "selection": chosen.id, "attempt": chosen.attempt,
                       "owner": self.owner["epoch"] if self.owner else None}
        return chosen.sent

    def _taken_up(self, chosen: Selection) -> bool:
        """The supervisor's published progress or run names this selection's attempt."""
        progress = self.status.get("preparation")
        named = (progress.get("selection"), progress.get("attempt")) if isinstance(progress, dict) else None
        return (chosen.id, chosen.attempt) in (named, (self.status.get("selection"), self.status.get("attempt")))

    def prepared(self, request: dict[str, str], reply: dict[str, Any] | None, now: float) -> None:
        """The supervisor's answer to a preparation request: accepted (a restart is coming),
        reused (no restart), refused, or fenced off by a newer Owner action. Only its
        evidence later confirms the map. No answer (None) is not a refusal: the request
        stays dispatched, and the supervisor's published progress decides."""
        chosen = self.selection
        if chosen is None or (chosen.id, chosen.attempt) != (request.get("selection"), request.get("attempt")):
            return
        chosen.reask_at = now + REASK if reply is None else None
        if reply is None:
            return
        if reply.get("ok") is True and reply.get("outcome") == "preparing":
            return
        self.restart_from = None
        if reply.get("ok") is not True and reply.get("error") != "owner_action":
            # (owner_action: the Owner acted after this Lobby last looked, and its fence,
            # published already, drops this selection on the next check-in.)
            chosen.failure = START_LIMIT if reply.get("error") == "start-limit-hit" else FAILED

    # ----- requests ------------------------------------------------------
    def join(self, name: str, now: float, report: dict[str, Any] | None = None) -> Member:
        name = " ".join(name.split()) if isinstance(name, str) else ""
        if not NAME.match(name):
            raise LobbyError("invalid_name")
        report = report or {}
        release = report.get("game_release")
        run = report.get("run")
        recovery = release if isinstance(run, str) and run and isinstance(release, str) and GAME_RELEASE.fullmatch(release) else None
        for member in self.members.values():
            if member.name.casefold() == name.casefold():
                if member.game_release or member.ended_release:
                    known = run == member.run and recovery == (member.game_release or member.ended_release)
                else:
                    known = run == member.recovery_run and recovery == member.recovery_release
                if recovery and known:
                    return member   # a connection recovering from a lost join response
                raise LobbyError("name_taken")
        if len(self.members) >= MAX_MEMBERS:
            raise LobbyError("lobby_full")
        self.counter += 1
        member = Member(token=secrets.token_urlsafe(18), name=name, order=self.counter, last_seen=now,
                        recovery_release=recovery, recovery_run=run if recovery else None)
        self.members[member.token] = member
        return member

    def report(self, member: Member, report: dict[str, Any], now: float) -> bool | None:
        """Apply what the member's own browser says about itself."""
        member.last_seen = now
        member.resuming = report.get("state") == "resuming"
        stale = report.get("run") != self.run() or not self.run()
        fresh = report.get("fresh") is True
        ending = "game_over" in report
        if ending:
            card = _card(report["game_over"])
            if stale or card is None:
                return True  # acknowledge obsolete or invalid ending reports without applying their state
            release = report.get("game_over_release")
            if self.accepts_ending(member, report, self.run()):
                self._game_over(card, now)
            else:
                self._complete_card(member, release, card)
                if not member.ended or release not in (None, member.ended_release):
                    return True
            if not fresh:
                return True
        files = report.get("files")
        if files in FILES:
            member.files = files
        progress = report.get("progress")
        if isinstance(progress, int) and not isinstance(progress, bool):
            member.progress = max(0, min(100, progress))
        if member.files == "failed":
            if member.phase == LINE or (member.phase == CONNECTING and report.get("state") in (GATHERING, "resuming")):
                self._leave_match(member)  # it can't start the game: don't hold a slot or the line
            member.ready = False
            member.autojoin = False
        if fresh:
            # A page (re)load: "Back to launcher", or rejoining after nzp-auth restarted.
            if member.phase != GATHERING:
                self._leave_match(member)
            member.ready = False
            member.autojoin = False
            if member.ended and self.list_after is not None:
                self.list_after = max(self.list_after, self.wall() + LIST_LEAVE)
            member.ended = False
        if ending:
            return True
        state = report.get("state")
        if state == "resuming":
            if (member.phase == CONNECTING and member.released_at is not None
                    and (member.run != self.run() or now - member.released_at >= RESUME_TIMEOUT)):
                self._leave_match(member)
                member.ready = False
            return
        if state not in REPORTED:
            return
        if member.ended and report.get("run") != member.run:
            member.ended = False           # this browser never started the game that ended
        if member.ended:
            return                         # the game Game Over ended; the page checks in fresh soon
        if state == GATHERING:
            # "left" means the browser's game ended (failed connect, disconnect,
            # Host_EndGame). Without it the browser simply hasn't seen its
            # release yet, unless that has taken far too long.
            late = member.phase == CONNECTING and now - (member.released_at or now) > START_TIMEOUT
            left = report.get("left") is True
            if member.phase in (CONNECTING, PLAYING) and (left or late):
                self._leave_match(member)
                member.ready = False
            # A disconnected tab may still show an old game after its card
            # has cleared or the server has moved on to another run.
            if left and member.phase == GATHERING:
                match, run = report.get("game_match"), report.get("run")
                if isinstance(match, str) and GAME_RELEASE.fullmatch(match):
                    if match in self.finished_matches or (isinstance(run, str) and run and self.run() and stale):
                        member.ended = True
            return
        if stale:
            # Still showing a game from before the server restarted.
            if member.phase in (CONNECTING, PLAYING):
                self._leave_match(member)
                member.ready = False
            return
        if member.phase in (GATHERING, LINE):
            # Already in the game (e.g. nzp-auth restarted mid-match): keep them in.
            match = report.get("game_match")
            if match is None and self.finished_matches:
                # A launcher opened before match IDs cannot safely reattach to a newer match.
                match = self.finished_matches[-1]
            if isinstance(match, str) and GAME_RELEASE.fullmatch(match):
                if match in self.finished_matches:
                    member.ended = True
                    already_known = (member.ended_card == match and member.ended_release == report.get("game_release")
                                     and member.run == self.run())
                    member.ended_card = match if report.get("game_match") == match or already_known else None
                    member.ended_release = report.get("game_release")
                    member.run = self.run()
                    return
                if self.match_id and match != self.match_id:
                    return   # a different match now owns the join line
                self.match_id = match
            if self.match_id is None:
                self.match_id = secrets.token_hex(8)
            if member.token in self.line:
                self.line.remove(member.token)
            member.phase = CONNECTING
            member.run = self.run()
            member.released_at = member.released_at or now
            release = report.get("game_release")
            member.game_release = release if isinstance(release, str) and GAME_RELEASE.fullmatch(release) else secrets.token_hex(8)
            member.match_id = self.match_id
            member.ready = False
        if report.get("connected") is True and member.connected_at is None:
            member.connected_at = now
        if state == PLAYING:
            member.phase = PLAYING
            if self.match_start is None:
                self.match_start = now

    def act(self, member: Member, action: str, now: float, *, expected_match: Any = None) -> None:
        if action == "ready":
            if member.phase == GATHERING and member.files != "failed":
                member.ready = True
        elif action == "unready":
            member.ready = False
            member.autojoin = False
            self._cancel_start()           # including a Host's Start now
        elif action == "start":
            if self.host() is not member or member.phase != GATHERING or member.files == "failed":
                raise LobbyError("not_allowed")
            if (not self.server_ready() and self.selection is None) or self.match_running():
                raise LobbyError("not_allowed")
            member.ready = True
            self.last_match = None
            if self.countdown_end is not None:
                self.countdown_end = now          # skip the rest of the countdown
            else:
                self.start_signal = HOST_SIGNAL   # the Countdown begins on the next tick
        elif action == "retry":
            # The Host tries the failed (or refused) map again under a new attempt, so the
            # earlier attempt's late result cannot complete it.
            chosen = self.selection
            if self.host() is not member or chosen is None or chosen.failure is None or self.match_running():
                raise LobbyError("not_allowed")
            chosen.attempt, chosen.dispatched, chosen.failure = secrets.token_hex(8), False, None
        elif action == "dropin":
            # On Reconnect, the departing player's last published server presence
            # can linger. Count the other lobby players and outsiders instead.
            if expected_match is not None and (expected_match != self.match_id or self.taken_slots() == 0):
                raise LobbyError("match_ended")
            if member.phase != GATHERING or member.files != "done" or not self.match_running():
                raise LobbyError("not_allowed")
            if self.taken_slots() >= self.max_players:
                raise LobbyError("match_full")
            member.phase, member.via = LINE, "dropin"
            member.autojoin = False
            self.line.append(member.token)
        elif action == "dontjoin":
            if member.phase == LINE or (member.phase == CONNECTING and member.connected_at is None):
                self._leave_match(member)
                member.ready = False
        elif action != "checkin":
            raise LobbyError("unknown_action")

    # ----- what a browser sees -------------------------------------------
    def view(self, you: Member | None, now: float) -> dict[str, Any]:
        released = sum(1 for m in self.members.values() if m.phase in (CONNECTING, PLAYING))
        host = self.host()
        roster = []
        for m in self.ordered():
            entry: dict[str, Any] = {
                "name": m.name, "host": m is host, "you": m is you, "ready": m.ready,
                "files": m.files, "progress": m.progress, "phase": m.phase, "autojoin": m.autojoin,
            }
            if m.phase == LINE:
                entry["pos"] = released + self.line.index(m.token) + 1
            roster.append(entry)
        running = self.match_running()
        countdown = None
        if self.countdown_end is not None:
            countdown = max(0.0, round(self.countdown_end - now, 1))
        selection = None
        if self.selection is not None:
            if self.selection.failure is not None:
                state, countdown = self.selection.failure, None   # the Join line is held
            elif self.selection_confirmed():
                state = "ready"
            elif self._capacity_pending() and self.start_signal is None and self._confirmed_on_old_capacity(self.selection):
                # Re-preparation waits for a start signal so an idle toggle stays quiet and reversible.
                state = "ready"
            elif not self.selection.dispatched:
                state = "staged"           # for the next Match, once this one is over
            elif self.countdown_end is not None and now >= self.countdown_end:
                state, countdown = "waiting", None
            else:
                state = "preparing"
            selection = {"map": self.selection.map, "title": self.selection.title, "state": state}
        ballot = None
        if self.ballot is not None:
            counts = {c["map"]: 0 for c in self.ballot.candidates}
            for name in self.ballot.votes.values():
                counts[name] += 1
            ballot = {"id": self.ballot.id, "total": self.ballot_length,
                      "left": max(0.0, round(self.ballot.ends - now, 1)),
                      "candidates": [{**c, "votes": counts[c["map"]]} for c in self.ballot.candidates]}
        busy = (countdown is not None or bool(self.line) or ballot is not None
                or (selection is not None and selection["state"] not in ("ready", "staged", FAILED, START_LIMIT))
                or any(m.phase == CONNECTING or m.autojoin for m in self.members.values()))
        active_cap = self.max_players if running else self.next_max_players
        data: dict[str, Any] = {
            "members": roster,
            "outside": self.outsiders(),
            "match_running": running,
            "playing": self.taken_slots(),
            "full": self.taken_slots() >= active_cap,
            "max_players": active_cap,
            "next_max_players": self.next_max_players,
            "countdown": countdown,
            "countdown_total": self.countdown,
            "waiting_for_server": (not self.server_ready() and not running and self.everyone_ready()
                                   and selection is None),
            "selection": selection,
            "ballot": ballot,
            "notice": (NO_MAP if self.no_map and self.start_signal is not None and self.selection is None
                       and self.ballot is None else self.notice),
            "poll": POLL_ACTIVE if busy else POLL_IDLE,
            "last_match": self.last_match,
        }
        if you is not None:
            mine: dict[str, Any] = {
                "name": you.name, "phase": you.phase, "ready": you.ready, "autojoin": you.autojoin,
                "host": you is host, "go": you.phase in (CONNECTING, PLAYING), "run": you.run, "via": you.via,
                "ended": you.ended, "release": you.game_release, "match": you.match_id,
                "vote": self.ballot.votes.get(you.token) if self.ballot is not None else None,
            }
            if you.phase == LINE:
                index = self.line.index(you.token)
                mine["pos"] = released + index + 1
                mine["index"] = index
                ahead = self.members.get(self.line[index - 1]) if index > 0 else self.members.get(self.gate or "")
                if ahead is not None:
                    mine["ahead"] = ahead.name
                    mine["ahead_phase"] = ahead.phase
                    if index == 0 and ahead.first and ahead.phase == CONNECTING and ahead.released_at is not None:
                        mine["first_wait"] = int(now - ahead.released_at)
                        mine["ahead_first"] = True
            data["you"] = mine
        return data


def _count(value: Any, high: int) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= high:
        return None
    return value


def _card(report: Any) -> dict[str, Any] | None:
    """The last-match card from a browser's "game over" check-in, or None if it is malformed."""
    if not isinstance(report, dict) or report.get("kind") not in ("over", "escaped"):
        return None
    reached = _count(report.get("round"), 100000)
    stats = report.get("stats")
    if reached is None or not isinstance(stats, list) or len(stats) > MAX_PLAYERS * 2:
        return None
    players = []
    for row in stats:
        # A bad row (e.g. an unprintable direct-connect name) is left off the card;
        # the Game Over still counts.
        name = row.get("name") if isinstance(row, dict) else None
        if not isinstance(name, str):
            continue
        name = " ".join("".join(ch for ch in name if ch.isprintable()).split())[:31]
        values = {key: _count(row.get(key), 10**9) for key in STAT_KEYS}
        if not name or any(v is None for v in values.values()):
            continue
        players.append({"name": name, **values})
    players.sort(key=lambda p: -p["points"])
    expected = _count(report.get("expected"), MAX_PLAYERS * 2)
    return {"kind": report["kind"], "round": reached, "players": players, "expected": expected or None}
