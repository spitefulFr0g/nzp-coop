#!/usr/bin/env python3
"""Fetch the pinned NZP files for the image build and verify every one.

Client files are fetched from the pinned web-build commit and checked against
their size, Git blob SHA-1 and SHA-256. Engine archives are fetched by their
immutable GitHub asset id (the release tag is rolling) and checked against
size and SHA-256; their members are extracted only after every member name has
been checked, and the server binary is checked against its own SHA-256 and left
non-executable. Community map archives are fetched by their pinned HTTPS URL,
checked against size and SHA-256, and repacked into one pk3 per map (see
repack_map). Nothing downloaded is executed here.
"""
from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import os
import pathlib
import re
import shutil
import sys
import urllib.request
import zipfile

ROOT = pathlib.Path(__file__).resolve().parents[1]
MANIFEST = ROOT / "pins/artifacts.json"
CACHE = ROOT / ".cache/nzp"
USER_AGENT = "nzp-coop-image-build/1"


def sha256(path: pathlib.Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def git_blob(path: pathlib.Path) -> str:
    h = hashlib.sha1()
    size = path.stat().st_size
    h.update(f"blob {size}\0".encode())
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def fetch(url: str, dest: pathlib.Path, expected_bytes: int | None = None, accept: str | None = None) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".part")
    headers = {"User-Agent": USER_AGENT}
    if accept:
        headers["Accept"] = accept
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=60) as src, tmp.open("wb") as out:
            while chunk := src.read(1024 * 1024):
                out.write(chunk)
        if expected_bytes is not None and tmp.stat().st_size != expected_bytes:
            raise ValueError(f"size mismatch for {url}: {tmp.stat().st_size} != {expected_bytes}")
        os.replace(tmp, dest)
    finally:
        tmp.unlink(missing_ok=True)


# A download in progress: DownloadStore's <sha256>.part, or fetch()'s own .part beside it.
PARTIAL_DOWNLOAD = re.compile(r"^[0-9a-f]{64}\.part(\.part)?$")


class DownloadStore:
    """Downloads kept by their pinned SHA-256 in `root` (the image build's cache mount), so a
    rebuild fetches only files whose pins changed. Each is copied to its place and checked
    there as before; a stored file that is not its pinned size and hash is fetched again.
    Nothing is kept under a digest until it matches, and `.part` files that a killed build
    left behind are removed (the cache mount is locked, so no other build is using them)."""

    def __init__(self, root: pathlib.Path | None, fetcher=None):
        self.root, self.fetcher = root, fetcher or fetch
        if root is not None and root.is_dir():
            for stale in root.iterdir():
                if PARTIAL_DOWNLOAD.fullmatch(stale.name) and stale.is_file() and not stale.is_symlink():
                    stale.unlink(missing_ok=True)

    def _fetch(self, url: str, dest: pathlib.Path, size: int, accept: str | None) -> None:
        if accept:
            self.fetcher(url, dest, size, accept)
        else:
            self.fetcher(url, dest, size)

    def _fetch_verified(self, url: str, target: pathlib.Path, size: int, digest: str, accept: str | None) -> None:
        """Download to <target>.part and move it to target only once its size and SHA-256 match."""
        new = target.with_name(target.name + ".part")
        try:
            self._fetch(url, new, size, accept)
            if new.stat().st_size != size or sha256(new) != digest:
                raise ValueError(f"SHA-256 mismatch for {url}")
            os.replace(new, target)
        finally:
            new.unlink(missing_ok=True)

    def get(self, url: str, dest: pathlib.Path, size: int, digest: str, accept: str | None = None) -> None:
        dest.parent.mkdir(parents=True, exist_ok=True)
        if self.root is None:
            self._fetch_verified(url, dest, size, digest, accept)
            return
        kept = self.root / digest
        if not (kept.is_file() and kept.stat().st_size == size and sha256(kept) == digest):
            kept.unlink(missing_ok=True)
            self._fetch_verified(url, kept, size, digest, accept)
        # Through a temporary name, so a copy cut short never looks like a finished file.
        tmp = dest.with_name(dest.name + ".part")
        try:
            shutil.copyfile(kept, tmp)
            os.replace(tmp, dest)
        finally:
            tmp.unlink(missing_ok=True)


def verify_release_identity(engine: dict) -> None:
    """Resolve immutable release id and confirm every candidate asset identity."""
    url = f"https://api.github.com/repos/{engine['repository'].removeprefix('https://github.com/')}/releases/{engine['release_id']}"
    req = urllib.request.Request(url, headers={"Accept": "application/vnd.github+json", "User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=30) as response:
        release = json.load(response)
    if release.get("id") != engine["release_id"] or release.get("tag_name") != engine["release_tag_at_review"]:
        raise ValueError("GitHub release identity/tag changed")
    observed = {x["id"]: x for x in release.get("assets", [])}
    for item in (engine["server"], engine["matching_web_archive"]):
        asset = observed.get(item["asset_id"])
        if not asset or asset.get("name") != item["asset_name"] or asset.get("size") != item["bytes"]:
            raise ValueError(f"GitHub asset identity/size mismatch: {item['asset_id']}")


def safe_member(name: str) -> pathlib.PurePosixPath:
    p = pathlib.PurePosixPath(name)
    if p.is_absolute() or ".." in p.parts or not p.parts or "\\" in name or "\x00" in name:
        raise ValueError(f"unsafe ZIP member: {name!r}")
    return p


def extract_member(zf: zipfile.ZipFile, member: str, dest: pathlib.Path) -> None:
    info = zf.getinfo(member)
    safe_member(info.filename)
    # Unix symlinks are not acceptable, even when the link target looks safe.
    if (info.external_attr >> 16) & 0o170000 == 0o120000:
        raise ValueError(f"symlink member rejected: {member}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    with zf.open(info) as src, dest.open("wb") as out:
        while chunk := src.read(1024 * 1024):
            out.write(chunk)


# ----- community maps ----------------------------------------------------------
MAP_NAME = re.compile(r"[A-Za-z0-9_-]{1,32}")
# Game content a map may bring. Anything else (source zips, editor projects,
# readmes, empty licence stubs) stays out of the pk3.
MAP_CONTENT = ("maps/", "gfx/", "models/", "sounds/", "tracks/", "data/")
_ZIP_TIME = (1980, 1, 1, 0, 0, 0)
# The Internet Archive, where most maps are posted, sometimes stalls past a read timeout.
MAP_FETCH_ATTEMPTS = 3


def check_map_pins(pins: list[dict]) -> None:
    seen: set[str] = set()
    for pin in pins:
        name = pin.get("name")
        if not (isinstance(name, str) and MAP_NAME.fullmatch(name)):
            raise ValueError(f"map pin name {name!r} is not 1-32 letters, digits, _ or -")
        if name.lower() in seen:
            raise ValueError(f"map {name} is pinned twice (names differ only by case)")
        seen.add(name.lower())
        url = pin.get("url")
        if not (isinstance(url, str) and url.startswith("https://")):
            raise ValueError(f"map {name}: the URL must be https")
        if not (type(pin.get("bytes")) is int and pin["bytes"] > 0):
            raise ValueError(f"map {name}: bytes must be a positive integer")
        if not (isinstance(pin.get("sha256"), str) and re.fullmatch(r"[0-9a-f]{64}", pin["sha256"])):
            raise ValueError(f"map {name}: sha256 must be 64 lowercase hex digits")


def map_archive_path(cache: pathlib.Path, pin: dict) -> pathlib.Path:
    return cache / "maps" / "archives" / f"{pin['sha256']}.zip"


def fetch_map_archive(cache: pathlib.Path, pin: dict, fetcher=None) -> pathlib.Path:
    # fetcher(url, dest, bytes, sha256); the default downloads without a store.
    """The pinned map archive, downloaded when not cached; its size and SHA-256 always checked."""
    path = map_archive_path(cache, pin)
    for attempt in range(1, MAP_FETCH_ATTEMPTS + 1):
        if path.exists():
            break
        try:
            (fetcher or DownloadStore(None).get)(pin["url"], path, pin["bytes"], pin["sha256"])
        # Timeouts, connection errors, a connection closed mid-transfer, a short or wrong download.
        except (OSError, ValueError, http.client.HTTPException) as exc:
            if attempt == MAP_FETCH_ATTEMPTS:
                raise
            print(f"map {pin['name']}: download attempt {attempt} failed ({exc}); trying again")
    digest = sha256(path)
    if path.stat().st_size != pin["bytes"] or digest != pin["sha256"]:
        raise ValueError(f"map {pin['name']}: SHA-256 mismatch ({digest}, {path.stat().st_size} bytes)")
    return path


def repack_map(src: pathlib.Path, name: str, dest: pathlib.Path, stock: set[str]) -> dict[str, str]:
    """Write the map's game content as a reproducible pk3; {path: sha256} of what it holds.

    A leading nzp/ shared by every file is stripped. Only MAP_CONTENT folders are
    kept, never dotfiles or nested archives. The pk3 must hold maps/<name>.bsp and
    may not hold a path that the stock pk3 has (in any letter case), so a map can
    never change another map or the game."""
    stock_lower = {s.lower() for s in stock}
    with zipfile.ZipFile(src) as zf:
        infos = [i for i in zf.infolist() if not i.is_dir()]
        for info in infos:
            safe_member(info.filename)
            if (info.external_attr >> 16) & 0o170000 == 0o120000:
                raise ValueError(f"symlink member rejected: {info.filename}")
        strip = "nzp/" if infos and all(i.filename.startswith("nzp/") for i in infos) else ""
        chosen: dict[str, zipfile.ZipInfo] = {}
        for info in infos:
            path = info.filename[len(strip):]
            parts = path.split("/")
            if not path.lower().startswith(MAP_CONTENT) or any(p.startswith(".") for p in parts) or path.lower().endswith(".zip"):
                continue
            if path.lower() in stock_lower:
                raise ValueError(f"map {name}: {path} would replace the stock game file")
            if path.lower() in {c.lower() for c in chosen}:
                raise ValueError(f"map {name}: {path} appears twice (names differ only by case)")
            chosen[path] = info
        if f"maps/{name}.bsp" not in chosen:
            raise ValueError(f"map {name}: the archive has no maps/{name}.bsp")
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(dest.name + ".part")
        kept: dict[str, str] = {}
        try:
            with zipfile.ZipFile(tmp, "w") as out:
                for path in sorted(chosen):
                    data = zf.read(chosen[path])
                    info = zipfile.ZipInfo(path, date_time=_ZIP_TIME)
                    info.create_system = 3
                    info.external_attr = 0o100644 << 16
                    info.compress_type = zipfile.ZIP_DEFLATED
                    out.writestr(info, data, compresslevel=9)
                    kept[path] = hashlib.sha256(data).hexdigest()
            os.replace(tmp, dest)
        finally:
            tmp.unlink(missing_ok=True)
    return kept


def check_shared_files(contents: dict[str, dict[str, str]]) -> None:
    """Two maps may ship the same path (any letter case) only with identical bytes."""
    owner: dict[str, tuple[str, str]] = {}
    for name, files in contents.items():
        for path, digest in files.items():
            first = owner.setdefault(path.lower(), (name, digest))
            if first[1] != digest:
                raise ValueError(f"maps {first[0]} and {name} ship different files at {path}")


def build_maps(cache: pathlib.Path, pins: list[dict], stock_pk3: pathlib.Path, fetcher=None) -> list[dict]:
    """Fetch, verify and repack every pinned map into cache/maps/nzp/map-<name>.pk3."""
    check_map_pins(pins)
    if not pins:
        return []
    with zipfile.ZipFile(stock_pk3) as zf:
        stock = set(zf.namelist())
    made, contents = [], {}
    for pin in pins:
        archive = fetch_map_archive(cache, pin, fetcher)
        file = f"nzp/map-{pin['name'].lower()}.pk3"
        out = cache / "maps" / file
        contents[pin["name"]] = repack_map(archive, pin["name"], out, stock)
        made.append({"name": pin["name"], "file": file, "bytes": out.stat().st_size, "sha256": sha256(out),
                     "source_sha256": pin["sha256"]})
        print(f"verified map {pin['name']} {pin['sha256']}; repacked {file} {made[-1]['sha256']}")
    check_shared_files(contents)
    (cache / "maps" / "maps.json").write_text(json.dumps(made, indent=2) + "\n")
    return made


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--manifest", type=pathlib.Path, default=MANIFEST)
    ap.add_argument("--cache", type=pathlib.Path, default=CACHE)
    ap.add_argument("--downloads", type=pathlib.Path,
                    help="keep downloads here by SHA-256 and reuse them (the image build's cache mount)")
    ap.add_argument("--client-only", action="store_true", help="fetch all client tree files only")
    ap.add_argument("--skip-release-api", action="store_true",
                    help="skip the GitHub API release identity check (the SHA-256 checks still apply)")
    args = ap.parse_args()
    manifest = json.loads(args.manifest.read_text())
    args.cache.mkdir(parents=True, exist_ok=True)
    store = DownloadStore(args.downloads)
    client = manifest["client"]
    client_dir = args.cache / "client" / client["commit"]
    hashes = {}
    for item in client["files"]:
        rel = safe_member(item["path"])
        dest = client_dir.joinpath(*rel.parts)
        if not dest.exists():
            store.get(client["raw_base_url"] + item["path"], dest, item["bytes"], item["sha256"])
        blob, digest = git_blob(dest), sha256(dest)
        if blob != item["git_blob_sha1"]:
            raise ValueError(f"Git blob mismatch for {item['path']}: {blob}")
        if not item.get("sha256"):
            raise ValueError(f"no SHA-256 pinned for {item['path']}")
        if digest != item["sha256"] or dest.stat().st_size != item["bytes"]:
            raise ValueError(f"SHA-256 or size mismatch for {item['path']}: {digest}")
        hashes[item["path"]] = {"bytes": dest.stat().st_size, "git_blob_sha1": blob, "sha256": digest}
        print(f"verified client {item['path']} {digest}")

    maps = build_maps(args.cache, manifest.get("maps", []), client_dir / "nzp" / "game.pk3", fetcher=store.get)

    engine = manifest["engine"]
    archives = [engine["server"], engine["matching_web_archive"]]
    if not args.client_only:
        if args.skip_release_api:
            print("release identity check skipped; archive SHA-256 checks still apply")
        else:
            verify_release_identity(engine)
        repo = engine["repository"].removeprefix("https://github.com/")
        for asset in archives:
            archive = args.cache / "archives" / str(asset["asset_id"]) / asset["asset_name"]
            if not archive.exists():
                # By immutable asset id: the release tag (bleeding-edge) is rolling.
                store.get(f"https://api.github.com/repos/{repo}/releases/assets/{asset['asset_id']}", archive,
                          asset["bytes"], asset["sha256"], accept="application/octet-stream")
            digest = sha256(archive)
            if digest != asset["sha256"] or archive.stat().st_size != asset["bytes"]:
                raise ValueError(f"archive SHA-256 or size mismatch for {asset['asset_name']}: {digest}")
            print(f"verified archive asset_id={asset['asset_id']} sha256={digest}")
            with zipfile.ZipFile(archive) as zf:
                # Reject unsafe names/symlinks across the whole archive, before any extraction.
                for info in zf.infolist():
                    safe_member(info.filename)
                    if (info.external_attr >> 16) & 0o170000 == 0o120000:
                        raise ValueError(f"symlink member rejected: {info.filename}")
                if "member" in asset:
                    out = args.cache / "server" / asset["member"]
                    extract_member(zf, asset["member"], out)
                    actual = sha256(out)
                    if actual != asset["member_sha256"]:
                        out.unlink(missing_ok=True)
                        raise ValueError(f"server member hash mismatch: {actual}")
                    out.chmod(0o644)
                    print(f"verified server member {asset['member']} sha256={actual}; left non-executable")
                else:
                    if set(asset["members"]) != {"ftewebgl.js", "ftewebgl.wasm"}:
                        raise ValueError("engine web archive pins must identify both browser engine files")
                    for member in asset["members"]:
                        out = args.cache / "web-engine" / member
                        extract_member(zf, member, out)
                        if member not in hashes or git_blob(out) != hashes[member]["git_blob_sha1"]:
                            raise ValueError(f"engine web archive does not match the published client: {member}")
                        print(f"web archive member {member} sha256={sha256(out)}")
    (args.cache / "verified-lock.json").write_text(json.dumps({
        "client_commit": client["commit"], "client": hashes, "maps": maps,
    }, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"artifact verification failed: {exc}", file=sys.stderr)
        raise SystemExit(1)
