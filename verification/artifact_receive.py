#!/usr/bin/env python3
"""Fail-closed receiver for private verification image artifacts.

Supports:
  1. Live read-only T3 thread reception via stock Hermes registry dispatch
     (`tools.mcp.manager.discover_mcp_tools(allowed_mcp_names=[mcp_name])` and
     `tools.registry.registry.dispatch`), calling ONLY read-only `t3_thread_read`
     and saving private raw receipts.
  2. Plain exported JSON bundle reception (`--from-json`) for portable tests.

Never touches unrelated sessions or local databases, refuses upstream truncation
even when `textTruncated` is false, validates manifest/part/base64/size/hash/image
headers, and writes atomically with restrictive permissions (no files on failure).
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import io
import json
import math
import os
import re
import sys
import time
from pathlib import Path
from typing import Any, Callable

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from verification.artifact_export import (  # noqa: E402
    DEFAULT_MAX_SIZE,
    MANIFEST_KEYS,
    MAX_PART_B64_CHARS,
    PART_KEYS,
    PROTOCOL_VERSION,
    atomic_write_bytes,
    inspect_image_bytes,
    media_type_for_name,
    reject_symlink_ancestors,
    validate_max_part_b64_chars,
    validate_name,
    validate_sha256,
    validate_source,
)

UPSTREAM_TRUNCATION_MARKER = "[Earlier output truncated]"
_ALLOWED_TOOL_RE = re.compile(r"^(?:mcp_[A-Za-z0-9_-]+_)?t3_thread_read$")
_EXIT_CODE_RE = re.compile(r"^Command exited with code (\d+)\.$", re.MULTILINE)
_B64_CHARS_RE = re.compile(r"^[A-Za-z0-9+/=]+$")
_DEFAULT_MAX_PARTS = 4096
_DEFAULT_MAX_SLICES_PER_ITEM = 64
_DEFAULT_MAX_PAGES = 200


class ReceiveError(ValueError):
    """Raised when any framing, manifest, chunk, integrity, or path check fails."""


def validate_read_only_tool_name(tool_name: str) -> str:
    if not isinstance(tool_name, str) or not _ALLOWED_TOOL_RE.fullmatch(tool_name):
        raise ReceiveError(f"refusing non-read-only or unrecognized tool: {tool_name!r}")
    return tool_name


def discover_hermes_thread_read_tool(
    mcp_name: str = "t3-code",
) -> tuple[str, Callable[[str, dict], Any]]:
    """Discover the exact read-only `t3_thread_read` tool via stock Hermes registry."""
    try:
        from tools.mcp import manager as mcp_manager  # type: ignore[import-not-found]
        from tools.registry import registry as hermes_registry  # type: ignore[import-not-found]
    except Exception as exc:
        raise ReceiveError(f"stock Hermes registry unavailable: {exc}") from exc

    discovered = mcp_manager.discover_mcp_tools(allowed_mcp_names=[mcp_name])
    candidates: list[str] = []
    if isinstance(discovered, dict):
        items = list(discovered.keys())
    elif isinstance(discovered, (list, tuple, set)):
        items = list(discovered)
    else:
        items = []
    for entry in items:
        if isinstance(entry, str):
            name = entry
        elif isinstance(entry, dict):
            name = str(entry.get("name") or entry.get("tool_name") or "")
        else:
            name = str(getattr(entry, "name", "") or "")
        if _ALLOWED_TOOL_RE.fullmatch(name):
            candidates.append(name)

    candidates = sorted(set(candidates))
    if len(candidates) != 1:
        raise ReceiveError(
            f"expected exactly 1 read-only t3_thread_read tool for {mcp_name!r}, found {candidates!r}"
        )
    tool_name = validate_read_only_tool_name(candidates[0])
    dispatch = getattr(hermes_registry, "dispatch", None)
    if not callable(dispatch):
        raise ReceiveError("stock Hermes registry.dispatch is not callable")
    return tool_name, dispatch


def _ensure_private_dir(path: Path) -> Path:
    d = Path(path)
    try:
        reject_symlink_ancestors(d)
    except ValueError as exc:
        raise ReceiveError(str(exc)) from exc
    d.mkdir(parents=True, exist_ok=True)
    os.chmod(d, 0o700)
    return d


def _parse_dispatch_result(raw_result: Any) -> tuple[dict, bytes]:
    """Normalize a Hermes registry dispatch result into (parsed_dict, raw_receipt_bytes).

    Preserves the exact unmodified raw receipt bytes. Supports either a direct
    `t3_thread_read` envelope (`{"thread": ..., "items": ...}`) or a single stock
    Hermes wrapper (`{"result": "<json>"}` / `{"result": {...}}`), failing closed
    on error wrappers or unknown outer structures.
    """
    if isinstance(raw_result, dict):
        raw_bytes = (json.dumps(raw_result, separators=(",", ":"), sort_keys=True) + "\n").encode("utf-8")
        outer = raw_result
    elif isinstance(raw_result, str):
        raw_bytes = raw_result.encode("utf-8")
        try:
            outer = json.loads(raw_result)
        except json.JSONDecodeError as exc:
            raise ReceiveError(f"t3_thread_read returned invalid JSON: {exc}") from exc
        if not isinstance(outer, dict):
            raise ReceiveError("t3_thread_read response must be a JSON object")
    else:
        raise ReceiveError(f"unexpected t3_thread_read response type: {type(raw_result).__name__}")

    if "error" in outer:
        raise ReceiveError(f"t3_thread_read returned error wrapper: {outer['error']!r}")

    if set(outer.keys()) == {"result"}:
        inner_raw = outer["result"]
        if isinstance(inner_raw, str):
            try:
                parsed = json.loads(inner_raw)
            except json.JSONDecodeError as exc:
                raise ReceiveError(f"t3_thread_read result payload is invalid JSON: {exc}") from exc
        elif isinstance(inner_raw, dict):
            parsed = inner_raw
        else:
            raise ReceiveError(f"unexpected t3_thread_read result type: {type(inner_raw).__name__}")
        if not isinstance(parsed, dict):
            raise ReceiveError("t3_thread_read unwrapped result must be a JSON object")
        if "error" in parsed:
            raise ReceiveError(f"t3_thread_read result returned error: {parsed['error']!r}")
        if "thread" not in parsed or "items" not in parsed:
            raise ReceiveError("unwrapped t3_thread_read result missing 'thread'/'items'")
        return parsed, raw_bytes

    if "thread" in outer and "items" in outer:
        return outer, raw_bytes

    raise ReceiveError(f"unrecognized t3_thread_read response wrapper keys: {sorted(outer.keys())!r}")


def _validate_manifest(manifest: Any, *, max_size: int = DEFAULT_MAX_SIZE, max_parts: int = _DEFAULT_MAX_PARTS) -> dict:
    if not isinstance(manifest, dict):
        raise ReceiveError("manifest must be a JSON object")
    if set(manifest.keys()) != set(MANIFEST_KEYS):
        extra = sorted(set(manifest.keys()) - set(MANIFEST_KEYS))
        missing = sorted(set(MANIFEST_KEYS) - set(manifest.keys()))
        raise ReceiveError(f"manifest key allowlist violation (extra={extra}, missing={missing})")
    if manifest["type"] != "artifact_manifest":
        raise ReceiveError(f"unexpected manifest type: {manifest['type']!r}")
    if manifest["version"] != PROTOCOL_VERSION or isinstance(manifest["version"], bool):
        raise ReceiveError(f"unsupported manifest version: {manifest['version']!r}")
    try:
        name = validate_name(manifest["name"])
        source = validate_source(manifest["source"])
        digest = validate_sha256(manifest["sha256"])
        part_limit = validate_max_part_b64_chars(manifest["max_part_b64_chars"])
        expected_media = media_type_for_name(name)
    except ValueError as exc:
        raise ReceiveError(str(exc)) from exc
    if manifest["media_type"] != expected_media:
        raise ReceiveError(f"manifest media_type {manifest['media_type']!r} mismatches name {name!r}")
    for key in ("width", "height", "size", "parts"):
        val = manifest[key]
        if isinstance(val, bool) or not isinstance(val, int) or val <= 0:
            raise ReceiveError(f"manifest {key} must be a positive integer")
    size = manifest["size"]
    if size > max_size:
        raise ReceiveError(f"manifest size {size} exceeds limit {max_size}")
    parts = manifest["parts"]
    expected_parts = math.ceil((((size + 2) // 3) * 4) / part_limit)
    if parts > max_parts or parts != expected_parts:
        raise ReceiveError(f"manifest parts {parts} does not match expected {expected_parts}")
    return {
        "type": "artifact_manifest",
        "version": PROTOCOL_VERSION,
        "name": name,
        "source": source,
        "media_type": expected_media,
        "width": manifest["width"],
        "height": manifest["height"],
        "size": size,
        "sha256": digest,
        "parts": parts,
        "max_part_b64_chars": part_limit,
    }


def _validate_part(part: Any, manifest: dict) -> dict:
    if not isinstance(part, dict):
        raise ReceiveError("part must be a JSON object")
    if set(part.keys()) != set(PART_KEYS):
        extra = sorted(set(part.keys()) - set(PART_KEYS))
        missing = sorted(set(PART_KEYS) - set(part.keys()))
        raise ReceiveError(f"part key allowlist violation (extra={extra}, missing={missing})")
    if part["type"] != "artifact_part":
        raise ReceiveError(f"unexpected part type: {part['type']!r}")
    if part["version"] != PROTOCOL_VERSION or isinstance(part["version"], bool):
        raise ReceiveError(f"unsupported part version: {part['version']!r}")
    if part["name"] != manifest["name"]:
        raise ReceiveError(f"part name {part['name']!r} != manifest name {manifest['name']!r}")
    if part["sha256"] != manifest["sha256"]:
        raise ReceiveError("part sha256 does not match manifest sha256")
    if isinstance(part["parts"], bool) or part["parts"] != manifest["parts"]:
        raise ReceiveError("part total count does not match manifest")
    idx = part["part"]
    if isinstance(idx, bool) or not isinstance(idx, int) or idx < 1 or idx > manifest["parts"]:
        raise ReceiveError(f"part index out of range: {idx!r}")
    b64 = part["b64"]
    if not isinstance(b64, str) or not (1 <= len(b64) <= manifest["max_part_b64_chars"] <= MAX_PART_B64_CHARS):
        raise ReceiveError(f"part {idx} b64 length invalid")
    if not _B64_CHARS_RE.fullmatch(b64):
        raise ReceiveError(f"part {idx} contains non-base64 characters")
    if idx < manifest["parts"]:
        if len(b64) != manifest["max_part_b64_chars"]:
            raise ReceiveError(f"non-final part {idx} length {len(b64)} != {manifest['max_part_b64_chars']}")
        if "=" in b64:
            raise ReceiveError(f"non-final part {idx} contains base64 padding")
    return part


def _verify_with_pillow_if_available(raw: bytes, media_type: str, width: int, height: int) -> bool:
    """If Pillow is installed locally, verify full image decode & dimensions."""
    try:
        from PIL import Image  # type: ignore[import-not-found]
    except ImportError:
        return False
    expected_fmt = "PNG" if media_type == "image/png" else "WEBP"
    try:
        with Image.open(io.BytesIO(raw)) as img:
            if img.format != expected_fmt:
                raise ReceiveError(f"Pillow format {img.format!r} != expected {expected_fmt!r}")
            if img.size != (width, height):
                raise ReceiveError(f"Pillow dimensions {img.size} != expected {(width, height)}")
            img.load()
    except ReceiveError:
        raise
    except Exception as exc:
        raise ReceiveError(f"Pillow decode verification failed: {exc}") from exc
    return True


def assemble_and_write(
    manifest_obj: dict,
    part_objs: list[dict],
    out_dir: Path,
    *,
    expected_source: str | None = None,
    max_size: int = DEFAULT_MAX_SIZE,
    overwrite: bool = False,
) -> dict:
    """Strictly validate manifest + parts, verify image bytes, and write atomically."""
    if expected_source is not None:
        try:
            expected_source = validate_source(expected_source)
        except ValueError as exc:
            raise ReceiveError(str(exc)) from exc
    manifest = _validate_manifest(manifest_obj, max_size=max_size)
    if expected_source is not None and manifest["source"] != expected_source:
        raise ReceiveError(
            f"manifest source {manifest['source']!r} != expected_source {expected_source!r}"
        )
    parts_by_index: dict[int, dict] = {}
    for raw_part in part_objs:
        part = _validate_part(raw_part, manifest)
        idx = part["part"]
        if idx in parts_by_index:
            if parts_by_index[idx]["b64"] != part["b64"]:
                raise ReceiveError(f"conflicting duplicate for part {idx}")
            continue
        parts_by_index[idx] = part

    missing = [i for i in range(1, manifest["parts"] + 1) if i not in parts_by_index]
    if missing:
        raise ReceiveError(f"missing artifact parts: {missing[:10]}")

    full_b64 = "".join(parts_by_index[i]["b64"] for i in range(1, manifest["parts"] + 1))
    if len(full_b64) % 4 != 0:
        raise ReceiveError("concatenated base64 length is not a multiple of 4")
    try:
        raw = base64.b64decode(full_b64, validate=True)
    except Exception as exc:
        raise ReceiveError(f"base64 decode failed: {exc}") from exc
    if base64.b64encode(raw).decode("ascii") != full_b64:
        raise ReceiveError("non-canonical base64 payload")
    if len(raw) != manifest["size"]:
        raise ReceiveError(f"decoded size {len(raw)} != manifest size {manifest['size']}")
    actual_sha = hashlib.sha256(raw).hexdigest()
    if actual_sha != manifest["sha256"]:
        raise ReceiveError(f"sha256 mismatch: {actual_sha} != {manifest['sha256']}")

    try:
        media_type, width, height = inspect_image_bytes(raw)
    except ValueError as exc:
        raise ReceiveError(f"image header verification failed: {exc}") from exc
    if media_type != manifest["media_type"]:
        raise ReceiveError(f"decoded media_type {media_type!r} != manifest {manifest['media_type']!r}")
    if (width, height) != (manifest["width"], manifest["height"]):
        raise ReceiveError(
            f"decoded dimensions {width}x{height} != manifest {manifest['width']}x{manifest['height']}"
        )
    pillow_verified = _verify_with_pillow_if_available(raw, media_type, width, height)

    # All validation passed — now safely resolve destination and write atomically.
    out_root = _ensure_private_dir(out_dir)
    dest = out_root / manifest["name"]
    if dest.parent.resolve() != out_root.resolve():
        raise ReceiveError(f"destination path traversal refused: {dest}")
    try:
        atomic_write_bytes(dest, raw, mode=0o600, overwrite=overwrite)
    except (ValueError, OSError) as exc:
        raise ReceiveError(f"atomic write failed: {exc}") from exc

    return {
        "output_path": str(dest),
        "name": manifest["name"],
        "source": manifest["source"],
        "media_type": media_type,
        "width": width,
        "height": height,
        "size": len(raw),
        "sha256": actual_sha,
        "parts": manifest["parts"],
        "pillow_verified": pillow_verified,
    }


def receive_from_exported_json(
    bundle_path: Path,
    out_dir: Path,
    *,
    expected_source: str | None = None,
    max_size: int = DEFAULT_MAX_SIZE,
    overwrite: bool = False,
) -> dict:
    """Portable receiver mode: read a plain exported JSON bundle and write validated artifact."""
    t0 = time.monotonic()
    try:
        bundle = json.loads(Path(bundle_path).read_text(encoding="utf-8"))
    except Exception as exc:
        raise ReceiveError(f"failed to read exported JSON bundle: {exc}") from exc
    if not isinstance(bundle, dict) or set(bundle.keys()) != {"manifest", "parts"}:
        raise ReceiveError("exported JSON bundle must have exactly keys {'manifest', 'parts'}")
    if not isinstance(bundle["parts"], list):
        raise ReceiveError("exported JSON bundle 'parts' must be a list")
    result = assemble_and_write(
        bundle["manifest"],
        bundle["parts"],
        out_dir,
        expected_source=expected_source,
        max_size=max_size,
        overwrite=overwrite,
    )
    result["mode"] = "json"
    result["elapsed_s"] = round(time.monotonic() - t0, 4)
    return result


def _validate_thread_envelope(resp: dict, expected_thread_id: str) -> list[dict]:
    thread = resp.get("thread")
    if not isinstance(thread, dict) or thread.get("threadId") != expected_thread_id:
        raise ReceiveError(
            f"threadId mismatch: expected {expected_thread_id!r}, got {thread.get('threadId') if isinstance(thread, dict) else None!r}"
        )
    items = resp.get("items")
    if not isinstance(items, list):
        raise ReceiveError("t3_thread_read response missing 'items' list")
    return items


def _check_slice_framing(item: dict, *, expected_thread_id: str, expected_offset: int) -> tuple[str, bool, int | None]:
    src_thread = item.get("sourceThreadId")
    if src_thread is not None and src_thread != expected_thread_id:
        raise ReceiveError(f"item sourceThreadId mismatch: {src_thread!r} != {expected_thread_id!r}")
    if "textOffset" in item and item["textOffset"] is not None:
        returned_offset = item["textOffset"]
        if isinstance(returned_offset, bool) or not isinstance(returned_offset, int) or returned_offset != expected_offset:
            raise ReceiveError(
                f"returned textOffset {returned_offset!r} != expected {expected_offset}"
            )
    text = item.get("text")
    if not isinstance(text, str):
        raise ReceiveError("command_execution item missing string 'text'")
    truncated = item.get("textTruncated")
    if not isinstance(truncated, bool):
        raise ReceiveError(f"item textTruncated must be bool, got {truncated!r}")
    next_offset = item.get("nextTextOffset")
    if truncated:
        if isinstance(next_offset, bool) or not isinstance(next_offset, int):
            raise ReceiveError(f"truncated item missing integer nextTextOffset: {next_offset!r}")
        expected_next = expected_offset + len(text)
        if next_offset <= expected_offset or next_offset != expected_next:
            raise ReceiveError(
                f"non-contiguous slice offset: offset={expected_offset}, len={len(text)}, nextTextOffset={next_offset}"
            )
    else:
        if next_offset is not None:
            raise ReceiveError(f"terminal slice must have null/omitted nextTextOffset, got {next_offset!r}")
    return text, truncated, next_offset


def _is_artifact_candidate_text(text: str, command_input: str | None = None) -> bool:
    if '"artifact_manifest"' in text or '"artifact_part"' in text:
        return True
    if command_input and "artifact_export.py" in command_input:
        return True
    return False


def _extract_completed_command_json(item: dict, full_text: str, saw_truncation_marker: bool) -> dict | None:
    """Validate completed command framing and extract a single artifact JSON object, or None if unrelated."""
    is_candidate = _is_artifact_candidate_text(full_text, item.get("commandInput"))
    if saw_truncation_marker:
        if is_candidate:
            raise ReceiveError(f"upstream truncation marker {UPSTREAM_TRUNCATION_MARKER!r} detected")
        return None

    exit_match = _EXIT_CODE_RE.search(full_text)
    explicit_exit = item.get("exitCode")
    if explicit_exit is not None:
        if isinstance(explicit_exit, bool) or explicit_exit != 0:
            if is_candidate:
                raise ReceiveError(f"command exited with non-zero exitCode={explicit_exit!r}")
            return None

    if exit_match is not None:
        code = int(exit_match.group(1))
        if code != 0:
            if is_candidate:
                raise ReceiveError(f"command exited with non-zero code {code}")
            return None
        marker = "\nCommand output:\n"
        idx = full_text.find(marker, exit_match.end())
        if idx < 0:
            if is_candidate:
                raise ReceiveError("completed command missing 'Command output:' framing")
            return None
        stdout = full_text[idx + len(marker) :]
    elif explicit_exit == 0:
        stdout = item.get("commandOutput") if isinstance(item.get("commandOutput"), str) else full_text
    else:
        if is_candidate:
            raise ReceiveError("command_execution item missing exit code 0 framing")
        return None

    stripped = stdout.strip()
    if not stripped.startswith("{") or not stripped.endswith("}"):
        if is_candidate:
            raise ReceiveError("artifact command output is not a single JSON object")
        return None
    try:
        parsed = json.loads(stripped)
    except json.JSONDecodeError as exc:
        if is_candidate:
            raise ReceiveError(f"artifact command output JSON parse error: {exc}") from exc
        return None
    if not isinstance(parsed, dict):
        return None
    if parsed.get("type") in ("artifact_manifest", "artifact_part"):
        return parsed
    return None


def receive_from_t3_thread(
    *,
    thread_id: str,
    out_dir: Path,
    receipts_dir: Path,
    dispatch: Callable[[str, dict], Any] | None = None,
    tool_name: str | None = None,
    mcp_name: str = "t3-code",
    run_id: str | None = None,
    artifact_name: str | None = None,
    expected_source: str | None = None,
    after_position: int = -1,
    max_size: int = DEFAULT_MAX_SIZE,
    overwrite: bool = False,
) -> dict:
    """Receive and verify an artifact from a T3 thread using ONLY read-only `t3_thread_read`."""
    if not isinstance(thread_id, str) or not thread_id.strip():
        raise ReceiveError("thread_id must be a non-empty string")
    if isinstance(after_position, bool) or not isinstance(after_position, int) or after_position < -1:
        raise ReceiveError(f"after_position must be an integer >= -1, got {after_position!r}")
    if artifact_name is not None:
        try:
            artifact_name = validate_name(artifact_name)
        except ValueError as exc:
            raise ReceiveError(str(exc)) from exc
    if expected_source is not None:
        try:
            expected_source = validate_source(expected_source)
        except ValueError as exc:
            raise ReceiveError(str(exc)) from exc

    if dispatch is None:
        discovered_tool, dispatch = discover_hermes_thread_read_tool(mcp_name=mcp_name)
        resolved_tool = validate_read_only_tool_name(tool_name or discovered_tool)
    else:
        resolved_tool = validate_read_only_tool_name(tool_name or "t3_thread_read")

    receipts_root = _ensure_private_dir(receipts_dir)
    t0 = time.monotonic()
    read_calls = 0
    raw_bytes_total = 0

    def _call_read(args: dict, label: str) -> dict:
        nonlocal read_calls, raw_bytes_total
        read_calls += 1
        raw_res = dispatch(resolved_tool, args)
        parsed, raw_bytes = _parse_dispatch_result(raw_res)
        raw_bytes_total += len(raw_bytes)
        receipt_path = receipts_root / f"read-{read_calls:04d}-{label}.json"
        atomic_write_bytes(receipt_path, raw_bytes, mode=0o600, overwrite=True)
        return parsed

    manifests: list[dict] = []
    parts: list[dict] = []
    after_pos = after_position
    seen_item_ids: set[str] = set()

    for page_num in range(1, _DEFAULT_MAX_PAGES + 1):
        resp = _call_read(
            {
                "threadId": thread_id,
                "view": "activity",
                "afterPosition": after_pos,
                "limit": 100,
                "maxCharsPerItem": 20000,
            },
            f"page-{page_num:03d}",
        )
        items = _validate_thread_envelope(resp, thread_id)
        for item in items:
            if not isinstance(item, dict):
                raise ReceiveError("thread activity item must be an object")
            item_id = item.get("itemId")
            if not isinstance(item_id, str) or not item_id:
                raise ReceiveError("thread activity item missing itemId")
            if item_id in seen_item_ids:
                continue
            seen_item_ids.add(item_id)

            src_thread = item.get("sourceThreadId")
            if src_thread is not None and src_thread != thread_id:
                raise ReceiveError(f"item sourceThreadId mismatch: {src_thread!r} != {thread_id!r}")

            item_pos = item.get("position")
            if after_position >= 0:
                if isinstance(item_pos, bool) or not isinstance(item_pos, int):
                    raise ReceiveError(
                        f"item {item_id!r} missing integer position with after_position={after_position}"
                    )
                if item_pos <= after_position:
                    continue

            item_run_id = item.get("runId")
            if run_id is not None and item_run_id != run_id:
                continue

            if item.get("type") != "command_execution":
                continue

            initial_text, truncated, next_offset = _check_slice_framing(
                item, expected_thread_id=thread_id, expected_offset=0
            )
            if item.get("status") != "completed":
                if _is_artifact_candidate_text(initial_text, item.get("commandInput")):
                    raise ReceiveError(f"artifact command item {item_id!r} not completed (status={item.get('status')!r})")
                continue

            chunks = [initial_text]
            cmd_output_chunks = [item["commandOutput"]] if isinstance(item.get("commandOutput"), str) else []
            saw_trunc = (
                UPSTREAM_TRUNCATION_MARKER in initial_text
                or (isinstance(item.get("commandOutput"), str) and UPSTREAM_TRUNCATION_MARKER in item["commandOutput"])
            )
            slice_count = 0
            while truncated:
                slice_count += 1
                if slice_count > _DEFAULT_MAX_SLICES_PER_ITEM:
                    raise ReceiveError(f"item {item_id!r} exceeded max slice count")
                assert next_offset is not None
                slice_resp = _call_read(
                    {
                        "threadId": thread_id,
                        "itemId": item_id,
                        "textOffset": next_offset,
                        "view": "activity",
                        "maxCharsPerItem": 20000,
                    },
                    f"slice-{page_num:03d}-{slice_count:03d}",
                )
                slice_items = _validate_thread_envelope(slice_resp, thread_id)
                if len(slice_items) != 1 or not isinstance(slice_items[0], dict):
                    raise ReceiveError(f"expected exactly 1 item for itemId={item_id!r} slice")
                s_item = slice_items[0]
                if s_item.get("itemId") != item_id:
                    raise ReceiveError(f"slice itemId mismatch: {s_item.get('itemId')!r} != {item_id!r}")
                if s_item.get("runId") != item_run_id:
                    raise ReceiveError(f"slice runId mismatch: {s_item.get('runId')!r} != {item_run_id!r}")
                if s_item.get("type") != "command_execution" or s_item.get("status") != "completed":
                    raise ReceiveError(f"slice framing invalid for {item_id!r}")
                s_text, truncated, next_offset = _check_slice_framing(
                    s_item, expected_thread_id=thread_id, expected_offset=next_offset
                )
                if isinstance(s_item.get("commandOutput"), str):
                    cmd_output_chunks.append(s_item["commandOutput"])
                if UPSTREAM_TRUNCATION_MARKER in s_text or (
                    isinstance(s_item.get("commandOutput"), str) and UPSTREAM_TRUNCATION_MARKER in s_item["commandOutput"]
                ):
                    saw_trunc = True
                chunks.append(s_text)

            full_text = "".join(chunks)
            full_cmd_output = "".join(cmd_output_chunks)
            if UPSTREAM_TRUNCATION_MARKER in full_text or UPSTREAM_TRUNCATION_MARKER in full_cmd_output:
                saw_trunc = True
            obj = _extract_completed_command_json(item, full_text, saw_trunc)
            if obj is None:
                continue
            if artifact_name is not None and obj.get("name") != artifact_name:
                continue
            if obj["type"] == "artifact_manifest":
                manifests.append(obj)
            elif obj["type"] == "artifact_part":
                parts.append(obj)

        has_more = resp.get("hasMore")
        if not isinstance(has_more, bool):
            raise ReceiveError(f"t3_thread_read response 'hasMore' must be bool, got {has_more!r}")
        if not has_more:
            break
        next_pos = resp.get("nextPosition")
        if isinstance(next_pos, bool) or not isinstance(next_pos, int) or next_pos <= after_pos:
            raise ReceiveError(f"invalid pagination nextPosition={next_pos!r} after {after_pos!r}")
        after_pos = next_pos
    else:
        raise ReceiveError(f"thread exceeded max pages ({_DEFAULT_MAX_PAGES})")

    if not manifests:
        raise ReceiveError("no valid artifact_manifest found in completed command outputs")
    # Deduplicate identical manifests; reject conflicting manifests for the target artifact.
    unique_manifests: list[dict] = []
    for m in manifests:
        if m not in unique_manifests:
            unique_manifests.append(m)
    if len(unique_manifests) != 1:
        raise ReceiveError(f"expected 1 artifact_manifest (use --name to disambiguate), found {len(unique_manifests)}")

    result = assemble_and_write(
        unique_manifests[0],
        parts,
        out_dir,
        expected_source=expected_source,
        max_size=max_size,
        overwrite=overwrite,
    )
    elapsed_s = round(time.monotonic() - t0, 4)
    result.update(
        {
            "mode": "t3_thread_read",
            "tool_name": resolved_tool,
            "thread_id": thread_id,
            "after_position": after_position,
            "read_calls": read_calls,
            "raw_bytes": raw_bytes_total,
            "receipts_dir": str(receipts_root),
            "elapsed_s": elapsed_s,
        }
    )
    summary_bytes = (json.dumps(result, separators=(",", ":"), sort_keys=True) + "\n").encode("utf-8")
    atomic_write_bytes(receipts_root / "summary.json", summary_bytes, mode=0o600, overwrite=True)
    return result


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--from-json", type=Path, help="Portable plain exported JSON bundle path")
    src.add_argument("--thread-id", help="T3 threadId to read via stock Hermes registry t3_thread_read")
    ap.add_argument("--out-dir", type=Path, required=True, help="Private output directory for verified artifact")
    ap.add_argument("--receipts-dir", type=Path, help="Private directory for raw t3_thread_read receipts")
    ap.add_argument("--mcp-name", default="t3-code", help="Allowed MCP server name for Hermes discovery")
    ap.add_argument("--run-id", help="Optional runId filter for t3_thread_read")
    ap.add_argument("--name", help="Optional artifact filename filter")
    ap.add_argument("--expected-source", help="Optional exact manifest source label to pin")
    ap.add_argument("--after-position", type=int, default=-1, help="Start t3_thread_read pagination after this position")
    ap.add_argument("--max-size", type=int, default=DEFAULT_MAX_SIZE)
    ap.add_argument("--overwrite", action="store_true")

    args = ap.parse_args(argv)
    try:
        if args.from_json:
            res = receive_from_exported_json(
                args.from_json,
                args.out_dir,
                expected_source=args.expected_source,
                max_size=args.max_size,
                overwrite=args.overwrite,
            )
        else:
            if not args.receipts_dir:
                ap.error("--receipts-dir is required with --thread-id")
            res = receive_from_t3_thread(
                thread_id=args.thread_id,
                out_dir=args.out_dir,
                receipts_dir=args.receipts_dir,
                mcp_name=args.mcp_name,
                run_id=args.run_id,
                artifact_name=args.name,
                expected_source=args.expected_source,
                after_position=args.after_position,
                max_size=args.max_size,
                overwrite=args.overwrite,
            )
    except ReceiveError as exc:
        print(f"artifact_receive: ERROR: {exc}", file=os.sys.stderr)
        return 1
    print(json.dumps(res, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
