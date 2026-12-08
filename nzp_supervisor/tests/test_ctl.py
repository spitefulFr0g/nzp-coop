"""nzp-ctl, including the Docker health check (which must never query the game)."""
from __future__ import annotations

import io
import tempfile
import unittest
from pathlib import Path

from nzp_supervisor import ctl
from web.control import ControlError


class HealthTests(unittest.TestCase):
    def setUp(self):
        self.requests: list[dict] = []
        self.urls: list[str] = []

    def control(self, payload, path=None, timeout=None):
        self.requests.append(payload)
        return {"ok": True}

    def http(self, url, timeout):
        self.urls.append(url)
        return 200

    def test_health_asks_the_supervisor_and_nginx_only(self):
        code = ctl.health({"NZP_PLAYER_PORT": "9080", "NZP_OWNER_PORT": "9081"}, control=self.control, http_status=self.http)
        self.assertEqual(code, 0)
        self.assertEqual(self.requests, [{"cmd": "ping"}])
        self.assertEqual(self.urls, ["http://127.0.0.1:9080/healthz", "http://127.0.0.1:9081/healthz"])
        for url in self.urls:
            self.assertNotIn("27500", url)

    def test_health_fails_when_either_part_fails(self):
        def broken_control(payload, path=None, timeout=None):
            raise ControlError("unavailable")
        self.assertEqual(ctl.health({}, control=broken_control, http_status=self.http), 1)
        self.assertEqual(self.urls, [])  # no HTTP check once the supervisor failed
        self.assertEqual(ctl.health({}, control=self.control, http_status=lambda url, timeout: 502), 1)
        owner_down = lambda url, timeout: 502 if url.endswith(":8081/healthz") else 200
        self.assertEqual(ctl.health({}, control=self.control, http_status=owner_down), 1)

    def test_the_health_command_never_mentions_the_game_port(self):
        source = Path(ctl.__file__).read_text()
        health = source[source.index("def health"):source.index("def ", source.index("def health") + 4)]
        self.assertNotIn("27500", health)
        self.assertNotIn("probe", health)
        self.assertNotIn('"cmd": "status"', health)


class OwnerPasswordCommandTests(unittest.TestCase):
    def test_prints_the_generated_password_or_explains(self):
        with tempfile.TemporaryDirectory() as temp:
            out = io.StringIO()
            self.assertEqual(ctl.owner_password(Path(temp), out), 1)
            self.assertIn("NZP_OWNER_PASSWORD", out.getvalue())
            (Path(temp) / "secrets").mkdir()
            (Path(temp) / "secrets" / "owner-password").write_text("generated-secret\n")
            out = io.StringIO()
            self.assertEqual(ctl.owner_password(Path(temp), out), 0)
            self.assertEqual(out.getvalue(), "generated-secret\n")


if __name__ == "__main__":
    unittest.main()
