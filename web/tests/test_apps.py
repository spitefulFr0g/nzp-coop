from __future__ import annotations

import base64
import functools
import hashlib
import json
import re
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from werkzeug.security import generate_password_hash

from web.admin import create_app as create_admin_app
from web.auth import create_app as create_auth_app, read_game_status, release_tag
from web.control import ControlError

PLAYER_ORIGIN = "https://nzp.example.com"
LAN_ORIGIN = "http://192.168.1.20:8080"
OWNER_ORIGIN = "https://owner.example.com:8081"
OWNER_PASSWORD = "correct horse battery"


def csrf_from(html: str) -> str:
    match = re.search(r'name="csrf_token" value="([^"]+)"', html)
    if not match:
        raise AssertionError("CSRF token missing from form")
    return match.group(1)


def sign_in_owner(app, client) -> None:
    """A signed-in owner session without going through the sign-in form."""
    with client.session_transaction() as sess:
        sess["owner"] = True
        sess.permanent = True


@functools.lru_cache(maxsize=None)
def fixture_hash(password: str) -> str:
    """A real hash of a fixed test password, made once: tests only ever verify it."""
    return generate_password_hash(password)


def write_credentials(path: Path, password: str, key: str) -> None:
    path.write_text(json.dumps({"hash": fixture_hash(password), "session_key": key}))


class PlayerAuthTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.readiness = str(Path(self.temp.name) / "readiness.json")
        self.properties = {
            "ActiveState": "active",
            "SubState": "running",
            "InvocationID": "invocation-current",
            "Result": "success",
        }
        self.app = create_auth_app({
            "TESTING": True,
            "SECRET_KEY": "test-auth-secret-distinct",
            "PLAYER_PASSWORD_HASH": fixture_hash("shared-passphrase"),
            "PUBLIC_ORIGINS": (PLAYER_ORIGIN,),
            "SESSION_COOKIE_SECURE": True,
            "RELEASE_ID": "release-test",
            "READINESS_FILE": self.readiness,
            "GAME_STATE": lambda: dict(self.properties),
            "LOGIN_MAX_ATTEMPTS": 2,
            "LOGIN_WINDOW_SECONDS": 60,
        })
        self.client = self.app.test_client()

    def tearDown(self):
        self.temp.cleanup()

    def login_token(self) -> str:
        return csrf_from(self.client.get("/auth/login").get_data(as_text=True))

    def test_health_route_answers_without_a_session_or_cookie(self):
        response = self.client.get("/auth/healthz")
        self.assertEqual((response.status_code, response.get_data(as_text=True)), (200, "ok\n"))
        self.assertIsNone(response.headers.get("Set-Cookie"))

    def test_login_sets_secure_eight_hour_host_only_cookie_and_authenticates(self):
        token = self.login_token()
        response = self.client.post("/auth/login", data={"csrf_token": token, "password": "shared-passphrase"})
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["Location"], "/")
        cookie = response.headers["Set-Cookie"]
        self.assertIn("nzp_player_session=", cookie)
        self.assertIn("Secure", cookie)
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Strict", cookie)
        self.assertNotIn("Domain=", cookie)
        self.assertIn("Expires=", cookie)
        self.assertEqual(self.client.get("/auth/check").status_code, 204)
        self.assertEqual(self.client.get("/api/status").status_code, 200)

    def test_sign_in_page_style_is_the_only_thing_its_policy_allows(self):
        page = self.client.get("/auth/login")
        styles = re.findall(r"<style>(.*?)</style>", page.get_data(as_text=True), re.S)
        self.assertEqual(len(styles), 1)
        digest = base64.b64encode(hashlib.sha256(styles[0].encode("utf-8")).digest()).decode("ascii")
        policy = page.headers["Content-Security-Policy"]
        self.assertIn(f"style-src 'sha256-{digest}'", policy)
        self.assertIn("default-src 'none'", policy)
        self.assertNotIn("unsafe-inline", policy)
        self.assertNotIn("script-src", policy)
        # Every other answer of this app keeps the policy that allows nothing.
        self.assertNotIn("style-src", self.client.get("/api/status").headers["Content-Security-Policy"])

    def test_sign_in_page_states(self):
        page = self.client.get("/auth/login").get_data(as_text=True)
        self.assertIn('name="password"', page)
        self.assertNotIn('role="alert"', page)
        token = csrf_from(page)
        refused = self.client.post("/auth/login", data={"csrf_token": token, "password": "wrong"})
        self.assertIn('role="alert"', refused.get_data(as_text=True))
        self.client.post("/auth/login", data={"csrf_token": token, "password": "shared-passphrase"})
        signed_in = self.client.get("/auth/login").get_data(as_text=True)
        self.assertIn('action="/auth/logout"', signed_in)
        self.assertIn('href="/"', signed_in)
        self.assertNotIn('name="password"', signed_in)

    def test_picker_and_launcher_link_to_each_other(self):
        launcher = Path(__file__).resolve().parents[2] / "launcher"
        self.assertIn('href="/nzp/"', (launcher / "home.html").read_text(encoding="utf-8"))
        self.assertRegex((launcher / "index.html").read_text(encoding="utf-8"), r'<a class="all-games" href="/">')

    def test_referrer_policy_keeps_browser_origin_header(self):
        # no-referrer makes Chromium send "Origin: null" on form POSTs.
        self.assertEqual(self.client.get("/auth/login").headers["Referrer-Policy"], "same-origin")

    def test_missing_or_invalid_csrf_and_wrong_origin_are_denied(self):
        self.assertEqual(self.client.post("/auth/login", data={"password": "shared-passphrase"}).status_code, 403)
        token = self.login_token()
        bad_origin = self.client.post(
            "/auth/login", data={"csrf_token": token, "password": "shared-passphrase"},
            headers={"Origin": "https://attacker.example"},
        )
        self.assertEqual(bad_origin.status_code, 403)
        self.assertEqual(self.client.post("/auth/logout", data={"csrf_token": token}).status_code, 403)

    def test_failed_login_is_rate_limited_and_does_not_authenticate(self):
        token = self.login_token()
        for _ in range(2):
            response = self.client.post("/auth/login", data={"csrf_token": token, "password": "wrong"})
            self.assertEqual(response.status_code, 401)
        throttled = self.client.post("/auth/login", data={"csrf_token": token, "password": "shared-passphrase"})
        self.assertEqual(throttled.status_code, 429)
        self.assertEqual(self.client.get("/auth/check").status_code, 401)

    def test_logout_revokes_cookie_and_mutations_require_csrf(self):
        token = self.login_token()
        self.client.post("/auth/login", data={"csrf_token": token, "password": "shared-passphrase"})
        with self.client.session_transaction() as sess:
            logout_token = sess["csrf_token"]
        self.assertEqual(self.client.post("/auth/logout", data={"csrf_token": "bad"}).status_code, 403)
        self.assertEqual(self.client.post("/auth/logout", data={"csrf_token": logout_token}).status_code, 303)
        self.assertEqual(self.client.get("/auth/check").status_code, 401)
        self.assertEqual(self.client.get("/api/status").status_code, 401)

    def test_body_limit_and_no_open_redirect(self):
        token = self.login_token()
        oversized = self.client.post(
            "/auth/login", data="x" * 5000, content_type="application/x-www-form-urlencoded",
            headers={"X-CSRF-Token": token},
        )
        self.assertEqual(oversized.status_code, 413)
        response = self.client.post("/auth/login", data={"csrf_token": token, "password": "shared-passphrase", "next": "https://attacker.example"})
        self.assertEqual(response.headers.get("Location"), "/")

    def test_status_requires_current_invocation_readiness_evidence(self):
        self.assertEqual(self.client.get("/api/status").status_code, 401)
        token = self.login_token()
        self.client.post("/auth/login", data={"csrf_token": token, "password": "shared-passphrase"})
        Path(self.readiness).write_text(json.dumps({
            "state": "ready", "invocation_id": "old-invocation", "updated": time.time(),
            "map_loaded": True, "fteqw_upgrade": True,
        }))
        stale = self.client.get("/api/status").get_json()
        self.assertEqual(stale["state"], "starting")
        self.assertFalse(stale["ready"])
        Path(self.readiness).write_text(json.dumps({
            "state": "ready", "invocation_id": "invocation-current", "updated": time.time(),
            "map_loaded": True, "fteqw_upgrade": True,
        }))
        ready = self.client.get("/api/status").get_json()
        self.assertEqual(ready["state"], "ready")
        self.assertTrue(ready["ready"])
        self.assertEqual(ready["release_id"], "release-test")

    def test_max_players_defaults_to_eight_and_respects_env_ceiling(self):
        base_cfg = {
            "TESTING": True,
            "SECRET_KEY": "test-auth-secret-maxp",
            "PLAYER_PASSWORD_HASH": fixture_hash("shared-passphrase"),
            "PUBLIC_ORIGINS": (PLAYER_ORIGIN,),
            "GAME_STATE": lambda: dict(self.properties),
        }
        with mock.patch.dict("os.environ", {}, clear=False) as env:
            env.pop("NZP_MAX_PLAYERS", None)
            app8 = create_auth_app(base_cfg)
            self.assertEqual(app8.config["MAX_PLAYERS"], 8)
            client = app8.test_client()
            with client.session_transaction() as sess:
                sess["authenticated"] = True
                sess.permanent = True
            reply = client.post("/api/lobby", json={"op": "peek"}, headers={"Origin": PLAYER_ORIGIN})
            self.assertEqual(reply.status_code, 200)
            self.assertEqual(reply.get_json()["lobby"]["max_players"], 8)
        for fallback in ("", "invalid"):
            with mock.patch.dict("os.environ", {"NZP_MAX_PLAYERS": fallback}):
                self.assertEqual(create_auth_app(base_cfg).config["MAX_PLAYERS"], 8)
        with mock.patch.dict("os.environ", {"NZP_MAX_PLAYERS": "4"}):
            self.assertEqual(create_auth_app(base_cfg).config["MAX_PLAYERS"], 4)
        with mock.patch.dict("os.environ", {"NZP_MAX_PLAYERS": "6"}):
            self.assertEqual(create_auth_app(base_cfg).config["MAX_PLAYERS"], 6)
        with mock.patch.dict("os.environ", {"NZP_MAX_PLAYERS": "99"}):
            self.assertEqual(create_auth_app(base_cfg).config["MAX_PLAYERS"], 8)

    def test_read_game_status_reads_readiness_once_when_active(self):
        Path(self.readiness).write_text(json.dumps({
            "state": "ready", "invocation_id": "invocation-current", "updated": 1000,
            "map_loaded": True, "fteqw_upgrade": True, "map": "ndu", "map_title": "Nacht der Untoten",
            "max_players": 4, "next_max_players": 4,
        }))
        opens = 0
        real_open = open

        def counting_open(path, *args, **kwargs):
            nonlocal opens
            if str(path) == self.readiness:
                opens += 1
            return real_open(path, *args, **kwargs)

        with mock.patch("builtins.open", side_effect=counting_open):
            status = read_game_status("r1", self.readiness, lambda: dict(self.properties), max_age=60, now=lambda: 1030)
        self.assertEqual(opens, 1)
        self.assertEqual((status["ready"], status["max_players"], status["next_max_players"]), (True, 4, 4))

    def test_status_carries_the_release_tag_for_browsers_without_webcrypto(self):
        # crypto.subtle only exists in secure contexts (HTTPS or localhost); a
        # player on http://<LAN address> needs the tag from the server.
        token = self.login_token()
        self.client.post("/auth/login", data={"csrf_token": token, "password": "shared-passphrase"})
        status = self.client.get("/api/status").get_json()
        self.assertEqual(status["release_tag"], release_tag("release-test"))
        self.assertRegex(status["release_tag"], r"^[0-9a-f]{12}$")

    def test_stale_readiness_evidence_is_not_ready(self):
        Path(self.readiness).write_text(json.dumps({
            "state": "ready", "invocation_id": "invocation-current", "updated": 1000,
            "map_loaded": True, "fteqw_upgrade": True,
        }))
        show = lambda: dict(self.properties)
        fresh = read_game_status("r1", self.readiness, show, max_age=60, now=lambda: 1030)
        self.assertEqual(fresh["state"], "ready")
        stale = read_game_status("r1", self.readiness, show, max_age=60, now=lambda: 1061)
        self.assertEqual((stale["state"], stale["ready"], stale["reason"]), ("starting", False, "readiness_probe_stale"))
        Path(self.readiness).write_text(json.dumps({
            "state": "ready", "invocation_id": "invocation-current", "updated": "soon",
            "map_loaded": True, "fteqw_upgrade": True,
        }))
        self.assertFalse(read_game_status("r1", self.readiness, show)["ready"])

    def test_socket_check_requires_session_and_matching_release(self):
        check = lambda uri: self.client.get("/auth/socket-check", headers={"X-Original-URI": uri}).status_code
        tag = release_tag("release-test")
        self.assertEqual(check(f"/socket?r={tag}"), 401)
        token = self.login_token()
        self.client.post("/auth/login", data={"csrf_token": token, "password": "shared-passphrase"})
        self.assertEqual(check(f"/socket?r={tag}"), 204)
        for uri in ("/socket", f"/socket?r={release_tag('release-old')}", f"/socket?r={tag}&r={tag}",
                    f"/other?r={tag}", "/socket?release=release-test", ""):
            self.assertEqual(check(uri), 403, uri)

    def test_status_not_ready_when_service_active_but_no_evidence_or_incomplete_evidence(self):
        self.assertEqual(read_game_status("r1", self.readiness, lambda: dict(self.properties))["state"], "starting")
        Path(self.readiness).write_text(json.dumps({
            "state": "ready", "invocation_id": "invocation-current", "updated": 2,
            "map_loaded": False, "fteqw_upgrade": True,
        }))
        state = read_game_status("r1", self.readiness, lambda: dict(self.properties))
        self.assertEqual(state["state"], "starting")
        self.assertFalse(state["ready"])

    def test_stopped_and_failed_game_states(self):
        self.properties = {"ActiveState": "inactive", "InvocationID": "", "Result": "success"}
        self.assertEqual(read_game_status("r1", self.readiness, lambda: dict(self.properties))["state"], "stopped")
        self.properties = {"ActiveState": "failed", "InvocationID": "x", "Result": "start-limit-hit"}
        self.assertEqual(read_game_status("r1", self.readiness, lambda: dict(self.properties))["state"], "failed")
        self.assertEqual(read_game_status("r1", self.readiness, lambda: {})["reason"], "status_unavailable")


class PlayerOriginAndCookieTests(unittest.TestCase):
    """Running without a proxy: plain HTTP and several ways to reach the site."""

    def make(self, secure: bool):
        return create_auth_app({
            "TESTING": True, "SECRET_KEY": "k", "PLAYER_PASSWORD_HASH": fixture_hash("shared-passphrase"),
            "PUBLIC_ORIGINS": (PLAYER_ORIGIN, LAN_ORIGIN), "SESSION_COOKIE_SECURE": secure,
            "GAME_STATE": lambda: {},
        }).test_client()

    def login(self, client, origin):
        token = csrf_from(client.get("/auth/login").get_data(as_text=True))
        return client.post("/auth/login", data={"csrf_token": token, "password": "shared-passphrase"}, headers={"Origin": origin})

    def test_every_configured_origin_may_sign_in_and_use_the_lobby(self):
        for origin in (PLAYER_ORIGIN, LAN_ORIGIN):
            client = self.make(False)
            self.assertEqual(self.login(client, origin).status_code, 303, origin)
            self.assertEqual(client.post("/api/lobby", json={"op": "peek"}, headers={"Origin": origin}).status_code, 200, origin)
        client = self.make(False)
        self.assertEqual(self.login(client, "http://192.168.1.20:9999").status_code, 403)

    def test_plain_http_mode_drops_the_secure_flag_only_when_configured(self):
        plain = self.login(self.make(False), LAN_ORIGIN).headers["Set-Cookie"]
        self.assertNotIn("Secure", plain)
        self.assertIn("HttpOnly", plain)
        self.assertIn("SameSite=Strict", plain)
        secure = self.login(self.make(True), PLAYER_ORIGIN).headers["Set-Cookie"]
        self.assertIn("Secure", secure)

    def test_environment_defaults_are_generic(self):
        app = create_auth_app({"TESTING": True})
        self.assertEqual(app.config["PUBLIC_ORIGINS"], ("http://localhost:8080",))
        self.assertNotIn("ts.net", json.dumps({k: str(v) for k, v in app.config.items()}))


class PlayerCredentialFileTests(unittest.TestCase):
    """The supervisor rotates the password by replacing one file; no restart."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.credentials = Path(self.temp.name) / "credentials.json"
        write_credentials(self.credentials, "first-password", "first-session-key")
        self.app = create_auth_app({
            "TESTING": True, "CREDENTIALS_FILE": str(self.credentials), "PUBLIC_ORIGINS": (PLAYER_ORIGIN,),
            "GAME_STATE": lambda: {},
        })
        self.client = self.app.test_client()

    def tearDown(self):
        self.temp.cleanup()

    def login(self, client, password):
        token = csrf_from(client.get("/auth/login").get_data(as_text=True))
        return client.post("/auth/login", data={"csrf_token": token, "password": password})

    def test_rotation_signs_every_player_out_and_only_the_new_password_works(self):
        self.assertEqual(self.login(self.client, "first-password").status_code, 303)
        self.assertEqual(self.client.get("/auth/check").status_code, 204)
        write_credentials(self.credentials, "second-password", "second-session-key")
        self.assertEqual(self.client.get("/auth/check").status_code, 401)
        self.assertEqual(self.client.get("/api/status").status_code, 401)
        fresh = self.app.test_client()
        self.assertEqual(self.login(fresh, "first-password").status_code, 401)
        self.assertEqual(self.login(fresh, "second-password").status_code, 303)
        self.assertEqual(fresh.get("/auth/check").status_code, 204)

    def test_a_sign_in_overlapping_a_rotation_gets_no_lasting_session(self):
        """The old password is checked, then the password is rotated before the reply is signed."""
        import web.auth as auth
        real = auth.check_password_hash

        def rotate_after_check(stored, password):
            accepted = real(stored, password)
            write_credentials(self.credentials, "second-password", "second-session-key-2")
            return accepted

        token = csrf_from(self.client.get("/auth/login").get_data(as_text=True))
        with mock.patch.object(auth, "check_password_hash", rotate_after_check):
            self.client.post("/auth/login", data={"csrf_token": token, "password": "first-password"})
        self.assertEqual(self.client.get("/auth/check").status_code, 401)
        self.assertEqual(self.client.get("/api/status").status_code, 401)

    def test_missing_or_broken_credentials_fail_closed(self):
        self.credentials.unlink()
        page = self.client.get("/auth/login")
        self.assertEqual(page.status_code, 503)
        self.assertEqual(self.client.post("/auth/login", data={"password": "first-password"}).status_code, 503)
        self.assertEqual(self.client.get("/auth/check").status_code, 401)
        self.credentials.write_text("{not json")
        self.assertEqual(self.client.get("/auth/login").status_code, 503)
        write_credentials(self.credentials, "first-password", "first-session-key")
        self.assertEqual(self.login(self.client, "first-password").status_code, 303)


class LobbyStatusStatCacheTests(unittest.TestCase):
    """Lobby status re-reads state.json/readiness.json on stat change, with no 1 s blind TTL."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        base = Path(self.temp.name)
        self.state_path = base / "state.json"
        self.readiness_path = base / "readiness.json"
        self.wall = [1000.0]
        self.mono = [100.0]
        self.app = create_auth_app({
            "TESTING": True,
            "SECRET_KEY": "k",
            "PLAYER_PASSWORD_HASH": fixture_hash("pw"),
            "PUBLIC_ORIGINS": (PLAYER_ORIGIN,),
            "STATE_FILE": str(self.state_path),
            "READINESS_FILE": str(self.readiness_path),
            "READINESS_MAX_AGE": 60.0,
            "LOBBY_CLOCK": lambda: self.mono[0],
            "STATUS_WALL_CLOCK": lambda: self.wall[0],
            "MAPS_PK3": str(base / "game.pk3"),
        })
        self.client = self.app.test_client()
        with self.client.session_transaction() as sess:
            sess["authenticated"] = True
            sess.permanent = True

    def tearDown(self):
        self.temp.cleanup()

    def write_atomic(self, path: Path, payload: dict):
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload), encoding="utf-8")
        tmp.replace(path)

    def peek(self):
        reply = self.client.post("/api/lobby", json={"op": "peek"}, headers={"Origin": PLAYER_ORIGIN})
        self.assertEqual(reply.status_code, 200)
        return reply.get_json()

    def test_status_updates_immediately_when_state_or_readiness_file_changes(self):
        self.write_atomic(self.state_path, {"ActiveState": "activating", "InvocationID": "run-1", "Result": "success"})
        self.write_atomic(self.readiness_path, {"state": "starting", "invocation_id": "run-1", "updated": 1000})
        self.assertEqual(self.peek()["status"]["state"], "starting")
        # Same monotonic timestamp (0 ms later): atomic file replacement is visible immediately.
        self.write_atomic(self.state_path, {"ActiveState": "active", "InvocationID": "run-1", "Result": "success"})
        self.write_atomic(self.readiness_path, {
            "state": "ready", "invocation_id": "run-1", "updated": 1000,
            "map_loaded": True, "fteqw_upgrade": True, "map": "ndu", "map_title": "Nacht der Untoten",
            "players": [], "player_count": 0,
        })
        status = self.peek()["status"]
        self.assertEqual((status["state"], status["ready"], status["map"]), ("ready", True, "ndu"))

    def test_unchanged_files_reuse_cached_status_without_reparsing(self):
        import web.auth as auth
        self.write_atomic(self.state_path, {"ActiveState": "active", "InvocationID": "run-1", "Result": "success"})
        self.write_atomic(self.readiness_path, {
            "state": "ready", "invocation_id": "run-1", "updated": 1000,
            "map_loaded": True, "fteqw_upgrade": True, "map": "ndu",
        })
        with mock.patch.object(auth, "read_game_status", wraps=auth.read_game_status) as spy:
            for _ in range(4):
                self.assertEqual(self.peek()["status"]["state"], "ready")
            self.assertEqual(spy.call_count, 1)
            self.write_atomic(self.readiness_path, {
                "state": "ready", "invocation_id": "run-1", "updated": 1005,
                "map_loaded": True, "fteqw_upgrade": True, "map": "4all",
            })
            self.assertEqual(self.peek()["status"]["map"], "4all")
            self.assertEqual(spy.call_count, 2)

    def test_cached_ready_status_still_expires_when_readiness_becomes_stale(self):
        self.write_atomic(self.state_path, {"ActiveState": "active", "InvocationID": "run-1", "Result": "success"})
        self.write_atomic(self.readiness_path, {
            "state": "ready", "invocation_id": "run-1", "updated": 1000,
            "map_loaded": True, "fteqw_upgrade": True, "map": "ndu",
        })
        self.wall[0] = 1010.0
        self.assertEqual(self.peek()["status"]["state"], "ready")
        # Supervisor stopped refreshing the file; stat signature did not change, but max_age elapsed.
        self.wall[0] = 1065.0
        status = self.peek()["status"]
        self.assertEqual((status["state"], status["ready"], status["reason"]), ("starting", False, "readiness_probe_stale"))


class LauncherPageTests(unittest.TestCase):
    """The launcher is only ever served to signed-in players."""

    def test_the_header_offers_sign_out_not_sign_in(self):
        page = (Path(__file__).resolve().parents[2] / "launcher" / "index.html").read_text(encoding="utf-8")
        link = re.search(r'<a class="account-link" href="([^"]+)">([^<]+)', page)
        self.assertIsNotNone(link)
        self.assertEqual(link.group(1), "/auth/login")  # that page shows the Sign out button to a signed-in player
        self.assertEqual(link.group(2).strip(), "Sign out")


LAUNCHER = Path(__file__).resolve().parents[2] / "launcher"
THEME_TOKENS = (
    "--scheme", "--bg", "--bg-glow", "--panel", "--panel-glass", "--field", "--ink", "--strong", "--muted",
    "--dim", "--line", "--hair", "--soft", "--accent", "--accent-hover", "--caption-accent", "--accent-ink", "--good", "--good-ink",
    "--bad", "--warn", "--focus", "--font-display", "--font-body", "--radius",
    "--grain-opacity", "--art-filter", "--art-sky", "--art-glow", "--art-shade",
)
# Every id launcher.js, the browser harness (lib.mjs, geometry.mjs, screenshots.mjs) and
# the tests read. Each must stay in index.html exactly once.
PARITY_IDS = (
    "server-state", "state-label", "lobby-card", "countbar", "countbar-fill", "lobby-label", "launch-title",
    "join-form", "player-name", "join-button", "join-label", "name-error", "name-help", "banner", "banner-text",
    "roster", "my-files", "panel", "panel-title", "panel-text", "panel-bar", "panel-bar-fill", "launch-message",
    "actions", "release-note", "night-art", "map-art", "map-image", "map-label", "map-title", "map-author",
    "game-view", "game-status", "game-canvas", "back-button", "fill-button", "fullscreen-button", "match-card",
    "page-title",
)
# Visible strings the harness clicks or reads, and the game-view controls: unchanged.
ACTION_LABELS = (
    "'Ready'", "'✓ Ready'", "'Start now'", "'Drop in →'", "'Drop in (downloading…)'", "'Match full'",
    "'Don’t join'", "'✓ Ready (cancel join)'", "'Retry download ↻'", "'Shrink'", "'Fill window'",
    "'Exit full screen'", "'Full screen'",
)


def _launcher(name: str) -> str:
    return (LAUNCHER / name).read_text(encoding="utf-8")


def _css_rules(css: str):
    """(selector, declarations) for every style rule, including those inside @media; @keyframes skipped."""
    css = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
    rules, depth, start, stack = [], 0, 0, []
    for i, ch in enumerate(css):
        if ch == "{":
            stack.append(css[start:i].strip())
            start = i + 1
        elif ch == "}":
            selector = stack.pop() if stack else ""
            body = css[start:i]
            if "{" not in body and not any(s.startswith("@keyframes") for s in stack) and not selector.startswith("@"):
                decls = {}
                for part in body.split(";"):
                    if ":" in part:
                        prop, value = part.split(":", 1)
                        decls[prop.strip().lower()] = value.strip()
                rules.append((selector, decls))
            start = i + 1
    return rules


def _theme_tokens(css: str) -> dict:
    tokens = {}
    for selector, decls in _css_rules(css):
        m = re.fullmatch(r':root\[data-theme="([a-z]+)"\]', selector)
        if m:
            tokens.setdefault(m.group(1), {}).update({k: v for k, v in decls.items() if k.startswith("--")})
    return tokens


def _luminance(hex_colour: str) -> float:
    value = hex_colour.lstrip("#")
    channels = [int(value[i:i + 2], 16) / 255 for i in (0, 2, 4)]
    lin = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in channels]
    return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]


def contrast(a: str, b: str) -> float:
    la, lb = sorted((_luminance(a), _luminance(b)), reverse=True)
    return (la + 0.05) / (lb + 0.05)


class LauncherThemeTests(unittest.TestCase):
    """Theme selection and lobby behavior for the launcher."""

    def setUp(self):
        self.html = _launcher("index.html")
        self.css = _launcher("style.css")
        self.js = _launcher("launcher.js")

    def test_dispatch_is_the_only_presentation(self):
        root = re.search(r"<html\b[^>]*>", self.html).group(0)
        self.assertIn('data-theme="dispatch"', root)
        self.assertNotIn('id="theme-select"', self.html)
        self.assertEqual(set(_theme_tokens(self.css)), {"dispatch"})
        self.assertNotIn("nzp-theme", self.js)

    def test_every_theme_defines_every_token(self):
        tokens = _theme_tokens(self.css)
        self.assertEqual(set(tokens), {"dispatch"})
        for theme, values in tokens.items():
            with self.subTest(theme=theme):
                self.assertEqual(sorted(set(THEME_TOKENS) - set(values)), [])
                self.assertEqual(values["--scheme"], "dark")

    def test_every_theme_is_dark(self):
        # Every theme is a dark one: dark page, card and fields, light text, and native controls in dark mode.
        rules = {s: d for s, d in _css_rules(self.css)}
        for theme, values in _theme_tokens(self.css).items():
            with self.subTest(theme=theme):
                self.assertEqual(rules[f':root[data-theme="{theme}"]'].get("color-scheme"), "dark")
                for surface in ("--bg", "--bg-glow", "--panel", "--field", "--art-shade", "--art-ink"):
                    self.assertLess(_luminance(values[surface][:7]), 0.03, surface)
                self.assertLess(_luminance(values["--panel-glass"][:7]), 0.03)
                for text in ("--ink", "--strong", "--muted"):
                    self.assertGreater(_luminance(values[text]), 0.3, text)

    def test_every_id_the_scripts_and_harness_read_is_still_there_once(self):
        for ident in PARITY_IDS + ("dispatch-start", "dispatch-ready", "dispatch-capacity", "last-match-title"):
            with self.subTest(id=ident):
                self.assertEqual(len(re.findall(rf'\bid="{ident}"', self.html)), 1)
        self.assertIn("toggle.id = 'match-card-toggle'", self.js)
        for cls in ('class="topbar"', 'class="hero-art"', 'class="map-art"', 'class="lobby-actions"'):
            self.assertIn(cls, self.html)

    def test_action_and_game_control_labels_are_unchanged(self):
        for label in ACTION_LABELS:
            with self.subTest(label=label):
                self.assertIn(label, self.js)
        for text in (">Fill window<", ">Full screen<", ">Back to launcher<", ">Join<", "Sign out", "About NZP"):
            self.assertIn(text, self.html)

    def test_no_remote_assets_fonts_or_imports(self):
        self.assertNotRegex(self.css, r"@import|@font-face|url\(\s*['\"]?(https?:)?//")
        self.assertEqual(re.findall(r'<link [^>]*href="([^"]+)"', self.html), ["/launcher/style.css"])
        self.assertEqual(re.findall(r'<script [^>]*src="([^"]+)"', self.html), ["/launcher/launcher.js"])
        self.assertEqual(re.findall(r'href="(https?://[^"]+)"', self.html), ["https://github.com/nzp-team/nzportable"])
        self.assertNotRegex(self.js, r"https?://")
        self.assertNotRegex(self.html, r"<img [^>]*src=|<style|style=\"|<script>")

    def test_text_colours_come_from_theme_tokens(self):
        for selector, decls in _css_rules(self.css):
            for prop in ("color", "caret-color", "outline-color"):
                value = decls.get(prop)
                if value is not None:
                    with self.subTest(selector=selector, prop=prop):
                        self.assertRegex(value, r"^(var\(--[a-z-]+\)|inherit|transparent|currentColor)$")

    def test_contrast_floors_hold_in_every_theme(self):
        # Small text 4.5:1; focus rings and large display text 3:1 (WCAG 2.2 AA).
        small = [("--ink", "--bg"), ("--ink", "--panel"), ("--strong", "--panel"), ("--muted", "--bg"),
                 ("--muted", "--panel"), ("--dim", "--panel"), ("--dim", "--bg"), ("--accent", "--panel"),
                 ("--accent", "--bg"), ("--accent-ink", "--accent"), ("--accent-ink", "--accent-hover"),
                 ("--good-ink", "--good"), ("--good", "--panel"), ("--bad", "--panel"), ("--warn", "--panel"),
                 ("--ink", "--field"), ("--muted", "--field"), ("--accent", "--field")]
        ui = [("--focus", "--bg"), ("--focus", "--panel"), ("--line", "--panel"), ("--line", "--field")]
        for theme, values in _theme_tokens(self.css).items():
            for pairs, floor in ((small, 4.5), (ui, 3.0)):
                for fg, bg in pairs:
                    with self.subTest(theme=theme, pair=f"{fg} on {bg}"):
                        self.assertRegex(values[fg], r"^#[0-9a-f]{6}$")
                        self.assertRegex(values[bg], r"^#[0-9a-f]{6}$")
                        self.assertGreaterEqual(contrast(values[fg], values[bg]), floor)

    def test_every_control_shows_a_visible_focus_ring(self):
        rules = [(s, d) for s, d in _css_rules(self.css) if ":focus-visible" in s]
        self.assertTrue(any(d.get("outline", "").startswith("3px solid var(--focus)") for _, d in rules))

    def test_the_host_map_control_is_a_labelled_keyboard_form(self):
        for ident in ("map-choice", "map-select", "map-set"):
            self.assertEqual(len(re.findall(rf'\bid="{ident}"', self.html)), 1, ident)
        form = re.search(r'<form [^>]*id="map-choice"[^>]*>(.*?)</form>', self.html, re.S)
        self.assertIsNotNone(form)
        self.assertIn('<label class="field-label" for="map-select">Next map</label>', form.group(1))
        self.assertRegex(form.group(1), r'<button [^>]*id="map-set"[^>]*type="submit"|<button [^>]*type="submit"[^>]*id="map-set"')
        # Submitting (Enter or the button) sends the choice; picking an option alone does not.
        self.assertIn("send('choose', { map:", self.js)
        self.assertNotRegex(self.js, r"mapSelect\.addEventListener\('change', [^)]*send\(")
        for text in ("`Preparing ${", "`Waiting for ${"):
            self.assertIn(text, self.js)
        self.assertIn("unknown_map", self.js)

    def test_the_map_ballot_replaces_the_last_match_link_and_scores_stay_below_the_roster(self):
        for ident in ("ballot", "ballot-title", "ballot-left", "ballot-options"):
            self.assertEqual(len(re.findall(rf'\bid="{ident}"', self.html)), 1, ident)
        controls = re.search(r'<div class="lobby-controls">(.*?)<div class="lobby-roster">', self.html, re.S)
        self.assertIsNotNone(controls)
        self.assertIn('id="ballot"', controls.group(1))                 # on the left, with the controls
        self.assertNotIn('href="#last-match-title"', self.html)          # the ballot took the link's place
        roster = self.html.index('id="roster"')
        self.assertGreater(self.html.index('class="dispatch-last-match"'), roster)   # scores below the roster
        self.assertGreater(self.html.index('id="match-card"'), roster)
        ballot = re.search(r'<section [^>]*id="ballot"[^>]*>', self.html).group(0)
        self.assertIn('aria-labelledby="ballot-title"', ballot)
        # Each candidate is a real button: Tab reaches it, Enter or Space votes, aria-pressed shows the vote.
        self.assertIn("send('vote', { ballot:", self.js)
        self.assertIn("setAttribute('aria-pressed'", self.js)
        self.assertIn("ballot_closed", self.js)

    def test_dispatch_uses_local_art_and_an_opaque_map_caption(self):
        embedded_grain = re.findall(r'url\("data:[^"]*"\)', self.css)
        self.assertEqual(len(embedded_grain), 1)
        urls = set(re.findall(r"url\(([^)]+)\)", self.css.replace(embedded_grain[0], "")))
        self.assertEqual(urls, {"'/launcher/dispatch-yard.png'"})
        self.assertTrue((LAUNCHER / "dispatch-yard.png").read_bytes().startswith(b"\x89PNG\r\n\x1a\n"))
        caption = dict(_css_rules(self.css))[".map-caption"]
        self.assertEqual(caption.get("background"), "var(--bg)")


class FakeControl:
    """Stands in for the supervisor's control socket."""

    def __init__(self):
        self.calls: list[dict] = []
        self.replies: dict[str, dict] = {}
        self.error: Exception | None = None
        self.log_text = "<script>alert('escaped')</script>\n" * 2

    def __call__(self, payload, timeout=5.0):
        self.calls.append(payload)
        if self.error:
            raise self.error
        cmd = payload["cmd"]
        if cmd == "logs":
            return {"ok": True, "logs": self.log_text}
        return self.replies.get(cmd, {"ok": True})

    def commands(self):
        return [c["cmd"] for c in self.calls if c["cmd"] != "logs"]


class OwnerTestCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        base = Path(self.temp.name)
        self.owner_hash = base / "password-hash.json"
        self.owner_hash.write_text(json.dumps({"hash": fixture_hash(OWNER_PASSWORD)}))
        self.player_password = base / "player-password"
        self.player_password.write_text("Secret-Pass_123\n")
        self.state = {"ActiveState": "inactive", "InvocationID": "", "Result": "success"}
        self.control = FakeControl()
        self.app = create_admin_app(self.config(base))
        self.client = self.app.test_client()

    def config(self, base):
        return {
            "TESTING": True,
            "SECRET_KEY": "test-admin-secret-distinct",
            "OWNER_HASH_FILE": str(self.owner_hash),
            "OWNER_ORIGINS": (OWNER_ORIGIN,),
            "PUBLIC_ORIGINS": (PLAYER_ORIGIN,),
            "SESSION_COOKIE_SECURE": True,
            "GAME_STATE": lambda: dict(self.state),
            "CONTROL": self.control,
            "PLAYER_PASSWORD_FILE": str(self.player_password),
            "READINESS_FILE": str(base / "missing.json"),
            "LOGIN_MAX_ATTEMPTS": 3,
        }

    def tearDown(self):
        self.temp.cleanup()

    @property
    def password(self):
        return self.player_password.read_text().strip()

    def sign_in(self, client=None, password=OWNER_PASSWORD, origin=OWNER_ORIGIN):
        client = client or self.client
        token = csrf_from(client.get("/login").get_data(as_text=True))
        headers = {"Origin": origin} if origin else {}
        return client.post("/login", data={"csrf_token": token, "password": password}, headers=headers)

    def page_csrf(self):
        return csrf_from(self.client.get("/").get_data(as_text=True))

    def post(self, path, origin=OWNER_ORIGIN, **kwargs):
        headers = kwargs.pop("headers", {})
        if origin:
            headers["Origin"] = origin
        return self.client.post(path, headers=headers, **kwargs)


class OwnerSignInTests(OwnerTestCase):
    def test_everything_but_sign_in_requires_the_owner_session(self):
        page = self.client.get("/")
        self.assertEqual((page.status_code, page.headers["Location"]), (303, "/login"))
        for path in ("/api/status", "/api/logs", "/admin.js", "/maps/ndu.png"):
            self.assertEqual(self.client.get(path).status_code, 401, path)
        self.assertEqual(self.client.post("/api/start", headers={"Origin": OWNER_ORIGIN}).status_code, 401)
        self.assertEqual(self.control.calls, [])
        self.assertEqual(self.client.get("/admin.css").status_code, 200)

    def test_health_route_answers_without_a_session_or_cookie(self):
        response = self.client.get("/healthz")
        self.assertEqual((response.status_code, response.get_data(as_text=True)), (200, "ok\n"))
        self.assertIsNone(response.headers.get("Set-Cookie"))
        self.assertEqual(self.control.calls, [])

    def test_identity_headers_from_the_old_proxy_grant_nothing(self):
        for header in ("Tailscale-User-Login", "X-Forwarded-User", "Remote-User"):
            response = self.client.get("/api/status", headers={header: "owner@example.com"})
            self.assertEqual(response.status_code, 401, header)

    def test_sign_in_sets_an_owner_cookie_and_sign_out_clears_it(self):
        response = self.sign_in()
        self.assertEqual((response.status_code, response.headers["Location"]), (303, "/"))
        cookie = response.headers["Set-Cookie"]
        for attribute in ("nzp_admin_session=", "HttpOnly", "SameSite=Strict", "Secure"):
            self.assertIn(attribute, cookie)
        self.assertNotIn("Domain=", cookie)
        self.assertEqual(self.client.get("/").status_code, 200)
        self.assertEqual(self.client.get("/api/status").status_code, 200)
        signed_out = self.post("/logout", data={"csrf_token": self.page_csrf()})
        self.assertEqual(signed_out.status_code, 303)
        self.assertEqual(self.client.get("/api/status").status_code, 401)

    def test_wrong_password_csrf_or_origin_is_refused_and_limited(self):
        token = csrf_from(self.client.get("/login").get_data(as_text=True))
        self.assertEqual(self.client.post("/login", data={"password": OWNER_PASSWORD}, headers={"Origin": OWNER_ORIGIN}).status_code, 403)
        self.assertEqual(self.client.post("/login", data={"csrf_token": token, "password": OWNER_PASSWORD}).status_code, 403)
        self.assertEqual(self.sign_in(origin=PLAYER_ORIGIN).status_code, 403)
        for _ in range(3):
            self.assertEqual(self.sign_in(password="not the password").status_code, 401)
        self.assertEqual(self.sign_in().status_code, 429)
        self.assertEqual(self.client.get("/api/status").status_code, 401)

    def test_a_player_session_cookie_is_not_an_owner_session(self):
        self.client.set_cookie("nzp_player_session", "anything", domain="localhost")
        self.assertEqual(self.client.get("/api/status").status_code, 401)

    def test_unreadable_owner_hash_fails_closed(self):
        self.owner_hash.unlink()
        self.assertEqual(self.sign_in().status_code, 503)
        self.assertEqual(self.client.get("/api/status").status_code, 401)

    def test_owner_cookie_follows_plain_http_mode(self):
        app = create_admin_app({**self.config(Path(self.temp.name)), "SESSION_COOKIE_SECURE": False})
        response = self.sign_in(app.test_client())
        self.assertNotIn("Secure", response.headers["Set-Cookie"])

    def test_environment_defaults_are_generic(self):
        app = create_admin_app({"TESTING": True})
        self.assertEqual(app.config["OWNER_ORIGINS"], ("http://localhost:8081",))
        self.assertNotIn("@", app.config.get("OWNER_HASH_FILE", ""))


class OwnerPanelTests(OwnerTestCase):
    def setUp(self):
        super().setUp()
        self.assertEqual(self.sign_in().status_code, 303)

    def test_referrer_policy_keeps_browser_origin_header(self):
        self.assertEqual(self.client.get("/").headers["Referrer-Policy"], "same-origin")

    def test_dashboard_has_status_controls_player_site_and_escaped_logs(self):
        response = self.client.get("/")
        page = response.get_data(as_text=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn("Game state: <strong>stopped</strong>", page)
        self.assertIn("/api/start", page)
        self.assertIn("&lt;script&gt;", page)
        self.assertNotIn("<script>alert", page)
        self.assertIn(f'<a href="{PLAYER_ORIGIN}/">{PLAYER_ORIGIN}/</a>', page)
        self.assertIn('action="/logout"', page)
        # The update system is gone.
        self.assertNotIn("update", page.lower())
        self.assertNotIn("Public link", page)

    def test_password_is_never_in_the_normal_page_or_status(self):
        page = self.client.get("/").get_data(as_text=True)
        self.assertNotIn(self.password, page)
        self.assertIn("Show password", page)
        self.assertNotIn(self.password, self.client.get("/api/status").get_data(as_text=True))

    def test_reveal_requires_post_csrf_and_origin(self):
        csrf = self.page_csrf()
        self.assertEqual(self.client.get("/api/password/reveal").status_code, 405)
        denied = [
            self.post("/api/password/reveal", origin=None, data={"csrf_token": csrf}),
            self.post("/api/password/reveal", data={"csrf_token": "bad"}),
            self.post("/api/password/reveal", origin=PLAYER_ORIGIN, data={"csrf_token": csrf}),
            self.app.test_client().post("/api/password/reveal", data={"csrf_token": csrf}, headers={"Origin": OWNER_ORIGIN}),
        ]
        for response in denied:
            self.assertIn(response.status_code, (401, 403))
            self.assertNotIn(self.password, response.get_data(as_text=True))
        shown = self.post("/api/password/reveal", data={"csrf_token": csrf})
        self.assertEqual(shown.status_code, 200)
        self.assertIn(f"<code id=\"password-value\">{self.password}</code>", shown.get_data(as_text=True))
        self.assertEqual(shown.headers["Cache-Control"], "no-store")

    def test_copy_fetch_requires_origin_and_csrf_header(self):
        csrf = self.page_csrf()
        accept = {"Accept": "application/json"}
        for origin, headers in ((None, {**accept, "X-CSRF-Token": csrf}), (OWNER_ORIGIN, accept),
                                (OWNER_ORIGIN, {**accept, "X-CSRF-Token": "bad"})):
            response = self.post("/api/password/reveal", origin=origin, headers=dict(headers))
            self.assertEqual(response.status_code, 403)
            self.assertNotIn(self.password, response.get_data(as_text=True))
        ok = self.post("/api/password/reveal", headers={**accept, "X-CSRF-Token": csrf})
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(ok.get_json(), {"password": self.password})
        self.assertEqual(ok.headers["Cache-Control"], "no-store")

    def test_copy_button_and_script_without_inline_code(self):
        page = self.client.get("/")
        html = page.get_data(as_text=True)
        self.assertIn('id="copy-password"', html)
        self.assertIn('<script src="/admin.js"></script>', html)
        csp = page.headers["Content-Security-Policy"]
        self.assertIn("script-src 'self'", csp)
        self.assertNotIn("unsafe-inline", csp)
        script = self.client.get("/admin.js")
        self.assertEqual(script.status_code, 200)
        self.assertIn("javascript", script.headers["Content-Type"])
        self.assertIn("copy-password", script.get_data(as_text=True))
        script.close()

    def test_reveal_returns_the_stored_password_exactly(self):
        self.player_password.write_text(" spaced synthetic password \n")
        accept = {"Accept": "application/json"}
        shown = self.post("/api/password/reveal", headers={**accept, "X-CSRF-Token": self.page_csrf()})
        self.assertEqual(shown.get_json(), {"password": " spaced synthetic password "})

    def test_revealed_password_is_html_escaped(self):
        self.player_password.write_text("<b>x</b>\n")
        shown = self.post("/api/password/reveal", data={"csrf_token": self.page_csrf()})
        self.assertIn("&lt;b&gt;x&lt;/b&gt;", shown.get_data(as_text=True))

    def test_rotate_requires_confirmation_csrf_and_origin(self):
        csrf = self.page_csrf()
        self.assertEqual(self.client.get("/api/password/rotate").status_code, 405)
        self.assertEqual(self.post("/api/password/rotate", origin=None, data={"csrf_token": csrf, "confirm": "yes"}).status_code, 403)
        self.assertEqual(self.post("/api/password/rotate", data={"csrf_token": "bad", "confirm": "yes"}).status_code, 403)
        self.assertEqual(self.post("/api/password/rotate", data={"csrf_token": csrf}).status_code, 400)
        self.assertEqual(self.control.commands(), [])
        self.control.replies["rotate-password"] = {"ok": True, "outcome": "done"}
        done = self.post("/api/password/rotate", data={"csrf_token": csrf, "confirm": "yes"})
        self.assertEqual(done.status_code, 200)
        self.assertEqual(self.control.commands(), ["rotate-password"])
        body = done.get_data(as_text=True)
        self.assertIn("Every player has been signed out", body)
        self.assertNotIn(self.password, body)

    def test_rotation_says_when_the_game_could_not_start_again(self):
        self.control.replies["rotate-password"] = {"ok": True, "outcome": "done", "restart_error": "start-limit-hit"}
        done = self.post("/api/password/rotate", data={"csrf_token": self.page_csrf(), "confirm": "yes"})
        self.assertEqual(done.status_code, 200)
        body = done.get_data(as_text=True)
        self.assertIn("Every player has been signed out", body)
        self.assertNotIn("is restarting", body)
        self.assertIn("started too often", body)

    def test_rotate_failure_reports_the_actual_outcome(self):
        csrf = self.page_csrf()
        expected = {"unchanged": "old password still works", "players_not_disconnected": "could not be confirmed disconnected",
                    "": "outcome is unknown"}
        for outcome, text in expected.items():
            self.control.replies["rotate-password"] = {"ok": False, "outcome": outcome, "detail": "secret detail"}
            failed = self.post("/api/password/rotate", data={"csrf_token": csrf, "confirm": "yes"})
            self.assertEqual(failed.status_code, 503)
            body = failed.get_data(as_text=True)
            self.assertIn(text, body)
            self.assertNotIn("secret detail", body)
        self.control.error = ControlError("unavailable")
        self.assertEqual(self.post("/api/password/rotate", data={"csrf_token": csrf, "confirm": "yes"}).status_code, 503)

    def test_controls_require_exact_origin_csrf_and_only_fixed_actions(self):
        csrf = self.page_csrf()
        for action in ("start", "stop", "restart"):
            response = self.post(f"/api/{action}", data={"csrf_token": csrf})
            self.assertEqual(response.status_code, 202)
        self.assertEqual(self.control.commands(), ["start", "stop", "restart"])
        self.assertTrue(all(c.get("wait") for c in self.control.calls if c["cmd"] in ("start", "restart")))
        self.assertEqual(self.post("/api/start", origin=None, data={"csrf_token": csrf}).status_code, 403)
        self.assertEqual(self.post("/api/start", origin=PLAYER_ORIGIN, data={"csrf_token": csrf}).status_code, 403)
        self.assertEqual(self.post("/api/start", data={"csrf_token": "bad"}).status_code, 403)
        self.assertEqual(self.post("/api/daemon-reload", data={"csrf_token": csrf}).status_code, 404)
        self.assertEqual(self.post("/api/rotate-password", data={"csrf_token": csrf}).status_code, 404)
        self.assertEqual(self.control.commands(), ["start", "stop", "restart"])

    def test_html_form_controls_return_to_the_dashboard(self):
        response = self.post("/api/stop", data={"csrf_token": self.page_csrf()},
                             headers={"Accept": "text/html,application/xhtml+xml,*/*;q=0.8"})
        self.assertEqual((response.status_code, response.headers["Location"]), (303, "/"))

    def test_get_never_changes_state(self):
        for path in ("/api/start", "/api/stop", "/api/restart"):
            self.assertEqual(self.client.get(path).status_code, 405)
        self.assertEqual(self.control.commands(), [])
        self.assertEqual(self.client.get("/api/logs").status_code, 200)

    def test_large_logs_are_bounded(self):
        self.control.log_text = "x" * (30 * 1024)
        payload = self.client.get("/api/logs").get_json()["logs"]
        self.assertLessEqual(len(payload.encode()), 24 * 1024 + len("\n[output truncated]"))
        self.assertTrue(payload.endswith("[output truncated]"))

    def test_control_failures_are_bounded_and_explained(self):
        csrf = self.page_csrf()
        self.control.replies["start"] = {"ok": False, "error": "still_starting"}
        self.assertEqual(self.post("/api/start", data={"csrf_token": csrf}).status_code, 202)
        self.control.replies["start"] = {"ok": False, "error": "start-limit-hit", "detail": "sensitive"}
        failed = self.post("/api/start", data={"csrf_token": csrf})
        self.assertEqual(failed.status_code, 503)
        self.assertNotIn("sensitive", failed.get_data(as_text=True))
        self.control.error = ControlError("timeout")
        self.assertEqual(self.post("/api/start", data={"csrf_token": csrf}).status_code, 504)
        self.control.error = ControlError("unavailable")
        self.assertEqual(self.post("/api/start", data={"csrf_token": csrf}).status_code, 503)
        page = self.client.get("/").get_data(as_text=True)
        self.assertIn("Logs are temporarily unavailable", page)

    def test_player_limit_toggle_defaults_to_eight_and_protects_mutation(self):
        page = self.client.get("/").get_data(as_text=True)
        self.assertIn('id="eight-player-toggle"', page)
        self.assertIn('role="switch"', page)
        self.assertIn('aria-checked="true"', page)
        self.assertIn("up to 8 players", page)
        csrf = self.page_csrf()
        self.assertEqual(self.client.get("/api/max-players").status_code, 405)
        self.assertEqual(self.post("/api/max-players", origin=None, data={"csrf_token": csrf, "limit": "4"}).status_code, 403)
        self.assertEqual(self.post("/api/max-players", origin=PLAYER_ORIGIN, data={"csrf_token": csrf, "limit": "4"}).status_code, 403)
        self.assertEqual(self.post("/api/max-players", data={"csrf_token": "bad", "limit": "4"}).status_code, 403)
        self.assertEqual(self.app.test_client().post("/api/max-players", data={"csrf_token": csrf, "limit": "4"}, headers={"Origin": OWNER_ORIGIN}).status_code, 401)
        for bad in ("", "0", "2", "6", "9", "eight", "true"):
            self.assertEqual(self.post("/api/max-players", data={"csrf_token": csrf, "limit": bad}).status_code, 400, bad)
        self.assertEqual(self.control.commands(), [])

        # Valid toggle to classic 4 calls set-player-limit without restart.
        self.control.replies["set-player-limit"] = {
            "ok": True, "saved_limit": 4, "ceiling": 8,
            "max_players": 4, "running_max_players": None, "next_max_players": 4,
            "pending": False, "constrained": False,
        }
        changed = self.post("/api/max-players", data={"csrf_token": csrf, "limit": "4"})
        self.assertEqual(changed.status_code, 200)
        non_logs = [c for c in self.control.calls if c["cmd"] != "logs"]
        self.assertEqual(non_logs[-1], {"cmd": "set-player-limit", "limit": 4})
        self.assertNotIn("restart", self.control.commands())
        self.assertIn("classic 4-player", changed.get_data(as_text=True).lower())

        # JSON response mode works for valid toggle too.
        self.control.replies["set-player-limit"] = {
            "ok": True, "saved_limit": 8, "ceiling": 8,
            "max_players": 4, "running_max_players": 4, "next_max_players": 8,
            "pending": True, "constrained": False,
        }
        as_json = self.post("/api/max-players", data={"csrf_token": csrf, "limit": "8"}, headers={"Accept": "application/json"})
        self.assertEqual(as_json.status_code, 200)
        body = as_json.get_json()
        self.assertEqual((body["ok"], body["saved_limit"], body["max_players"], body["next_max_players"], body["pending"]),
                         (True, 8, 4, 8, True))

        # Supervisor failure returns 503 cleanly.
        self.control.error = ControlError("unavailable")
        self.assertEqual(self.post("/api/max-players", data={"csrf_token": csrf, "limit": "4"}).status_code, 503)

    def test_player_limit_displays_actual_vs_pending_and_env_ceiling_constraint(self):
        readiness_path = Path(self.temp.name) / "readiness.json"
        self.state = {"ActiveState": "active", "InvocationID": "inv-1", "Result": "success"}
        readiness_path.write_text(json.dumps({
            "state": "ready", "invocation_id": "inv-1", "updated": int(time.time()),
            "map_loaded": True, "fteqw_upgrade": True, "map": "ndu", "map_title": "Nacht der Untoten",
            "max_players": 8, "next_max_players": 4, "saved_player_limit": 4, "max_players_ceiling": 8,
        }))
        app = create_admin_app({**self.config(Path(self.temp.name)), "READINESS_FILE": str(readiness_path)})
        client = app.test_client()
        self.assertEqual(self.sign_in(client).status_code, 303)
        page = client.get("/").get_data(as_text=True)
        self.assertIn('aria-checked="false"', page)
        self.assertIn("Running now: up to 8 players", page)
        self.assertIn("Next match (pending): up to 4 players", page)
        self.assertNotIn("update", page.lower())
        status = client.get("/api/status").get_json()
        self.assertEqual((status["max_players"], status["next_max_players"], status["saved_player_limit"], status["max_players_ceiling"]),
                         (8, 4, 4, 8))

        # Constrained by explicit NZP_MAX_PLAYERS=4 ceiling.
        readiness_path.write_text(json.dumps({
            "state": "stopped", "invocation_id": None, "updated": int(time.time()),
            "map_loaded": False, "fteqw_upgrade": False,
            "max_players": 4, "next_max_players": 4, "saved_player_limit": 8, "max_players_ceiling": 4,
        }))
        self.state = {"ActiveState": "inactive", "InvocationID": "", "Result": "success"}
        capped_page = client.get("/").get_data(as_text=True)
        self.assertIn("NZP_MAX_PLAYERS=4", capped_page)
        self.assertIn("up to 4 players", capped_page)


if __name__ == "__main__":
    unittest.main()
