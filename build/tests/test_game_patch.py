"""Regression checks for the QuakeC server patch (game/game-over.patch)."""
from __future__ import annotations

import json
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PATCH = ROOT / "game/game-over.patch"
PINS = ROOT / "pins/artifacts.json"


class GamePatchTests(unittest.TestCase):
    def test_empty_server_restart_runs_immediately_on_last_disconnect_under_fte(self):
        patch = PATCH.read_text()
        self.assertIn("diff --git a/source/server/player/player_core.qc b/source/server/player/player_core.qc", patch)
        # Extract only the player_core.qc diff section.
        section = patch.split("diff --git a/source/server/player/player_core.qc b/source/server/player/player_core.qc", 1)[1]
        section = section.split("\ndiff --git ", 1)[0]
        self.assertIn('-\tbprint(PRINT_HIGH, "[INFO]: Issuing server restart as player is connecting to an empty server.\\n");', section)
        self.assertIn('+\tbprint(PRINT_HIGH, "[INFO]: Restarting empty server.\\n");', section)
        self.assertIn("+#ifdef FTE", section)
        self.assertIn("+		RestartDedicatedServer();", section)
        self.assertIn("+#else", section)
        self.assertIn("+#endif // FTE", section)

    def test_pins_name_game_over_patch_and_valid_sha256(self):
        pins = json.loads(PINS.read_text())["game_code"]
        self.assertEqual(pins["patches"], ["game/game-over.patch"])
        self.assertRegex(pins["patched_qwprogs_sha256"], re.compile(r"^[0-9a-f]{64}$"))


if __name__ == "__main__":
    unittest.main()
