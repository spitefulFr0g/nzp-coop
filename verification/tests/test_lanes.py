"""Lane selection, start-budget waiting and cost summaries (verification/lanes.py)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from verification import lanes

ALL_BROWSER = ["s1", "s2", "s3", "s4", "s5", "s6", "s7", "s8", "s9", "s10", "s11", "s12", "screenshots"]
ALL_INTEGRATION = ["gateway", "owner", *ALL_BROWSER]


class SelectionTests(unittest.TestCase):
    def test_docs_only_changes_need_no_tests_build_or_containers(self):
        sel = lanes.select(["README.md", "docs/verification.md", "docs/adr/0001-one-image-with-a-supervisor.md",
                            "GLOSSARY.md", "AGENTS.md", "docs/agents/domain.md", ".gitignore", "assets/icon.svg"])
        self.assertTrue(sel["docs_only"])
        self.assertEqual((sel["unit"], sel["static"], sel["image"], sel["compose"], sel["integration"]),
                         ([], [], False, False, []))

    def test_notices_shipped_in_the_image_need_an_image_check_but_no_tests(self):
        sel = lanes.select(["NOTICE.md", "LICENSE"])
        self.assertFalse(sel["docs_only"])
        self.assertTrue(sel["image"])
        self.assertEqual((sel["unit"], sel["integration"]), ([], []))

    def test_runtime_code_runs_both_unit_suites_the_build_and_every_integration_check(self):
        # The suites import each other's modules (web.control, nzp_supervisor.readiness).
        for path in ("web/auth.py", "nzp_supervisor/game.py", "web/lobby.py"):
            sel = lanes.select([path])
            self.assertEqual(sel["unit"], ["supervisor", "web"], path)
            self.assertTrue(sel["image"], path)
            self.assertEqual(sel["integration"], ALL_INTEGRATION, path)

    def test_owner_panel_code_runs_the_owner_check_and_screenshots_not_the_lobby_scenarios(self):
        sel = lanes.select(["web/admin.py", "web/admin_static/admin.css"])
        self.assertEqual(sel["unit"], ["supervisor", "web"])
        self.assertEqual(sel["integration"], ["owner", "screenshots"])

    def test_test_only_changes_run_only_their_suite(self):
        self.assertEqual(lanes.select(["web/tests/test_lobby.py"])["unit"], ["web"])
        self.assertEqual(lanes.select(["nzp_supervisor/tests/test_game.py"])["unit"], ["supervisor"])
        sel = lanes.select(["web/tests/test_apps.py"])
        self.assertFalse(sel["image"])  # the build's test stage reruns, but the runtime image is unchanged
        self.assertEqual(sel["integration"], [])

    def test_launcher_changes_reach_the_lobby_scenarios(self):
        sel = lanes.select(["launcher/launcher.js"])
        self.assertEqual(sel["unit"], ["verification", "web"])   # test_launcher_*.mjs run in the verification suite
        self.assertTrue(sel["image"])
        self.assertEqual(sel["integration"], ["gateway", *ALL_BROWSER])

    def test_browser_harness_changes_run_a_syntax_check_and_only_the_affected_scenarios(self):
        sel = lanes.select(["verification/lobby-browsers/s3.mjs"])
        self.assertEqual(sel["static"], ["node-check"])
        self.assertEqual((sel["unit"], sel["image"], sel["integration"]), ([], False, ["s3"]))
        self.assertEqual(lanes.select(["verification/lobby-browsers/lib.mjs"])["integration"],
                         ALL_BROWSER)
        self.assertEqual(lanes.select(["verification/lobby-browsers/s6.mjs"])["integration"], ["s6"])
        self.assertEqual(lanes.select(["verification/lobby-browsers/s7.mjs"])["integration"], ["s7"])
        self.assertEqual(lanes.select(["verification/lobby-browsers/s8.mjs"])["integration"], ["s8"])
        for path in ("verification/lobby-browsers/s9.mjs", "verification/lobby-browsers/s9-fixtures.json"):
            self.assertEqual(lanes.select([path])["integration"], ["s9"], path)
        sel = lanes.select(["verification/lobby-browsers/s10.mjs"])
        self.assertEqual((sel["unit"], sel["static"], sel["image"], sel["integration"], sel["unknown"]),
                         ([], ["node-check"], False, ["s10"], []))

    def test_the_acceptance_judgements_run_their_unit_tests_and_the_acceptance_scenario(self):
        sel = lanes.select(["verification/lobby-browsers/acceptance.mjs"])
        self.assertEqual((sel["unit"], sel["static"], sel["image"], sel["integration"], sel["unknown"]),
                         (["verification"], ["node-check"], False, ["s10"], []))
        sel = lanes.select(["verification/tests/test_acceptance.mjs"])
        self.assertEqual((sel["unit"], sel["integration"], sel["unknown"]), (["verification"], [], []))

    def test_shared_harness_modules_run_their_unit_tests_and_every_scenario(self):
        for path in ("verification/lobby-browsers/lib.mjs", "verification/lobby-browsers/wait.mjs"):
            sel = lanes.select([path])
            self.assertEqual((sel["unit"], sel["static"], sel["integration"]),
                             (["verification"], ["node-check"], ALL_BROWSER), path)
        self.assertEqual(lanes.select(["verification/tests/test_wait.mjs"])["unit"], ["verification"])

    def test_layout_geometry_runs_with_the_scenario_that_uses_it(self):
        sel = lanes.select(["verification/lobby-browsers/geometry.mjs"])
        self.assertEqual((sel["unit"], sel["static"], sel["image"], sel["integration"], sel["unknown"]),
                         ([], ["node-check"], False, ["s5"], []))
        sel = lanes.select(["verification/lobby-browsers/layout.mjs"])
        self.assertEqual((sel["unit"], sel["static"], sel["image"], sel["integration"], sel["unknown"]),
                         ([], ["node-check"], False, [], []))

    def test_checker_scripts_and_lane_runner(self):
        sel = lanes.select(["verification/check_owner.py"])
        self.assertEqual((sel["risk"], sel["static"], sel["integration"]), ("standard", ["py-compile"], ["owner"]))
        sel = lanes.select(["verification/lanes.py", "verification/tests/test_lanes.py"])
        self.assertEqual(sel["risk"], "high")
        self.assertEqual(sel["unit"], ["build", "supervisor", "verification", "web"])
        self.assertEqual(sel["static"], ["node-check", "py-compile"])
        self.assertEqual((sel["integration"], sel["image"]), ([], False))

    def test_build_inputs_and_compose(self):
        for path in ("Dockerfile", ".dockerignore", "pins/artifacts.json", "build/fetch_artifacts.py",
                     "game/game-over.patch", "container/bin/nzp-ctl"):
            sel = lanes.select([path])
            self.assertTrue(sel["image"], path)
            self.assertEqual(sel["integration"], ALL_INTEGRATION, path)
        for path in ("build/fetch_artifacts.py", "build/assemble_image.py", "pins/artifacts.json"):
            self.assertEqual(lanes.select([path])["unit"], ["build"], path)   # the build scripts' own tests
        sel = lanes.select(["build/tests/test_maps.py"])
        self.assertEqual((sel["unit"], sel["image"], sel["integration"]), (["build"], False, []))
        self.assertEqual(lanes.UNIT_COMMANDS["build"][-4:], ["-s", "build/tests", "-t", "."])
        sel = lanes.select(["compose.yaml", ".env.example"])
        self.assertTrue(sel["compose"])
        self.assertFalse(sel["image"])

    def test_artifact_transfer_utilities_run_verification_unit_and_syntax_checks_only(self):
        for path in ("verification/artifact_export.py", "verification/artifact_receive.py"):
            sel = lanes.select([path])
            self.assertEqual(
                (sel["unit"], sel["static"], sel["image"], sel["compose"], sel["integration"], sel["unknown"]),
                (["verification"], ["py-compile"], False, False, [], []),
                path,
            )

    def test_the_candidate_harness_and_its_browser_pin(self):
        sel = lanes.select(["verification/candidate.py"])
        self.assertEqual((sel["unit"], sel["static"], sel["image"], sel["integration"], sel["unknown"]),
                         (["verification"], ["py-compile"], False, [], []))
        sel = lanes.select(["verification/preview.py"])
        self.assertEqual((sel["unit"], sel["static"], sel["image"], sel["integration"], sel["unknown"]),
                         (["verification"], ["py-compile"], False, [], []))
        sel = lanes.select(["verification/browser-runtime/package-lock.json"])
        self.assertEqual((sel["unit"], sel["image"], sel["integration"], sel["unknown"]),
                         (["verification"], False, ALL_BROWSER, []))

    def test_long_idle_matches_run_before_the_map_changes(self):
        order = [step["step"] for step in lanes.plan(["s10", "s7", "s12", "s11", "s5"])]
        self.assertEqual([s for s in order if s in ALL_BROWSER], ["s5", "s11", "s12", "s7", "s10"])

    def test_an_unknown_path_selects_everything(self):
        sel = lanes.select(["somewhere/new.txt"])
        self.assertEqual(sel["unknown"], ["somewhere/new.txt"])
        self.assertEqual(sel["unit"], ["build", "supervisor", "verification", "web"])
        self.assertTrue(sel["image"] and sel["compose"])
        self.assertEqual(sel["integration"], ALL_INTEGRATION)
        self.assertEqual(sel["static"], ["node-check", "py-compile"])

    def test_perf_tooling_runs_verification_unit_and_syntax_checks_only(self):
        sel = lanes.select(["verification/perf/compare.py", "verification/perf/server_harness.py"])
        self.assertEqual((sel["unit"], sel["static"], sel["image"], sel["integration"], sel["unknown"]),
                         (["verification"], ["py-compile"], False, [], []))
        sel_js = lanes.select(["verification/perf/client_probe.mjs", "verification/perf/companion_bot.mjs"])
        self.assertEqual((sel_js["unit"], sel_js["static"], sel_js["image"], sel_js["integration"], sel_js["unknown"]),
                         (["verification"], ["node-check"], False, [], []))

    def test_changed_paths_come_from_a_baseline_listing(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "a.md").write_text("same\n")
            (root / "b.py").write_text("new\n")
            (root / "c.md").write_text("added\n")
            baseline = {"a.md": lanes.sha256_file(root / "a.md"), "b.py": "0" * 64, "gone.md": "1" * 64}
            self.assertEqual(lanes.changed_paths(baseline, lanes.current_listing(root, ["a.md", "b.py", "c.md"])),
                             ["b.py", "c.md", "gone.md"])

    def test_a_tracked_file_deleted_from_the_worktree_counts_as_changed(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "kept.py").write_text("same\n")
            baseline = {"kept.py": lanes.sha256_file(root / "kept.py"), "gone.py": "1" * 64}
            # git ls-files -c still lists a tracked file that was deleted from the worktree.
            current = lanes.current_listing(root, ["kept.py", "gone.py"])
            self.assertEqual(current, {"kept.py": baseline["kept.py"]})
            self.assertEqual(lanes.changed_paths(baseline, current), ["gone.py"])

    def test_other_read_errors_are_not_mistaken_for_deletions(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "adir").mkdir()
            (root / "link").symlink_to(root / "missing-target")
            locked = root / "locked"
            locked.write_text("x\n")
            locked.chmod(0)
            with self.assertRaises(IsADirectoryError):
                lanes.current_listing(root, ["adir"])
            with self.assertRaises(FileNotFoundError):  # the link exists; only its target is gone
                lanes.current_listing(root, ["link"])
            if os.geteuid() != 0:  # root reads mode-0 files
                with self.assertRaises(PermissionError):
                    lanes.current_listing(root, ["locked"])
            locked.chmod(0o600)

    def test_a_file_under_an_unreadable_directory_is_an_error_not_a_deletion(self):
        # os.path.lexists says False here too; only a FileNotFoundError means deleted.
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "blocked").mkdir()
            (root / "blocked" / "file.py").write_text("x\n")
            (root / "blocked").chmod(0)
            try:
                if os.geteuid() != 0:  # root passes through mode-0 directories
                    with self.assertRaises(PermissionError):
                        lanes.current_listing(root, ["blocked/file.py"])
            finally:
                (root / "blocked").chmod(0o700)

    def test_only_file_not_found_from_lstat_counts_as_deleted(self):
        real_lstat = Path.lstat
        def lstat(path):
            if path.name == "file.py":
                raise PermissionError(13, "Permission denied", str(path))
            return real_lstat(path)
        with tempfile.TemporaryDirectory() as temp, mock.patch.object(Path, "lstat", lstat):
            (Path(temp) / "file.py").write_text("x\n")
            with self.assertRaises(PermissionError):
                lanes.current_listing(Path(temp), ["file.py"])
            self.assertEqual(lanes.current_listing(Path(temp), ["gone.py"]), {})

    def test_a_baseline_can_be_a_candidate_manifest_or_a_sha256sum_listing(self):
        with tempfile.TemporaryDirectory() as temp:
            manifest = Path(temp) / "MANIFEST.json"
            manifest.write_text(json.dumps({"members": [{"path": "a.md", "sha256": "a" * 64}]}))
            listing = Path(temp) / "listing.txt"
            listing.write_text(f"{'b' * 64}  b.py\n")
            self.assertEqual(lanes.read_baseline(manifest), {"a.md": "a" * 64})
            self.assertEqual(lanes.read_baseline(listing), {"b.py": "b" * 64})


class RiskClassificationTests(unittest.TestCase):
    def test_docs_and_test_only_changes_are_low_risk_and_avoid_multiplayer(self):
        docs = lanes.select(["README.md", "docs/verification.md"])
        self.assertEqual(docs["risk"], "low")
        self.assertTrue(docs["docs_only"])
        self.assertTrue(docs["reasons"])
        self.assertEqual(len(docs["decisions"]), 2)
        self.assertEqual(docs["dependencies"]["integration_order"], [])

        tests_only = lanes.select(["web/tests/test_lobby.py"])
        self.assertEqual(tests_only["risk"], "low")
        self.assertFalse(tests_only["docs_only"])
        self.assertEqual(tests_only["unit"], ["web"])
        self.assertEqual(tests_only["integration"], [])
        self.assertFalse(tests_only["image"])

    def test_small_presentation_and_fixture_edits_are_standard_risk_and_avoid_full_multiplayer(self):
        css = lanes.select(["launcher/style.css"])
        self.assertEqual(css["risk"], "standard")
        self.assertEqual(css["unit"], ["web"])
        self.assertTrue(css["image"])
        self.assertEqual(css["integration"], ["gateway", "s5", "screenshots"])
        self.assertIn("verification/lobby-browsers/layout.mjs", css["dependencies"]["manual_checks"])
        self.assertEqual(css["dependencies"]["integration_order"],
                         ["ensure-running", "gateway", "s5", "screenshots"])

        art = lanes.select(["launcher/dispatch-yard.png"])
        self.assertEqual(art["risk"], "standard")
        self.assertEqual(art["integration"], ["gateway", "s5", "screenshots"])

        fixtures = lanes.select(["web/fixtures.py"])
        self.assertEqual(fixtures["risk"], "standard")
        self.assertEqual(fixtures["unit"], ["supervisor", "web"])
        self.assertTrue(fixtures["image"])
        self.assertEqual(fixtures["integration"], ["s9"])
        self.assertEqual(fixtures["dependencies"]["scripted_fixtures"],
                         {"s9": "verification/lobby-browsers/s9-fixtures.json"})
        self.assertEqual(fixtures["dependencies"]["separate_runs"], ["s9"])

    def test_auth_network_engine_and_policy_changes_stay_high_risk_and_conservative(self):
        for path in ("web/auth.py", "web/control.py", "web/lobby.py", "nzp_supervisor/game.py",
                     "nzp_supervisor/credentials.py", "game/game-over.patch", "container/bin/nzp-ctl",
                     "Dockerfile", ".dockerignore", ".github/workflows/release.yml"):
            sel = lanes.select([path])
            self.assertEqual(sel["risk"], "high", path)
            self.assertTrue(sel["image"], path)
            self.assertEqual(sel["integration"], ALL_INTEGRATION, path)

        launcher_js = lanes.select(["launcher/launcher.js"])
        self.assertEqual(launcher_js["risk"], "high")
        self.assertEqual(launcher_js["integration"], ["gateway", *ALL_BROWSER])

        launcher_html = lanes.select(["launcher/index.html"])
        self.assertEqual(launcher_html["risk"], "high")
        self.assertEqual(launcher_html["integration"], ["gateway", *ALL_BROWSER])

        workflow = lanes.select([".github/workflows/release.yml"])
        self.assertEqual(workflow["unknown"], [])
        self.assertTrue(workflow["compose"])
        self.assertEqual(workflow["unit"], ["build", "supervisor", "verification", "web"])
        self.assertEqual(workflow["static"], ["node-check", "py-compile"])

    def test_mixed_risk_changes_escalate_to_highest_risk_and_union_lanes(self):
        mixed = lanes.select(["README.md", "launcher/style.css", "web/auth.py"])
        self.assertEqual(mixed["risk"], "high")
        self.assertFalse(mixed["docs_only"])
        self.assertEqual(mixed["unit"], ["supervisor", "web"])
        self.assertTrue(mixed["image"])
        self.assertEqual(mixed["integration"], ALL_INTEGRATION)

        standard_mix = lanes.select(["web/admin.py", "web/fixtures.py"])
        self.assertEqual(standard_mix["risk"], "standard")
        self.assertEqual(standard_mix["integration"], ["owner", "s9", "screenshots"])
        self.assertEqual(standard_mix["dependencies"]["separate_runs"], ["s9"])
        self.assertEqual(standard_mix["dependencies"]["integration_order"],
                         ["ensure-running", "s9", "screenshots", "owner"])

        unknown_mix = lanes.select(["README.md", "new-area/thing.dat"])
        self.assertEqual(unknown_mix["risk"], "high")
        self.assertEqual(unknown_mix["unknown"], ["new-area/thing.dat"])
        self.assertEqual(unknown_mix["integration"], ALL_INTEGRATION)
        self.assertTrue(unknown_mix["compose"])

    def test_ambiguous_or_traversal_paths_fail_conservatively_to_high_risk(self):
        for bad in ("docs/../web/auth.py", "/etc/passwd", "../outside.md", ""):
            sel = lanes.select([bad])
            self.assertEqual(sel["risk"], "high", repr(bad))
            self.assertIn(bad, sel["unknown"], repr(bad))
            self.assertEqual(sel["unit"], ["build", "supervisor", "verification", "web"], repr(bad))
            self.assertTrue(sel["image"] and sel["compose"], repr(bad))
            self.assertEqual(sel["integration"], ALL_INTEGRATION, repr(bad))

    def test_empty_selection_is_low_risk_with_no_lanes(self):
        sel = lanes.select([])
        self.assertEqual(sel["risk"], "low")
        self.assertFalse(sel["docs_only"])
        self.assertEqual((sel["unit"], sel["static"], sel["image"], sel["compose"], sel["integration"]),
                         ([], [], False, False, []))


class GitChangeParsingTests(unittest.TestCase):
    def test_parses_nul_delimited_add_modify_delete_and_both_sides_of_rename(self):
        raw = (b"M\x00launcher/style.css\x00"
               b"D\x00web/auth.py\x00"
               b"R100\x00docs/old.md\x00docs/new.md\x00"
               b"C090\x00web/fixtures.py\x00web/fixtures_copy.py\x00")
        changes = lanes.parse_git_name_status(raw)
        self.assertEqual([(c.status, c.path, c.old_path) for c in changes], [
            ("M", "launcher/style.css", None),
            ("D", "web/auth.py", None),
            ("R", "docs/new.md", "docs/old.md"),
            ("C", "web/fixtures_copy.py", "web/fixtures.py"),
        ])

    def test_rename_from_high_risk_to_docs_retains_high_risk_via_old_path(self):
        changes = lanes.parse_git_name_status(b"R100\x00web/auth.py\x00docs/archived-auth.md\x00")
        sel = lanes.select_changes(changes)
        self.assertEqual(sel["risk"], "high")
        self.assertFalse(sel["docs_only"])
        self.assertEqual(sel["paths"], ["docs/archived-auth.md", "web/auth.py"])
        self.assertEqual(sel["integration"], ALL_INTEGRATION)
        self.assertTrue(sel["image"])

    def test_rename_from_docs_to_high_risk_retains_high_risk_via_new_path(self):
        changes = lanes.parse_git_name_status(b"R085\x00docs/notes.md\x00web/auth.py\x00")
        sel = lanes.select_changes(changes)
        self.assertEqual(sel["risk"], "high")
        self.assertEqual(sel["integration"], ALL_INTEGRATION)

    def test_rename_between_docs_stays_low_risk_docs_only(self):
        changes = lanes.parse_git_name_status(b"R100\x00docs/a.md\x00docs/b.md\x00")
        sel = lanes.select_changes(changes)
        self.assertEqual(sel["risk"], "low")
        self.assertTrue(sel["docs_only"])
        self.assertEqual(sel["integration"], [])

    def test_deletion_of_sensitive_or_policy_file_retains_conservative_coverage(self):
        auth_del = lanes.select_changes(lanes.parse_git_name_status(b"D\x00web/auth.py\x00"))
        self.assertEqual(auth_del["risk"], "high")
        self.assertEqual(auth_del["integration"], ALL_INTEGRATION)

        policy_del = lanes.select_changes(lanes.parse_git_name_status(b"D\x00verification/lanes.py\x00"))
        self.assertEqual(policy_del["risk"], "high")
        self.assertEqual(policy_del["unit"], ["build", "supervisor", "verification", "web"])
        self.assertEqual(policy_del["static"], ["node-check", "py-compile"])

    def test_typechange_or_unmerged_status_escalates_conservatively_to_high_risk(self):
        for raw in (b"T\x00README.md\x00", b"U\x00docs/verification.md\x00"):
            sel = lanes.select_changes(lanes.parse_git_name_status(raw))
            self.assertEqual(sel["risk"], "high", raw)
            self.assertFalse(sel["docs_only"], raw)
            self.assertEqual(sel["unit"], ["build", "supervisor", "verification", "web"], raw)
            self.assertTrue(sel["image"] and sel["compose"], raw)
            self.assertEqual(sel["integration"], ALL_INTEGRATION, raw)

    def test_malformed_git_name_status_raises_value_error(self):
        for bad in (b"R100\x00only-one-path\x00", b"M\x00", b"???\x00README.md\x00",
                    b"M\x00docs/a.md", b"R100\x00docs/a.md\x00docs/b.md"):
            with self.assertRaises(ValueError):
                lanes.parse_git_name_status(bad)

    def test_unknown_status_missing_rename_source_and_flag_like_rev_are_handled_safely(self):
        missing_old = lanes.select_changes([lanes.Change(path="docs/new.md", status="R", old_path=None)])
        self.assertEqual(missing_old["risk"], "high")
        self.assertEqual(missing_old["integration"], ALL_INTEGRATION)

        unknown_status = lanes.select_changes([lanes.Change(path="README.md", status="Z")])
        self.assertEqual(unknown_status["risk"], "high")
        self.assertEqual(unknown_status["integration"], ALL_INTEGRATION)

        with self.assertRaises(ValueError):
            lanes.git_diff_changes("--output=/tmp/bad")

    def test_cli_select_supports_git_diff_in_a_real_git_repo(self):
        with tempfile.TemporaryDirectory() as temp:
            repo = Path(temp)
            git = lambda *a: subprocess.run(["git", "-C", str(repo), *a], check=True,
                                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            git("init", "-q")
            git("config", "user.email", "test@example.com")
            git("config", "user.name", "Test")
            (repo / "web").mkdir()
            (repo / "docs").mkdir()
            (repo / "web" / "auth.py").write_text("x = 1\n")
            git("add", ".")
            git("commit", "-q", "-m", "base")
            git("mv", "web/auth.py", "docs/moved.md")
            git("commit", "-q", "-m", "rename")

            raw = lanes.git_diff_changes("HEAD~1..HEAD", root=repo)
            sel = lanes.select_changes(raw)
            self.assertEqual(sel["risk"], "high")
            self.assertEqual(sel["paths"], ["docs/moved.md", "web/auth.py"])
            self.assertEqual(sel["integration"], ALL_INTEGRATION)

    def test_fast_cli_reports_incomplete_when_heavier_lanes_remain_and_propagates_failure(self):
        with mock.patch.object(lanes, "measure", return_value={"kind": "measured", "step": "unit:web",
                                                               "command": ["false"], "exit": 1,
                                                               "elapsed_s": 0.1, "attempt": 1}), \
             mock.patch("sys.stdout") as fake_out:
            code = lanes.main(["fast", "--paths", "launcher/style.css"])
        self.assertEqual(code, 1)
        printed = "".join(call.args[0] for call in fake_out.write.call_args_list)
        payload = json.loads(printed)
        self.assertFalse(payload["complete"])
        self.assertEqual(payload["selection"]["risk"], "standard")
        self.assertEqual(payload["still_required"]["integration"], ["gateway", "s5", "screenshots"])


class StartBudgetTests(unittest.TestCase):
    def run_budget(self, counts, need, timeout=600):
        clock = {"now": 0.0}
        seen = iter(counts)
        status = lambda: {"starts_in_window": next(seen)}
        def sleep(seconds):
            clock["now"] += seconds
        waited = lanes.wait_for_start_budget(need, status, sleep=sleep, clock=lambda: clock["now"],
                                             timeout=timeout, poll=5)
        return waited, clock["now"]

    def test_no_wait_when_the_window_has_room(self):
        self.assertEqual(self.run_budget([2], need=4), (0.0, 0.0))

    def test_waits_until_enough_starts_leave_the_window(self):
        waited, now = self.run_budget([6, 5, 3], need=3)
        self.assertEqual((waited, now), (10.0, 10.0))

    def test_a_need_above_the_limit_waits_for_an_empty_window(self):
        waited, _ = self.run_budget([1, 0], need=7)
        self.assertEqual(waited, 5.0)

    def test_reads_the_count_from_the_supervisors_status_reply(self):
        reply = json.dumps({"ok": True, "status": {"active_state": "active", "starts_in_window": 2}}, indent=2)
        self.assertEqual(lanes.parse_ctl_status(reply), {"active_state": "active", "starts_in_window": 2})
        with self.assertRaises(ValueError):
            lanes.parse_ctl_status(json.dumps({"ok": False, "error": "unavailable"}))

    def test_gives_up_after_the_timeout(self):
        with self.assertRaises(TimeoutError):
            self.run_budget([6] * 100, need=1, timeout=20)

    def test_a_wait_is_reported_once_with_the_published_count(self):
        notes, clock = [], {"now": 0.0}
        seen = iter([6, 6, 4])
        def sleep(seconds):
            clock["now"] += seconds
        waited = lanes.wait_for_start_budget(2, lambda: {"starts_in_window": next(seen)}, sleep=sleep,
                                             clock=lambda: clock["now"], poll=5, report=notes.append)
        self.assertEqual(waited, 10.0)
        self.assertEqual(len(notes), 1)
        self.assertIn("6 starts in the window", notes[0])
        self.assertIn("2 needed", notes[0])

    def test_nothing_is_reported_when_the_window_has_room(self):
        notes = []
        lanes.wait_for_start_budget(1, lambda: {"starts_in_window": 0}, report=notes.append)
        self.assertEqual(notes, [])


class PlanTests(unittest.TestCase):
    def test_the_scripted_recovery_scenario_starts_nothing(self):
        plan = lanes.plan(["s9", "s6"])
        self.assertEqual([step["step"] for step in plan], ["ensure-running", "s6", "s9"])
        self.assertEqual(plan[2]["starts"], 0)

    def test_the_map_change_scenario_waits_for_one_start(self):
        plan = lanes.plan(["s6", "s3", "s5"])
        self.assertEqual([step["step"] for step in plan], ["ensure-running", "s5", "s6", "s3"])
        self.assertEqual(plan[2]["starts"], 1)

    def test_the_staged_map_scenario_runs_after_the_game_over_scenario_and_waits_for_one_start(self):
        plan = lanes.plan(["s7", "s3", "s5", "s6"])
        self.assertEqual([step["step"] for step in plan], ["ensure-running", "s5", "s6", "s7", "s3"])
        self.assertEqual(plan[3]["starts"], 1)

    def test_the_ballot_scenario_runs_after_the_staged_map_scenario_and_waits_for_one_start(self):
        plan = lanes.plan(["s3", "s8", "s7", "s6"])
        self.assertEqual([step["step"] for step in plan], ["ensure-running", "s6", "s7", "s8", "s3"])
        self.assertEqual(plan[3]["starts"], 1)

    def test_the_acceptance_scenario_runs_after_the_other_map_scenarios_and_waits_for_two_starts(self):
        plan = lanes.plan(["s3", "s10", "s9", "s8"])
        self.assertEqual([step["step"] for step in plan], ["ensure-running", "s8", "s9", "s10", "s3"])
        self.assertEqual(plan[3]["starts"], 2)

    def test_plan_orders_checks_and_states_each_start_need(self):
        plan = lanes.plan(["owner", "s3", "s1", "gateway"])
        self.assertEqual([step["step"] for step in plan], ["ensure-running", "gateway", "s1", "s3", "owner"])
        self.assertEqual({step["step"]: step["starts"] for step in plan},
                         {"ensure-running": 1, "gateway": 0, "s1": 0, "s3": 1, "owner": 6})


class ContainerBindingTests(unittest.TestCase):
    STATUS = json.dumps({"ok": True, "status": {"active_state": "active", "starts_in_window": 0}})

    def run_integration(self, environ, *extra):
        calls = []
        def fake_run(argv, **kw):
            calls.append((argv, kw.get("env")))
            out = self.STATUS if argv[-2:] == ["nzp-ctl", "status"] else ""
            return subprocess.CompletedProcess(argv, 0, stdout=out)
        with mock.patch.dict(os.environ, environ, clear=True), \
             mock.patch.object(lanes.subprocess, "run", side_effect=fake_run), \
             mock.patch("sys.stdout"), mock.patch("sys.stderr"):
            code = lanes.main(["integration", "--container", "chosen", "--steps", "s1", *extra])
        return code, calls

    def test_a_different_inherited_container_is_refused_before_any_action(self):
        code, calls = self.run_integration({"NZP_CONTAINER": "other", "PATH": "/usr/bin"})
        self.assertEqual(code, 2)
        self.assertEqual(calls, [])

    def test_browser_steps_get_the_selected_container(self):
        for environ in ({"PATH": "/usr/bin"}, {"PATH": "/usr/bin", "NZP_CONTAINER": "chosen"}):
            code, calls = self.run_integration(environ)
            self.assertEqual(code, 0)
            browser = [(argv, env) for argv, env in calls if argv[0] == "node"]
            self.assertEqual(len(browser), 1)
            self.assertEqual(browser[0][1]["NZP_CONTAINER"], "chosen")
            docker = [argv for argv, _ in calls if argv[0] == "docker"]
            self.assertTrue(docker and all(argv[2] == "chosen" for argv in docker))

    def test_browser_records_say_which_viewport_and_capture_mode_ran(self):
        with tempfile.TemporaryDirectory() as temp:
            summary = Path(temp) / "run.json"
            code, _ = self.run_integration({"PATH": "/usr/bin", "VW": "1200", "VH": "800", "NZP_CAPTURE": "all"},
                                           "--summary", str(summary))
            self.assertEqual(code, 0)
            record = json.loads(summary.read_text())["records"][-1]
        self.assertEqual((record["step"], record["viewport"], record["capture"]), ("s1", "VW=1200 VH=800", "all"))


class CandidateIntegrationTests(unittest.TestCase):
    """`integration --candidate` hands the whole run to verification/candidate.py."""

    def run_main(self, *argv):
        calls = []
        def fake_run(command, **kw):
            calls.append(command)
            return subprocess.CompletedProcess(command, 0)
        with mock.patch.object(lanes.subprocess, "run", side_effect=fake_run), \
             mock.patch("sys.stdout"), mock.patch("sys.stderr"):
            code = lanes.main(["integration", *argv])
        return code, calls

    def test_one_command_runs_the_scenarios_against_a_new_candidate(self):
        code, calls = self.run_main("--candidate", "--steps", "s5", "--budget-timeout", "900")
        self.assertEqual(code, 0)
        self.assertEqual(calls, [[sys.executable, "-B", "verification/candidate.py", "--steps", "s5",
                                  "--budget-timeout", "900.0"]])

    def test_a_summary_file_is_passed_on(self):
        code, calls = self.run_main("--candidate", "--steps", "s5", "--summary", "verification/out/run.json")
        self.assertEqual(calls[0][-2:], ["--summary", "verification/out/run.json"])

    def test_fixtures_are_passed_on_only_with_a_candidate(self):
        code, calls = self.run_main("--candidate", "--steps", "s5", "--fixtures", "verification/out/f.json")
        self.assertEqual(calls[0][-2:], ["--fixtures", "verification/out/f.json"])
        with self.assertRaises(SystemExit):
            self.run_main("--container", "c", "--steps", "s5", "--fixtures", "verification/out/f.json")

    def test_a_container_or_a_candidate_but_not_both(self):
        for argv in (("--steps", "s5"), ("--candidate", "--container", "c", "--steps", "s5")):
            with self.assertRaises(SystemExit):
                self.run_main(*argv)


class CostTests(unittest.TestCase):
    def test_a_measured_step_records_time_exit_and_attempts(self):
        ticks = iter([10.0, 12.5])
        record = lanes.measure("unit:web", ["true"], runner=lambda argv: 0, clock=lambda: next(ticks))
        self.assertEqual(record, {"kind": "measured", "step": "unit:web", "command": ["true"],
                                  "exit": 0, "elapsed_s": 2.5, "attempt": 1})

    def test_build_logs_give_cache_counts(self):
        log = "#5 [base 1/2] FROM x\n#5 CACHED\n#6 [base 2/2] RUN y\n#6 DONE 1.0s\n#7 [test 1/1] RUN z\n#7 CACHED\n"
        self.assertEqual(lanes.build_cache_stats(log), {"steps": 3, "cached": 2, "executed": 1})

    def test_summary_separates_kinds_and_finds_retries_and_slow_steps(self):
        records = [
            {"kind": "measured", "step": "unit:web", "elapsed_s": 3.3, "exit": 0, "attempt": 1},
            {"kind": "measured", "step": "s2", "elapsed_s": 120.0, "exit": 1, "attempt": 1},
            {"kind": "measured", "step": "s2", "elapsed_s": 110.0, "exit": 0, "attempt": 2},
            {"kind": "historical", "step": "s2", "elapsed_s": 150.0, "source": "earlier record"},
            {"kind": "unavailable", "item": "provider billing"},
        ]
        summary = lanes.summarize(records)
        self.assertEqual(summary["measured"]["total_s"], 233.3)
        self.assertEqual(summary["measured"]["failed_steps"], ["s2"])
        self.assertEqual(summary["measured"]["retried_steps"], ["s2"])
        self.assertEqual(summary["measured"]["slowest"][0], {"step": "s2", "elapsed_s": 120.0})
        self.assertEqual(summary["historical"]["count"], 1)
        self.assertEqual(summary["unavailable"], ["provider billing"])

    def test_runs_of_different_harnesses_are_not_retries_of_each_other(self):
        records = [
            {"kind": "measured", "step": "s1", "elapsed_s": 67.0, "exit": 0, "harness": "before"},
            {"kind": "measured", "step": "s1", "elapsed_s": 46.0, "exit": 0},
            {"kind": "measured", "step": "s3", "elapsed_s": 92.0, "exit": 1},
            {"kind": "measured", "step": "s3", "elapsed_s": 61.0, "exit": 0},
        ]
        measured = lanes.summarize(records)["measured"]
        self.assertEqual(measured["retried_steps"], ["s3"])
        self.assertEqual(measured["slowest"][1], {"step": "s1", "elapsed_s": 67.0, "harness": "before"})

    def test_runs_with_another_viewport_or_capture_mode_are_variants_not_retries(self):
        records = [
            {"kind": "measured", "step": "s2", "elapsed_s": 241.3, "exit": 1, "harness": "before"},
            {"kind": "measured", "step": "s2", "elapsed_s": 69.7, "exit": 0, "harness": "before", "viewport": "VW=640 VH=400"},
            {"kind": "measured", "step": "s4", "elapsed_s": 102.0, "exit": 0, "viewport": "VW=1200 VH=800"},
            {"kind": "measured", "step": "s4", "elapsed_s": 101.0, "exit": 0, "capture": "all"},
        ]
        measured = lanes.summarize(records)["measured"]
        self.assertEqual(measured["retried_steps"], [])
        self.assertEqual(measured["failed_steps"], ["s2 [harness=before]"])
        self.assertEqual(measured["variants"], {
            "s2": [{"harness": "before"}, {"harness": "before", "viewport": "VW=640 VH=400"}],
            "s4": [{"capture": "all"}, {"viewport": "VW=1200 VH=800"}]})
        self.assertIn({"step": "s2", "elapsed_s": 69.7, "harness": "before", "viewport": "VW=640 VH=400"},
                      measured["slowest"])

    def test_byte_counts_are_measured_from_files(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "brief.txt"
            path.write_bytes(b"x" * 1234)
            self.assertEqual(lanes.byte_record("brief", path),
                             {"kind": "measured", "item": "brief", "bytes": 1234, "path": str(path)})


if __name__ == "__main__":
    unittest.main()
