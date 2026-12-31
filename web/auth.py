"""Public player authentication and game status application."""

from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import threading
import time
import urllib.parse
from collections import defaultdict, deque
from datetime import timedelta
from typing import Any, Callable

from flask import Flask, Response, abort, jsonify, redirect, render_template_string, request, session
from flask.sessions import SecureCookieSessionInterface
from itsdangerous import URLSafeTimedSerializer
from werkzeug.security import check_password_hash

from . import fixtures
from .control import DEFAULT_LOBBY_SOCKET, DEFAULT_STATE_FILE, ControlError, read_state
from .control import request as control_request
from .lobby import BALLOT, COUNTDOWN, DEFAULT_MAX_PLAYERS, MAX_PLAYERS, Lobby, LobbyError
from .maps import MAP_NAME as _MAP_NAME, available_maps, map_image

_LOGIN_STYLE = """
:root { color-scheme: dark; font-family: Arial, sans-serif; background: #1d201a; color: #f0eee4; }
* { box-sizing: border-box; }
body { margin: 0; min-width: 320px; min-height: 100vh; display: grid; place-items: center; padding: 24px 16px; }
main { width: min(100%, 24rem); }
h1 { margin: 0 0 8px; color: #fcfaf3; font-size: 2rem; line-height: 1.15; }
p { margin: 0 0 24px; color: #dedfcd; line-height: 1.5; }
label { display: block; margin-bottom: 8px; font-weight: 700; }
input, button { width: 100%; min-height: 3rem; border-radius: 0; font: inherit; }
input { padding: 0 12px; border: 1px solid #889279; background: #141812; color: #f0eee4; }
button { margin-top: 12px; border: 0; background: #e1ecaf; color: #151a10; font-weight: 700; cursor: pointer; }
button:hover { background: #f2f8d4; }
button.quiet { border: 1px solid #889279; background: none; color: #f0eee4; }
a.go { display: grid; place-items: center; min-height: 3rem; background: #e1ecaf; color: #151a10; font-weight: 700; text-decoration: none; }
:focus-visible { outline: 3px solid #eff6c4; outline-offset: 3px; }
.error { margin: 16px 0 0; color: #ffb19d; }
"""

# The page's only allowance beyond "nothing": this exact stylesheet, by hash.
_LOGIN_STYLE_SOURCE = "'sha256-" + base64.b64encode(hashlib.sha256(_LOGIN_STYLE.encode("utf-8")).digest()).decode("ascii") + "'"

_LOGIN_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="theme-color" content="#1d201a"><title>Sign in</title><style>{{ style|safe }}</style></head><body><main>
{% if session.get('authenticated') %}
<h1>You’re signed in</h1>
<p>Signing out only affects this browser.</p>
<a class="go" href="/">Choose a game</a>
<form method="post" action="/auth/logout">
  <input type="hidden" name="csrf_token" value="{{ csrf_token }}">
  <button class="quiet" type="submit">Sign out</button>
</form>
{% elif unavailable %}
<h1>Sign-in is unavailable</h1>
<p>Ask the server owner to check the container logs.</p>
{% else %}
<h1>Sign in to play</h1>
<p>Use the player password the server owner gave you.</p>
<form method="post" action="/auth/login">
  <input type="hidden" name="csrf_token" value="{{ csrf_token }}">
  <label for="password">Player password</label>
  <input id="password" type="password" name="password" required autofocus autocomplete="current-password"{% if error %} aria-describedby="error" aria-invalid="true"{% endif %}>
  <button type="submit">Sign in</button>
</form>
{% endif %}
{% if error %}<p class="error" id="error" role="alert">{{ error }}</p>{% endif %}
</main></body></html>"""

_READINESS_MAX_BYTES = 4096
_CREDENTIALS_KEY = "nzp.player_credentials"
_LOBBY_ID = re.compile(r"[0-9a-f]{16}")


def origins_from(value: str) -> tuple[str, ...]:
    """Allowed origins from a space- or comma-separated list (already validated by the supervisor)."""
    return tuple(item for item in re.split(r"[\s,]+", value.strip()) if item)


class CredentialFile:
    """The player password hash and session key, re-read whenever the file is replaced.

    The supervisor rotates the password by atomically switching the set this
    path points to, so the new hash and key apply to the next request without
    restarting this app (which would empty the lobby). A missing or broken file means nobody
    can sign in and every session is invalid (fail closed).
    """

    def __init__(self, path: str):
        self.path = path
        self._lock = threading.Lock()
        self._signature: tuple[int, int, int] | None = None
        self._value: tuple[str, str] | None = None

    def load(self) -> tuple[str, str] | None:
        with self._lock:
            try:
                stat = os.stat(self.path)
            except OSError:
                self._signature, self._value = None, None
                return None
            signature = (stat.st_ino, stat.st_mtime_ns, stat.st_size)
            if signature != self._signature:
                value = None
                try:
                    with open(self.path, "rb") as handle:
                        data = json.loads(handle.read(16384))
                    if (isinstance(data, dict) and isinstance(data.get("hash"), str) and data["hash"]
                            and isinstance(data.get("session_key"), str) and len(data["session_key"]) >= 16):
                        value = (data["hash"], data["session_key"])
                except (OSError, ValueError):
                    value = None
                self._signature, self._value = signature, value
            return self._value


class _PlayerSessionInterface(SecureCookieSessionInterface):
    """Signs sessions with the request's player session key; none means no sessions.

    The key comes from the credentials read once per request (see credentials()
    in create_app), so a reply is signed with the key that belongs to the hash
    its password was checked against, even if the password is rotated meanwhile.
    """

    def get_signing_serializer(self, app: Flask):
        key = app.extensions["nzp_session_key"]()
        if not key:
            return None
        return URLSafeTimedSerializer(key, salt=self.salt, serializer=self.serializer,
                                      signer_kwargs={"key_derivation": self.key_derivation, "digest_method": self.digest_method})


def release_tag(release_id: str) -> str:
    """Short release fingerprint the launcher sends on /socket (matches launcher.js)."""
    return hashlib.sha256(release_id.encode("utf-8")).hexdigest()[:12]


def read_game_status(
    release_id: str,
    readiness_file: str,
    show: Callable[[], dict[str, str]] = read_state,
    max_age: float = 60.0,
    now: Callable[[], float] = time.time,
    include_run: bool = False,
) -> dict[str, Any]:
    """Report readiness only when evidence belongs to the current invocation.

    show() returns the supervisor's systemd-like properties (state.json).
    include_run adds "run", a short fingerprint of the game's run id, so the
    lobby can tell a game that restarted from one that didn't. /api/status
    leaves it out. release_tag is what the launcher sends on /socket; browsers
    without WebCrypto (plain HTTP on a LAN address) can't compute it.
    """
    props = show()
    active = props.get("ActiveState", "")
    invocation = props.get("InvocationID", "")
    result = props.get("Result", "")
    base: dict[str, Any] = {
        "state": "failed",
        "ready": False,
        "release_id": release_id,
        "release_tag": release_tag(release_id),
        "reason": "status_unavailable",
    }

    def attach_limits(data: Any = None) -> dict[str, Any]:
        limits = _player_limits_from(data) if data is not None else read_player_limit_state(readiness_file)
        if limits is not None:
            base["max_players"] = limits["max_players"]
            base["next_max_players"] = limits["next_max_players"]
        return base

    if not props:
        return attach_limits()
    if include_run and invocation:
        base["run"] = hashlib.sha256(invocation.encode("utf-8")).hexdigest()[:12]
    if active == "failed":
        base.update(state="failed", reason="game_failed")
        return attach_limits()
    if active in {"inactive", "deactivating"}:
        base.update(state="stopped" if active == "inactive" else "stopping", reason=None)
        return attach_limits()
    if active == "activating":
        base.update(state="starting", reason=None)
        return attach_limits()
    if active != "active":
        base.update(state="failed", reason="service_not_active")
        return attach_limits()
    if result not in {"", "success"}:
        base.update(state="failed", reason="service_failed")
        return attach_limits()
    try:
        with open(readiness_file, "rb") as evidence_file:
            raw = evidence_file.read(_READINESS_MAX_BYTES + 1)
        if len(raw) > _READINESS_MAX_BYTES:
            raise ValueError("oversized evidence")
        evidence = json.loads(raw)
    except (OSError, ValueError, json.JSONDecodeError):
        base.update(state="starting", reason="readiness_evidence_missing_or_invalid")
        return base
    attach_limits(evidence)
    if not isinstance(evidence, dict) or evidence.get("invocation_id") != invocation:
        base.update(state="starting", reason="readiness_evidence_stale")
        return base
    # The supervisor refreshes evidence every 15 s. Evidence that stops
    # being refreshed (timer stopped, probe blocked, listener lost) must not
    # keep reporting "ready" forever.
    updated = evidence.get("updated")
    if not isinstance(updated, (int, float)) or isinstance(updated, bool) or now() - updated > max_age:
        base.update(state="starting", reason="readiness_probe_stale")
        return base
    evidence_state = evidence.get("state")
    if evidence_state == "failed":
        base.update(state="failed", reason="game_readiness_failed")
        return base
    # This matches nzp_supervisor.game's readiness.json schema. It doesn't
    # contain a release_id; release_id here describes the image's client/server
    # pair, while invocation_id binds evidence to one run of the game.
    if evidence_state != "ready" or evidence.get("map_loaded") is not True or evidence.get("fteqw_upgrade") is not True:
        base.update(state="starting", reason="game_readiness_incomplete")
        return base
    base.update(state="ready", ready=True, reason=None, probed=updated)
    # The Lobby selection and attempt this run was prepared for (the Lobby's start gate).
    selection, attempt = evidence.get("selection"), evidence.get("attempt")
    if isinstance(selection, str) and _LOBBY_ID.fullmatch(selection) and isinstance(attempt, str) and _LOBBY_ID.fullmatch(attempt):
        base.update(selection=selection, attempt=attempt)
    # Which co-op map is running (the map this run was started on).
    name, title = evidence.get("map"), evidence.get("map_title")
    if isinstance(name, str) and _MAP_NAME.match(name):
        base["map"] = name
        base["map_title"] = " ".join(title.split())[:48] if isinstance(title, str) and title.strip() else name
    # Who is on the game server, from the same status reply (no extra query).
    players = evidence.get("players")
    if isinstance(players, list):
        names = [" ".join("".join(ch for ch in n if ch.isprintable()).split())[:31] for n in players[:8] if isinstance(n, str)]
        base["players"] = [n for n in names if n]
        count = evidence.get("player_count")
        base["player_count"] = count if isinstance(count, int) and not isinstance(count, bool) and 0 <= count <= 64 else len(base["players"])
    return base


_PREPARATION_STATES = ("waiting", "preparing", "ready", "failed")


def _readiness_entry(readiness_file: str, key: str) -> Any:
    """One top-level entry of readiness.json, whatever state the game is in; None when unreadable."""
    try:
        with open(readiness_file, "rb") as evidence_file:
            raw = evidence_file.read(_READINESS_MAX_BYTES + 1)
        if len(raw) > _READINESS_MAX_BYTES:
            return None
        return json.loads(raw).get(key)
    except (OSError, ValueError, AttributeError):
        return None


def _player_limits_from(data: Any) -> dict[str, int] | None:
    if not isinstance(data, dict):
        return None
    max_p = data.get("max_players")
    next_p = data.get("next_max_players")
    if type(max_p) is not int or not 1 <= max_p <= MAX_PLAYERS:
        return None
    if type(next_p) is not int or not 1 <= next_p <= MAX_PLAYERS:
        next_p = max_p
    result: dict[str, int] = {"max_players": max_p, "next_max_players": next_p}
    saved = data.get("saved_player_limit")
    if type(saved) is int and saved in (4, 8):
        result["saved_player_limit"] = saved
    ceiling = data.get("max_players_ceiling")
    if type(ceiling) is int and 1 <= ceiling <= MAX_PLAYERS:
        result["max_players_ceiling"] = ceiling
    return result


def read_player_limit_state(readiness_file: str) -> dict[str, int] | None:
    """Published player-limit state from readiness.json, whatever state the game is in."""
    try:
        with open(readiness_file, "rb") as evidence_file:
            raw = evidence_file.read(_READINESS_MAX_BYTES + 1)
        if len(raw) > _READINESS_MAX_BYTES:
            return None
        data = json.loads(raw)
    except (OSError, ValueError):
        return None
    return _player_limits_from(data)


def read_owner(readiness_file: str) -> dict[str, Any] | None:
    """The supervisor's Owner fence ("owner" in readiness.json): an epoch every Owner start,
    restart and stop moves on, and the Owner's map choice then (None before the first). The
    Lobby treats a new epoch as an Owner action and sends the epoch it last saw with each
    preparation request. None when absent or malformed."""
    found = _readiness_entry(readiness_file, "owner")
    if not isinstance(found, dict):
        return None
    epoch, choice = found.get("epoch"), found.get("choice")
    if type(epoch) is not int or not 0 <= epoch < 2 ** 53:
        return None
    if choice is not None and not (isinstance(choice, str) and _MAP_NAME.match(choice)):
        return None
    return {"epoch": epoch, "choice": choice}


def read_preparation(readiness_file: str) -> dict[str, str] | None:
    """The supervisor's progress on the Lobby's latest preparation request ("preparation"
    in readiness.json), whatever state the game is in: a prepared run that fails leaves the
    game failed. It names its map, selection and attempt, so the Lobby applies it only to
    that exact request. None when absent or malformed."""
    found = _readiness_entry(readiness_file, "preparation")
    if not isinstance(found, dict):
        return None
    name, selection, attempt, state = (found.get(k) for k in ("map", "selection", "attempt", "state"))
    if not (isinstance(name, str) and _MAP_NAME.match(name) and isinstance(selection, str) and _LOBBY_ID.fullmatch(selection)
            and isinstance(attempt, str) and _LOBBY_ID.fullmatch(attempt) and state in _PREPARATION_STATES):
        return None
    progress = {"map": name, "selection": selection, "attempt": attempt, "state": state}
    reason = found.get("reason")
    if state == "failed":
        progress["reason"] = reason if isinstance(reason, str) and re.fullmatch(r"[a-z-]{1,32}", reason) else "failed"
    return progress


def _started_map(path: str) -> str | None:
    """The map the supervisor recorded for the current run (world-readable)."""
    try:
        with open(path, "rb") as handle:
            data = json.loads(handle.read(1024))
    except (OSError, ValueError):
        return None
    name = data.get("map") if isinstance(data, dict) else None
    return name if isinstance(name, str) and _MAP_NAME.match(name) else None


def create_app(config: dict[str, Any] | None = None) -> Flask:
    app = Flask(__name__)
    state_file = os.environ.get("NZP_STATE_FILE", DEFAULT_STATE_FILE)
    try:
        raw_max_players = os.environ.get("NZP_MAX_PLAYERS", "")
        max_players = min(MAX_PLAYERS, max(1, int(raw_max_players or DEFAULT_MAX_PLAYERS)))
    except ValueError:
        max_players = DEFAULT_MAX_PLAYERS
    app.config.from_mapping(
        # SECRET_KEY and PLAYER_PASSWORD_HASH are used only without CREDENTIALS_FILE (tests).
        SECRET_KEY=secrets.token_urlsafe(48),
        PLAYER_PASSWORD_HASH="",
        CREDENTIALS_FILE=os.environ.get("NZP_PLAYER_CREDENTIALS", ""),
        PUBLIC_ORIGINS=origins_from(os.environ.get("NZP_PUBLIC_ORIGINS", "http://localhost:8080")),
        RELEASE_ID=os.environ.get("NZP_RELEASE_ID", "unknown-release"),
        READINESS_MAX_AGE=60.0,
        READINESS_FILE=os.environ.get("NZP_READINESS_FILE", "/run/nzp/game/readiness.json"),
        SESSION_COOKIE_NAME="nzp_player_session",
        SESSION_COOKIE_HTTPONLY=True,
        # Secure unless every player origin is plain HTTP (see NZP_COOKIE_SECURE).
        SESSION_COOKIE_SECURE=os.environ.get("NZP_PLAYER_COOKIE_SECURE", "1") == "1",
        SESSION_COOKIE_SAMESITE="Strict",
        SESSION_COOKIE_PATH="/",
        SESSION_COOKIE_DOMAIN=None,
        PERMANENT_SESSION_LIFETIME=timedelta(hours=8),
        SESSION_REFRESH_EACH_REQUEST=False,
        MAX_CONTENT_LENGTH=4096,
        LOGIN_WINDOW_SECONDS=900,
        LOGIN_MAX_ATTEMPTS=10,
        LOGIN_CLOCK=time.monotonic,
        STATE_FILE=state_file,
        GAME_STATE=None,
        MAPS_PK3=os.environ.get("NZP_MAPS_PK3", "/opt/nzp/runtime/nzp/game.pk3"),
        STARTED_MAP_FILE=os.environ.get("NZP_STARTED_MAP_FILE", "/run/nzp/game/map.json"),
        LOBBY_CLOCK=time.monotonic,
        STATUS_WALL_CLOCK=time.time,
        STATUS_CACHE_SECONDS=1.0,
        LOBBY_SOCKET=os.environ.get("NZP_LOBBY_SOCKET", DEFAULT_LOBBY_SOCKET),
        PREPARE_MAP=None,   # tests replace the supervisor's lobby socket with a fake
        LOBBY_RANDOM=None,  # tests script the ballot's random picks; None: the system's randomness
        MAX_PLAYERS=max_players,
        # None unless an isolated verification instance names a fixture file (web/fixtures.py).
        FIXTURES=fixtures.from_environ(os.environ),
    )
    if config:
        app.config.update(config)

    credential_files: dict[str, CredentialFile] = {}

    def load_credentials() -> tuple[str, str] | None:
        path = app.config["CREDENTIALS_FILE"]
        if not path:
            return (app.config["PLAYER_PASSWORD_HASH"], app.config["SECRET_KEY"])
        if path not in credential_files:
            credential_files[path] = CredentialFile(path)
        return credential_files[path].load()

    def credentials() -> tuple[str, str] | None:
        """The hash and session key, read once per request (first when the session is opened).

        Reading them again later in the same request could check a password
        against the old hash and then sign the new session with the rotated key.
        """
        if _CREDENTIALS_KEY not in request.environ:
            request.environ[_CREDENTIALS_KEY] = load_credentials()
        return request.environ[_CREDENTIALS_KEY]

    def session_key() -> str | None:
        current = credentials()
        return current[1] if current else None

    app.extensions["nzp_session_key"] = session_key
    app.session_interface = _PlayerSessionInterface()

    def ballot_maps() -> list[dict[str, Any]]:
        """The maps a ballot may offer: the Release's co-op catalogue."""
        return [{"map": m.name, "title": m.title, "image": m.image is not None}
                for m in available_maps(app.config["MAPS_PK3"])]

    found = app.config["FIXTURES"]
    lobby = Lobby(clock=app.config["LOBBY_CLOCK"], max_players=app.config["MAX_PLAYERS"],
                  countdown=found.countdown_seconds if found else COUNTDOWN,
                  ballot=found.ballot_seconds if found else BALLOT,
                  catalogue=ballot_maps, rng=app.config["LOBBY_RANDOM"])
    app.extensions["nzp_lobby"] = lobby
    scripted = fixtures.ScriptedPreparation(found.preparation_script()) if found and found.preparation else None
    status_cache: dict[str, Any] = {"at": float("-inf"), "sig": None, "value": None}

    def _stat_signature(path: str) -> tuple[int, int, int] | None:
        try:
            st = os.stat(path)
        except OSError:
            return None
        return (st.st_ino, st.st_mtime_ns, st.st_size)

    def game_state_reader() -> Callable[[], dict[str, str]]:
        custom = app.config["GAME_STATE"]
        if custom is not None:
            return custom
        path = app.config["STATE_FILE"]
        return lambda: read_state(path)

    attempts: dict[str, deque[float]] = defaultdict(deque)
    attempt_lock = threading.Lock()

    @app.before_request
    def enforce_origin_for_mutations() -> None:
        if request.method in {"POST", "PUT", "PATCH", "DELETE"}:
            origin = request.headers.get("Origin")
            if origin is not None and origin not in app.config["PUBLIC_ORIGINS"]:
                abort(403)

    @app.after_request
    def harden_response(response):
        # Only the lobby's map pictures (immutable per release) may be cached.
        if not response.headers.get("X-NZP-Cacheable"):
            response.headers["Cache-Control"] = "no-store"
        response.headers.pop("X-NZP-Cacheable", None)
        response.headers["X-Content-Type-Options"] = "nosniff"
        # no-referrer makes browsers send "Origin: null" on form POSTs, which the
        # exact-Origin check would reject; same-origin keeps referrers on-site.
        response.headers["Referrer-Policy"] = "same-origin"
        response.headers["Content-Security-Policy"] = (
            "default-src 'none'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'"
            + (f"; style-src {_LOGIN_STYLE_SOURCE}" if request.path == "/auth/login" else ""))
        return response

    def csrf_token() -> str:
        token = session.get("csrf_token")
        if not isinstance(token, str):
            token = secrets.token_urlsafe(32)
            session["csrf_token"] = token
        return token

    def valid_csrf() -> bool:
        expected = session.get("csrf_token", "")
        supplied = request.form.get("csrf_token", "") or request.headers.get("X-CSRF-Token", "")
        return isinstance(expected, str) and bool(expected) and bool(supplied) and hmac.compare_digest(expected.encode("utf-8"), supplied.encode("utf-8"))

    def login_limited() -> bool:
        now = app.config["LOGIN_CLOCK"]()
        key = _client_key()
        with attempt_lock:
            entries = attempts[key]
            while entries and now - entries[0] >= app.config["LOGIN_WINDOW_SECONDS"]:
                entries.popleft()
            return len(entries) >= app.config["LOGIN_MAX_ATTEMPTS"]

    def record_login_failure() -> None:
        now = app.config["LOGIN_CLOCK"]()
        key = _client_key()
        with attempt_lock:
            entries = attempts[key]
            while entries and now - entries[0] >= app.config["LOGIN_WINDOW_SECONDS"]:
                entries.popleft()
            entries.append(now)

    def _client_key() -> str:
        # The public app is reachable through the Nginx-only Unix socket;
        # Nginx overwrites X-Real-IP with its observed client address.
        candidate = request.headers.get("X-Real-IP", "") or request.remote_addr or "unknown"
        try:
            return str(ipaddress.ip_address(candidate))
        except ValueError:
            return "unknown"

    def sign_in_page(error: str | None = None, unavailable: bool = False) -> str:
        return render_template_string(_LOGIN_PAGE, style=_LOGIN_STYLE, error=error, unavailable=unavailable,
                                      csrf_token="" if unavailable else csrf_token())

    def unavailable_page():
        return sign_in_page(unavailable=True), 503

    @app.get("/auth/login")
    def login_page():
        if credentials() is None:
            return unavailable_page()
        return sign_in_page()

    @app.post("/auth/login")
    def login():
        current = credentials()
        if current is None:
            return unavailable_page()
        if not valid_csrf():
            abort(403)
        if login_limited():
            return sign_in_page("Too many attempts. Try again in 15 minutes."), 429
        password_hash = current[0]
        password = request.form.get("password", "")
        try:
            authenticated = bool(password_hash) and check_password_hash(password_hash, password)
        except (ValueError, TypeError):
            authenticated = False
        if not authenticated:
            record_login_failure()
            return sign_in_page("That password wasn’t accepted."), 401
        session.clear()
        session.permanent = True
        session["authenticated"] = True
        session["csrf_token"] = secrets.token_urlsafe(32)
        return redirect("/", code=303)

    @app.post("/auth/logout")
    def logout():
        if not session.get("authenticated") or not valid_csrf():
            abort(403)
        session.clear()
        return redirect("/", code=303)

    @app.get("/auth/healthz")
    def healthz():
        # Container health (through Nginx); touches no session, credentials or game.
        return app.response_class("ok\n", mimetype="text/plain")

    @app.get("/auth/check")
    def auth_check():
        if session.get("authenticated") is True and session.permanent:
            return "", 204
        return "", 401

    @app.get("/auth/socket-check")
    def socket_check():
        # Nginx's auth subrequest for /socket. Besides a valid session, the
        # client must say which release it loaded (ws[s]://…/socket?r=<tag>), so
        # a browser still running an older image's client can never join a
        # server running a newer one. The tag is short because the engine truncates
        # server addresses at 63 characters.
        if session.get("authenticated") is not True or not session.permanent:
            return "", 401
        original = urllib.parse.urlsplit(request.headers.get("X-Original-URI", ""))
        claimed = urllib.parse.parse_qs(original.query).get("r", [])
        if original.path != "/socket" or claimed != [release_tag(app.config["RELEASE_ID"])]:
            return "", 403
        return "", 204

    @app.get("/api/status")
    def status():
        if session.get("authenticated") is not True or not session.permanent:
            abort(401)
        return jsonify(read_game_status(
            app.config["RELEASE_ID"], app.config["READINESS_FILE"], game_state_reader(),
            app.config["READINESS_MAX_AGE"], now=app.config["STATUS_WALL_CLOCK"],
        ))

    def lobby_status(now: float) -> dict[str, Any]:
        # Re-read state.json and readiness.json only when their stat signature changes
        # (matching CredentialFile), or when a cached ready record has exceeded max_age.
        wall_now = app.config["STATUS_WALL_CLOCK"]
        readiness_path = app.config["READINESS_FILE"]
        if app.config["GAME_STATE"] is None:
            sig = (_stat_signature(app.config["STATE_FILE"]), _stat_signature(readiness_path))
            cached = status_cache["value"]
            stale = (
                cached is not None and cached.get("ready") is True
                and (not isinstance(cached.get("probed"), (int, float))
                     or wall_now() - cached["probed"] > app.config["READINESS_MAX_AGE"])
            )
            refresh = cached is None or sig != status_cache["sig"] or stale
        else:
            sig = None
            refresh = status_cache["value"] is None or now - status_cache["at"] >= app.config["STATUS_CACHE_SECONDS"]
        if refresh:
            status_cache["value"] = read_game_status(
                app.config["RELEASE_ID"], readiness_path, game_state_reader(),
                app.config["READINESS_MAX_AGE"], now=wall_now, include_run=True,
            )
            preparation = read_preparation(readiness_path)
            if preparation is not None:
                status_cache["value"]["preparation"] = preparation
            owner = read_owner(readiness_path)
            if owner is not None:
                status_cache["value"]["owner"] = owner
            status_cache["sig"] = sig
            status_cache["at"] = now
        if scripted is not None:
            return scripted.overlay(status_cache["value"], now)
        return status_cache["value"]

    def next_map(status: dict[str, Any]) -> dict[str, Any] | None:
        """The map the next (or running) match uses, for the launcher's picture.

        The running map when the server knows it; while it is starting, the map
        the supervisor recorded. The owner's choice file isn't readable here,
        so an offline server shows no map.
        """
        name = status.get("map")
        if not name and status.get("state") == "starting":
            name = _started_map(app.config["STARTED_MAP_FILE"])
        if not isinstance(name, str):
            return None
        info = next((m for m in available_maps(app.config["MAPS_PK3"]) if m.name == name), None)
        if info is None:
            return {"name": name, "title": status.get("map_title") or name, "author": "", "image": False}
        return {"name": info.name, "title": info.title, "author": info.author, "image": info.image is not None}

    def prepare_map(payload: dict[str, str]) -> dict[str, Any] | None:
        """Ask the supervisor (lobby socket: prepare only) to run the selected map.
        None: no answer (a timeout, say, while the supervisor stops the previous game).
        That is not a refusal: the request may well have arrived."""
        if scripted is not None:
            reply = scripted.request(payload, app.config["LOBBY_CLOCK"]())
            if reply is not None:
                return reply
        try:
            if app.config["PREPARE_MAP"] is not None:
                return app.config["PREPARE_MAP"](payload)
            return control_request(payload, path=app.config["LOBBY_SOCKET"], timeout=3.0)
        except ControlError:
            return None

    def catalogue_map(name: Any):
        if not isinstance(name, str) or not _MAP_NAME.fullmatch(name):
            return None
        return next((m for m in available_maps(app.config["MAPS_PK3"]) if m.name == name), None)

    @app.post("/api/lobby")
    def lobby_api():
        if session.get("authenticated") is not True or not session.permanent:
            abort(401)
        # A JSON POST from the launcher page itself; SameSite=Strict covers the rest.
        if request.headers.get("Origin") not in app.config["PUBLIC_ORIGINS"]:
            abort(403)
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return jsonify(error="bad_request"), 400
        op = body.get("op")
        token = body.get("token")
        report = body.get("report") if isinstance(body.get("report"), dict) else {}
        now = app.config["LOBBY_CLOCK"]()
        status = lobby_status(now)
        error = None
        code = 200
        game_over_ack = False
        with lobby.lock:
            member = lobby.members.get(token) if isinstance(token, str) else None
            if member is not None and "game_over" in report and lobby.accepts_ending(member, report, status.get("run")):
                member.last_seen = now   # process a valid in-flight ending before expiring its member
            lobby.tick(status, now)
            member = lobby.members.get(token) if isinstance(token, str) else None
            try:
                if op == "join":
                    if member is None:
                        member = lobby.join(body.get("name"), now, report)
                    game_over_ack = lobby.report(member, report, now) is True
                elif op != "peek":
                    if member is None:
                        error, code = "unknown_member", 409
                    else:
                        game_over_ack = lobby.report(member, report, now) is True
                        if op == "choose":
                            info = catalogue_map(body.get("map"))
                            if info is None:
                                raise LobbyError("unknown_map")
                            lobby.choose(member, info.name, info.title)
                        elif op == "vote":
                            lobby.vote(member, body.get("ballot"), body.get("map"))
                        else:
                            lobby.act(member, op if isinstance(op, str) else "", now, expected_match=body.get("match"))
            except LobbyError as refused:
                error = refused.code
            lobby.tick(status, now)   # may settle the upcoming map (a closed ballot, the only map)
            # The supervisor answers at once (the restart runs on its side), and this
            # app has one worker, so the request is sent while the lobby is held.
            preparation = lobby.preparation(now)
            if preparation is not None:
                lobby.prepared(preparation, prepare_map(preparation), now)
                lobby.tick(status, now)
            view = lobby.view(member, now)
            if view.get("you", {}).get("host"):
                view["maps"] = [{"name": m.name, "title": m.title} for m in available_maps(app.config["MAPS_PK3"])]
        public = {k: v for k, v in status.items() if k not in ("run", "selection", "attempt", "preparation", "owner")}
        payload: dict[str, Any] = {"status": public, "map": next_map(status), "lobby": view, "error": error}
        if game_over_ack:
            payload["game_over_ack"] = True
        if op == "join" and member is not None:
            payload["token"] = member.token
        return jsonify(payload), code

    @app.get("/api/lobby/map/<name>.png")
    def lobby_map_picture(name: str):
        if session.get("authenticated") is not True or not session.permanent:
            abort(401)
        if not _MAP_NAME.match(name):
            abort(404)
        data = map_image(app.config["MAPS_PK3"], name)
        if data is None:
            abort(404)
        response = Response(data, mimetype="image/png")
        response.headers["Cache-Control"] = "private, max-age=3600"
        response.headers["X-NZP-Cacheable"] = "1"
        return response

    @app.errorhandler(413)
    def request_too_large(_error):
        return jsonify(error="request_too_large"), 413

    return app


app = create_app()

