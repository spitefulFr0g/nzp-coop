"""Owner and player passwords: where they come from, where they live, rotation."""
from __future__ import annotations

import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from werkzeug.security import check_password_hash

from nzp_supervisor import credentials as cred

# Production hashes use cred.HASH_METHOD (600000 PBKDF2 iterations, about 0.2 s per hash
# or check). The tests below are about storage, rotation and atomicity, not hash cost,
# so they run with a cheap iteration count; HashCostTests checks the production setting.
PRODUCTION_HASH_METHOD = cred.HASH_METHOD
_cheap_hashes = mock.patch.object(cred, "HASH_METHOD", "pbkdf2:sha256:1000")


def setUpModule():
    _cheap_hashes.start()


def tearDownModule():
    _cheap_hashes.stop()


class HashCostTests(unittest.TestCase):
    def test_production_hashes_use_the_full_iteration_count(self):
        self.assertEqual(PRODUCTION_HASH_METHOD, "pbkdf2:sha256:600000")
        with mock.patch.object(cred, "HASH_METHOD", PRODUCTION_HASH_METHOD):
            stored = cred._hash("correct horse battery")
        self.assertTrue(stored.startswith("pbkdf2:sha256:600000$"))
        self.assertTrue(cred._verifies(stored, "correct horse battery"))
        self.assertFalse(cred._verifies(stored, "correct horse battery "))


class Recorder:
    """Stands in for os.chown so tests run unprivileged; records final ownership."""

    def __init__(self):
        self.owners: dict[str, tuple[int, int]] = {}

    def __call__(self, path, uid, gid):
        self.owners[str(path)] = (uid, gid)


IDS = cred.Ids(auth_gid=2001, admin_gid=2002)


def mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


class OwnerPasswordTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.data = Path(self.temp.name)
        self.chown = Recorder()
        self.paths = cred.Paths(self.data)

    def tearDown(self):
        self.temp.cleanup()

    def ensure(self, supplied):
        return cred.ensure_owner(self.paths, supplied, IDS, chown=self.chown)

    def test_supplied_password_is_stored_only_as_a_hash_the_panel_can_read(self):
        result = self.ensure("correct horse battery")
        self.assertFalse(result.generated)
        record = json.loads(self.paths.owner_hash.read_text())
        self.assertTrue(check_password_hash(record["hash"], "correct horse battery"))
        self.assertNotIn("correct horse battery", self.paths.owner_hash.read_text())
        self.assertEqual(mode(self.paths.owner_hash), 0o640)
        self.assertEqual(self.chown.owners[str(self.paths.owner_hash)], (0, IDS.admin_gid))
        self.assertEqual(mode(self.paths.owner_session_key), 0o640)
        self.assertGreaterEqual(len(self.paths.owner_session_key.read_text().strip()), 40)
        self.assertFalse(self.paths.owner_generated.exists())

    def test_same_password_keeps_owner_sessions_and_a_new_one_signs_them_out(self):
        self.assertFalse(self.ensure("correct horse battery").changed)  # first start: nothing to sign out
        key = self.paths.owner_session_key.read_bytes()
        self.assertFalse(self.ensure("correct horse battery").changed)
        self.assertEqual(self.paths.owner_session_key.read_bytes(), key)
        self.assertTrue(self.ensure("another long passphrase").changed)
        self.assertNotEqual(self.paths.owner_session_key.read_bytes(), key)
        record = json.loads(self.paths.owner_hash.read_text())
        self.assertTrue(check_password_hash(record["hash"], "another long passphrase"))

    def test_without_a_password_one_is_generated_once_and_kept_root_only(self):
        first = self.ensure(None)
        self.assertTrue(first.generated)
        self.assertFalse(first.changed)
        secret = self.paths.owner_generated.read_text().strip()
        self.assertGreaterEqual(len(secret), 20)
        self.assertEqual(mode(self.paths.owner_generated), 0o600)
        self.assertEqual(self.chown.owners[str(self.paths.owner_generated)], (0, 0))
        record = json.loads(self.paths.owner_hash.read_text())
        self.assertTrue(check_password_hash(record["hash"], secret))
        key = self.paths.owner_session_key.read_bytes()
        again = self.ensure(None)
        self.assertTrue(again.generated)
        self.assertEqual(self.paths.owner_generated.read_text().strip(), secret)
        self.assertEqual(self.paths.owner_session_key.read_bytes(), key)

    def test_an_interrupted_owner_change_has_signed_owners_out_and_is_applied_again(self):
        self.ensure("correct horse battery")
        key = self.paths.owner_session_key.read_bytes()
        real = os.replace

        def fail_on_hash(source, target):
            if str(target) == str(self.paths.owner_hash):
                raise OSError("simulated failure")
            return real(source, target)

        with mock.patch.object(os, "replace", fail_on_hash), self.assertRaises(OSError):
            self.ensure("another long passphrase")
        self.assertNotEqual(self.paths.owner_session_key.read_bytes(), key)
        self.assertTrue(self.ensure("another long passphrase").changed)
        record = json.loads(self.paths.owner_hash.read_text())
        self.assertTrue(check_password_hash(record["hash"], "another long passphrase"))

    def test_supplying_a_password_later_replaces_the_generated_one(self):
        self.ensure(None)
        self.ensure("correct horse battery")
        self.assertFalse(self.paths.owner_generated.exists())


class PlayerPasswordTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.data = Path(self.temp.name)
        self.chown = Recorder()
        self.paths = cred.Paths(self.data)

    def tearDown(self):
        self.temp.cleanup()

    def ensure(self, supplied):
        return cred.ensure_player(self.paths, supplied, IDS, chown=self.chown)

    def stored(self):
        return json.loads(self.paths.player_credentials.read_text())

    def test_first_start_without_a_password_generates_one(self):
        result = self.ensure(None)
        self.assertEqual(result.source, "generated")
        password = self.paths.player_password.read_text().strip()
        self.assertTrue(check_password_hash(self.stored()["hash"], password))
        # The login app reads the hash and session key; only the panel reads plaintext.
        self.assertEqual(mode(self.paths.player_credentials), 0o640)
        self.assertEqual(self.chown.owners[str(self.paths.player_credentials)], (0, IDS.auth_gid))
        self.assertEqual(mode(self.paths.player_password), 0o640)
        self.assertEqual(self.chown.owners[str(self.paths.player_password)], (0, IDS.admin_gid))
        self.assertNotIn(password, self.paths.player_credentials.read_text())

    def test_restart_keeps_the_stored_password_and_sessions(self):
        self.ensure("friends-only-1")
        before = self.stored()
        result = self.ensure("friends-only-1")
        self.assertEqual(result.source, "stored")
        self.assertEqual(self.stored(), before)

    def test_rotation_survives_a_restart_while_the_variable_is_unchanged(self):
        self.ensure("friends-only-1")
        rotated = cred.rotate_player(self.paths, IDS, chown=self.chown)
        self.ensure("friends-only-1")
        self.assertEqual(self.paths.player_password.read_text().strip(), rotated)
        self.assertTrue(check_password_hash(self.stored()["hash"], rotated))

    def test_changing_the_variable_applies_it_once_and_signs_players_out(self):
        self.ensure("friends-only-1")
        key = self.stored()["session_key"]
        result = self.ensure("friends-only-2")
        self.assertEqual(result.source, "variable")
        self.assertTrue(check_password_hash(self.stored()["hash"], "friends-only-2"))
        self.assertNotEqual(self.stored()["session_key"], key)
        self.assertEqual(self.paths.player_password.read_text().strip(), "friends-only-2")

    def test_rotation_replaces_hash_and_session_key_atomically(self):
        self.ensure("friends-only-1")
        before = self.stored()
        password = cred.rotate_player(self.paths, IDS, chown=self.chown)
        after = self.stored()
        self.assertNotEqual(password, "friends-only-1")
        self.assertGreaterEqual(len(password), 24)
        self.assertTrue(check_password_hash(after["hash"], password))
        self.assertFalse(check_password_hash(after["hash"], "friends-only-1"))
        self.assertNotEqual(after["session_key"], before["session_key"])
        self.assertEqual(self.paths.player_password.read_text().strip(), password)
        self.assertEqual(mode(self.paths.player_credentials), 0o640)
        self.assertEqual(self.leftovers(), [])

    def test_failed_rotation_changes_nothing(self):
        self.ensure("friends-only-1")
        before = (self.paths.player_credentials.read_bytes(), self.paths.player_password.read_bytes())

        def broken_chown(path, uid, gid):
            if "password" in os.path.basename(path):
                raise OSError("simulated failure")
            self.chown(path, uid, gid)

        with self.assertRaises(OSError):
            cred.rotate_player(self.paths, IDS, chown=broken_chown)
        self.assertEqual((self.paths.player_credentials.read_bytes(), self.paths.player_password.read_bytes()), before)
        self.assertEqual(self.leftovers(), [])

    # ----- all-or-nothing rotation and repair ---------------------------------------------
    def leftovers(self):
        """Anything in player/ besides the active set (and its pointer)."""
        active = {"current", os.readlink(self.paths.player_dir / "current")} if (self.paths.player_dir / "current").is_symlink() else set()
        return sorted(p.name for p in self.paths.player_dir.iterdir() if p.name not in active)

    def active_set(self):
        record = self.stored()
        return record["hash"], record["session_key"], self.paths.player_password.read_text().removesuffix("\n")

    def assert_consistent(self):
        hash_, key, password = self.active_set()
        self.assertTrue(check_password_hash(hash_, password), "the owner's copy must match the active hash")
        self.assertGreaterEqual(len(key), 16)

    def test_rotation_is_all_or_nothing_whichever_step_fails(self):
        """Fail each file-system step in turn: afterwards the old set or the new set is active, never a mix."""
        self.ensure("friends-only-1")
        before = self.active_set()
        steps = ("replace", "rename", "symlink", "fsync", "mkdir", "unlink", "rmdir")
        for failing in range(1, 60):
            calls = {"n": 0}
            originals = {name: getattr(os, name) for name in steps}

            def wrap(name):
                def call(*args, **kwargs):
                    calls["n"] += 1
                    if calls["n"] == failing:
                        raise OSError(f"simulated failure at {name}")
                    return originals[name](*args, **kwargs)
                return call

            with mock.patch.multiple(os, **{name: wrap(name) for name in steps}):
                try:
                    password = cred.rotate_player(self.paths, IDS, chown=self.chown)
                except OSError:
                    password = None
            with self.subTest(failing_step=failing):
                self.assert_consistent()
                if password is None:
                    self.assertEqual(self.active_set(), before, "a failed rotation must leave the old set active")
                else:
                    self.assertEqual(self.active_set()[2], password)
                    self.assertNotEqual(self.active_set()[1], before[1])
            if password is not None:
                self.assertGreaterEqual(failing, 6, "the rotation should have several steps before its commit")
                break  # every step up to the commit has been failed once
        else:
            self.fail("rotation never completed")

    def test_a_restart_repairs_a_copy_that_does_not_match_the_active_hash(self):
        self.ensure(None)
        self.paths.player_password.write_text("not-the-active-password\n")
        result = self.ensure(None)
        self.assertEqual(result.source, "repaired")
        self.assert_consistent()

    def test_a_torn_set_from_the_earlier_two_file_layout_is_repaired(self):
        legacy_credentials, legacy_password = self.paths.player_dir / "credentials.json", self.paths.player_dir / "password"
        self.paths.player_dir.mkdir(parents=True)
        legacy_credentials.write_text(json.dumps({"hash": cred._hash("new-password-1"), "session_key": "k" * 48}))
        legacy_password.write_text("old-password-1\n")
        result = self.ensure(None)
        self.assertEqual(result.source, "repaired")
        self.assert_consistent()
        self.assertFalse(legacy_credentials.exists() or legacy_password.exists())

    def test_a_consistent_set_from_the_earlier_layout_is_kept_with_its_sessions(self):
        legacy_credentials, legacy_password = self.paths.player_dir / "credentials.json", self.paths.player_dir / "password"
        self.paths.player_dir.mkdir(parents=True)
        legacy_credentials.write_text(json.dumps({"hash": cred._hash("kept-password-1"), "session_key": "k" * 48}))
        legacy_password.write_text("kept-password-1\n")
        result = self.ensure(None)
        self.assertEqual(result.source, "stored")
        self.assertEqual(self.active_set()[1:], ("k" * 48, "kept-password-1"))
        self.assertFalse(legacy_credentials.exists() or legacy_password.exists())
        self.assertEqual(self.leftovers(), [])

    def test_start_removes_sets_left_behind_by_an_interrupted_rotation(self):
        self.ensure(None)
        before = self.active_set()
        (self.paths.player_dir / "set-interrupted").mkdir()
        (self.paths.player_dir / "set-interrupted" / "password").write_text("half-written\n")
        (self.paths.player_dir / ".current.tmp").symlink_to("set-interrupted")
        self.assertEqual(self.ensure(None).source, "stored")
        self.assertEqual(self.active_set(), before)
        self.assertEqual(self.leftovers(), [])

    def test_the_stored_copy_round_trips_exactly(self):
        """Only the final newline is the file's own; anything else is the password."""
        self.ensure(None)
        password = cred.rotate_player(self.paths, IDS, chown=self.chown)
        self.assertEqual(self.paths.player_password.read_text(), password + "\n")
        self.assertEqual(self.ensure(None).source, "stored")

    def test_a_legacy_pair_whose_password_has_edge_spaces_migrates_with_its_sessions(self):
        """Earlier images accepted such passwords; their stored pair is consistent, not damaged."""
        value = " synthetic-player-password "
        self.paths.player_dir.mkdir(parents=True)
        self.paths.legacy_player_credentials.write_text(json.dumps({"hash": cred._hash(value), "session_key": "k" * 48}))
        self.paths.legacy_player_password.write_text(value + "\n")
        self.assertEqual(self.ensure(None).source, "stored")
        self.assertEqual(self.active_set()[1], "k" * 48)
        self.assertEqual(self.paths.player_password.read_text(), value + "\n")
        self.assertEqual(self.ensure(None).source, "stored")

    def test_the_apps_read_both_files_through_one_pointer(self):
        self.ensure(None)
        pointer = self.paths.player_dir / "current"
        self.assertTrue(pointer.is_symlink())
        self.assertEqual(self.paths.player_credentials.parent, pointer)
        self.assertEqual(self.paths.player_password.parent, pointer)


if __name__ == "__main__":
    unittest.main()
