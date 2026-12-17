"""The release layout: community map pk3s reach the browser files, the game and the release id."""
from __future__ import annotations

import gzip
import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from build import assemble_image as ai

CLIENT = ["default.fmf", "ftewebgl.js", "ftewebgl.wasm", "nzp/game.pk3", "nzp/progs.pk3", "nzportable.ico"]


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class AssembleTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        base = Path(self.temp.name)
        self.cache, self.root = base / "cache", base / "root"
        commit = "c" * 40
        files = []
        for path in CLIENT:
            data = f"client {path}".encode()
            out = self.cache / "client" / commit / path
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_bytes(data)
            files.append({"path": path, "bytes": len(data), "sha256": sha(data)})
        server = self.cache / "server" / "nzportable64"
        server.parent.mkdir(parents=True)
        server.write_bytes(b"server")
        self.game_code = base / "qwprogs.dat"
        self.game_code.write_bytes(b"progs")
        self.pins = {
            "architecture": "x86_64",
            "client": {"commit": commit, "files": files},
            "engine": {"source_reference": "e" * 40, "release_id": 7,
                       "server": {"asset_id": 9, "member": "nzportable64", "member_sha256": sha(b"server")}},
            "game_code": {"commit": "q" * 40, "patches": [], "patched_qwprogs_sha256": sha(b"progs")},
        }

    def tearDown(self):
        self.temp.cleanup()

    def add_maps(self, *maps: tuple[str, bytes]):
        made = []
        for name, data in maps:
            file = f"nzp/map-{name.lower()}.pk3"
            out = self.cache / "maps" / file
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_bytes(data)
            made.append({"name": name, "file": file, "bytes": len(data), "sha256": sha(data), "source_sha256": "0" * 64})
        (self.cache / "maps" / "maps.json").write_text(json.dumps(made))
        self.pins["maps"] = [{"name": name, "sha256": "0" * 64} for name, _ in maps]

    def assemble(self) -> tuple[str, Path]:
        pins = self.root.parent / "pins.json"
        pins.write_text(json.dumps(self.pins))
        self.assertEqual(ai.main(["--pins", str(pins), "--cache", str(self.cache), "--game-code", str(self.game_code),
                                  "--root", str(self.root)]), 0)
        opt = self.root / "opt/nzp"
        return json.loads((opt / "release.json").read_text())["release_id"], opt

    def test_without_maps_the_release_id_and_layout_are_unchanged(self):
        rid, opt = self.assemble()
        self.assertEqual(rid, f"webgl-cccccccc-fte-eeeeeee.qc-{sha(b'progs')[:8]}.r7")
        release = json.loads((opt / "release.json").read_text())
        self.assertEqual(release["map_pk3s"], [])
        listing = json.loads((opt / "releases" / rid / "client" / "client.json").read_text())
        self.assertEqual([f["path"] for f in listing["files"]], ["default.fmf", "nzp/game.pk3", "nzp/progs.pk3"])
        self.assertEqual(listing["maps"], {})

    def test_engine_assets_have_deterministic_gzip_sidecars_outside_manifest(self):
        rid, opt = self.assemble()
        client = opt / "releases" / rid / "client"
        manifest = json.loads((opt / "manifest.json").read_text())
        for name in ("ftewebgl.js", "ftewebgl.wasm"):
            gz = client / f"{name}.gz"
            self.assertTrue(gz.is_file(), name)
            self.assertEqual(gzip.decompress(gz.read_bytes()), (client / name).read_bytes())
            # Sidecars are served transparently by gzip_static and must not be listed as separate routes.
            self.assertNotIn(f"releases/{rid}/client/{name}.gz", manifest["files"])
        # Re-assembling produces byte-identical .gz files (mtime=0).
        first_bytes = (client / "ftewebgl.wasm.gz").read_bytes()
        self.root = self.root.with_name("root2")
        rid2, opt2 = self.assemble()
        self.assertEqual(rid, rid2)
        self.assertEqual((opt2 / "releases" / rid2 / "client" / "ftewebgl.wasm.gz").read_bytes(), first_bytes)

    def test_map_pk3s_are_served_loaded_by_the_game_and_named_in_the_release_id(self):
        self.add_maps(("town", b"town pk3"), ("TR2_Manor", b"manor pk3"))
        rid, opt = self.assemble()
        maps_tag = rid.split(".qc-")[0].rsplit("-maps-", 1)[1]
        self.assertRegex(maps_tag, r"^[0-9a-f]{8}$")
        client = opt / "releases" / rid / "client"
        self.assertEqual((client / "nzp/map-tr2_manor.pk3").read_bytes(), b"manor pk3")
        runtime = opt / "runtime" / "nzp"
        self.assertEqual(str((runtime / "map-town.pk3").readlink()), f"/opt/nzp/releases/{rid}/client/nzp/map-town.pk3")
        release = json.loads((opt / "release.json").read_text())
        self.assertEqual(release["map_pk3s"], [f"/opt/nzp/releases/{rid}/client/nzp/map-town.pk3",
                                               f"/opt/nzp/releases/{rid}/client/nzp/map-tr2_manor.pk3"])
        self.assertEqual([m["name"] for m in release["maps"]], ["town", "TR2_Manor"])
        listing = json.loads((client / "client.json").read_text())
        self.assertEqual([f["path"] for f in listing["files"]],
                         ["default.fmf", "nzp/game.pk3", "nzp/progs.pk3", "nzp/map-town.pk3", "nzp/map-tr2_manor.pk3"])
        self.assertEqual(listing["maps"], {"town": "nzp/map-town.pk3", "TR2_Manor": "nzp/map-tr2_manor.pk3"})
        town = listing["files"][3]
        self.assertEqual((town["bytes"], town["sha256"]), (len(b"town pk3"), sha(b"town pk3")))
        manifest = json.loads((opt / "manifest.json").read_text())
        self.assertIn(f"releases/{rid}/client/nzp/map-town.pk3", manifest["files"])
        self.assertIn(f"releases/{rid}/client/client.json", manifest["files"])
        self.assertEqual(manifest["links"]["nzp/map-town.pk3"], f"/opt/nzp/releases/{rid}/client/nzp/map-town.pk3")

    def test_changing_a_map_changes_the_release_id_the_launcher_caches_under(self):
        self.add_maps(("town", b"town pk3"))
        first, _ = self.assemble()
        self.root = self.root.with_name("root2")
        self.add_maps(("town", b"town pk3 v2"))
        second, _ = self.assemble()
        self.assertNotEqual(first.split(".qc-")[0], second.split(".qc-")[0])

    def test_a_map_pk3_that_does_not_match_its_record_stops_the_build(self):
        self.add_maps(("town", b"town pk3"))
        (self.cache / "maps" / "nzp" / "map-town.pk3").write_bytes(b"tampered")
        pins = self.root.parent / "pins.json"
        pins.write_text(json.dumps(self.pins))
        with self.assertRaisesRegex(ValueError, "map-town.pk3"):
            ai.main(["--pins", str(pins), "--cache", str(self.cache), "--game-code", str(self.game_code), "--root", str(self.root)])

    def test_a_map_built_from_another_download_than_its_pin_stops_the_build(self):
        self.add_maps(("town", b"town pk3"))
        self.pins["maps"] = [{"name": "town", "sha256": "1" * 64}]     # the cache holds source "0" * 64
        pins = self.root.parent / "pins.json"
        pins.write_text(json.dumps(self.pins))
        with self.assertRaisesRegex(ValueError, "pinned"):
            ai.main(["--pins", str(pins), "--cache", str(self.cache), "--game-code", str(self.game_code), "--root", str(self.root)])

    def test_the_built_maps_must_be_the_pinned_ones(self):
        self.add_maps(("town", b"town pk3"))
        self.pins["maps"] = [{"name": "town", "sha256": "0" * 64}, {"name": "derriese", "sha256": "0" * 64}]
        pins = self.root.parent / "pins.json"
        pins.write_text(json.dumps(self.pins))
        with self.assertRaisesRegex(ValueError, "pinned"):
            ai.main(["--pins", str(pins), "--cache", str(self.cache), "--game-code", str(self.game_code), "--root", str(self.root)])


if __name__ == "__main__":
    unittest.main()
