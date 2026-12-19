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

    def test_relink_zombies_guards_setmodel_and_avoids_double_limb_relinks(self):
        patch = PATCH.read_text()
        self.assertIn("diff --git a/source/server/main.qc b/source/server/main.qc", patch)
        section = patch.split("diff --git a/source/server/main.qc b/source/server/main.qc", 1)[1]
        section = section.split("\ndiff --git ", 1)[0]
        # Intact zombies must only clear limb models when set and only set body model on change.
        self.assertIn("if (ent.larm.modelindex)", section)
        self.assertIn("if (ent.rarm.modelindex)", section)
        self.assertIn("if (ent.head.modelindex)", section)
        self.assertIn("if (ent.model != want_full)", section)
        # Gibbed zombies must fix the tautology and only call setmodel when the model differs.
        self.assertIn("if (ent.model != want_body)", section)
        # Limb hitboxes must not call both setorigin and setsize unconditionally every tick.
        self.assertIn("-\t\t\t\tsetorigin (ent2, ent.origin);", section)
        self.assertIn("+\t\t\t\tfloat moved = (ent2.origin != ent.origin);", section)
        self.assertIn("+\t\t\t\tif (moved || ent2.mins != min || ent2.maxs != max)", section)

    def test_rounds_change_multicasts_only_on_change_and_syncs_on_spawn(self):
        patch = PATCH.read_text()
        self.assertIn("diff --git a/source/server/rounds.qc b/source/server/rounds.qc", patch)
        rounds_sec = patch.split("diff --git a/source/server/rounds.qc b/source/server/rounds.qc", 1)[1].split("\ndiff --git ", 1)[0]
        self.assertIn("+	if (rounds_change != last_rounds_change) {", rounds_sec)
        self.assertIn("+		last_rounds_change = rounds_change;", rounds_sec)
        self.assertIn("diff --git a/source/server/clientfuncs.qc b/source/server/clientfuncs.qc", patch)
        cf_sec = patch.split("diff --git a/source/server/clientfuncs.qc b/source/server/clientfuncs.qc", 1)[1].split("\ndiff --git ", 1)[0]
        self.assertIn("MULTICAST_ALL_R", cf_sec)
        self.assertIn("void(entity client, float val) SetRoundsChangeOne =", cf_sec)
        self.assertIn("MULTICAST_ONE_R", cf_sec)
        player_sec = patch.split("diff --git a/source/server/player/player_core.qc b/source/server/player/player_core.qc", 1)[1].split("\ndiff --git ", 1)[0]
        self.assertIn("+	SetRoundsChangeOne(self, rounds_change);", player_sec)
        main_sec = patch.split("diff --git a/source/server/main.qc b/source/server/main.qc", 1)[1].split("\ndiff --git ", 1)[0]
        self.assertIn("void() worldspawn =", main_sec)
        self.assertIn("+\tlast_rounds_change = -1;", main_sec)
        self.assertIn("+\tSetRoundsChangeOne(self, rounds_change);", main_sec)

    def test_firetrace_hoists_aim_and_enemy_bbox_toggles_outside_pellet_loop(self):
        patch = PATCH.read_text()
        self.assertIn("diff --git a/source/server/weapons/weapon_core.qc b/source/server/weapons/weapon_core.qc", patch)
        sec = patch.split("diff --git a/source/server/weapons/weapon_core.qc b/source/server/weapons/weapon_core.qc", 1)[1].split("\ndiff --git ", 1)[0]
        self.assertIn("+\tvector base_dir = aim (self, 0) * 2048;", sec)
        self.assertIn("+\tif (shotcount > 0)", sec)
        self.assertIn("+\t\tAI_SetAllEnemiesBBOX();", sec)
        self.assertIn("+\t\tAI_RevertEnemySolidState();", sec)
        self.assertIn("MOVE_HITMODEL | MOVE_LAGGED", sec)

    def test_pins_name_game_over_patch_and_valid_sha256(self):
        pins = json.loads(PINS.read_text())["game_code"]
        self.assertEqual(pins["patches"], ["game/game-over.patch"])
        self.assertRegex(pins["patched_qwprogs_sha256"], re.compile(r"^[0-9a-f]{64}$"))


if __name__ == "__main__":
    unittest.main()
