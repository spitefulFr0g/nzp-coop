"""Behaviour tests for verification/preview.py (no real containers)."""
from __future__ import annotations

import contextlib
import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from verification import candidate, preview

ROOT = Path(__file__).resolve().parents[2]
VALID_ID = "20261224-120000-a1b2c3"


def _done(argv: list[str], code: int = 0, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(argv, code, stdout=stdout, stderr=stderr)


class PreviewConfigTests(unittest.TestCase):
    def test_loopback_ports_preview_prefix_and_label(self):
        run = preview.make_run(VALID_ID, "nzp-coop:candidate-0123456789ab", 42001, 42002)
        argv = candidate.container_command(run)
        self.assertEqual(run.name, f"nzp-preview-run-{VALID_ID}")
        self.assertEqual(argv[argv.index("--name") + 1], f"nzp-preview-run-{VALID_ID}")
        self.assertIn(f"nzp.preview.id={VALID_ID}", argv)
        self.assertFalse([a for a in argv if "nzp.verification.run" in a])
        published = [argv[i + 1] for i, a in enumerate(argv) if a == "--publish"]
        self.assertEqual(published, ["127.0.0.1:42001:8080", "127.0.0.1:42002:8081"])
        self.assertTrue(all(p.startswith("127.0.0.1:") for p in published))
        self.assertIn(f"nzp-preview-run-{VALID_ID}:/data", argv)

    def test_id_validation_rejects_unsafe_and_unrelated_names(self):
        self.assertEqual(preview.validate_id(VALID_ID), VALID_ID)
        self.assertEqual(preview.validate_id(candidate.new_run_id())[:8].isdigit(), True)
        for bad in ("", "../etc", "foo/bar", "-all", "nzp-preview-nzp-1", "nzp-personal", "20261224-120000-ZZZZZZ"):
            with self.assertRaises(ValueError, msg=bad):
                preview.validate_id(bad)

    def test_max_players_passed_through_and_range_checked(self):
        default_argv = candidate.container_command(preview.make_run(VALID_ID, "img:1", 42001, 42002))
        self.assertIn("NZP_MAX_PLAYERS=8", default_argv)
        four_argv = candidate.container_command(preview.make_run(VALID_ID, "img:1", 42001, 42002, max_players=4))
        self.assertIn("NZP_MAX_PLAYERS=4", four_argv)
        for bad in (0, -1, 9, 100, True):
            with self.assertRaises(ValueError, msg=bad):
                preview.make_run(VALID_ID, "img:1", 42001, 42002, max_players=bad)
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(preview.main(["start", "--max-players", "9"]), 2)
            self.assertEqual(preview.main(["start", "--max-players", "0"]), 2)

    def test_preview_state_lives_under_git_ignored_directory(self):
        path = preview.preview_dir(VALID_ID) / "secrets" / "player"
        rel = path.relative_to(ROOT)
        self.assertEqual(rel.parts[:3], ("verification", "out", "previews"))
        self.assertEqual(
            subprocess.run(["git", "-C", str(ROOT), "check-ignore", "-q", "--no-index", str(rel)]).returncode, 0
        )


class PreviewLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.previews_root = Path(self.temp.name) / "previews"

    def test_start_prints_urls_and_secret_paths_without_leaking_secret_values(self):
        docker_argvs: list[list[str]] = []

        def fake_harness_run(self_h, argv, **kw):
            docker_argvs.append(list(argv))
            return _done(argv, 0)

        out = io.StringIO()
        with mock.patch.object(preview, "PREVIEWS_ROOT", self.previews_root), \
             mock.patch.object(candidate, "new_run_id", return_value=VALID_ID), \
             mock.patch.object(candidate, "ensure_image", return_value=("nzp-coop:candidate-0123456789ab", "reused")), \
             mock.patch.object(candidate, "free_port", side_effect=[43001, 43002]), \
             mock.patch.object(candidate.Harness, "run", fake_harness_run), \
             mock.patch.object(candidate, "wait_for_container"), \
             contextlib.redirect_stdout(out):
            code = preview.main(["start", "--max-players", "6"])

        self.assertEqual(code, 0)
        self.assertEqual(len(docker_argvs), 1)
        run_argv = docker_argvs[0]
        self.assertIn("NZP_MAX_PLAYERS=6", run_argv)
        secrets_dir = self.previews_root / VALID_ID / "secrets"
        player_secret = (secrets_dir / "player").read_text().strip()
        owner_secret = (secrets_dir / "owner").read_text().strip()
        self.assertTrue(player_secret and owner_secret)
        stdout = out.getvalue()
        for secret in (player_secret, owner_secret):
            self.assertNotIn(secret, stdout)
            self.assertNotIn(secret, " ".join(run_argv))
        self.assertIn(VALID_ID, stdout)
        self.assertIn("http://127.0.0.1:43001", stdout)
        self.assertIn("http://127.0.0.1:43002", stdout)
        self.assertIn(str(secrets_dir / "player"), stdout)
        self.assertIn(str(secrets_dir / "owner"), stdout)
        self.assertIn(f"python3 verification/preview.py stop {VALID_ID}", stdout)

    def test_failed_start_cleans_up_container_volume_and_secrets(self):
        calls: list[list[str]] = []

        def fake_docker(argv):
            calls.append(list(argv))
            return _done(argv, 0)

        err = io.StringIO()
        with mock.patch.object(preview, "PREVIEWS_ROOT", self.previews_root), \
             mock.patch.object(candidate, "new_run_id", return_value=VALID_ID), \
             mock.patch.object(candidate, "ensure_image", return_value=("nzp-coop:candidate-0123456789ab", "reused")), \
             mock.patch.object(candidate, "free_port", side_effect=[43001, 43002]), \
             mock.patch.object(candidate.Harness, "run", lambda self_h, argv, **kw: _done(argv, 0)), \
             mock.patch.object(candidate, "wait_for_container", side_effect=RuntimeError("not ready")), \
             mock.patch.object(preview, "_docker", side_effect=fake_docker), \
             contextlib.redirect_stderr(err):
            code = preview.main(["start"])

        self.assertEqual(code, 1)
        expected_name = f"nzp-preview-run-{VALID_ID}"
        self.assertIn(["docker", "rm", "--force", expected_name], calls)
        self.assertIn(["docker", "volume", "rm", "--force", expected_name], calls)
        self.assertFalse((self.previews_root / VALID_ID / "secrets").exists())

    def test_stop_refuses_invalid_id_and_unowned_containers(self):
        calls: list[list[str]] = []
        with mock.patch.object(preview, "_docker", side_effect=lambda argv: calls.append(argv) or _done(argv, 0)), \
             contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(preview.main(["stop", "nzp-preview-nzp-1"]), 2)
            self.assertEqual(preview.main(["stop", "../escape"]), 2)
        self.assertEqual(calls, [])

        for bad_labels in ({}, {"nzp.verification.run": VALID_ID}, {"nzp.preview.id": "20261224-120000-ffffff"}):
            calls.clear()
            secrets_dir = self.previews_root / VALID_ID / "secrets"
            secrets_dir.mkdir(parents=True, exist_ok=True)
            (secrets_dir / "player").write_text("keep\n")

            def fake_inspect(argv, labels=bad_labels):
                calls.append(list(argv))
                return _done(argv, 0, stdout=json.dumps(labels))

            with mock.patch.object(preview, "PREVIEWS_ROOT", self.previews_root), \
                 mock.patch.object(preview, "_docker", side_effect=fake_inspect), \
                 contextlib.redirect_stderr(io.StringIO()):
                code = preview.main(["stop", VALID_ID])

            self.assertEqual(code, 1, bad_labels)
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0][:2], ["docker", "inspect"])
            self.assertTrue((secrets_dir / "player").exists())

    def test_stop_removes_owned_preview_and_list_uses_label_filter(self):
        secrets_dir = self.previews_root / VALID_ID / "secrets"
        secrets_dir.mkdir(parents=True, exist_ok=True)
        (secrets_dir / "owner").write_text("pw\n")
        calls: list[list[str]] = []

        def fake_docker(argv):
            calls.append(list(argv))
            if argv[:2] == ["docker", "ps"]:
                row = f"{VALID_ID}\tnzp-preview-run-{VALID_ID}\tUp 1 minute\t127.0.0.1:43001->8080/tcp\n"
                bogus = "other\tnzp-preview-nzp-1\tUp 5 days\t127.0.0.1:8080->8080/tcp\n"
                return _done(argv, 0, stdout=row + bogus)
            if argv[:2] == ["docker", "inspect"]:
                return _done(argv, 0, stdout=json.dumps({"nzp.preview.id": VALID_ID}))
            return _done(argv, 0)

        out = io.StringIO()
        with mock.patch.object(preview, "PREVIEWS_ROOT", self.previews_root), \
             mock.patch.object(preview, "_docker", side_effect=fake_docker), \
             contextlib.redirect_stdout(out):
            self.assertEqual(preview.main(["list"]), 0)
            self.assertEqual(preview.main(["stop", "--all"]), 0)

        ps_call = calls[0]
        self.assertIn("--filter", ps_call)
        self.assertIn("label=nzp.preview.id", ps_call)
        self.assertIn(VALID_ID, out.getvalue())
        self.assertNotIn("nzp-preview-nzp-1", out.getvalue())
        expected_name = f"nzp-preview-run-{VALID_ID}"
        self.assertIn(["docker", "rm", "--force", expected_name], calls)
        self.assertIn(["docker", "volume", "rm", "--force", expected_name], calls)
        self.assertFalse(secrets_dir.exists())


if __name__ == "__main__":
    unittest.main()
