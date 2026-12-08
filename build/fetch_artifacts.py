#!/usr/bin/env python3
"""Fetch the pinned NZP files for the image build and verify every one.

Client files are fetched from the pinned web-build commit and checked against
their size, Git blob SHA-1 and SHA-256. Engine archives are fetched by their
immutable GitHub asset id (the release tag is rolling) and checked against
size and SHA-256; their members are extracted only after every member name has
been checked, and the server binary is checked against its own SHA-256 and left
non-executable. Nothing downloaded is executed here.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import pathlib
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


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--manifest", type=pathlib.Path, default=MANIFEST)
    ap.add_argument("--cache", type=pathlib.Path, default=CACHE)
    ap.add_argument("--client-only", action="store_true", help="fetch all client tree files only")
    ap.add_argument("--skip-release-api", action="store_true",
                    help="skip the GitHub API release identity check (the SHA-256 checks still apply)")
    args = ap.parse_args()
    manifest = json.loads(args.manifest.read_text())
    args.cache.mkdir(parents=True, exist_ok=True)
    client = manifest["client"]
    client_dir = args.cache / "client" / client["commit"]
    hashes = {}
    for item in client["files"]:
        rel = safe_member(item["path"])
        dest = client_dir.joinpath(*rel.parts)
        if not dest.exists():
            fetch(client["raw_base_url"] + item["path"], dest, item["bytes"])
        blob, digest = git_blob(dest), sha256(dest)
        if blob != item["git_blob_sha1"]:
            raise ValueError(f"Git blob mismatch for {item['path']}: {blob}")
        if not item.get("sha256"):
            raise ValueError(f"no SHA-256 pinned for {item['path']}")
        if digest != item["sha256"]:
            raise ValueError(f"SHA-256 mismatch for {item['path']}: {digest}")
        hashes[item["path"]] = {"bytes": dest.stat().st_size, "git_blob_sha1": blob, "sha256": digest}
        print(f"verified client {item['path']} {digest}")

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
                fetch(f"https://api.github.com/repos/{repo}/releases/assets/{asset['asset_id']}", archive,
                      asset["bytes"], accept="application/octet-stream")
            digest = sha256(archive)
            if digest != asset["sha256"]:
                raise ValueError(f"archive SHA-256 mismatch for {asset['asset_name']}: {digest}")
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
        "client_commit": client["commit"], "client": hashes,
    }, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"artifact verification failed: {exc}", file=sys.stderr)
        raise SystemExit(1)
