from __future__ import annotations

import json
import os
import subprocess
import tempfile
import time
import unittest
import zipfile
from pathlib import Path

from web.admin import create_app as create_admin_app
from web.auth import read_game_status
from web.maps import available_maps, map_image, read_choice, write_choice
from web.tests.test_apps import OWNER_ORIGIN, PLAYER_ORIGIN, FakeControl, csrf_from, sign_in_owner

ROOT = Path(__file__).resolve().parents[2]
PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 32


def make_pk3(path: Path) -> None:
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("maps/ndu.bsp", b"bsp")
        archive.writestr("maps/ndu.txt", "Nacht der Untoten\nDesolate bunker on a Ge-\nrman airfield.\n \n \n \n \n \n \nNZ:P Team\n1\n1\n")
        archive.writestr("gfx/menu/custom/NDU.png", PNG)  # case differs from the map name
        archive.writestr("maps/4all.bsp", b"bsp")
        archive.writestr("maps/4all.txt", "F4ll\nBring the fight\nto their turf.\n")
        archive.writestr("maps/fake.bsp", b"bsp")
        archive.writestr("gfx/menu/custom/fake.png", b"<svg onload=alert(1)>")  # not a PNG
        archive.writestr("maps/Bad Name.bsp", b"bsp")
        archive.writestr("maps/notes.txt", "no bsp, so not a map")


def make_map_pk3(path: Path) -> None:
    """A community map pk3: a mixed-case map, plus names that clash with the stock pk3."""
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("maps/TR2_Manor.bsp", b"bsp")
        archive.writestr("maps/TR2_Manor.txt", "Croft Manor\nA mansion\nwith zombies.\n \n \n \n \n \n \nMap by Fomx\n1\n1\n")
        archive.writestr("gfx/menu/custom/tr2_manor.png", PNG)  # case differs from the map name
        archive.writestr("maps/4all.bsp", b"other bsp")
        archive.writestr("maps/4all.txt", "Impostor\n")
        archive.writestr("maps/NDU.bsp", b"other bsp")  # differs from the stock ndu only by case
        archive.writestr("maps/Town.bsp", b"bsp")
        archive.writestr("maps/Town.txt", "Town\n")


class MapCatalogueTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.pk3 = Path(self.temp.name) / "game.pk3"
        make_pk3(self.pk3)

    def tearDown(self):
        self.temp.cleanup()

    def test_maps_come_from_the_pk3_with_titles_and_pictures(self):
        maps = available_maps(str(self.pk3))
        self.assertEqual([m.name for m in maps], ["ndu", "4all", "fake"])  # default first, then by title
        ndu = maps[0]
        self.assertEqual((ndu.title, ndu.author), ("Nacht der Untoten", "NZ:P Team"))
        self.assertEqual(ndu.description, "Desolate bunker on a German airfield.")
        self.assertEqual(maps[1].title, "F4ll")
        self.assertEqual(maps[2].title, "fake")  # no .txt: the name stands in
        self.assertEqual(map_image(str(self.pk3), "ndu"), PNG)
        self.assertIsNone(map_image(str(self.pk3), "4all"))
        self.assertIsNone(map_image(str(self.pk3), "fake"))
        self.assertIsNone(map_image(str(self.pk3), "../ndu"))

    def test_map_pk3s_join_the_catalogue_and_the_stock_pk3_wins_clashes(self):
        extra = Path(self.temp.name) / "map-extra.pk3"
        make_map_pk3(extra)
        pk3s = os.pathsep.join([str(self.pk3), str(extra)])
        maps = available_maps(pk3s)
        self.assertEqual([m.name for m in maps], ["ndu", "TR2_Manor", "4all", "fake", "Town"])
        manor = maps[1]
        self.assertEqual((manor.title, manor.author, manor.description), ("Croft Manor", "Map by Fomx", "A mansion with zombies."))
        self.assertEqual(maps[2].title, "F4ll")  # the stock 4all, not the map pk3's
        self.assertEqual(map_image(pk3s, "TR2_Manor"), PNG)
        self.assertEqual(map_image(pk3s, "ndu"), PNG)
        self.assertIsNone(map_image(pk3s, "tr2_manor"))  # names are exact
        self.assertIsNone(map_image(pk3s, "NDU"))

    def test_an_unreadable_map_pk3_does_not_hide_the_others(self):
        broken = Path(self.temp.name) / "map-broken.pk3"
        broken.write_bytes(b"not a zip")
        extra = Path(self.temp.name) / "map-extra.pk3"
        make_map_pk3(extra)
        pk3s = os.pathsep.join([str(self.pk3), str(broken), str(Path(self.temp.name) / "gone.pk3"), str(extra)])
        self.assertEqual([m.name for m in available_maps(pk3s)], ["ndu", "TR2_Manor", "4all", "fake", "Town"])

    def test_unreadable_pk3_gives_no_maps(self):
        self.assertEqual(available_maps(str(Path(self.temp.name) / "missing.pk3")), ())
        broken = Path(self.temp.name) / "broken.pk3"
        broken.write_bytes(b"not a zip")
        self.assertEqual(available_maps(str(broken)), ())

    def test_choice_round_trip_and_bad_values_fall_back_to_ndu(self):
        choice = Path(self.temp.name) / "map"
        self.assertEqual(read_choice(str(choice)), "ndu")
        write_choice(str(choice), "4all")
        self.assertEqual(read_choice(str(choice)), "4all")
        self.assertEqual(choice.stat().st_mode & 0o777, 0o640)
        with self.assertRaises(ValueError):
            write_choice(str(choice), "+exec evil")
        write_choice(str(choice), "TR2_Manor")
        self.assertEqual(read_choice(str(choice)), "TR2_Manor")
        for bad in ("Bad Name", "a" * 33, "town/../x", ""):
            with self.assertRaises(ValueError):
                write_choice(str(choice), bad)
        choice.write_text("../../etc\n")
        self.assertEqual(read_choice(str(choice)), "ndu")
        self.assertEqual([p.name for p in Path(self.temp.name).iterdir() if p.name.startswith(".map-")], [])


class StatusMapTests(unittest.TestCase):
    def test_ready_status_names_the_running_map(self):
        with tempfile.TemporaryDirectory() as temp:
            evidence = Path(temp) / "readiness.json"
            show = lambda: {"ActiveState": "active", "InvocationID": "inv", "Result": "success"}
            record = {"state": "ready", "invocation_id": "inv", "updated": time.time(),
                      "map_loaded": True, "fteqw_upgrade": True, "map": "lexi_temple", "map_title": "Temple"}
            evidence.write_text(json.dumps(record))
            status = read_game_status("r1", str(evidence), show)
            self.assertEqual((status["map"], status["map_title"]), ("lexi_temple", "Temple"))
            evidence.write_text(json.dumps({**record, "map": "TR2_Manor", "map_title": "Croft Manor"}))
            self.assertEqual(read_game_status("r1", str(evidence), show)["map"], "TR2_Manor")
            evidence.write_text(json.dumps({**record, "map": "<b>"}))
            self.assertNotIn("map", read_game_status("r1", str(evidence), show))


class AdminMapPickerTests(unittest.TestCase):
    ORIGIN = OWNER_ORIGIN

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        base = Path(self.temp.name)
        make_pk3(base / "game.pk3")
        make_map_pk3(base / "map-extra.pk3")
        self.choice = base / "map"
        self.active = "active"
        self.control = FakeControl()
        self.app = create_admin_app({
            "TESTING": True,
            "SECRET_KEY": "test-admin-secret-maps",
            "OWNER_ORIGINS": (OWNER_ORIGIN,),
            "GAME_STATE": lambda: {"ActiveState": self.active, "InvocationID": "inv", "Result": "success"},
            "CONTROL": self.control,
            "READINESS_FILE": str(base / "missing.json"),
            "MAPS_PK3": os.pathsep.join([str(base / "game.pk3"), str(base / "map-extra.pk3")]),
            "MAP_CHOICE_FILE": str(self.choice),
        })
        self.client = self.app.test_client()
        sign_in_owner(self.app, self.client)

    def tearDown(self):
        self.temp.cleanup()

    @property
    def actions(self):
        return self.control.commands()

    def headers(self, **extra):
        return dict(extra)

    def post_map(self, name, **extra):
        csrf = csrf_from(self.client.get("/").get_data(as_text=True))
        return self.client.post("/api/map", data={"csrf_token": csrf, "map": name}, headers=self.headers(**{"Origin": self.ORIGIN, **extra}))

    def test_dashboard_lists_maps_with_pictures_and_the_current_choice(self):
        page = self.client.get("/", headers=self.headers()).get_data(as_text=True)
        self.assertIn('value="ndu" data-title="Nacht der Untoten" checked', page)
        self.assertIn('<img src="/maps/ndu.png"', page)
        self.assertIn("F4ll", page)
        self.assertIn("No picture", page)
        self.assertIn('<link rel="stylesheet" href="/admin.css">', page)
        # The grid lives in a collapsed full-screen picker with its own confirm button.
        self.assertIn('<details class="map-picker" id="map-picker"><summary class="choose-button">Choose map</summary>', page)
        self.assertLess(page.index("<summary"), page.index('class="map-grid"'))
        self.assertLess(page.index('class="map-grid"'), page.index('id="map-confirm"'))
        self.assertIn('<p class="map-current-title">Nacht der Untoten', page)
        # Password sits right under the Start/Stop controls, above the map list.
        self.assertLess(page.index('action="/api/stop"'), page.index("<h2>Player password</h2>"))
        self.assertLess(page.index("<h2>Player password</h2>"), page.index('id="maps-title"'))

    def test_switching_while_running_saves_and_restarts(self):
        response = self.post_map("4all")
        self.assertEqual(response.status_code, 200)
        self.assertIn("Switched to F4ll", response.get_data(as_text=True))
        self.assertEqual(read_choice(str(self.choice)), "4all")
        self.assertEqual(self.actions, ["restart"])

    def test_a_mixed_case_community_map_can_be_chosen_and_pictured(self):
        page = self.client.get("/", headers=self.headers()).get_data(as_text=True)
        self.assertIn('value="TR2_Manor" data-title="Croft Manor"', page)
        self.assertIn('<img src="/maps/TR2_Manor.png"', page)
        response = self.post_map("TR2_Manor")
        self.assertEqual(response.status_code, 200)
        self.assertIn("Switched to Croft Manor", response.get_data(as_text=True))
        self.assertEqual(read_choice(str(self.choice)), "TR2_Manor")
        image = self.client.get("/maps/TR2_Manor.png", headers=self.headers())
        self.assertEqual((image.status_code, image.data), (200, PNG))
        self.assertEqual(self.post_map("tr2_manor").status_code, 400)

    def test_switching_while_stopped_only_saves(self):
        self.active = "inactive"
        self.assertIn("when you press Start", self.post_map("4all").get_data(as_text=True))
        self.assertEqual(self.actions, [])
        self.assertEqual(read_choice(str(self.choice)), "4all")

    def test_restart_failure_is_reported(self):
        self.control.replies["restart"] = {"ok": False, "error": "start-limit-hit"}
        response = self.post_map("4all")
        self.assertEqual(response.status_code, 503)
        self.assertIn("did not restart", response.get_data(as_text=True))

    def test_unknown_map_bad_csrf_or_origin_change_nothing(self):
        self.assertEqual(self.post_map("missing").status_code, 400)
        self.assertEqual(self.post_map("Bad Name").status_code, 400)
        self.assertEqual(self.post_map("4all", Origin=PLAYER_ORIGIN).status_code, 403)
        self.assertEqual(self.client.post("/api/map", data={"map": "4all"}, headers=self.headers(Origin=self.ORIGIN)).status_code, 403)
        self.assertEqual(self.client.get("/api/map", headers=self.headers()).status_code, 405)
        self.assertFalse(self.choice.exists())
        self.assertEqual(self.actions, [])

    def test_pictures_are_owner_only_png_and_cacheable(self):
        response = self.client.get("/maps/ndu.png", headers=self.headers())
        self.assertEqual((response.status_code, response.mimetype, response.data), (200, "image/png", PNG))
        self.assertEqual(response.headers["Cache-Control"], "private, max-age=3600")
        self.assertEqual(response.headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(self.app.test_client().get("/maps/ndu.png").status_code, 401)
        for path in ("/maps/fake.png", "/maps/4all.png", "/maps/missing.png", "/maps/..%2Fndu.png"):
            response = self.client.get(path, headers=self.headers())
            self.assertEqual(response.status_code, 404, path)
            self.assertEqual(response.headers["Cache-Control"], "no-store")

    def test_csp_allows_only_own_images_and_styles(self):
        csp = self.client.get("/", headers=self.headers()).headers["Content-Security-Policy"]
        self.assertIn("img-src 'self'", csp)
        self.assertIn("style-src 'self'", csp)
        css = self.client.get("/admin.css", headers=self.headers())
        self.assertEqual((css.status_code, css.mimetype), (200, "text/css"))
        css.close()


if __name__ == "__main__":
    unittest.main()
