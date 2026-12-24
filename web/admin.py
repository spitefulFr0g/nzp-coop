"""Owner panel: sign in with the owner password, control the game, choose the
map, show/copy/rotate the player password and read recent game logs.

It listens on its own port (NZP_OWNER_PORT) behind the container's Nginx, so
it can be left unpublished. Game actions go to the supervisor's control
socket, which only this app's user (and root) may open.
"""

from __future__ import annotations

import hmac
import ipaddress
import json
import os
import secrets
import threading
import time
from collections import defaultdict, deque
from datetime import timedelta
from pathlib import Path
from typing import Any

from flask import Flask, abort, jsonify, redirect, render_template_string, request, send_file, session
from werkzeug.security import check_password_hash

from . import control
from .auth import origins_from, read_game_status, read_player_limit_state
from .lobby import DEFAULT_MAX_PLAYERS, MAX_PLAYERS
from .maps import MAP_NAME, available_maps, map_image, read_choice, write_choice

_STATIC = Path(__file__).resolve().parent / "admin_static"
_ACTIONS = frozenset({"start", "stop", "restart"})
_PLAYER_LIMIT_MODES = (4, 8)
_LOG_LIMIT = 24 * 1024
_CONTROL_WAIT = 20      # the supervisor waits this long for the game to become ready
_PUBLIC_PATHS = frozenset({"/login", "/admin.css", "/healthz"})

_HEAD = """<!doctype html>
<html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>{{ title }}</title><link rel="stylesheet" href="/admin.css">"""

_LOGIN_PAGE = _HEAD + """<main class="signin"><h1>NZP owner controls</h1>
{% if error %}<p role="alert" class="notice">{{ error }}</p>{% endif %}
<form method="post" action="/login" class="signin-form">
<input type="hidden" name="csrf_token" value="{{ csrf_token }}">
<label for="owner-password">Owner password</label>
<input id="owner-password" type="password" name="password" required autocomplete="current-password" autofocus>
<button type="submit">Sign in</button>
</form>
<p class="map-meta">This panel is for the server owner. Players sign in on the player site.</p></main></html>"""

_ADMIN_PAGE = _HEAD + """<header class="panel-head"><h1>NZP owner controls</h1>
<form method="post" action="/logout"><input type="hidden" name="csrf_token" value="{{ csrf_token }}"><button type="submit" class="link-button">Sign out</button></form></header>
{% if control_notice %}<p role="status" class="notice"><strong>{{ control_notice }}</strong></p>{% endif %}
<p>Game state: <strong>{{ status.state }}</strong>{% if status.reason %} ({{ status.reason }}){% endif %}</p>
<p>Player site: {% for origin in player_sites %}<a href="{{ origin }}/">{{ origin }}/</a>{% if not loop.last %} · {% endif %}{% endfor %}</p>
<p>Map: <strong>{{ status.map_title or "unknown until the game is ready" }}</strong></p>
<p>Player limit: <strong>up to {{ players.max_players }} player{{ '' if players.max_players == 1 else 's' }}</strong>{% if players.pending %} <em class="tag tag-pending">next match: {{ players.next_max_players }}</em>{% endif %}</p>
<p class="map-meta">Release: {{ status.release_id }}</p>
<section aria-label="Game controls" class="controls">
{% for action in actions %}<form method="post" action="/api/{{ action }}">
<input type="hidden" name="csrf_token" value="{{ csrf_token }}"><button type="submit">{{ action|capitalize }}</button></form> {% endfor %}
</section>
<section aria-labelledby="players-title" class="players"><h2 id="players-title">Player limit</h2>
{% if players_notice %}<p role="status" class="notice"><strong>{{ players_notice }}</strong></p>{% endif %}
<div class="players-card">
<form method="post" action="/api/max-players" class="players-form">
<input type="hidden" name="csrf_token" value="{{ csrf_token }}">
<input type="hidden" name="limit" value="{{ 4 if players.eight_enabled else 8 }}">
<button type="submit" id="eight-player-toggle" class="switch-button" role="switch" aria-checked="{{ 'true' if players.eight_enabled else 'false' }}" aria-describedby="players-timing">
<span class="switch-track" aria-hidden="true"><span class="switch-thumb"></span></span>
<span class="switch-label">8-player co-op: <strong>{{ 'On' if players.eight_enabled else 'Off (classic 4-player)' }}</strong></span>
</button>
</form>
<div class="players-summary">
{% if players.running_max_players is not none %}
<p>Running now: up to {{ players.running_max_players }} player{{ '' if players.running_max_players == 1 else 's' }} <em class="tag">active</em></p>
{% if players.pending %}<p>Next match (pending): up to {{ players.next_max_players }} player{{ '' if players.next_max_players == 1 else 's' }} <em class="tag tag-pending">pending</em></p>{% endif %}
{% else %}
<p>Effective limit: up to {{ players.next_max_players }} player{{ '' if players.next_max_players == 1 else 's' }}</p>
{% endif %}
<p id="players-timing" class="map-meta">{% if players.pending %}Takes effect automatically when the next match starts (after any current match ends), or immediately if you press Restart. Running matches are not interrupted.{% elif players.running_max_players is not none %}Changing this setting does not kick players or restart a running match; it takes effect on the next match or next Restart.{% else %}Takes effect the next time you press Start.{% endif %}</p>
{% if players.ceiling < 8 %}<p class="players-constraint">Constrained by <code>NZP_MAX_PLAYERS={{ players.ceiling }}</code>: {% if players.ceiling <= 4 %}this server cannot exceed {{ players.ceiling }} player{{ '' if players.ceiling == 1 else 's' }} while that environment limit is set.{% else %}8-player co-op is capped at {{ players.ceiling }} players while that environment limit is set (classic 4-player uses 4).{% endif %}</p>{% endif %}
</div>
</div>
</section>
<section aria-label="Player password"><h2>Player password</h2>
{% if notice %}<p role="status"><strong>{{ notice }}</strong></p>{% endif %}
{% if password is not none %}<p>Current password: <code id="password-value">{{ password }}</code> <a href="/">Hide</a></p>
{% else %}<p>Current password: <span aria-label="hidden">••••••••</span></p>
<form method="post" action="/api/password/reveal"><input type="hidden" name="csrf_token" value="{{ csrf_token }}"><button type="submit">Show password</button></form>{% endif %}
<p><button type="button" id="copy-password" hidden>Copy password</button> <span id="copy-status" role="status"></span></p>
<form method="post" action="/api/password/rotate"><input type="hidden" name="csrf_token" value="{{ csrf_token }}">
<label><input type="checkbox" name="confirm" value="yes" required> Make a new password, sign every player out and restart the game (ends the current match)</label>
<button type="submit">Rotate password</button></form>
</section>
{% if map_notice %}<p role="status" class="notice"><strong>{{ map_notice }}</strong></p>{% endif %}
<section aria-labelledby="maps-title" class="maps"><h2 id="maps-title">Co-op map</h2>
{% if maps %}<div class="map-current">
{% if chosen and chosen.image %}<img src="/maps/{{ chosen.name }}.png" alt="">{% endif %}
<div><p class="map-current-label">Chosen map</p>
<p class="map-current-title">{{ chosen.title if chosen else choice }}{% if choice == status.map %} <em class="tag">running</em>{% endif %}</p>
{% if status.map and choice != status.map %}<p class="map-meta">Running now: {{ status.map_title }}. The chosen map starts on the next Start or Restart.</p>{% endif %}</div></div>
<form method="post" action="/api/map"><input type="hidden" name="csrf_token" value="{{ csrf_token }}">
<details class="map-picker" id="map-picker"><summary class="choose-button">Choose map</summary>
<div class="picker-panel" role="dialog" aria-modal="true" aria-labelledby="picker-title">
<header class="picker-head"><h3 id="picker-title">Choose a co-op map</h3>
<p>If the game is running it restarts on the confirmed map, which ends the current match; players rejoin with Play on the launcher. If it is stopped, the next Start uses it.</p></header>
<div class="picker-body"><div class="map-grid">
{% for m in maps %}<label class="map-card"><input type="radio" name="map" value="{{ m.name }}" data-title="{{ m.title }}"{% if m.name == choice %} checked{% endif %} required>
{% if m.image %}<img src="/maps/{{ m.name }}.png" alt="{{ m.title }} menu picture" loading="lazy">{% else %}<span class="no-image">No picture</span>{% endif %}
<span class="map-title">{{ m.title }}{% if m.name == status.map %} <em class="tag">running</em>{% endif %}{% if m.name == choice and m.name != status.map %} <em class="tag">chosen</em>{% endif %}</span>
<span class="map-meta">{{ m.name }}{% if m.author %} · by {{ m.author }}{% endif %}</span>
<span class="map-desc">{{ m.description }}</span></label>
{% endfor %}</div></div>
<footer class="picker-foot"><span id="map-selected" class="map-selected" role="status"></span>
<a href="/" class="picker-cancel" id="map-cancel">Cancel</a><button type="submit" id="map-confirm" class="picker-confirm">Confirm map</button></footer>
</div></details></form>
{% else %}<p>The map list is unavailable (the image's game.pk3 could not be read).</p>{% endif %}
</section>
<h2>Recent logs</h2><pre>{{ logs }}</pre>
<script src="/admin.js"></script>
</html>"""

_ROTATION_MESSAGES = {
    "done": "New password created. Every player has been signed out and disconnected; a running game is restarting.",
    "done-not-restarted": "New password created. Every player has been signed out and disconnected, but the game did not start again.",
    "unchanged": "Rotation failed before anything changed; the old password still works. Players were disconnected if the game was running.",
    "players_not_disconnected": "The password changed, but players could not be confirmed disconnected because the game did not stop. Use Stop, then check the logs.",
}
_ROTATION_UNKNOWN = "Rotation did not complete and its outcome is unknown. Check the logs, then press Show to see the current password."
_CONTROL_ERRORS = {
    "start-limit-hit": "The game was started too often (6 starts in 5 minutes). Wait a few minutes, then press Start.",
    "timeout": "The game did not become ready in time and was stopped. Check the logs.",
    "exited": "The game stopped while starting. Check the logs.",
}


def _read_key(path: str) -> str | None:
    try:
        with open(path, encoding="utf-8") as handle:
            value = handle.read(512).strip()
    except OSError:
        return None
    return value if len(value) >= 16 else None


def _read_password(path: str) -> str | None:
    """The stored player password exactly: only the file's final newline is removed."""
    try:
        with open(path, encoding="utf-8") as handle:
            value = handle.read(512).removesuffix("\n")
    except (OSError, ValueError):
        return None
    return value or None


def _owner_hash(path: str) -> str | None:
    try:
        with open(path, "rb") as handle:
            data = json.loads(handle.read(4096))
    except (OSError, ValueError):
        return None
    value = data.get("hash") if isinstance(data, dict) else None
    return value if isinstance(value, str) and value else None


def _read_player_limit(path: str) -> int:
    try:
        with open(path, encoding="ascii") as handle:
            raw = handle.read(32).strip()
    except (OSError, UnicodeDecodeError):
        return DEFAULT_MAX_PLAYERS
    if raw == "4":
        return 4
    if raw == "8":
        return 8
    return DEFAULT_MAX_PLAYERS


def _ceiling_from_env() -> int:
    try:
        raw = os.environ.get("NZP_MAX_PLAYERS", "")
        return min(MAX_PLAYERS, max(1, int(raw or DEFAULT_MAX_PLAYERS)))
    except ValueError:
        return DEFAULT_MAX_PLAYERS


def create_app(config: dict[str, Any] | None = None) -> Flask:
    app = Flask(__name__)
    state_file = os.environ.get("NZP_STATE_FILE", control.DEFAULT_STATE_FILE)
    socket_path = os.environ.get("NZP_CONTROL_SOCKET", control.DEFAULT_SOCKET)
    app.config.from_mapping(
        # Persisted by the supervisor; replaced when the owner password changes.
        SECRET_KEY=_read_key(os.environ.get("NZP_OWNER_SESSION_KEY_FILE", "/data/owner/session-key")) or secrets.token_urlsafe(48),
        OWNER_HASH_FILE=os.environ.get("NZP_OWNER_HASH_FILE", "/data/owner/password-hash.json"),
        OWNER_ORIGINS=origins_from(os.environ.get("NZP_OWNER_ORIGINS", "http://localhost:8081")),
        PUBLIC_ORIGINS=origins_from(os.environ.get("NZP_PUBLIC_ORIGINS", "http://localhost:8080")),
        RELEASE_ID=os.environ.get("NZP_RELEASE_ID", "unknown-release"),
        READINESS_FILE=os.environ.get("NZP_READINESS_FILE", "/run/nzp/game/readiness.json"),
        SESSION_COOKIE_NAME="nzp_admin_session",
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SECURE=os.environ.get("NZP_OWNER_COOKIE_SECURE", "1") == "1",
        SESSION_COOKIE_SAMESITE="Strict",
        SESSION_COOKIE_PATH="/",
        SESSION_COOKIE_DOMAIN=None,
        PERMANENT_SESSION_LIFETIME=timedelta(hours=8),
        SESSION_REFRESH_EACH_REQUEST=False,
        MAX_CONTENT_LENGTH=4096,
        LOGIN_WINDOW_SECONDS=900,
        LOGIN_MAX_ATTEMPTS=10,
        LOGIN_CLOCK=time.monotonic,
        GAME_STATE=lambda: control.read_state(state_file),
        CONTROL=lambda payload, timeout=5.0: control.request(payload, path=socket_path, timeout=timeout),
        PLAYER_PASSWORD_FILE=os.environ.get("NZP_PLAYER_PASSWORD_FILE", "/data/player/password"),
        MAPS_PK3=os.environ.get("NZP_MAPS_PK3", "/opt/nzp/runtime/nzp/game.pk3"),
        MAP_CHOICE_FILE=os.environ.get("NZP_MAP_CHOICE_FILE", "/data/map/choice"),
        MAP_WRITER=write_choice,
        PLAYER_LIMIT_FILE=os.environ.get("NZP_PLAYER_LIMIT_FILE", "/data/players/limit"),
        MAX_PLAYERS_CEILING=_ceiling_from_env(),
    )
    if config:
        app.config.update(config)

    attempts: dict[str, deque[float]] = defaultdict(deque)
    attempt_lock = threading.Lock()

    def client_key() -> str:
        # Nginx overwrites X-Real-IP with the client address it observed.
        candidate = request.headers.get("X-Real-IP", "") or request.remote_addr or "unknown"
        try:
            return str(ipaddress.ip_address(candidate))
        except ValueError:
            return "unknown"

    def recent_failures(record: bool = False) -> int:
        now = app.config["LOGIN_CLOCK"]()
        with attempt_lock:
            entries = attempts[client_key()]
            while entries and now - entries[0] >= app.config["LOGIN_WINDOW_SECONDS"]:
                entries.popleft()
            if record:
                entries.append(now)
            return len(entries)

    def signed_in() -> bool:
        return session.get("owner") is True and session.permanent

    @app.before_request
    def require_owner():
        if request.path not in _PUBLIC_PATHS and not signed_in():
            if request.method == "GET" and request.path == "/":
                return redirect("/login", code=303)
            return jsonify(error="login_required"), 401
        if request.method in {"POST", "PUT", "PATCH", "DELETE"}:
            if request.headers.get("Origin") not in app.config["OWNER_ORIGINS"]:
                abort(403)
        return None

    @app.after_request
    def harden_response(response):
        # Map pictures come from the image's pk3; everything else is live.
        cacheable = request.path.startswith("/maps/") and response.status_code == 200
        response.headers["Cache-Control"] = "private, max-age=3600" if cacheable else "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        # no-referrer makes browsers send "Origin: null" on form POSTs, which the
        # exact-Origin check would reject; same-origin keeps referrers on-site.
        response.headers["Referrer-Policy"] = "same-origin"
        response.headers["Content-Security-Policy"] = "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; connect-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'"
        return response

    def token() -> str:
        value = session.get("csrf_token")
        if not isinstance(value, str):
            value = secrets.token_urlsafe(32)
            session["csrf_token"] = value
        return value

    def check_csrf() -> None:
        expected = session.get("csrf_token", "")
        supplied = request.form.get("csrf_token", "") or request.headers.get("X-CSRF-Token", "")
        if not isinstance(expected, str) or not expected or not supplied or not hmac.compare_digest(expected.encode("utf-8"), supplied.encode("utf-8")):
            abort(403)

    def login_page(error: str | None = None, code: int = 200):
        return render_template_string(_LOGIN_PAGE, title="NZP owner sign-in", csrf_token=token(), error=error), code

    @app.get("/login")
    def show_login():
        if signed_in():
            return redirect("/", code=303)
        return login_page()

    @app.post("/login")
    def login():
        check_csrf()
        if recent_failures() >= app.config["LOGIN_MAX_ATTEMPTS"]:
            return login_page("Too many attempts. Try again later.", 429)
        stored = _owner_hash(app.config["OWNER_HASH_FILE"])
        if stored is None:
            app.logger.error("owner sign-in unavailable: the owner password hash cannot be read")
            return login_page("Sign-in is unavailable right now. Check the container logs.", 503)
        try:
            accepted = check_password_hash(stored, request.form.get("password", ""))
        except (ValueError, TypeError):
            accepted = False
        if not accepted:
            recent_failures(record=True)
            app.logger.warning("owner sign-in refused (client %s)", client_key())
            return login_page("The password was not accepted.", 401)
        session.clear()
        session.permanent = True
        session["owner"] = True
        session["csrf_token"] = secrets.token_urlsafe(32)
        app.logger.warning("owner signed in (client %s)", client_key())
        return redirect("/", code=303)

    @app.post("/logout")
    def logout():
        check_csrf()
        session.clear()
        return redirect("/login", code=303)

    def call(payload: dict[str, Any], timeout: float = 5.0) -> dict[str, Any]:
        return app.config["CONTROL"](payload, timeout=timeout)

    def game_status():
        return read_game_status(app.config["RELEASE_ID"], app.config["READINESS_FILE"], app.config["GAME_STATE"])

    def player_limit_state(current_status: dict[str, Any], override: dict[str, Any] | None = None) -> dict[str, Any]:
        if isinstance(override, dict) and type(override.get("saved_limit")) is int:
            saved = override["saved_limit"]
            ceiling = override.get("ceiling", app.config["MAX_PLAYERS_CEILING"])
            running = override.get("running_max_players")
            next_p = override.get("next_max_players", min(saved, ceiling))
            max_p = override.get("max_players", running if running is not None else next_p)
        else:
            published = read_player_limit_state(app.config["READINESS_FILE"])
            ceiling = (published["max_players_ceiling"] if published and "max_players_ceiling" in published
                       else app.config["MAX_PLAYERS_CEILING"])
            saved = (published["saved_player_limit"] if published and "saved_player_limit" in published
                     else _read_player_limit(app.config["PLAYER_LIMIT_FILE"]))
            next_p = published["next_max_players"] if published else min(saved, ceiling)
            active = current_status.get("state") in {"starting", "ready", "stopping"}
            running = (published["max_players"] if published else next_p) if active else None
            max_p = running if running is not None else next_p
        return {
            "saved_limit": saved,
            "ceiling": ceiling,
            "max_players": max_p,
            "running_max_players": running,
            "next_max_players": next_p,
            "pending": running is not None and running != next_p,
            "constrained": ceiling < saved,
            "eight_enabled": saved == MAX_PLAYERS,
        }

    def bounded_logs() -> tuple[int, str]:
        try:
            reply = call({"cmd": "logs"})
        except control.ControlError:
            return 503, ""
        output = reply.get("logs") if isinstance(reply.get("logs"), str) else ""
        encoded = output.encode("utf-8", errors="replace")
        if len(encoded) > _LOG_LIMIT:
            output = encoded[:_LOG_LIMIT].decode("utf-8", errors="replace") + "\n[output truncated]"
        return (200 if reply.get("ok") else 503), output

    def dashboard(password: str | None = None, notice: str | None = None, code: int = 200,
                  map_notice: str | None = None, control_notice: str | None = None,
                  players_notice: str | None = None, players_override: dict[str, Any] | None = None):
        session.permanent = True
        log_code, logs = bounded_logs()
        if log_code != 200:
            logs = logs or "Logs are temporarily unavailable."
        maps = available_maps(app.config["MAPS_PK3"])
        choice = read_choice(app.config["MAP_CHOICE_FILE"])
        current_status = game_status()
        players = player_limit_state(current_status, override=players_override)
        return render_template_string(
            _ADMIN_PAGE, title="NZP owner controls", status=current_status, logs=logs, actions=sorted(_ACTIONS),
            csrf_token=token(), password=password, notice=notice, map_notice=map_notice, control_notice=control_notice,
            players_notice=players_notice, players=players,
            maps=maps, choice=choice, chosen=next((m for m in maps if m.name == choice), None),
            player_sites=app.config["PUBLIC_ORIGINS"],
        ), code

    @app.get("/")
    def index():
        # The password is never part of the normal page; see /api/password/reveal.
        return dashboard()

    @app.get("/healthz")
    def healthz():
        # Container health (through Nginx); touches no session, control socket or game.
        return app.response_class("ok\n", mimetype="text/plain")

    @app.get("/admin.js")
    def admin_script():
        return send_file(_STATIC / "admin.js", mimetype="text/javascript", max_age=0)

    @app.get("/admin.css")
    def admin_style():
        return send_file(_STATIC / "admin.css", mimetype="text/css", max_age=0)

    @app.get("/maps/<name>.png")
    def map_picture(name: str):
        if not MAP_NAME.match(name):
            abort(404)
        data = map_image(app.config["MAPS_PK3"], name)
        if data is None:
            abort(404)
        return app.response_class(data, mimetype="image/png")

    def game_action(action: str) -> tuple[str, str | None]:
        """("ok"|"starting"|"failed"|"timeout"|"unavailable", error code)."""
        wait = action in {"start", "restart"}
        try:
            reply = call({"cmd": action, "wait": wait, "timeout": _CONTROL_WAIT}, timeout=_CONTROL_WAIT + 10)
        except control.ControlError as error:
            return ("timeout" if str(error) == "timeout" else "unavailable"), None
        if reply.get("ok") is True:
            return "ok", None
        if reply.get("error") == "still_starting":
            return "starting", None
        code = reply.get("error")
        return "failed", code if isinstance(code, str) else None

    @app.post("/api/map")
    def choose_map():
        check_csrf()
        name = request.form.get("map", "")
        maps = {m.name: m for m in available_maps(app.config["MAPS_PK3"])}
        if name not in maps:
            return dashboard(map_notice="Pick one of the listed maps.", code=400)
        title = maps[name].title
        try:
            app.config["MAP_WRITER"](app.config["MAP_CHOICE_FILE"], name)
        except (OSError, ValueError):
            app.logger.exception("could not save the map choice")
            return dashboard(map_notice="The map choice could not be saved. Nothing changed.", code=503)
        app.logger.warning("owner chose co-op map %s", name)
        if app.config["GAME_STATE"]().get("ActiveState") not in {"active", "activating"}:
            return dashboard(map_notice=f"{title} saved. The game will start on it when you press Start.")
        outcome, code = game_action("restart")
        if outcome in {"starting", "timeout"}:
            return dashboard(map_notice=f"Switching to {title}. The game is still starting; reload this page in a moment.")
        if outcome != "ok":
            hint = _CONTROL_ERRORS.get(code or "", "Check the logs, then press Restart.")
            return dashboard(map_notice=f"{title} is saved, but the game did not restart. {hint}", code=503)
        return dashboard(map_notice=f"Switched to {title}. Players rejoin with Play on the launcher.")

    @app.post("/api/password/reveal")
    def reveal_password():
        check_csrf()
        wants_json = request.accept_mimetypes.best == "application/json"
        password = _read_password(app.config["PLAYER_PASSWORD_FILE"])
        if password is None:
            if wants_json:
                return jsonify(error="password_unavailable"), 503
            return dashboard(notice="The password copy is unavailable.", code=503)
        if wants_json:  # the Copy button; the page itself never holds the password
            app.logger.warning("owner copied the player password")
            return jsonify(password=password)
        app.logger.warning("owner revealed the player password")
        return dashboard(password=password)

    @app.post("/api/password/rotate")
    def rotate_password():
        check_csrf()
        if request.form.get("confirm") != "yes":
            return dashboard(notice="Tick the confirmation box to rotate the password.", code=400)
        try:
            reply = call({"cmd": "rotate-password"}, timeout=60)
        except control.ControlError:
            return dashboard(notice="Password rotation is unavailable.", code=503)
        outcome = reply.get("outcome") if isinstance(reply.get("outcome"), str) else ""
        if reply.get("ok") is not True:
            app.logger.warning("player password rotation failed (%s)", outcome or "unknown")
            return dashboard(notice=_ROTATION_MESSAGES.get(outcome, _ROTATION_UNKNOWN) if outcome != "done" else _ROTATION_UNKNOWN, code=503)
        app.logger.warning("owner rotated the player password; player sessions revoked")
        restart_error = reply.get("restart_error")
        if isinstance(restart_error, str) and restart_error:
            app.logger.warning("the game did not start again after the rotation (%s)", restart_error[:40])
            hint = _CONTROL_ERRORS.get(restart_error, "Check the logs, then press Start.")
            return dashboard(notice=f"{_ROTATION_MESSAGES['done-not-restarted']} {hint}")
        return dashboard(notice=_ROTATION_MESSAGES["done"])

    @app.post("/api/max-players")
    def set_max_players():
        check_csrf()
        wants_json = request.accept_mimetypes.best == "application/json"
        raw = request.form.get("limit", "").strip()
        if raw not in {"4", "8"}:
            if wants_json:
                return jsonify(error="invalid_limit"), 400
            return dashboard(players_notice="Choose either 8-player co-op or classic 4-player.", code=400)
        limit = int(raw)
        try:
            reply = call({"cmd": "set-player-limit", "limit": limit})
        except control.ControlError:
            if wants_json:
                return jsonify(error="control_unavailable"), 503
            return dashboard(players_notice="Could not save the player limit right now. Nothing changed.", code=503)
        if reply.get("ok") is not True:
            if wants_json:
                return jsonify(error="save_failed"), 503
            return dashboard(players_notice="The player limit could not be saved. Nothing changed.", code=503)
        info = player_limit_state(game_status(), override=reply)
        app.logger.warning("owner set player limit mode to %d (effective %d, ceiling %d, pending=%s)",
                           info["saved_limit"], info["next_max_players"], info["ceiling"], info["pending"])
        if wants_json:
            return jsonify({
                "ok": True,
                "saved_limit": info["saved_limit"],
                "ceiling": info["ceiling"],
                "max_players": info["max_players"],
                "running_max_players": info["running_max_players"],
                "next_max_players": info["next_max_players"],
                "pending": info["pending"],
                "constrained": info["constrained"],
            })
        mode_name = "8-player co-op" if info["saved_limit"] == MAX_PLAYERS else "Classic 4-player"
        plural = "" if info["next_max_players"] == 1 else "s"
        if info["constrained"]:
            suffix = f" (capped at {info['next_max_players']} player{plural} by NZP_MAX_PLAYERS={info['ceiling']})"
        else:
            suffix = f" (up to {info['next_max_players']} player{plural})"
        if info["pending"]:
            when = f"Running match stays at {info['running_max_players']}; takes effect on the next match or next Restart."
        elif info["running_max_players"] is not None:
            when = "Matches the running server."
        else:
            when = "Takes effect the next time you press Start."
        return dashboard(players_notice=f"{mode_name} saved{suffix}. {when}", players_override=reply)

    @app.get("/api/status")
    def status():
        current = game_status()
        players = player_limit_state(current)
        return jsonify({
            **current,
            "max_players": players["max_players"],
            "next_max_players": players["next_max_players"],
            "saved_player_limit": players["saved_limit"],
            "max_players_ceiling": players["ceiling"],
            "max_players_pending": players["pending"],
            "player_site": list(app.config["PUBLIC_ORIGINS"]),
        })

    @app.get("/api/logs")
    def logs():
        code, output = bounded_logs()
        return jsonify(logs=output), code

    @app.post("/api/<action>")
    def game_control(action: str):
        if action not in _ACTIONS:
            abort(404)
        check_csrf()
        outcome, code = game_action(action)
        html = request.accept_mimetypes.best == "text/html"
        if outcome in {"ok", "starting"}:
            return redirect("/", code=303) if html else (jsonify(ok=True, action=action), 202)
        if html:
            message = _CONTROL_ERRORS.get(code or "", "The game did not respond to that request. Check the logs.")
            return dashboard(control_notice=message, code=503)
        if outcome == "timeout":
            return jsonify(error="control_timeout"), 504
        if outcome == "unavailable":
            return jsonify(error="control_unavailable"), 503
        return jsonify(error="control_failed", reason=code if code in _CONTROL_ERRORS else None), 503

    @app.errorhandler(413)
    def request_too_large(_error):
        return jsonify(error="request_too_large"), 413

    return app


app = create_app()
