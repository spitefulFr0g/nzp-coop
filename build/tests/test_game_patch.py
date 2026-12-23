"""Regression checks for the QuakeC server patch (game/game-over.patch)."""
from __future__ import annotations

import json
import re
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from build import build_game_code as bgc

ROOT = Path(__file__).resolve().parents[2]
PATCH = ROOT / "game/game-over.patch"
EIGHT_PATCH = ROOT / "game/eight-player.patch"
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

    def test_pins_name_patches_and_valid_server_and_client_sha256s(self):
        pins = json.loads(PINS.read_text())["game_code"]
        self.assertEqual(pins["patches"], ["game/game-over.patch", "game/eight-player.patch", "game/world-progress.patch"])
        self.assertRegex(pins["patched_qwprogs_sha256"], re.compile(r"^[0-9a-f]{64}$"))
        self.assertRegex(pins["stock_csprogs_sha256"], re.compile(r"^[0-9a-f]{64}$"))
        self.assertRegex(pins["patched_csprogs_sha256"], re.compile(r"^[0-9a-f]{64}$"))

    def test_eight_player_patch_fixes_spawns_join_line_teleporter_and_hud(self):
        patch = EIGHT_PATCH.read_text()
        spawns_sec = patch.split("diff --git a/source/server/player/spawn_points.qc b/source/server/player/spawn_points.qc", 1)[1].split("\ndiff --git ", 1)[0]
        self.assertIn("+#define SPAWN_PLR_LEGACY    8", spawns_sec)
        self.assertIn("+        Spawns_DropToFloor(spawn_points[SPAWN_PLR_LEGACY]);", spawns_sec)

        player_sec = patch.split("diff --git a/source/server/player/player_core.qc b/source/server/player/player_core.qc", 1)[1].split("\ndiff --git ", 1)[0]
        self.assertIn("-\twhile(!found_viable_spawn)", player_sec)
        self.assertIn("ents_in_spawn_range != self", player_sec)
        self.assertIn("rounds == 1", player_sec)

        defs_sec = patch.split("diff --git a/source/server/defs/custom.qc b/source/server/defs/custom.qc", 1)[1].split("\ndiff --git ", 1)[0]
        self.assertIn("+.entity entities[8];", defs_sec)

        tp_sec = patch.split("diff --git a/source/server/entities/teleporter.qc b/source/server/entities/teleporter.qc", 1)[1].split("\ndiff --git ", 1)[0]
        self.assertIn("i < 8", tp_sec)
        self.assertIn("case 4:", tp_sec)
        self.assertIn("'56 0 0'", tp_sec)
        self.assertIn("case 7:", tp_sec)
        self.assertIn("'0 -56 0'", tp_sec)
        self.assertIn("Teleporter_ResolveDestination", tp_sec)
        self.assertIn("trace_startsolid", tp_sec)

        hud_sec = patch.split("diff --git a/source/client/hud.qc b/source/client/hud.qc", 1)[1].split("\ndiff --git ", 1)[0]
        self.assertIn("for (int i = 0; i < 8; i = i + 1)", hud_sec)
        self.assertIn("for (float i = 7; i >= 0; i = i - 1)", hud_sec)
        self.assertIn("findfloat(world, playernum, player_index + 1)", hud_sec)

        cmain_sec = patch.split("diff --git a/source/client/main.qc b/source/client/main.qc", 1)[1].split("\ndiff --git ", 1)[0]
        self.assertIn("MAX_REVIVE_ICONS", cmain_sec)

        chat_sec = patch.split("diff --git a/source/client/chat.qc b/source/client/chat.qc", 1)[1].split("\ndiff --git ", 1)[0]
        self.assertIn("case 5:", chat_sec)
        self.assertIn("case 8:", chat_sec)

    def test_build_game_code_verifies_both_hashes_before_writing_and_normalizes_date(self):
        stock = b"hdr Compiled [2024/01/02] body"
        built = b"hdr Compiled [2026/12/20] body"
        self.assertEqual(bgc._apply_stock_date(built, stock), stock)

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            pk3 = base / "progs.pk3"
            with zipfile.ZipFile(pk3, "w") as zf:
                zf.writestr("qwprogs.dat", b"stock-ssqc")
                zf.writestr("csprogs.dat", b"stock-csqc")
            pins = base / "pins.json"
            pins.write_text(json.dumps({
                "game_code": {
                    "patches": [],
                    "patched_qwprogs_sha256": bgc.sha256(b"built-ssqc"),
                    "patched_csprogs_sha256": bgc.sha256(b"expected-csqc"),
                }
            }))
            out_srv = base / "out/qwprogs.dat"
            out_cli = base / "out/csprogs.dat"
            argv = [
                "build_game_code.py", "--progs-pk3", str(pk3),
                "--output", str(out_srv), "--client-output", str(out_cli),
                "--pins", str(pins), "--cache", str(base / "cache"),
            ]
            with mock.patch.object(bgc, "build", return_value=(b"built-ssqc", b"wrong-csqc")), \
                 mock.patch("sys.argv", argv):
                with self.assertRaisesRegex(bgc.BuildStop, "patched csprogs.dat"):
                    bgc.main()
            self.assertFalse(out_srv.exists(), "qwprogs.dat must not be written if csprogs.dat fails hash check")
            self.assertFalse(out_cli.exists())


if __name__ == "__main__":
    unittest.main()
