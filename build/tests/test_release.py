"""Installation files and the 24-map release gate."""
import unittest
from pathlib import Path

from build.release import check_maps, compose_file


class ReleaseTests(unittest.TestCase):
    def test_compose_uses_only_the_supplied_image_and_keeps_settings(self):
        template = (Path(__file__).resolve().parents[2] / "compose.yaml").read_text()
        digest = "example.com/nzp@sha256:" + "a" * 64
        for image, offline in [(digest, False), ("nzp-coop:v1.2.3", True)]:
            with self.subTest(image=image):
                result = compose_file(template, image, offline=offline)
                self.assertNotIn("build:", result)
                self.assertNotIn("--build", result)
                self.assertNotIn("NZP_IMAGE", result)
                self.assertIn(f"    image: {image}\n", result)
                self.assertEqual("pull_policy: never" in result, offline)
                self.assertTrue(result.endswith(template[template.index("    platform:"):]))

    def test_missing_community_map_cannot_pass_with_24_other_maps(self):
        community = {"nzp_kinodertoten", "town", "derriese", "tink_HarvestFestival", "TR2_Manor"}
        stock = {f"map_{i}" for i in range(19)}
        check_maps(stock | community)
        for names in [stock, stock | community | {"extra"}, stock | (community - {"town"}) | {"other"}]:
            with self.subTest(names=names), self.assertRaisesRegex(ValueError, "24"):
                check_maps(names)
