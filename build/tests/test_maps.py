"""Community map pins: download checks and the repack into one pk3 per map."""
from __future__ import annotations

import hashlib
import http.client
import io
import json
import tempfile
import unittest
import zipfile
from pathlib import Path

from build import fetch_artifacts as fa


def zip_bytes(members: dict[str, bytes], *, dirs: tuple[str, ...] = (), symlink: str | None = None) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        for d in dirs:
            archive.writestr(zipfile.ZipInfo(d), b"")
        for name, data in members.items():
            archive.writestr(name, data)
        if symlink:
            info = zipfile.ZipInfo(symlink)
            info.external_attr = 0o120777 << 16
            archive.writestr(info, b"maps/town.bsp")
    return out.getvalue()


def flaky_fail():
    raise TimeoutError("The read operation timed out")


STOCK = {"maps/ndu.bsp", "maps/ndu.txt", "gfx/env/stock_sky.png", "sounds/misc/buy.wav"}


class RepackTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def source(self, members, **kw) -> Path:
        path = self.base / f"src-{len(list(self.base.iterdir()))}.zip"
        path.write_bytes(zip_bytes(members, **kw))
        return path

    def test_game_content_is_kept_and_sources_and_junk_are_dropped(self):
        src = self.source({
            "nzp/maps/tink_HarvestFestival.bsp": b"bsp", "nzp/maps/tink_HarvestFestival.nsz": b"zones",
            "nzp/maps/tink_HarvestFestival.mbox": b"box", "nzp/gfx/menu/custom/tink_HarvestFestival.png": b"png",
            "nzp/models/props/corn.mdl": b"mdl", "nzp/sounds/misc/moo.wav": b"wav", "nzp/tracks/song.ogg": b"ogg",
            "nzp/data/configuration/maps/tink_HarvestFestival.json": b"{}",
            "nzp/HarvestFestival.zip": b"zip", "nzp/harvest_source.zip": b"zip", "nzp/licenses/tink.txt": b"",
            "nzp/gfx/.DS_Store": b"junk", "nzp/readme.txt": b"hi", "nzp/projectfiles/x.map": b"map",
        }, dirs=("nzp/", "nzp/maps/"))
        dest = self.base / "map-tink_harvestfestival.pk3"
        kept = fa.repack_map(src, "tink_HarvestFestival", dest, STOCK)
        with zipfile.ZipFile(dest) as archive:
            names = archive.namelist()
            self.assertEqual(archive.read("maps/tink_HarvestFestival.nsz"), b"zones")
        self.assertEqual(names, sorted([
            "data/configuration/maps/tink_HarvestFestival.json", "gfx/menu/custom/tink_HarvestFestival.png", "maps/tink_HarvestFestival.bsp", "maps/tink_HarvestFestival.mbox",
            "maps/tink_HarvestFestival.nsz", "models/props/corn.mdl", "sounds/misc/moo.wav", "tracks/song.ogg"]))
        self.assertEqual(set(kept), set(names))
        self.assertEqual(kept["tracks/song.ogg"], hashlib.sha256(b"ogg").hexdigest())

    def test_a_partial_nzp_prefix_is_not_stripped(self):
        src = self.source({"maps/town.bsp": b"bsp", "nzp/maps/x.bsp": b"bsp"})
        dest = self.base / "map-town.pk3"
        fa.repack_map(src, "town", dest, STOCK)
        with zipfile.ZipFile(dest) as archive:
            self.assertEqual(archive.namelist(), ["maps/town.bsp"])   # nzp/... is not game content

    def test_the_repack_is_byte_for_byte_reproducible(self):
        members = {"maps/town.bsp": b"bsp" * 1000, "gfx/menu/custom/town.png": b"png", "maps/town.way": b"way"}
        first, second = self.base / "a.pk3", self.base / "b.pk3"
        fa.repack_map(self.source(members), "town", first, STOCK)
        fa.repack_map(self.source(dict(reversed(members.items()))), "town", second, STOCK)
        self.assertEqual(first.read_bytes(), second.read_bytes())

    def test_a_map_may_not_replace_a_stock_file_in_any_letter_case(self):
        for clash in ("gfx/env/stock_sky.png", "Sounds/Misc/BUY.wav", "maps/NDU.txt"):
            src = self.source({"maps/town.bsp": b"bsp", clash: b"mine"})
            with self.assertRaisesRegex(ValueError, "replace the stock"):
                fa.repack_map(src, "town", self.base / "map-town.pk3", STOCK)

    def test_the_pinned_bsp_must_be_there_by_its_exact_name(self):
        for members in ({"maps/other.bsp": b"bsp"}, {"maps/TOWN.bsp": b"bsp"}):
            with self.assertRaisesRegex(ValueError, "maps/town.bsp"):
                fa.repack_map(self.source(members), "town", self.base / "map-town.pk3", STOCK)

    def test_unsafe_members_are_refused(self):
        for kw in ({"members": {"maps/town.bsp": b"bsp", "../evil": b"x"}},
                   {"members": {"maps/town.bsp": b"bsp"}, "symlink": "maps/link.bsp"},
                   {"members": {"maps/town.bsp": b"bsp", "maps/Town.way": b"a", "maps/town.way": b"b"}}):
            with self.assertRaises(ValueError, msg=kw):
                fa.repack_map(self.source(kw["members"], symlink=kw.get("symlink")), "town", self.base / "x.pk3", STOCK)

    def test_maps_may_share_a_file_only_when_its_bytes_are_identical(self):
        same = {"town": {"gfx/env/sky.png": "aa"}, "derriese": {"gfx/env/sky.png": "aa"}}
        fa.check_shared_files(same)
        different = {"town": {"gfx/env/sky.png": "aa"}, "derriese": {"GFX/env/sky.png": "bb"}}
        with self.assertRaisesRegex(ValueError, "town.*derriese|derriese.*town"):
            fa.check_shared_files(different)


class MapPinTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def pin(self, data: bytes, **overrides) -> dict:
        return {"name": "town", "title": "Town", "url": "https://archive.example/town.zip",
                "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest(), **overrides}

    def test_a_cached_archive_is_used_only_when_its_size_and_hash_match(self):
        data = zip_bytes({"maps/town.bsp": b"bsp"})
        pin = self.pin(data)
        cached = fa.map_archive_path(self.base, pin)
        cached.parent.mkdir(parents=True)
        cached.write_bytes(data)
        fetched = []
        self.assertEqual(fa.fetch_map_archive(self.base, pin, fetcher=lambda *a: fetched.append(a)), cached)
        self.assertEqual(fetched, [])
        cached.write_bytes(data + b"x")
        with self.assertRaisesRegex(ValueError, "SHA-256 mismatch"):
            fa.fetch_map_archive(self.base, pin, fetcher=lambda *a: None)

    def test_a_missing_archive_is_fetched_by_its_pinned_url_and_size(self):
        data = zip_bytes({"maps/town.bsp": b"bsp"})
        pin = self.pin(data)
        calls = []

        def fetcher(url, dest, size, digest):
            calls.append((url, size, digest))
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)

        path = fa.fetch_map_archive(self.base, pin, fetcher=fetcher)
        self.assertEqual(calls, [("https://archive.example/town.zip", len(data), pin["sha256"])])
        self.assertEqual(path.read_bytes(), data)

    def test_a_stalled_download_is_tried_again_a_few_times(self):
        data = zip_bytes({"maps/town.bsp": b"bsp"})
        pin = self.pin(data)
        attempts = []

        def flaky(url, dest, size, digest):
            attempts.append(url)
            if len(attempts) < 3:
                raise TimeoutError("The read operation timed out")
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)

        self.assertEqual(fa.fetch_map_archive(self.base, pin, fetcher=flaky).read_bytes(), data)
        self.assertEqual(len(attempts), 3)
        attempts.clear()
        with self.assertRaises(TimeoutError):
            fa.fetch_map_archive(self.base / "other", pin, fetcher=lambda *a: (attempts.append(a), flaky_fail())[1])
        self.assertEqual(len(attempts), fa.MAP_FETCH_ATTEMPTS)

    def test_a_connection_closed_mid_download_is_tried_again(self):
        data = zip_bytes({"maps/town.bsp": b"bsp"})
        attempts = []

        def cut_short(url, dest, size, digest):
            attempts.append(url)
            if len(attempts) == 1:
                raise http.client.IncompleteRead(b"partial", 10)
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)

        self.assertEqual(fa.fetch_map_archive(self.base, self.pin(data), fetcher=cut_short).read_bytes(), data)
        self.assertEqual(len(attempts), 2)

    def test_pins_must_name_a_valid_unique_map_with_an_https_url(self):
        data = b"zip"
        for bad in ({"name": "../x"}, {"name": "a b"}, {"url": "http://archive.example/x.zip"},
                    {"sha256": "abc"}, {"bytes": 0}, {"bytes": "3"}):
            with self.assertRaises(ValueError, msg=bad):
                fa.check_map_pins([self.pin(data, **bad)])
        with self.assertRaisesRegex(ValueError, "twice"):
            fa.check_map_pins([self.pin(data), self.pin(data, name="Town")])
        fa.check_map_pins([self.pin(data), self.pin(data, name="TR2_Manor")])

    def test_build_maps_repacks_every_pin_and_records_what_it_made(self):
        town = zip_bytes({"maps/town.bsp": b"t", "gfx/env/sky.png": b"sky"})
        manor = zip_bytes({"maps/TR2_Manor.bsp": b"m", "gfx/env/sky.png": b"sky"})
        pins = [self.pin(town), self.pin(manor, name="TR2_Manor", title="Croft Manor")]
        for pin, data in zip(pins, (town, manor)):
            path = fa.map_archive_path(self.base, pin)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        stock = self.base / "game.pk3"
        stock.write_bytes(zip_bytes({"maps/ndu.bsp": b"n"}))
        made = fa.build_maps(self.base, pins, stock, fetcher=lambda *a: self.fail("no download expected"))
        self.assertEqual([m["file"] for m in made], ["nzp/map-town.pk3", "nzp/map-tr2_manor.pk3"])
        self.assertEqual([m["name"] for m in made], ["town", "TR2_Manor"])
        for item in made:
            out = self.base / "maps" / item["file"]
            self.assertEqual(item["sha256"], hashlib.sha256(out.read_bytes()).hexdigest())
            self.assertEqual(item["bytes"], out.stat().st_size)
        self.assertEqual(json.loads((self.base / "maps" / "maps.json").read_text()), made)


    def test_no_map_pins_build_no_maps_from_a_clean_cache(self):
        stock = self.base / "game.pk3"
        stock.write_bytes(zip_bytes({"maps/ndu.bsp": b"n"}))
        self.assertEqual(fa.build_maps(self.base / "clean", [], stock, fetcher=lambda *a: self.fail("no download")), [])


class DownloadStoreTests(unittest.TestCase):
    """Downloads kept by their pinned SHA-256 (a Docker cache mount), so a rebuild fetches only new pins."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.data = b"game files"
        self.digest = hashlib.sha256(self.data).hexdigest()
        self.calls = []

    def tearDown(self):
        self.temp.cleanup()

    def fetcher(self, url, dest, size, accept=None):
        self.calls.append((url, size, accept))
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(self.data)

    def test_a_stored_download_is_reused_by_later_builds(self):
        store = fa.DownloadStore(self.base / "downloads", fetcher=self.fetcher)
        store.get("https://example.com/a", self.base / "one" / "a.pk3", len(self.data), self.digest)
        store.get("https://example.com/a", self.base / "two" / "a.pk3", len(self.data), self.digest, accept="x/y")
        self.assertEqual(self.calls, [("https://example.com/a", len(self.data), None)])
        self.assertEqual((self.base / "two" / "a.pk3").read_bytes(), self.data)
        self.assertEqual((self.base / "downloads" / self.digest).read_bytes(), self.data)

    def test_a_damaged_stored_file_is_downloaded_again(self):
        store = fa.DownloadStore(self.base / "downloads", fetcher=self.fetcher)
        (self.base / "downloads").mkdir()
        (self.base / "downloads" / self.digest).write_bytes(b"truncated")
        store.get("https://example.com/a", self.base / "a.pk3", len(self.data), self.digest, accept="x/y")
        self.assertEqual(self.calls, [("https://example.com/a", len(self.data), "x/y")])
        self.assertEqual((self.base / "a.pk3").read_bytes(), self.data)

    def test_a_wrong_download_is_never_kept(self):
        store = fa.DownloadStore(self.base / "downloads", fetcher=self.fetcher)
        self.data = b"wrong file"          # same size, different bytes
        with self.assertRaises(ValueError):
            store.get("https://example.com/a", self.base / "a.pk3", len(self.data), self.digest)
        self.assertEqual(list((self.base / "downloads").iterdir()), [])
        self.assertFalse((self.base / "a.pk3").exists())

    def test_partial_files_left_by_a_killed_build_are_removed(self):
        (self.base / "downloads").mkdir()
        downloads = self.base / "downloads"
        (downloads / (self.digest + ".part")).write_bytes(b"half")
        (downloads / (self.digest + ".part.part")).write_bytes(b"half")
        (downloads / "notes.part").write_bytes(b"not ours")
        (downloads / (self.digest + ".part\n")).write_bytes(b"not ours")
        (downloads / ("a" * 64 + ".part")).mkdir()
        fa.DownloadStore(downloads, fetcher=self.fetcher)
        self.assertEqual(sorted(p.name for p in downloads.iterdir()),
                         sorted(["a" * 64 + ".part", "notes.part", self.digest + ".part\n"]))

    def test_a_copy_cut_short_leaves_nothing_at_the_destination(self):
        store = fa.DownloadStore(self.base / "downloads", fetcher=self.fetcher)
        store.get("https://example.com/a", self.base / "one.pk3", len(self.data), self.digest)

        def disk_full(src, dst):
            Path(dst).write_bytes(b"ga")
            raise OSError(28, "No space left on device")

        original, fa.shutil.copyfile = fa.shutil.copyfile, disk_full
        try:
            with self.assertRaises(OSError):
                store.get("https://example.com/a", self.base / "out" / "a.pk3", len(self.data), self.digest)
        finally:
            fa.shutil.copyfile = original
        self.assertEqual(list((self.base / "out").iterdir()), [])

    def test_without_a_store_a_wrong_download_is_not_put_in_place(self):
        store = fa.DownloadStore(None, fetcher=self.fetcher)
        self.data = b"wrong file"
        with self.assertRaises(ValueError):
            store.get("https://example.com/a", self.base / "out" / "a.pk3", len(self.data), self.digest)
        self.assertEqual(list((self.base / "out").iterdir()), [])

    def test_without_a_store_every_download_goes_straight_to_its_place(self):
        store = fa.DownloadStore(None, fetcher=self.fetcher)
        store.get("https://example.com/a", self.base / "a.pk3", len(self.data), self.digest)
        store.get("https://example.com/a", self.base / "b.pk3", len(self.data), self.digest)
        self.assertEqual(len(self.calls), 2)

    def test_the_image_build_keeps_its_downloads_in_a_cache_mount(self):
        dockerfile = (Path(fa.__file__).resolve().parents[1] / "Dockerfile").read_text()
        fetch_run = dockerfile[dockerfile.index("FROM ${DEBIAN_IMAGE} AS fetch"):dockerfile.index("AS gamecode")]
        self.assertIn("--mount=type=cache,id=nzp-downloads,target=/downloads", fetch_run)
        self.assertIn("--downloads /downloads", fetch_run)


class RepoPinTests(unittest.TestCase):
    def test_the_repository_pins_the_five_community_maps(self):
        pins = json.loads((Path(fa.__file__).resolve().parents[1] / "pins/artifacts.json").read_text())
        maps = pins["maps"]
        fa.check_map_pins(maps)
        self.assertEqual([m["name"] for m in maps],
                         ["nzp_kinodertoten", "town", "derriese", "tink_HarvestFestival", "TR2_Manor"])
        self.assertTrue(all(m["source"].startswith("https://github.com/nzp-team/nzportable/discussions/") for m in maps))


if __name__ == "__main__":
    unittest.main()
