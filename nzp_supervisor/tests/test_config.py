"""Container options: every documented variable, its default and its validation."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from nzp_supervisor.config import (
    ConfigError,
    DEFAULT_MAX_PLAYERS,
    effective_max_players,
    load_config,
    read_player_limit,
    write_player_limit,
)


class DefaultsTests(unittest.TestCase):
    def test_defaults_work_for_a_local_trial(self):
        config = load_config({})
        self.assertEqual(config.public_origins, ("http://localhost:8080",))
        self.assertEqual(config.owner_origins, ("http://localhost:8081",))
        self.assertEqual((config.player_port, config.owner_port), (8080, 8081))
        self.assertEqual(config.trusted_proxies, ())
        self.assertEqual(config.server_name, "NZP Co-op")
        self.assertEqual(config.max_players, 8)
        self.assertEqual(DEFAULT_MAX_PLAYERS, 8)
        self.assertEqual(config.default_map, "ndu")
        self.assertFalse(config.autostart)
        # Plain-HTTP origins cannot carry Secure cookies (browsers drop them).
        self.assertFalse(config.player_cookie_secure)
        self.assertFalse(config.owner_cookie_secure)
        self.assertIsNone(config.owner_password)
        self.assertIsNone(config.player_password)


class OriginTests(unittest.TestCase):
    def test_origins_are_normalised_and_listed(self):
        config = load_config({
            "NZP_PUBLIC_ORIGIN": "https://NZP.Example.com:443/, http://192.168.1.20:8080",
            "NZP_OWNER_ORIGIN": "http://[::1]:8081",
        })
        self.assertEqual(config.public_origins, ("https://nzp.example.com", "http://192.168.1.20:8080"))
        self.assertEqual(config.owner_origins, ("http://[::1]:8081",))

    def test_https_only_origins_get_secure_cookies(self):
        config = load_config({"NZP_PUBLIC_ORIGIN": "https://play.example.com", "NZP_OWNER_ORIGIN": "https://owner.example.com"})
        self.assertTrue(config.player_cookie_secure)
        self.assertTrue(config.owner_cookie_secure)
        mixed = load_config({"NZP_PUBLIC_ORIGIN": "https://play.example.com http://10.0.0.5:8080"})
        self.assertFalse(mixed.player_cookie_secure)
        forced = load_config({"NZP_PUBLIC_ORIGIN": "http://10.0.0.5:8080", "NZP_COOKIE_SECURE": "true"})
        self.assertTrue(forced.player_cookie_secure)
        off = load_config({"NZP_PUBLIC_ORIGIN": "https://play.example.com", "NZP_COOKIE_SECURE": "false"})
        self.assertFalse(off.player_cookie_secure)

    def test_bad_origins_are_refused(self):
        for value in ("nzp.example.com", "ftp://x.example", "https://x.example/path", "https://user@x.example",
                      "https://x.example?q=1", "https://x.example#f", "https://", "https://x.example:0",
                      "https://x.example:99999", 'https://x"y.example', "https://x example", "javascript:alert(1)"):
            with self.assertRaises(ConfigError, msg=value):
                load_config({"NZP_PUBLIC_ORIGIN": value})

    def test_player_origin_must_fit_the_engine_address_limit(self):
        # The browser engine truncates server addresses at 63 characters:
        # wss://<host>/socket?r=<12 hex> must fit.
        load_config({"NZP_PUBLIC_ORIGIN": "https://" + "a" * 35})
        with self.assertRaises(ConfigError) as caught:
            load_config({"NZP_PUBLIC_ORIGIN": "https://" + "a" * 36})
        self.assertIn("63", str(caught.exception))
        # The owner panel has no such limit.
        load_config({"NZP_OWNER_ORIGIN": "https://" + "a" * 60})


class OtherOptionTests(unittest.TestCase):
    def test_ports_must_be_valid_and_distinct(self):
        self.assertEqual(load_config({"NZP_PLAYER_PORT": "80", "NZP_OWNER_PORT": "9000"}).player_port, 80)
        for env in ({"NZP_PLAYER_PORT": "0"}, {"NZP_OWNER_PORT": "70000"}, {"NZP_PLAYER_PORT": "abc"},
                    {"NZP_PLAYER_PORT": "9000", "NZP_OWNER_PORT": "9000"}, {"NZP_PLAYER_PORT": "27500"}):
            with self.assertRaises(ConfigError, msg=env):
                load_config(env)

    def test_trusted_proxies_are_networks(self):
        config = load_config({"NZP_TRUSTED_PROXIES": "172.16.0.0/12, 10.0.0.1 fd00::/8"})
        self.assertEqual(config.trusted_proxies, ("172.16.0.0/12", "10.0.0.1/32", "fd00::/8"))
        with self.assertRaises(ConfigError):
            load_config({"NZP_TRUSTED_PROXIES": "not-an-ip"})

    def test_server_name_and_players_and_map(self):
        config = load_config({"NZP_SERVER_NAME": "Friday Night  Zombies", "NZP_MAX_PLAYERS": "2", "NZP_DEFAULT_MAP": "nzp_xmas"})
        self.assertEqual((config.server_name, config.max_players, config.default_map), ("Friday Night Zombies", 2, "nzp_xmas"))
        self.assertEqual(load_config({"NZP_MAX_PLAYERS": "8"}).max_players, 8)
        self.assertEqual(load_config({"NZP_MAX_PLAYERS": "5"}).max_players, 5)
        self.assertEqual(load_config({"NZP_DEFAULT_MAP": "TR2_Manor"}).default_map, "TR2_Manor")
        for env in ({"NZP_SERVER_NAME": 'evil"; quit'}, {"NZP_SERVER_NAME": "a\\b"}, {"NZP_SERVER_NAME": "x" * 41},
                    {"NZP_SERVER_NAME": "line\nbreak"}, {"NZP_SERVER_NAME": "  "},
                    {"NZP_MAX_PLAYERS": "0"}, {"NZP_MAX_PLAYERS": "9"}, {"NZP_DEFAULT_MAP": "../etc"}):
            with self.assertRaises(ConfigError, msg=env):
                load_config(env)

    def test_autostart_accepts_only_clear_booleans(self):
        self.assertTrue(load_config({"NZP_AUTOSTART": "true"}).autostart)
        self.assertTrue(load_config({"NZP_AUTOSTART": "1"}).autostart)
        self.assertFalse(load_config({"NZP_AUTOSTART": "no"}).autostart)
        with self.assertRaises(ConfigError):
            load_config({"NZP_AUTOSTART": "maybe"})

    def test_every_problem_is_reported_at_once(self):
        with self.assertRaises(ConfigError) as caught:
            load_config({"NZP_PLAYER_PORT": "x", "NZP_MAX_PLAYERS": "9"})
        self.assertIn("NZP_PLAYER_PORT", str(caught.exception))
        self.assertIn("NZP_MAX_PLAYERS", str(caught.exception))


class PasswordInputTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.dir = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def test_file_variables_win_and_strip_one_trailing_newline(self):
        owner = self.dir / "owner"
        owner.write_text("correct horse battery\n")
        config = load_config({"NZP_OWNER_PASSWORD_FILE": str(owner), "NZP_PLAYER_PASSWORD": "friends-only-1"})
        self.assertEqual(config.owner_password, "correct horse battery")
        self.assertEqual(config.player_password, "friends-only-1")

    def test_both_forms_at_once_are_refused(self):
        owner = self.dir / "owner"
        owner.write_text("correct horse battery")
        with self.assertRaises(ConfigError):
            load_config({"NZP_OWNER_PASSWORD_FILE": str(owner), "NZP_OWNER_PASSWORD": "correct horse battery"})

    def test_missing_file_or_short_passwords_are_refused_without_echoing_them(self):
        with self.assertRaises(ConfigError):
            load_config({"NZP_OWNER_PASSWORD_FILE": str(self.dir / "missing")})
        with self.assertRaises(ConfigError) as caught:
            load_config({"NZP_OWNER_PASSWORD": "short-pw"})
        self.assertNotIn("short-pw", str(caught.exception))
        with self.assertRaises(ConfigError) as caught:
            load_config({"NZP_PLAYER_PASSWORD": "abc"})
        self.assertNotIn("abc", str(caught.exception).replace("NZP_", ""))

    def test_passwords_with_spaces_at_either_end_are_refused_without_echoing_them(self):
        """Spaces at the ends are almost always a copy-paste slip, and stored copies must round-trip exactly."""
        spaced = " synthetic password 1 "
        for name in ("NZP_OWNER_PASSWORD", "NZP_PLAYER_PASSWORD"):
            for value in (spaced, spaced.strip() + " ", " " + spaced.strip()):
                with self.subTest(name=name, value=repr(value)), self.assertRaises(ConfigError) as caught:
                    load_config({name: value + ("-long-enough" if name == "NZP_OWNER_PASSWORD" and len(value) < 14 else "")})
                self.assertIn("spaces", str(caught.exception))
                self.assertNotIn("synthetic", str(caught.exception).replace(name, ""))
            path = self.dir / name
            path.write_text(spaced + "-long-enough\n")
            with self.subTest(name=name, form="file"), self.assertRaises(ConfigError):
                load_config({name + "_FILE": str(path)})

    def test_spaces_inside_a_password_are_kept(self):
        config = load_config({"NZP_PLAYER_PASSWORD": "friends only 1", "NZP_OWNER_PASSWORD": "correct horse battery"})
        self.assertEqual(config.player_password, "friends only 1")
        self.assertEqual(config.owner_password, "correct horse battery")


class PlayerLimitTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "limit"

    def tearDown(self):
        self.temp.cleanup()

    def test_missing_or_corrupt_limit_defaults_to_eight(self):
        self.assertEqual(read_player_limit(self.path), 8)
        for raw in ("", "invalid", "6\n", "0\n", "9\n"):
            self.path.write_text(raw, encoding="ascii")
            self.assertEqual(read_player_limit(self.path), 8, raw)

    def test_write_and_read_round_trip_and_reject_invalid(self):
        write_player_limit(self.path, 4)
        self.assertEqual(self.path.read_text(encoding="ascii"), "4\n")
        self.assertEqual(read_player_limit(self.path), 4)
        write_player_limit(self.path, 8)
        self.assertEqual(self.path.read_text(encoding="ascii"), "8\n")
        self.assertEqual(read_player_limit(self.path), 8)
        for bad in (0, 2, 5, 6, 9, True, False, "4"):
            with self.assertRaises(ValueError, msg=repr(bad)):
                write_player_limit(self.path, bad)

    def test_effective_max_players_respects_ceiling(self):
        self.assertEqual(effective_max_players(8, 8), 8)
        self.assertEqual(effective_max_players(4, 8), 4)
        self.assertEqual(effective_max_players(8, 6), 6)
        self.assertEqual(effective_max_players(4, 6), 4)
        self.assertEqual(effective_max_players(8, 4), 4)
        self.assertEqual(effective_max_players(4, 4), 4)
        self.assertEqual(effective_max_players(8, 2), 2)
        self.assertEqual(effective_max_players(4, 2), 2)
        self.assertEqual(effective_max_players(8, 1), 1)


if __name__ == "__main__":
    unittest.main()
