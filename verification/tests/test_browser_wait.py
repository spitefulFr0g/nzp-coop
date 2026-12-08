"""Runs the browser harness's own unit tests (verification/tests/test_*.mjs) with node --test."""
from __future__ import annotations

import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


class BrowserHarnessUnitTests(unittest.TestCase):
    def test_node_unit_tests_pass(self):
        node = shutil.which("node")
        self.assertIsNotNone(node, "node is needed for the browser harness tests")
        files = sorted(str(p.relative_to(ROOT)) for p in (ROOT / "verification/tests").glob("test_*.mjs"))
        self.assertTrue(files)
        proc = subprocess.run([node, "--test", *files], cwd=ROOT, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, text=True, timeout=120)
        self.assertEqual(proc.returncode, 0, proc.stdout[-4000:])


if __name__ == "__main__":
    unittest.main()
