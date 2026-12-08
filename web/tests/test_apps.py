from __future__ import annotations

import functools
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


class LauncherPageTests(unittest.TestCase):
    """The launcher is only ever served to signed-in players."""

    def test_the_header_offers_sign_out_not_sign_in(self):
        page = (Path(__file__).resolve().parents[2] / "launcher" / "index.html").read_text(encoding="utf-8")
        link = re.search(r'<a class="account-link" href="([^"]+)">([^<]+)', page)
        self.assertIsNotNone(link)
        self.assertEqual(link.group(1), "/auth/login")  # that page shows the Sign out button to a signed-in player
        self.assertEqual(link.group(2).strip(), "Sign out")


LAUNCHER = Path(__file__).resolve().parents[2] / "launcher"
# The five prototype themes, in selector order; the first is the default.
THEMES = [
    ("dust", "Dust Grid"),
    ("optic", "Night Optic"),
    ("dossier", "Dossier"),
    ("signal", "Signal Room"),
    ("briefing", "Cold Briefing"),
]
THEME_TOKENS = (
    "--scheme", "--bg", "--bg-glow", "--panel", "--panel-glass", "--field", "--ink", "--strong", "--muted",
    "--dim", "--line", "--hair", "--soft", "--accent", "--accent-hover", "--caption-accent", "--accent-ink", "--good", "--good-ink",
    "--bad", "--warn", "--focus", "--font-display", "--font-body", "--font-mono", "--radius",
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
# Properties that move or size a box. Theme rules may only paint (colour, font family,
# filters, shadows, backgrounds); only their absolutely placed overlays may set these.
DIMENSIONAL = re.compile(
    r"^(width|height|(min|max)-(width|height)|margin(-\w+)?|padding(-\w+)?|top|right|bottom|left|inset|position|"
    r"display|flex(-\w+)?|grid(-[\w-]+)?|gap|row-gap|column-gap|order|float|clip-path|aspect-ratio|font-size|"
    r"line-height|letter-spacing|word-spacing|text-indent|white-space|border|border-(top|right|bottom|left)|"
    r"border(-(top|right|bottom|left))?-width|outline-offset|box-sizing|overflow(-[xy])?|zoom|transform|font)$"
)
GAME_AND_ART = re.compile(r"\.game-view|\.canvas-wrap|#game-canvas|\.hero-art|\.map-art|#night-art|#map-art|#map-image")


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
    """Five paint-only launcher themes, chosen with a native select; nothing else changes."""

    def setUp(self):
        self.html = _launcher("index.html")
        self.css = _launcher("style.css")
        self.js = _launcher("launcher.js")

    def test_the_selector_offers_exactly_the_five_themes_and_the_default_is_first(self):
        root = re.search(r"<html\b[^>]*>", self.html).group(0)
        self.assertIn('data-theme="dust"', root)
        select = re.search(r'<select id="theme-select"[^>]*>(.*?)</select>', self.html, re.S)
        self.assertIsNotNone(select, "a native <select id=theme-select>")
        options = re.findall(r'<option value="([a-z]+)"[^>]*>([^<]+)</option>', select.group(1))
        self.assertEqual(options, THEMES)
        self.assertRegex(self.html, r'<label[^>]*for="theme-select"[^>]*>[^<]*Theme')

    def test_the_selector_sits_in_the_header_outside_the_actions_and_any_submit_button(self):
        header = re.search(r'<header class="topbar">(.*?)</header>', self.html, re.S).group(1)
        self.assertIn('id="theme-select"', header)
        self.assertNotRegex(header, r"<button")
        self.assertEqual(self.html.count('type="submit"'), 1)

    def test_every_theme_defines_every_token(self):
        tokens = _theme_tokens(self.css)
        self.assertEqual(sorted(tokens), sorted(t for t, _ in THEMES))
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

    def test_launcher_js_knows_the_same_themes_and_stores_only_an_allowed_one(self):
        known = re.search(r"const THEMES = \[([^\]]*)\]", self.js)
        self.assertIsNotNone(known)
        self.assertEqual(re.findall(r"'([a-z]+)'", known.group(1)), [t for t, _ in THEMES])
        self.assertIn("const THEME_KEY = 'nzp-theme'", self.js)
        theme_code = re.search(r"// ----- theme -+\n(.*?)// ----- ", self.js, re.S)
        self.assertIsNotNone(theme_code, "the theme code is one marked section")
        code = theme_code.group(1)
        self.assertIn("THEMES.includes(", code)
        # Paint only: the switch never renders, talks to the lobby, or touches the session.
        for forbidden in ("render(", "send(", "sessionStorage", "NAME_KEY", "SESSION_KEY", "CARD_KEY", "me.", "view"):
            self.assertNotIn(forbidden, code)

    def test_every_id_the_scripts_and_harness_read_is_still_there_once(self):
        for ident in PARITY_IDS + ("theme-select",):
            with self.subTest(id=ident):
                self.assertEqual(len(re.findall(rf'\bid="{ident}"', self.html)), 1)
        self.assertIn("toggle.id = 'match-card-toggle'", self.js)
        for cls in ('class="topbar"', 'class="eyebrow"', 'class="hero-art"', 'class="map-art"', 'class="lobby-actions"'):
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

    def test_theme_rules_only_paint(self):
        for selector, decls in _css_rules(self.css):
            if "data-theme" not in selector or selector.startswith(":root[data-theme"):
                continue
            overlay = all(re.search(r"::(before|after)\s*$", s.strip()) for s in selector.split(","))
            for prop in decls:
                with self.subTest(selector=selector, prop=prop):
                    if overlay:
                        # Decorative overlays are taken out of the flow and never catch the pointer.
                        self.assertIn(decls.get("position"), ("absolute", "fixed"))
                        self.assertEqual(decls.get("pointer-events"), "none")
                    else:
                        self.assertIsNone(DIMENSIONAL.match(prop), f"{selector} sets {prop}")

    def test_no_theme_changes_the_game_view_or_art_box(self):
        for selector, decls in _css_rules(self.css):
            if "data-theme" in selector and GAME_AND_ART.search(selector) and "::" not in selector:
                with self.subTest(selector=selector):
                    self.assertEqual([p for p in decls if DIMENSIONAL.match(p)], [])

    def test_only_the_existing_breakpoints(self):
        media = sorted(set(re.findall(r"@media\s*([^{]+?)\s*\{", self.css)))
        self.assertEqual(media, ["(max-width: 420px)", "(max-width: 760px)", "(min-width: 1250px)", "(prefers-reduced-motion: reduce)"])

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
                 ("--ink", "--field"), ("--muted", "--field")]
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

    def test_the_odd_taglines_are_gone_without_replacement(self):
        for gone in ("ONE ROOM", "SURVIVE TOGETHER", "NIGHTFALL", "art-caption", "PRIVATE CO-OP LOBBY"):
            with self.subTest(text=gone):
                self.assertNotIn(gone, self.html)
                self.assertNotIn(gone, self.css)
        eyebrow = re.search(r'<p class="eyebrow"[^>]*>(.*?)</p>', self.html, re.S)
        self.assertIsNotNone(eyebrow, "geometry.mjs measures .eyebrow, so the empty element stays")
        self.assertEqual(re.sub(r"<[^>]+>", "", eyebrow.group(1)).strip(), "")
        # Everything else on the page keeps its words.
        for kept in ("The night<br><em>isn’t over.</em>", "Load in with your crew. Hold the line, share the round, and see how long you last.",
                     "CO-OP SERVER", "NAZI ZOMBIES: PORTABLE", "COMMUNITY CO-OP", "NEXT MATCH", "Preparing the game…",
                     "Click the game to fill the window and capture your mouse. Press Escape to release it."):
            with self.subTest(text=kept):
                self.assertIn(kept, self.html)


ATMOSPHERE_TOKENS = ("--fog", "--frame", "--active", "--spine", "--spine-at")


def _hsl(hex_colour: str) -> tuple:
    r, g, b = (int(hex_colour.lstrip("#")[i:i + 2], 16) / 255 for i in (0, 2, 4))
    hi, lo = max(r, g, b), min(r, g, b)
    light = (hi + lo) / 2
    if hi == lo:
        return 0.0, 0.0, light
    d = hi - lo
    sat = d / (2 - hi - lo) if light > 0.5 else d / (hi + lo)
    hue = (60 * ((g - b) / d) % 360) if hi == r else 60 * ((b - r) / d + 2) if hi == g else 60 * ((r - g) / d + 4)
    return hue, sat, light


class LauncherAtmosphereTests(unittest.TestCase):
    """The second reference's cues as paint only: fog over the existing map art, a quiet
    frame around the map preview, a restrained vertical spine, one warm active slot,
    aligned roster slots and a quiet footer, each theme in its own material."""

    def setUp(self):
        self.css = _launcher("style.css")
        self.html = _launcher("index.html")
        self.tokens = _theme_tokens(self.css)
        self.rules = _css_rules(self.css)

    def _rule(self, selector: str) -> dict:
        found = [d for s, d in self.rules if s == selector]
        self.assertTrue(found, f"no rule for {selector}")
        merged = {}
        for decls in found:
            merged.update(decls)
        return merged

    def test_every_theme_sets_the_atmosphere_tokens_in_its_own_way(self):
        for theme, values in self.tokens.items():
            with self.subTest(theme=theme):
                self.assertEqual(sorted(set(ATMOSPHERE_TOKENS) - set(values)), [])
                self.assertIn(values["--spine-at"], ("left", "right"))
        for token in ("--fog", "--frame", "--spine"):
            with self.subTest(token=token):
                self.assertEqual(len({v[token] for v in self.tokens.values()}), len(THEMES), f"{token} is the same in two themes")

    def test_the_fog_is_desaturated_and_the_map_art_is_subdued(self):
        for theme, values in self.tokens.items():
            with self.subTest(theme=theme):
                self.assertRegex(values["--fog"], r"^#[0-9a-f]{6}$")
                _, sat, light = _hsl(values["--fog"])
                self.assertLessEqual(sat, 0.3, "fog is a grey, not a colour")
                self.assertGreater(light, 0.5)
                art = values["--art-filter"]
                self.assertRegex(art, r"^(grayscale\((0?\.[5-9]\d*|1)\)|saturate\(0?\.[0-6]\d*\))", "the art loses colour first")
                for amount in re.findall(r"contrast\(([\d.]+)\)", art):
                    self.assertLessEqual(float(amount), 1.05, "fog lowers contrast, it never adds it")
        for selector in (".map-art::after", ".hero-art::after"):
            with self.subTest(selector=selector):
                self.assertIn("var(--fog)", self._rule(selector).get("background", ""))
        inline = re.findall(r'url\("data:[^"]*"\)', self.css)
        self.assertEqual(len(inline), 1, "only the existing grain texture is a picture")
        self.assertNotIn("url(", re.sub(r'url\("data:[^"]*"\)', "", self.css), "no new pictures: the fog is gradients over the existing art")

    def test_the_map_preview_has_a_quiet_frame_that_never_catches_the_pointer(self):
        frame = self._rule(".map-art::before")
        self.assertEqual(frame.get("position"), "absolute")
        self.assertEqual(frame.get("pointer-events"), "none")
        self.assertIn("var(--frame)", frame.get("border", ""))
        self.assertIn("mask-image", frame)
        for theme, values in self.tokens.items():
            with self.subTest(theme=theme):
                self.assertRegex(values["--frame"], r"^#[0-9a-f]{8}$", "the frame is translucent")
                self.assertLessEqual(int(values["--frame"][7:9], 16), 0x80)

    def test_the_card_has_a_restrained_vertical_spine(self):
        card = self._rule(".launch-card")
        self.assertRegex(card.get("background", ""), r"linear-gradient\(180deg, var\(--spine\)[^)]*\) var\(--spine-at\) top / 2px 100% no-repeat")
        sides = {v["--spine-at"] for v in self.tokens.values()}
        self.assertEqual(sides, {"left", "right"}, "the spine sits where each theme's own card edge leaves room")
        for theme, values in self.tokens.items():
            with self.subTest(theme=theme):
                self.assertRegex(values["--spine"], r"^#[0-9a-f]{8}$")
                self.assertLessEqual(int(values["--spine"][7:9], 16), 0x70, "restrained")

    def test_one_warm_highlight_marks_the_active_slot_only(self):
        for theme, values in self.tokens.items():
            with self.subTest(theme=theme):
                hue, sat, _ = _hsl(values["--active"])
                self.assertTrue(15 <= hue <= 50 and sat >= 0.5, f"--active {values['--active']} is not warm")
                self.assertGreaterEqual(contrast(values["--active"], values["--panel"]), 3.0)
        users = [s for s, d in self.rules if any("var(--active)" in v for v in d.values())]
        self.assertTrue(users, "the active slot uses --active")
        for selector in users:
            with self.subTest(selector=selector):
                self.assertIn(".who.me", selector)

    def test_roster_rows_read_as_aligned_slots_with_tabular_status(self):
        row = self._rule(".roster-list li")
        self.assertIn("box-shadow", row, "every slot has its marker in the same column")
        self.assertIn("background", row)
        self.assertEqual(self._rule(".roster-list .st").get("font-variant-numeric"), "tabular-nums")
        me = self._rule(".roster-list li:has(.who.me)")
        self.assertIn("var(--active)", me.get("box-shadow", ""))

    def test_the_footer_is_quiet(self):
        footer = self._rule(".footer")
        self.assertIn("background", footer)
        self.assertEqual(self._rule(".footer-divider").get("color"), "var(--dim)")
        self.assertEqual(self._rule(".footer a span").get("color"), "var(--dim)")
        # The words stay.
        for kept in ("NAZI ZOMBIES: PORTABLE", "COMMUNITY CO-OP", "About NZP"):
            self.assertIn(kept, self.html)

    def test_the_map_caption_is_never_inside_a_translucent_group(self):
        # Opacity on .map-art fades every child with it, the caption too (about 2.6:1 on
        # phones). The art is dimmed on its own layers instead; layout.mjs measures the result.
        caption_or_its_box = re.compile(r"(^|[\s>])(\.map-art|#map-art|\.map-caption)(\s+[\w#.-]+)?$")
        for selector, decls in self.rules:
            for part in selector.split(","):
                if caption_or_its_box.search(part.strip()) and "opacity" in decls:
                    with self.subTest(selector=selector):
                        self.assertEqual(decls["opacity"], "1", f"{selector} fades the caption")
        # The art itself stays subdued on phones: a shade of the page colour over the picture.
        shades = [d.get("box-shadow", "") for s, d in self.rules if s == ".map-art::after"]
        self.assertTrue(any(re.search(r"inset .*var\(--bg\) 40%", v) for v in shades), shades)

    def test_the_map_caption_has_its_own_opaque_backing(self):
        # Real map art can be bright right behind the caption. An opaque plate of the page colour
        # keeps the text at its page contrast whatever the picture (layout.mjs measures it over
        # white and yellow fixtures). Paint only: a background and a shadow, no box changes.
        caption = self._rule(".map-caption")
        self.assertEqual(caption.get("background"), "var(--bg)")
        self.assertIn("var(--bg)", caption.get("box-shadow", ""))
        self.assertEqual([p for p in caption if p.startswith(("padding", "margin", "border", "width", "height"))
                          and p not in ("margin-left",)], [])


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


if __name__ == "__main__":
    unittest.main()
