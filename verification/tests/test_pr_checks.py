"""Fast PR checks workflow config and runner tests (verification/pr_checks.py)."""
from __future__ import annotations

import json
import re
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import yaml

from verification import lanes

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW_PATH = ROOT / ".github/workflows/pr-checks.yml"
SHA_REF_RE = re.compile(r"^[^@\s]+@[0-9a-f]{40}$")


class WorkflowConfigTests(unittest.TestCase):
    def _load_workflow(self) -> tuple[str, dict]:
        self.assertTrue(WORKFLOW_PATH.is_file(), f"missing workflow file: {WORKFLOW_PATH}")
        raw = WORKFLOW_PATH.read_text(encoding="utf-8")
        data = yaml.safe_load(raw)
        self.assertIsInstance(data, dict)
        return raw, data

    def test_uses_pull_request_only_and_read_only_permissions(self):
        _, data = self._load_workflow()
        # PyYAML 1.1 parses bare `on:` as boolean True.
        triggers = data.get("on", data.get(True))
        self.assertIsInstance(triggers, dict)
        self.assertIn("pull_request", triggers)
        self.assertNotIn("pull_request_target", triggers)
        self.assertEqual(data.get("permissions"), {"contents": "read"})
        for job_name, job in data.get("jobs", {}).items():
            if "permissions" in job:
                self.assertEqual(job["permissions"], {"contents": "read"}, job_name)

    def test_pins_trusted_actions_with_safe_checkout_and_no_secrets_or_artifacts(self):
        raw, data = self._load_workflow()
        self.assertNotIn("secrets.", raw)
        self.assertNotIn("upload-artifact", raw)
        self.assertNotIn("self-hosted", raw)
        self.assertIsInstance(data.get("concurrency"), dict)
        self.assertTrue(data["concurrency"].get("cancel-in-progress"))

        jobs = data.get("jobs", {})
        self.assertTrue(jobs)
        checkout_seen = False
        for job_name, job in jobs.items():
            self.assertEqual(job.get("runs-on"), "ubuntu-latest", job_name)
            self.assertIsInstance(job.get("timeout-minutes"), int, job_name)
            self.assertLessEqual(job["timeout-minutes"], 15, job_name)
            for step in job.get("steps", []):
                if "uses" in step:
                    uses = step["uses"]
                    self.assertRegex(uses, SHA_REF_RE, f"action must be pinned to 40-hex SHA: {uses}")
                    if uses.startswith("actions/checkout@"):
                        checkout_seen = True
                        with_cfg = step.get("with", {})
                        self.assertIs(with_cfg.get("persist-credentials"), False)
                        self.assertEqual(with_cfg.get("fetch-depth"), 0)
                if "run" in step:
                    self.assertNotIn("${{", step["run"],
                                     "do not interpolate GitHub expressions directly in run scripts; pass via env")
        self.assertTrue(checkout_seen, "workflow must include actions/checkout")


class PrChecksRunnerTests(unittest.TestCase):
    def test_validates_base_sha_strictly(self):
        from verification import pr_checks

        valid = "49bed278ce1369cdfa1f28636f164bc9b32381bd"
        self.assertEqual(pr_checks.validate_commit_sha(valid), valid)
        self.assertEqual(pr_checks.validate_commit_sha(valid.upper()), valid)
        for bad in ("", "main", "49bed27", "--output=/tmp/x", valid + ";id", valid + "\n", "g" * 40):
            with self.assertRaises(ValueError, msg=repr(bad)):
                pr_checks.validate_commit_sha(bad)

    def test_lanes_recognizes_pr_checks_runner_as_high_risk_ci_policy(self):
        sel = lanes.select(["verification/pr_checks.py"])
        self.assertEqual(sel["risk"], "high")
        self.assertEqual(sel["unknown"], [])
        self.assertEqual(sel["unit"], ["build", "supervisor", "verification", "web"])
        self.assertEqual(sel["static"], ["node-check", "py-compile"])
        self.assertTrue(sel["compose"])
        self.assertFalse(sel["image"])
        self.assertEqual(sel["integration"], [])

    def test_plan_for_docs_only_skips_flask_and_heavy_lanes(self):
        from verification import pr_checks

        with tempfile.TemporaryDirectory() as temp:
            gh_out = Path(temp) / "github_output"
            with mock.patch("sys.stdout") as fake_out:
                code = pr_checks.main(["plan", "--paths", "README.md", "docs/verification.md",
                                       "--github-output", str(gh_out)])
            self.assertEqual(code, 0)
            payload = json.loads("".join(call.args[0] for call in fake_out.write.call_args_list))
            self.assertTrue(payload["selection"]["docs_only"])
            self.assertFalse(payload["needs_flask"])
            self.assertEqual(payload["fast_steps"], [])
            self.assertEqual(payload["not_run"], {})
            self.assertIn("needs_flask=false\n", gh_out.read_text(encoding="utf-8"))

    def test_plan_for_web_change_requests_flask_and_lists_not_run_lanes(self):
        from verification import pr_checks

        with tempfile.TemporaryDirectory() as temp:
            gh_out = Path(temp) / "github_output"
            with mock.patch("sys.stdout") as fake_out:
                code = pr_checks.main(["plan", "--paths", "web/admin.py", "--github-output", str(gh_out)])
            self.assertEqual(code, 0)
            payload = json.loads("".join(call.args[0] for call in fake_out.write.call_args_list))
            self.assertTrue(payload["needs_flask"])
            self.assertEqual(payload["fast_steps"], ["unit:supervisor", "unit:web"])
            self.assertIn("image", payload["not_run"])
            self.assertIn("integration", payload["not_run"])
            self.assertEqual(payload["not_run"]["integration"]["steps"], ["owner", "screenshots"])
            self.assertIn("needs_flask=true\n", gh_out.read_text(encoding="utf-8"))

    def test_run_executes_selected_fast_and_compose_checks_and_reports_not_run_honestly(self):
        from verification import pr_checks

        ran = []
        def fake_measure(step, argv, **extra):
            ran.append((step, argv))
            return {"kind": "measured", "step": step, "command": argv, "exit": 0, "elapsed_s": 0.1, "attempt": 1}

        with tempfile.TemporaryDirectory() as temp:
            summary_md = Path(temp) / "summary.md"
            with mock.patch.object(lanes, "measure", side_effect=fake_measure), \
                 mock.patch("sys.stdout") as fake_out:
                code = pr_checks.main(["run", "--paths", ".github/workflows/pr-checks.yml",
                                       "--summary-md", str(summary_md)])
            self.assertEqual(code, 0)
            payload = json.loads("".join(call.args[0] for call in fake_out.write.call_args_list))
            steps = [r["step"] for r in payload["executed"]]
            self.assertIn("unit:build", steps)
            self.assertIn("unit:supervisor", steps)
            self.assertIn("unit:verification", steps)
            self.assertIn("unit:web", steps)
            self.assertIn("static:py-compile", steps)
            self.assertTrue(any(s.startswith("static:node-check:") for s in steps))
            self.assertIn("compose:config", steps)
            self.assertIn("compose:env-example", steps)
            self.assertFalse(payload["complete"])
            self.assertEqual(payload["not_run"]["image"]["status"], "not_run")
            self.assertEqual(payload["not_run"]["integration"]["status"], "not_run")
            md = summary_md.read_text(encoding="utf-8")
            self.assertIn("NOT RUN", md)
            self.assertIn("Fast PR checks", md)

    def test_run_propagates_failure_from_any_executed_check(self):
        from verification import pr_checks

        def fake_measure(step, argv, **extra):
            exit_code = 1 if step == "compose:env-example" else 0
            return {"kind": "measured", "step": step, "command": argv, "exit": exit_code,
                    "elapsed_s": 0.1, "attempt": 1}

        with mock.patch.object(lanes, "measure", side_effect=fake_measure), \
             mock.patch("sys.stdout") as fake_out:
            code = pr_checks.main(["run", "--paths", "compose.yaml"])
        self.assertEqual(code, 1)
        payload = json.loads("".join(call.args[0] for call in fake_out.write.call_args_list))
        self.assertFalse(payload["complete"])

    def test_base_sha_diff_uses_two_dot_range_on_real_git_repo(self):
        from verification import pr_checks

        with tempfile.TemporaryDirectory() as temp:
            repo = Path(temp)
            git = lambda *a: subprocess.run(["git", "-C", str(repo), *a], check=True,
                                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True).stdout.strip()
            git("init", "-q")
            git("config", "user.email", "test@example.com")
            git("config", "user.name", "Test")
            (repo / "README.md").write_text("base\n")
            git("add", ".")
            git("commit", "-q", "-m", "base")
            base_sha = git("rev-parse", "HEAD")
            (repo / "README.md").write_text("updated\n")
            git("add", ".")
            git("commit", "-q", "-m", "pr")

            changes = pr_checks.changes_for_base_sha(base_sha, root=repo)
            self.assertEqual([(c.status, c.path) for c in changes], [("M", "README.md")])


if __name__ == "__main__":
    unittest.main()
