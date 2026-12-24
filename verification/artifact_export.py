#!/usr/bin/env python3
"""Minimal read-only exporter for private verification image artifacts (PNG/WebP).

Emits a compact manifest JSON and separate compact JSON parts (each <= 6800 base64
chars) suitable for completed command outputs read through read-only `t3_thread_read`,
plus a portable JSON bundle mode for offline tests and a Playwright canvas WebP helper.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import math
import os
import re
import struct
import subprocess
import sys
import tempfile
import zlib
from pathlib import Path
from typing import Iterator

PROTOCOL_VERSION = 1
MAX_PART_B64_CHARS = 6800
DEFAULT_MAX_SIZE = 10 * 1024 * 1024  # 10 MiB

MANIFEST_KEYS = (
    "type",
    "version",
    "name",
    "source",
    "media_type",
    "width",
    "height",
    "size",
    "sha256",
    "parts",
    "max_part_b64_chars",
)
PART_KEYS = (
    "type",
    "version",
    "name",
    "sha256",
    "part",
    "parts",
    "b64",
)
ALLOWED_MEDIA_TYPES = {
    ".png": "image/png",
    ".webp": "image/webp",
}

_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}\.(png|webp)$")
_SOURCE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,255}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def validate_name(name: str) -> str:
    if not isinstance(name, str) or not _NAME_RE.fullmatch(name):
        raise ValueError(f"invalid artifact name: {name!r}")
    if ".." in name or "/" in name or "\\" in name or "\x00" in name:
        raise ValueError(f"unsafe artifact name: {name!r}")
    return name


def validate_source(source: str) -> str:
    if not isinstance(source, str) or not _SOURCE_RE.fullmatch(source):
        raise ValueError(f"invalid artifact source label: {source!r}")
    if source.startswith("/") or "\\" in source or "\x00" in source:
        raise ValueError(f"unsafe artifact source label: {source!r}")
    if any(seg in ("", ".", "..") for seg in source.split("/")):
        raise ValueError(f"unsafe path segment in artifact source label: {source!r}")
    return source


def validate_sha256(digest: str) -> str:
    if not isinstance(digest, str) or not _SHA256_RE.fullmatch(digest):
        raise ValueError(f"invalid sha256 digest: {digest!r}")
    return digest


def validate_max_part_b64_chars(value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("max_part_b64_chars must be an integer")
    if value < 4 or value > MAX_PART_B64_CHARS or value % 4 != 0:
        raise ValueError(f"max_part_b64_chars must be a multiple of 4 in [4, {MAX_PART_B64_CHARS}]")
    return value


def media_type_for_name(name: str) -> str:
    ext = Path(validate_name(name)).suffix.lower()
    media_type = ALLOWED_MEDIA_TYPES.get(ext)
    if media_type is None:
        raise ValueError(f"unsupported artifact extension: {ext!r}")
    return media_type


def _inspect_png(data: bytes) -> tuple[int, int]:
    if len(data) < 33 or data[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError("invalid PNG signature")
    ihdr_len = struct.unpack(">I", data[8:12])[0]
    ihdr_type = data[12:16]
    if ihdr_len != 13 or ihdr_type != b"IHDR":
        raise ValueError("invalid PNG IHDR chunk")
    ihdr_body = data[16:29]
    ihdr_crc = struct.unpack(">I", data[29:33])[0]
    if (zlib.crc32(ihdr_type + ihdr_body) & 0xFFFFFFFF) != ihdr_crc:
        raise ValueError("PNG IHDR CRC mismatch")
    width, height = struct.unpack(">II", ihdr_body[:8])
    if width <= 0 or height <= 0:
        raise ValueError(f"invalid PNG dimensions: {width}x{height}")
    # Verify chunk structure terminates with IEND.
    pos = 8
    saw_iend = False
    while pos + 12 <= len(data):
        clen = struct.unpack(">I", data[pos : pos + 4])[0]
        ctype = data[pos + 4 : pos + 8]
        end = pos + 12 + clen
        if end > len(data):
            raise ValueError("truncated PNG chunk")
        pos = end
        if ctype == b"IEND":
            saw_iend = True
            break
    if not saw_iend or pos != len(data):
        raise ValueError("PNG missing terminating IEND or has trailing bytes")
    return width, height


def _inspect_webp(data: bytes) -> tuple[int, int]:
    if len(data) < 20 or data[:4] != b"RIFF" or data[8:12] != b"WEBP":
        raise ValueError("invalid WebP RIFF header")
    riff_size = struct.unpack("<I", data[4:8])[0]
    if riff_size < 12 or riff_size + 8 != len(data):
        raise ValueError("WebP RIFF size mismatch")
    chunk_type = data[12:16]
    chunk_size = struct.unpack("<I", data[16:20])[0]
    payload = data[20 : 20 + chunk_size]
    if len(payload) != chunk_size:
        raise ValueError("truncated WebP primary chunk")
    if chunk_type == b"VP8X":
        if chunk_size < 10:
            raise ValueError("truncated VP8X chunk")
        width = 1 + int.from_bytes(payload[4:7], "little")
        height = 1 + int.from_bytes(payload[7:10], "little")
    elif chunk_type == b"VP8L":
        if chunk_size < 5 or payload[0] != 0x2F:
            raise ValueError("invalid VP8L chunk")
        bits = struct.unpack("<I", payload[1:5])[0]
        width = 1 + (bits & 0x3FFF)
        height = 1 + ((bits >> 14) & 0x3FFF)
    elif chunk_type == b"VP8 ":
        if chunk_size < 10:
            raise ValueError("truncated VP8 chunk")
        if (payload[0] & 1) != 0 or payload[3:6] != b"\x9d\x01\x2a":
            raise ValueError("invalid VP8 keyframe header")
        raw_w, raw_h = struct.unpack("<HH", payload[6:10])
        width = raw_w & 0x3FFF
        height = raw_h & 0x3FFF
    else:
        raise ValueError(f"unsupported WebP primary chunk: {chunk_type!r}")
    if width <= 0 or height <= 0:
        raise ValueError(f"invalid WebP dimensions: {width}x{height}")
    return width, height


def inspect_image_bytes(data: bytes) -> tuple[str, int, int]:
    """Return (media_type, width, height) for valid PNG or WebP bytes."""
    if not isinstance(data, (bytes, bytearray)) or not data:
        raise ValueError("empty image payload")
    raw = bytes(data)
    if raw[:8] == b"\x89PNG\r\n\x1a\n":
        w, h = _inspect_png(raw)
        return "image/png", w, h
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        w, h = _inspect_webp(raw)
        return "image/webp", w, h
    raise ValueError("unsupported or malformed image format (only PNG and WebP allowed)")


def _read_artifact_file(path: Path, *, max_size: int = DEFAULT_MAX_SIZE) -> bytes:
    src = Path(path)
    if not src.is_file():
        raise ValueError(f"artifact source is not a regular file: {src}")
    st = src.stat()
    if st.st_size <= 0 or st.st_size > max_size:
        raise ValueError(f"artifact size {st.st_size} outside allowed range [1, {max_size}]")
    return src.read_bytes()


def build_manifest(
    path: Path,
    *,
    source: str,
    name: str | None = None,
    max_part_b64_chars: int = MAX_PART_B64_CHARS,
    max_size: int = DEFAULT_MAX_SIZE,
) -> dict:
    """Build a compact manifest dict for an existing PNG or WebP file (read-only)."""
    src = Path(path)
    artifact_name = validate_name(name if name is not None else src.name)
    source_label = validate_source(source)
    part_limit = validate_max_part_b64_chars(max_part_b64_chars)
    raw = _read_artifact_file(src, max_size=max_size)
    media_type, width, height = inspect_image_bytes(raw)
    if media_type != media_type_for_name(artifact_name):
        raise ValueError(f"file content {media_type} does not match name {artifact_name!r}")
    b64_len = ((len(raw) + 2) // 3) * 4
    parts = math.ceil(b64_len / part_limit)
    return {
        "type": "artifact_manifest",
        "version": PROTOCOL_VERSION,
        "name": artifact_name,
        "source": source_label,
        "media_type": media_type,
        "width": width,
        "height": height,
        "size": len(raw),
        "sha256": hashlib.sha256(raw).hexdigest(),
        "parts": parts,
        "max_part_b64_chars": part_limit,
    }


def iter_parts(
    path: Path,
    *,
    name: str | None = None,
    max_part_b64_chars: int = MAX_PART_B64_CHARS,
    max_size: int = DEFAULT_MAX_SIZE,
) -> Iterator[dict]:
    """Yield 1-indexed compact part dicts, each <= max_part_b64_chars base64 chars."""
    src = Path(path)
    artifact_name = validate_name(name if name is not None else src.name)
    part_limit = validate_max_part_b64_chars(max_part_b64_chars)
    raw = _read_artifact_file(src, max_size=max_size)
    media_type, _, _ = inspect_image_bytes(raw)
    if media_type != media_type_for_name(artifact_name):
        raise ValueError(f"file content {media_type} does not match name {artifact_name!r}")
    digest = hashlib.sha256(raw).hexdigest()
    encoded = base64.b64encode(raw).decode("ascii")
    total_parts = math.ceil(len(encoded) / part_limit)
    for idx in range(total_parts):
        chunk = encoded[idx * part_limit : (idx + 1) * part_limit]
        yield {
            "type": "artifact_part",
            "version": PROTOCOL_VERSION,
            "name": artifact_name,
            "sha256": digest,
            "part": idx + 1,
            "parts": total_parts,
            "b64": chunk,
        }


def build_part(
    path: Path,
    part_index: int,
    *,
    name: str | None = None,
    max_part_b64_chars: int = MAX_PART_B64_CHARS,
    max_size: int = DEFAULT_MAX_SIZE,
) -> dict:
    """Build a single 1-indexed part dict."""
    if isinstance(part_index, bool) or not isinstance(part_index, int) or part_index < 1:
        raise ValueError(f"part_index must be >= 1, got {part_index!r}")
    for part in iter_parts(path, name=name, max_part_b64_chars=max_part_b64_chars, max_size=max_size):
        if part["part"] == part_index:
            return part
    raise ValueError(f"part_index {part_index} out of range")


def export_bundle(
    path: Path,
    *,
    source: str,
    name: str | None = None,
    max_part_b64_chars: int = MAX_PART_B64_CHARS,
    max_size: int = DEFAULT_MAX_SIZE,
) -> dict:
    """Build a portable JSON bundle containing manifest and all parts."""
    manifest = build_manifest(
        path,
        source=source,
        name=name,
        max_part_b64_chars=max_part_b64_chars,
        max_size=max_size,
    )
    parts = list(iter_parts(path, name=manifest["name"], max_part_b64_chars=manifest["max_part_b64_chars"], max_size=max_size))
    return {"manifest": manifest, "parts": parts}


def reject_symlink_ancestors(path: Path) -> None:
    """Refuse a path containing '..' traversal or any symlink component."""
    raw = Path(path)
    if ".." in raw.parts:
        raise ValueError(f"refusing path traversal component '..': {raw}")
    cur = raw if raw.is_absolute() else (Path.cwd() / raw)
    while True:
        if cur.is_symlink():
            raise ValueError(f"refusing symlink path component: {cur}")
        parent = cur.parent
        if parent == cur:
            break
        cur = parent


def atomic_write_bytes(path: Path, data: bytes, *, mode: int = 0o600, overwrite: bool = False) -> Path:
    """Write bytes atomically with restrictive permissions; leaves no file on error."""
    target = Path(path)
    reject_symlink_ancestors(target)
    if target.exists() and not overwrite:
        raise FileExistsError(f"refusing to overwrite existing file: {target}")
    parent = target.parent
    parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp-", dir=str(parent))
    tmp_path = Path(tmp_name)
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return target


def write_bundle_json(
    src_path: Path,
    out_path: Path,
    *,
    source: str,
    name: str | None = None,
    max_part_b64_chars: int = MAX_PART_B64_CHARS,
    max_size: int = DEFAULT_MAX_SIZE,
    overwrite: bool = False,
) -> dict:
    bundle = export_bundle(
        src_path,
        source=source,
        name=name,
        max_part_b64_chars=max_part_b64_chars,
        max_size=max_size,
    )
    encoded = (json.dumps(bundle, separators=(",", ":")) + "\n").encode("utf-8")
    atomic_write_bytes(out_path, encoded, mode=0o600, overwrite=overwrite)
    return bundle


_PLAYWRIGHT_WEBP_SCRIPT = r"""
const fs = require('fs');
const path = require('path');

async function main() {
  const [playwrightCore, chromiumPath, pngPath, outWebpPath, qualityStr] = process.argv.slice(1);
  const quality = Number(qualityStr);
  if (!(quality > 0 && quality <= 1)) {
    throw new Error(`invalid quality: ${qualityStr}`);
  }
  const { chromium } = require(playwrightCore);
  const pngBytes = fs.readFileSync(pngPath);
  const dataUrl = 'data:image/png;base64,' + pngBytes.toString('base64');
  const browser = await chromium.launch({ executablePath: chromiumPath, headless: true });
  try {
    const page = await browser.newPage();
    const res = await page.evaluate(async ({ src, q }) => {
      const loadImg = (u) => new Promise((resolve, reject) => {
        const img = new Image();
        img.onload = () => resolve(img);
        img.onerror = () => reject(new Error('image decode failed'));
        img.src = u;
      });
      const srcImg = await loadImg(src);
      const canvas = document.createElement('canvas');
      canvas.width = srcImg.naturalWidth;
      canvas.height = srcImg.naturalHeight;
      const ctx = canvas.getContext('2d');
      ctx.drawImage(srcImg, 0, 0);
      const webpUrl = canvas.toDataURL('image/webp', q);
      if (!webpUrl.startsWith('data:image/webp;base64,')) {
        throw new Error('canvas did not produce image/webp');
      }
      const checkImg = await loadImg(webpUrl);
      return {
        b64: webpUrl.slice('data:image/webp;base64,'.length),
        srcW: srcImg.naturalWidth,
        srcH: srcImg.naturalHeight,
        webpW: checkImg.naturalWidth,
        webpH: checkImg.naturalHeight,
      };
    }, { src: dataUrl, q: quality });
    if (res.srcW !== res.webpW || res.srcH !== res.webpH) {
      throw new Error(`dimension mismatch: ${res.srcW}x${res.srcH} vs ${res.webpW}x${res.webpH}`);
    }
    const outBytes = Buffer.from(res.b64, 'base64');
    fs.writeFileSync(outWebpPath, outBytes, { mode: 0o600 });
    process.stdout.write(JSON.stringify({ width: res.webpW, height: res.webpH, bytes: outBytes.length }) + '\n');
  } finally {
    await browser.close();
  }
}

main().catch((err) => {
  process.stderr.write((err && err.stack ? err.stack : String(err)) + '\n');
  process.exit(1);
});
"""


def derive_webp_via_playwright(
    png_path: Path,
    out_webp_path: Path,
    *,
    playwright_core: Path,
    chromium: Path,
    quality: float = 0.88,
    overwrite: bool = False,
) -> dict:
    """Derive a readable WebP from a PNG via existing Playwright browser canvas (source read-only)."""
    src = Path(png_path)
    dst = Path(out_webp_path)
    reject_symlink_ancestors(dst)
    if src.resolve() == dst.resolve() or (dst.exists() and os.path.samefile(src, dst)):
        raise ValueError(f"refusing to overwrite source PNG in place: {dst}")
    if dst.exists() and not overwrite:
        raise FileExistsError(f"refusing to overwrite existing file: {dst}")
    raw_png = _read_artifact_file(src)
    media_type, src_w, src_h = inspect_image_bytes(raw_png)
    if media_type != "image/png":
        raise ValueError(f"derive_webp_via_playwright expects PNG input, got {media_type}")
    dst.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp-webp-", dir=str(dst.parent))
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        os.chmod(tmp_path, 0o600)
        proc = subprocess.run(
            [
                "node",
                "-e",
                _PLAYWRIGHT_WEBP_SCRIPT,
                str(playwright_core),
                str(chromium),
                str(src),
                str(tmp_path),
                str(quality),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"Playwright WebP derivation failed: {proc.stderr.strip()}")
        webp_bytes = tmp_path.read_bytes()
        webp_media, w, h = inspect_image_bytes(webp_bytes)
        if webp_media != "image/webp" or (w, h) != (src_w, src_h):
            raise ValueError(f"derived WebP validation failed: {webp_media} {w}x{h} != {src_w}x{src_h}")
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, dst)
        return {
            "path": str(dst),
            "media_type": webp_media,
            "width": w,
            "height": h,
            "size": len(webp_bytes),
            "sha256": hashlib.sha256(webp_bytes).hexdigest(),
        }
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def _compact_json(obj: dict) -> str:
    return json.dumps(obj, separators=(",", ":"))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_man = sub.add_parser("manifest", help="Print compact manifest JSON to stdout")
    p_man.add_argument("--file", type=Path, required=True)
    p_man.add_argument("--source", required=True)
    p_man.add_argument("--name")
    p_man.add_argument("--max-part-b64-chars", type=int, default=MAX_PART_B64_CHARS)

    p_part = sub.add_parser("part", help="Print one compact part JSON to stdout")
    p_part.add_argument("--file", type=Path, required=True)
    p_part.add_argument("--part", type=int, required=True)
    p_part.add_argument("--name")
    p_part.add_argument("--max-part-b64-chars", type=int, default=MAX_PART_B64_CHARS)

    p_exp = sub.add_parser("export-json", help="Write portable JSON bundle (manifest + parts)")
    p_exp.add_argument("--file", type=Path, required=True)
    p_exp.add_argument("--source", required=True)
    p_exp.add_argument("--out", type=Path, required=True)
    p_exp.add_argument("--name")
    p_exp.add_argument("--max-part-b64-chars", type=int, default=MAX_PART_B64_CHARS)
    p_exp.add_argument("--overwrite", action="store_true")

    p_webp = sub.add_parser("derive-webp", help="Derive readable WebP from PNG via Playwright canvas")
    p_webp.add_argument("--input", type=Path, required=True)
    p_webp.add_argument("--output", type=Path, required=True)
    p_webp.add_argument("--playwright-core", type=Path, required=True)
    p_webp.add_argument("--chromium", type=Path, required=True)
    p_webp.add_argument("--quality", type=float, default=0.88)
    p_webp.add_argument("--overwrite", action="store_true")

    args = ap.parse_args(argv)
    if args.cmd == "manifest":
        print(_compact_json(build_manifest(args.file, source=args.source, name=args.name,
                                           max_part_b64_chars=args.max_part_b64_chars)))
        return 0
    if args.cmd == "part":
        print(_compact_json(build_part(args.file, args.part, name=args.name,
                                       max_part_b64_chars=args.max_part_b64_chars)))
        return 0
    if args.cmd == "export-json":
        bundle = write_bundle_json(args.file, args.out, source=args.source, name=args.name,
                                   max_part_b64_chars=args.max_part_b64_chars, overwrite=args.overwrite)
        print(_compact_json({"ok": True, "out": str(args.out), "manifest": bundle["manifest"]}))
        return 0
    if args.cmd == "derive-webp":
        info = derive_webp_via_playwright(args.input, args.output, playwright_core=args.playwright_core,
                                          chromium=args.chromium, quality=args.quality, overwrite=args.overwrite)
        print(_compact_json(info))
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
