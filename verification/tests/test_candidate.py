"""The one-command candidate harness (verification/candidate.py): its own logic, no containers."""
from __future__ import annotations

import json
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

from verification import candidate, lanes

ROOT = Path(__file__).resolve().parents[2]


class CandidateImageTests(unittest.TestCase):
    DOCKERIGNORE = "# allowlist\n*\n!pins/artifacts.json\n!web/\n**/__pycache__\n**/*.pyc\n"

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.files = {"Dockerfile": "FROM scratch", "pins/artifacts.json": "{}", "web/auth.py": "a",
                      "web/__pycache__/auth.pyc": "c", "web/tests/x.pyc": "c", "docs/notes.md": "d",
                      "README.md": "r", "pins/other.json": "o"}
        for name, text in self.files.items():
            (self.root / name).parent.mkdir(parents=True, exist_ok=True)
            (self.root / name).write_text(text)
        (self.root / ".dockerignore").write_text(self.DOCKERIGNORE)

    def tag(self):
        return candidate.candidate_tag(self.root, list(self.files))

    def test_only_the_allowlisted_build_context_counts(self):
        self.assertEqual(candidate.build_context(self.DOCKERIGNORE, list(self.files)),
                         ["pins/artifacts.json", "web/auth.py"])

    def test_the_tag_follows_the_image_inputs_and_ignores_everything_else(self):
        first = self.tag()
        self.assertRegex(first, r"^nzp-coop:candidate-[0-9a-f]{12}$")
        for unrelated in ("docs/notes.md", "README.md", "pins/other.json", "web/__pycache__/auth.pyc"):
            (self.root / unrelated).write_text("changed")
            self.assertEqual(self.tag(), first, f"{unrelated} does not reach the image")
        (self.root / "Dockerfile").write_text("FROM scratch\nRUN true")
        second = self.tag()
        self.assertNotEqual(second, first, "the Dockerfile builds a new candidate")
        (self.root / "web/auth.py").write_text("changed")
        self.assertNotEqual(self.tag(), second, "a runtime change builds a new candidate")

    def test_this_repositorys_context_matches_its_dockerignore(self):
        context = candidate.build_context((ROOT / ".dockerignore").read_text(), candidate.source_files(ROOT))
        self.assertIn("web/auth.py", context)
        self.assertIn("nzp_supervisor/main.py", context)
        self.assertIn("pins/artifacts.json", context)
        self.assertNotIn("README.md", context)
        self.assertFalse([p for p in context if p.startswith(("verification/", "docs/"))])


class ContainerTests(unittest.TestCase):
    def run_settings(self, fixtures=None):
        out = Path("/work/verification/out/candidate/20261209-120000-abcd")
        return candidate.Run(run_id="20261209-120000-abcd", image="nzp-coop:candidate-0123456789ab",
                             player_port=41001, owner_port=41002, out=out, fixtures=fixtures)

    def test_its_own_container_ports_volume_and_password_files(self):
        run = self.run_settings()
        argv = candidate.container_command(run)
        self.assertEqual(argv[:3], ["docker", "run", "--detach"])
        self.assertEqual(argv[argv.index("--name") + 1], "nzp-candidate-20261209-120000-abcd")
        self.assertIn("nzp-candidate-20261209-120000-abcd:/data", argv)
        self.assertIn("127.0.0.1:41001:8080", argv)
        self.assertIn("127.0.0.1:41002:8081", argv)
        self.assertIn("NZP_PUBLIC_ORIGIN=http://127.0.0.1:41001", argv)
        self.assertIn("NZP_OWNER_ORIGIN=http://127.0.0.1:41002", argv)
        self.assertIn(f"{run.out}/secrets:/run/nzp-verification/secrets:ro", argv)
        self.assertIn("NZP_PLAYER_PASSWORD_FILE=/run/nzp-verification/secrets/player", argv)
        self.assertIn("NZP_OWNER_PASSWORD_FILE=/run/nzp-verification/secrets/owner", argv)
        self.assertEqual(argv[-1], run.image)
        self.assertEqual(run.origin, "http://127.0.0.1:41001")

    def test_the_same_hardening_as_compose(self):
        argv = candidate.container_command(self.run_settings())
        self.assertEqual(argv[argv.index("--cap-drop") + 1], "ALL")
        added = [argv[i + 1] for i, a in enumerate(argv) if a == "--cap-add"]
        self.assertEqual(sorted(added), ["CHOWN", "DAC_OVERRIDE", "FOWNER", "KILL", "SETGID", "SETUID"])
        self.assertIn("no-new-privileges:true", argv)
        self.assertEqual(argv[argv.index("--platform") + 1], "linux/amd64")

    def test_the_default_image_and_compose_files_never_set_the_fixture_switch(self):
        for name in ("Dockerfile", "compose.yaml", ".env.example", "container/bin/nzp-supervisor",
                     "container/bin/nzp-ctl"):
            self.assertNotIn("NZP_VERIFICATION_FIXTURES", (ROOT / name).read_text(), name)

    def test_no_fixtures_unless_a_run_asks_for_them(self):
        argv = candidate.container_command(self.run_settings())
        self.assertFalse([a for a in argv if "fixtures" in a.lower()])
        argv = candidate.container_command(self.run_settings(fixtures=Path("/work/fixtures.json")))
        self.assertIn("NZP_VERIFICATION_FIXTURES=/run/nzp-verification/fixtures.json", argv)
        self.assertIn("/work/fixtures.json:/run/nzp-verification/fixtures.json:ro", argv)


class SummaryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.out = Path(self.temp.name)

    def write(self, name, body):
        (self.out / f"{name}.json").write_text(body if isinstance(body, str) else json.dumps(body))

    def test_a_passing_scenario(self):
        self.write("s5", {"results": [{"name": "a", "ok": True}, {"name": "b", "ok": True}], "elapsed_s": 12.5})
        self.assertEqual(candidate.scenario_result(self.out, "s5"),
                         {"scenario": "s5", "ok": True, "passed": 2, "total": 2, "failed": [], "elapsed_s": 12.5})

    def test_failed_checks_are_named(self):
        self.write("s5", {"results": [{"name": "a", "ok": True}, {"name": "back in the Lobby", "ok": False}]})
        result = candidate.scenario_result(self.out, "s5")
        self.assertEqual((result["ok"], result["passed"], result["total"], result["failed"]),
                         (False, 1, 2, ["back in the Lobby"]))

    def test_a_missing_empty_or_broken_record_is_a_failure_not_a_pass(self):
        self.assertFalse(candidate.scenario_result(self.out, "s5")["ok"])
        self.write("s5", {"results": []})
        self.assertFalse(candidate.scenario_result(self.out, "s5")["ok"])
        for broken in ("{not json", json.dumps({"results": [{"name": "a", "ok": "yes"}]}), json.dumps([1])):
            self.write("s5", broken)
            result = candidate.scenario_result(self.out, "s5")
            self.assertFalse(result["ok"], broken)
            self.assertIn("error", result)

    def test_the_run_passes_only_when_every_step_and_scenario_passed(self):
        steps = [{"step": "ensure-running", "exit": 0, "budget_wait_s": 42.0},
                 {"step": "s5", "exit": 0, "budget_wait_s": 0.0}]
        good = [{"scenario": "s5", "ok": True, "passed": 3, "total": 3, "failed": []}]
        summary = candidate.run_summary(steps, good)
        self.assertTrue(summary["ok"])
        self.assertEqual(summary["budget_wait_s"], 42.0)
        self.assertFalse(candidate.run_summary(steps, [{**good[0], "ok": False, "failed": ["x"]}])["ok"])
        self.assertFalse(candidate.run_summary([{**steps[0], "exit": 1}, steps[1]], good)["ok"])
        self.assertFalse(candidate.run_summary([], [])["ok"], "a run that ran nothing did not pass")
        self.assertFalse(candidate.run_summary(steps[:1], good)["ok"], "a scenario step that never ran")

    def test_the_summary_text_states_the_result_counts_and_the_wait(self):
        steps = [{"step": "ensure-running", "exit": 0, "budget_wait_s": 42.0}, {"step": "s5", "exit": 0, "budget_wait_s": 0.0}]
        text = candidate.summary_text(candidate.run_summary(steps, [
            {"scenario": "s5", "ok": False, "passed": 2, "total": 3, "failed": ["next match"]}]))
        self.assertIn("FAIL", text)
        self.assertIn("s5: 2/3", text)
        self.assertIn("next match", text)
        self.assertIn("waited 42 s for start budget", text)


def ignored(path: Path) -> bool:
    relative = Path(path).relative_to(ROOT)
    return subprocess.run(["git", "-C", str(ROOT), "check-ignore", "-q", "--no-index", str(relative)]).returncode == 0


class PrerequisiteTests(unittest.TestCase):
    def test_missing_tools_are_named_with_what_they_are_for(self):
        found = {"docker": "/usr/bin/docker", "git": "/usr/bin/git"}
        problems = candidate.missing_prerequisites(found.get)
        self.assertEqual(sorted(p.split(":")[0] for p in problems), ["node", "npm"])
        self.assertTrue(all(len(p.split(":", 1)[1].strip()) > 10 for p in problems), problems)
        self.assertEqual(candidate.missing_prerequisites(lambda name: f"/usr/bin/{name}"), [])


class BrowserRuntimeTests(unittest.TestCase):
    """The runtime comes from the committed pin, into an ignored directory, never from the host."""

    def test_the_pin_is_exact_and_locked_with_an_integrity_hash(self):
        package = json.loads((candidate.PIN_DIR / "package.json").read_text())
        version = package["dependencies"]["playwright-core"]
        self.assertRegex(version, r"^\d+\.\d+\.\d+$")
        lock = json.loads((candidate.PIN_DIR / "package-lock.json").read_text())
        locked = lock["packages"]["node_modules/playwright-core"]
        self.assertEqual(locked["version"], version)
        self.assertTrue(locked["integrity"].startswith("sha512-"))

    def test_provisioning_installs_the_lock_and_its_browser_inside_the_runtime_directory(self):
        runtime = candidate.RUNTIME_DIR
        self.assertTrue(ignored(runtime / "node_modules" / "x"))
        steps = candidate.runtime_steps(runtime)
        npm, browser = steps
        self.assertEqual(npm["argv"][:2], ["npm", "ci"])
        self.assertIn("--ignore-scripts", npm["argv"])
        self.assertEqual(npm["argv"][npm["argv"].index("--prefix") + 1], str(runtime))
        self.assertEqual(browser["argv"][1:], [str(runtime / "node_modules/playwright-core/cli.js"),
                                              "install", "chromium-headless-shell"])
        self.assertEqual(browser["env"], {"PLAYWRIGHT_BROWSERS_PATH": str(runtime / "browsers")})

    def test_scenarios_use_the_provisioned_runtime_not_one_from_the_environment(self):
        run = candidate.Run(run_id="r1", image="nzp-coop:candidate-0123456789ab", player_port=41001,
                            owner_port=41002, out=candidate.run_directory("r1"))
        inherited = {"PATH": "/usr/bin", "CHROME": "/elsewhere/chrome", "PLAYWRIGHT_CORE": "/elsewhere/index.mjs",
                     "PLAYWRIGHT_BROWSERS_PATH": "/elsewhere", "NZP_CONTAINER": "other", "LAUNCHER_JS": "/x.js",
                     "NZP_ORIGIN": "http://192.168.1.20:8080", "NZP_PASSWORD_FILE": "/elsewhere/pw"}
        env = candidate.scenario_environment(inherited, run, candidate.RUNTIME_DIR)
        self.assertEqual(env["PATH"], "/usr/bin")
        self.assertEqual(env["PLAYWRIGHT_CORE"], str(candidate.RUNTIME_DIR / "node_modules/playwright-core/index.mjs"))
        self.assertEqual(env["PLAYWRIGHT_BROWSERS_PATH"], str(candidate.RUNTIME_DIR / "browsers"))
        self.assertEqual(env["NZP_ORIGIN"], "http://127.0.0.1:41001")
        self.assertEqual(env["NZP_PASSWORD_FILE"], str(run.secrets / "player"))
        self.assertEqual(env["NZP_OWNER_ORIGIN"], "http://127.0.0.1:41002")
        self.assertEqual(env["NZP_OWNER_PASSWORD_FILE"], str(run.secrets / "owner"))
        self.assertEqual(env["NZP_OUT"], str(run.out))
        for gone in ("CHROME", "NZP_CONTAINER", "LAUNCHER_JS"):
            self.assertNotIn(gone, env)

    def test_a_scripted_scenario_runs_alone_with_its_own_fixture_file(self):
        script = candidate.fixtures_for(["s9"], None)
        self.assertEqual(script, candidate.ROOT / lanes.SCRIPTED["s9"])
        from web import fixtures as fixture_rules
        self.assertTrue(fixture_rules.parse(json.loads(script.read_text())).preparation)
        self.assertEqual(candidate.fixtures_for(["s9"], Path("/work/other.json")), Path("/work/other.json"))
        self.assertIsNone(candidate.fixtures_for(["s5", "s6"], None))
        with self.assertRaises(ValueError):
            candidate.fixtures_for(["s5", "s9"], None)     # its script would steer the other scenario's choices

    def test_scenarios_are_told_which_fixture_file_their_container_runs_with(self):
        plain = candidate.Run(run_id="r1", image="nzp-coop:candidate-0123456789ab", player_port=41001,
                              owner_port=41002, out=candidate.run_directory("r1"))
        env = candidate.scenario_environment({"NZP_FIXTURES_FILE": "/elsewhere.json"}, plain, candidate.RUNTIME_DIR)
        self.assertNotIn("NZP_FIXTURES_FILE", env)
        scripted = candidate.Run(run_id="r1", image="nzp-coop:candidate-0123456789ab", player_port=41001,
                                 owner_port=41002, out=candidate.run_directory("r1"), fixtures=Path("/work/f.json"))
        env = candidate.scenario_environment({}, scripted, candidate.RUNTIME_DIR)
        self.assertEqual(env["NZP_FIXTURES_FILE"], "/work/f.json")


class OutputPathTests(unittest.TestCase):
    def test_runs_profiles_secrets_and_the_runtime_land_in_ignored_paths(self):
        run = candidate.run_directory("20261209-120000-abcd")
        for path in (run / "summary.json", run / "profiles" / "A" / "Cookies", run / "secrets" / "player",
                     candidate.RUNTIME_DIR / "browsers" / "x"):
            self.assertTrue(ignored(path), f"{path} is not ignored")

    def test_run_ids_are_unique_and_safe_as_names(self):
        ids = {candidate.new_run_id() for _ in range(20)}
        self.assertEqual(len(ids), 20)
        self.assertTrue(all(re.fullmatch(r"[0-9]{8}-[0-9]{6}-[0-9a-f]{6}", i) for i in ids), ids)


class StepTests(unittest.TestCase):
    def test_browser_scenarios_and_the_gateway_and_owner_checks_run_against_a_candidate(self):
        self.assertEqual(candidate.check_steps(["s5"]), ["s5"])
        self.assertEqual(candidate.check_steps(["gateway"]), ["gateway"])
        self.assertEqual(candidate.check_steps(["owner"]), ["owner"])
        self.assertEqual(candidate.check_steps(["gateway", "owner", "s5", "gateway"]), ["gateway", "owner", "s5"])
        for steps in (["nope"], ["ensure-running"], ["gateway", "nope"], []):
            with self.assertRaises(ValueError, msg=steps):
                candidate.check_steps(steps)


class CheckArgumentTests(unittest.TestCase):
    """check_gateway.py and check_owner.py get this run's ports, origins, password files and
    the manifest copied out of this candidate, never their defaults (another container)."""

    def setUp(self):
        self.run = candidate.Run(run_id="r1", image="nzp-coop:candidate-0123456789ab", player_port=41001,
                                 owner_port=41002, out=candidate.run_directory("r1"))

    def test_the_manifest_is_copied_out_of_this_candidate_into_its_ignored_run_directory(self):
        self.assertEqual(self.run.manifest, self.run.out / "manifest.json")
        self.assertTrue(ignored(self.run.manifest))
        self.assertEqual(candidate.manifest_command(self.run),
                         ["docker", "cp", "nzp-candidate-r1:/opt/nzp/manifest.json", str(self.run.manifest)])

    def test_gateway_arguments(self):
        self.assertEqual(candidate.check_arguments(self.run)["gateway"], [
            "--connect", "127.0.0.1:41001", "--origin", "http://127.0.0.1:41001",
            "--manifest", str(self.run.manifest), "--password-file", str(self.run.secrets / "player"),
            "--output", str(self.run.out / "gateway.json")])

    def test_owner_arguments(self):
        self.assertEqual(candidate.check_arguments(self.run)["owner"], [
            "--owner-connect", "127.0.0.1:41002", "--owner-origin", "http://127.0.0.1:41002",
            "--player-connect", "127.0.0.1:41001", "--player-origin", "http://127.0.0.1:41001",
            "--owner-password-file", str(self.run.secrets / "owner"), "--manifest", str(self.run.manifest),
            "--output", str(self.run.out / "owner.json")])

    def test_the_arguments_parse_with_the_checks_own_parsers(self):
        for name, args in candidate.check_arguments(self.run).items():
            source = (ROOT / f"verification/check_{name}.py").read_text()
            flags = set(re.findall(r"add_argument\('(--[a-z-]+)'", source))
            given = {a for a in args if a.startswith("--")}
            self.assertLessEqual(given, flags, name)
            required = set(re.findall(r"add_argument\('(--[a-z-]+)'[^\n]*required=True", source))
            self.assertLessEqual(required, given, name)

    def test_the_integration_environment_carries_them_and_drops_inherited_ones(self):
        import shlex
        inherited = {"NZP_GATEWAY_ARGS": "--connect 192.168.1.20:8080", "NZP_OWNER_ARGS": "--rotate"}
        env = candidate.scenario_environment(inherited, self.run, candidate.RUNTIME_DIR)
        expected = candidate.check_arguments(self.run)
        self.assertEqual(shlex.split(env["NZP_GATEWAY_ARGS"]), expected["gateway"])
        self.assertEqual(shlex.split(env["NZP_OWNER_ARGS"]), expected["owner"])


class CheckResultTests(unittest.TestCase):
    """The gateway and owner checks write {checks: [{check, ...}], passed: true} only when
    every assertion held; a missing record is a failure."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.out = Path(self.temp.name)

    def test_a_passing_check_record(self):
        (self.out / "gateway.json").write_text(json.dumps({"checks": [{"check": "a"}, {"check": "b", "status": 401}],
                                                           "passed": True}))
        self.assertEqual(candidate.step_result(self.out, "gateway"),
                         {"scenario": "gateway", "ok": True, "passed": 2, "total": 2, "failed": []})

    def test_a_missing_empty_or_unpassed_record_is_a_failure(self):
        result = candidate.step_result(self.out, "owner")
        self.assertFalse(result["ok"])
        self.assertIn("scenarios.log", result["error"])
        for body in ({"checks": [], "passed": True}, {"checks": [{"check": "a"}], "passed": False},
                     {"checks": [{"nope": 1}], "passed": True}, [1]):
            (self.out / "owner.json").write_text(json.dumps(body))
            result = candidate.step_result(self.out, "owner")
            self.assertFalse(result["ok"], body)
            self.assertIn("error", result)

    def test_browser_scenarios_keep_their_own_record(self):
        (self.out / "s5.json").write_text(json.dumps({"results": [{"name": "a", "ok": True}]}))
        self.assertEqual(candidate.step_result(self.out, "s5"), candidate.scenario_result(self.out, "s5"))


class HarnessReliabilityTests(unittest.TestCase):
    """Exit-code preservation, structured failure classification, provenance, and s11 registration."""

    def test_run_summary_preserves_nonzero_lanes_exit_code(self):
        steps = [{"step": "s5", "exit": 0, "elapsed_s": 10.0, "budget_wait_s": 0.0}]
        scenarios = [{"scenario": "s5", "ok": True, "passed": 2, "total": 2, "failed": []}]
        failed = candidate.run_summary(steps, scenarios, lanes_exit=1)
        self.assertFalse(failed["ok"])
        self.assertEqual(failed["lanes_exit"], 1)
        passed = candidate.run_summary(steps, scenarios, lanes_exit=0)
        self.assertTrue(passed["ok"])
        self.assertEqual(passed["lanes_exit"], 0)

    def test_classify_failure_distinguishes_harness_app_and_unknown(self):
        self.assertEqual(candidate.classify_failure({"ok": True, "steps": [], "scenarios": []})["category"], "none")
        harness_fail = candidate.classify_failure({
            "ok": False,
            "error": "browser runtime: installing the pinned headless Chromium failed",
            "steps": [],
            "scenarios": [],
        })
        self.assertEqual(harness_fail["category"], "harness")
        app_fail = candidate.classify_failure({
            "ok": False,
            "steps": [{"step": "s11", "exit": 1}],
            "scenarios": [{"scenario": "s11", "ok": False, "passed": 3, "total": 4, "failed": ["5th player sees Match full"]}],
        })
        self.assertEqual(app_fail["category"], "app")
        unknown_fail = candidate.classify_failure({
            "ok": False,
            "lanes_exit": 137,
            "steps": [],
            "scenarios": [],
        })
        self.assertEqual(unknown_fail["category"], "unknown")

        # Ambiguous scenario error must not default to app; harness TypeError classifies as harness.
        ambiguous_err = candidate.classify_failure({
            "ok": False,
            "steps": [{"step": "s11", "exit": 1}],
            "scenarios": [{
                "scenario": "s11",
                "ok": False,
                "passed": 1,
                "total": 2,
                "failed": ["scenario error"],
                "failed_details": {"scenario error": "something unexpected happened"},
            }],
        })
        self.assertEqual(ambiguous_err["category"], "unknown")
        self.assertTrue(any("something unexpected happened" in r for r in ambiguous_err["reasons"]))

        js_harness_err = candidate.classify_failure({
            "ok": False,
            "steps": [{"step": "s11", "exit": 1}],
            "scenarios": [{
                "scenario": "s11",
                "ok": False,
                "passed": 1,
                "total": 2,
                "failed": ["scenario error"],
                "failed_details": {"scenario error": "TypeError: Cannot read properties of undefined"},
            }],
        })
        self.assertEqual(js_harness_err["category"], "harness")
        self.assertTrue(any("TypeError" in r for r in js_harness_err["reasons"]))

    def test_collect_provenance_includes_commit_image_and_browser_pin(self):
        prov = candidate.collect_provenance(ROOT, "nzp-coop:candidate-0123456789ab", "sha256:deadbeef")
        self.assertRegex(prov["git_commit"], r"^[0-9a-f]{40}$")
        self.assertIsInstance(prov["git_dirty"], bool)
        self.assertEqual(prov["image_tag"], "nzp-coop:candidate-0123456789ab")
        self.assertEqual(prov["image_id"], "sha256:deadbeef")
        self.assertTrue(prov["playwright_version"])
        self.assertTrue(prov["node_version"])
        self.assertGreaterEqual(prov["host_cpus"], 1)

    def test_s11_is_registered_in_lanes_and_candidate(self):
        self.assertIn("s11", lanes.BROWSER)
        self.assertIn("s11", lanes.ORDER)
        self.assertIn("s11", lanes.STARTS)
        self.assertEqual(candidate.check_steps(["s11"]), ["s11"])
        sel = lanes.select(["verification/lobby-browsers/s11.mjs"])
        self.assertEqual(sel["integration"], ["s11"])
        self.assertEqual(sel["risk"], "standard")


if __name__ == "__main__":
    unittest.main()
