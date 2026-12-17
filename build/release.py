"""Check the image inside Docker or render a standalone Compose file on the host."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path


def check_maps(names: set[str]) -> None:
    community = {"nzp_kinodertoten", "town", "derriese", "tink_HarvestFestival", "TR2_Manor"}
    if len(names) != 24 or not community <= names:
        raise ValueError(f"expected 24 maps including all five community maps, got {sorted(names)}")


def check_image() -> None:
    from web.maps import available_maps

    root = Path("/opt/nzp")
    release = json.loads((root / "release.json").read_text())
    client = root / "releases" / release["release_id"] / "client"
    listing = json.loads((client / "client.json").read_text())["files"]
    packs = [release["game_pk3"], *release["map_pk3s"]]
    for pack in packs:
        path = Path(pack)
        relative = path.relative_to(client)
        entry = next(item for item in listing if item["path"] == str(relative))
        if not (root / "runtime" / relative).samefile(path):
            raise ValueError(f"server and browser use different copies of {relative}")
        with path.open("rb") as f:
            if hashlib.file_digest(f, "sha256").hexdigest() != entry["sha256"]:
                raise ValueError(f"wrong hash for {relative}")
    check_maps({m.name for m in available_maps(os.pathsep.join(packs))})
    print("Verified all 24 maps in the server and browser release")


def compose_file(template: str, image: str, *, offline: bool) -> str:
    # Keep the literal environment substitutions. Never put build-host settings in a release.
    build = "    build:\n      context: .\n    image: ${NZP_IMAGE:-nzp-coop:local}\n"
    if template.count(build) != 1:
        raise ValueError("unexpected Compose build settings")
    replacement = f"    image: {image}\n"
    if offline:
        replacement += "    pull_policy: never\n"
    return template[template.index("name: nzp-coop"):].replace(build, replacement)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("check")
    compose = commands.add_parser("compose")
    compose.add_argument("image")
    compose.add_argument("--offline", action="store_true")
    args = parser.parse_args()
    if args.command == "check":
        check_image()
    else:
        print(compose_file(Path("compose.yaml").read_text(), args.image, offline=args.offline), end="")
