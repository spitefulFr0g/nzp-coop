"""Unit tests for private read-only artifact export and fail-closed receiver."""
from __future__ import annotations

import base64
import hashlib
import json
import os
import stat
import struct
import subprocess
import sys
import tempfile
import unittest
import zlib
from pathlib import Path

from verification import artifact_export, artifact_receive


def make_png(width: int = 2, height: int = 2) -> bytes:
    """Build a valid minimal RGB PNG with the given dimensions."""
    sig = b"\x89PNG\r\n\x1a\n"

    def chunk(ctype: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    raw = b"".join(b"\x00" + (b"\x10\x20\x30" * width) for _ in range(height))
    idat = zlib.compress(raw)
    return sig + chunk(b"IHDR", ihdr) + chunk(b"IDAT", idat) + chunk(b"IEND", b"")


def make_vp8l_webp(width: int = 3, height: int = 4) -> bytes:
    """Build a valid minimal RIFF/WEBP VP8L header with the given dimensions."""
    bits = ((width - 1) & 0x3FFF) | (((height - 1) & 0x3FFF) << 14)
    payload = b"\x2f" + struct.pack("<I", bits) + b"\x00\x00\x00"
    chunk = b"VP8L" + struct.pack("<I", len(payload)) + payload
    if len(payload) % 2:
        chunk += b"\x00"
    return b"RIFF" + struct.pack("<I", 4 + len(chunk)) + b"WEBP" + chunk


def make_vp8x_webp(width: int = 640, height: int = 400) -> bytes:
    """Build a valid minimal RIFF/WEBP VP8X header with the given dimensions."""
    w_m1 = (width - 1).to_bytes(3, "little")
    h_m1 = (height - 1).to_bytes(3, "little")
    payload = b"\x00\x00\x00\x00" + w_m1 + h_m1
    chunk = b"VP8X" + struct.pack("<I", len(payload)) + payload
    return b"RIFF" + struct.pack("<I", 4 + len(chunk)) + b"WEBP" + chunk


def make_vp8_webp(width: int = 120, height: int = 80) -> bytes:
    """Build a valid minimal RIFF/WEBP VP8 (lossy) header with the given dimensions."""
    # 3-byte frame tag (keyframe bit 0 == 0), 3-byte start code 9d 01 2a, 2-byte w, 2-byte h
    payload = b"\x00\x00\x00\x9d\x01\x2a" + struct.pack("<HH", width, height)
    chunk = b"VP8 " + struct.pack("<I", len(payload)) + payload
    return b"RIFF" + struct.pack("<I", 4 + len(chunk)) + b"WEBP" + chunk


# Genuinely decodable 12x8 WebP (libwebp VP8X+ICCP+VP8 bitstream) for full decoder tests.
_VALID_WEBP_12X8_B64 = (
    "UklGRhYCAABXRUJQVlA4WAoAAAAgAAAACwAABwAASUNDUMgBAAAAAAHIAAAAAAQwAABtbnRyUkdCIFhZWiAH4AABAA"
    "EAAAAAAABhY3NwAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAQAA9tYAAQAAAADTLQAAAAAAAAAAAAAAAAAAAAAA"
    "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAlkZXNjAAAA8AAAACRyWFlaAAABFAAAABRnWFlaAAABKA"
    "AAABRiWFlaAAABPAAAABR3dHB0AAABUAAAABRyVFJDAAABZAAAAChnVFJDAAABZAAAAChiVFJDAAABZAAAAChjcHJ0"
    "AAABjAAAADxtbHVjAAAAAAAAAAEAAAAMZW5VUwAAAAgAAAAcAHMAUgBHAEJYWVogAAAAAAAAb6IAADj1AAADkFhZWi"
    "AAAAAAAABimQAAt4UAABjaWFlaIAAAAAAAACSgAAAPhAAAts9YWVogAAAAAAAA9tYAAQAAAADTLXBhcmEAAAAAAAQA"
    "AAACZmYAAPKnAAANWQAAE9AAAApbAAAAAAAAAABtbHVjAAAAAAAAAAEAAAAMZW5VUwAAACAAAAAcAEcAbwBvAGcAbA"
    "BlACAASQBuAGMALgAgADIAMAAxADZWUDggKAAAALABAJ0BKgwACAAAwBIljAJ0ugAEMAAA/v5mof5mtjZ5RHrz1MW4"
    "AAA="
)

def make_valid_webp_12x8() -> bytes:
    """Return a genuinely decodable 12x8 WebP image."""
    return base64.b64decode(_VALID_WEBP_12X8_B64)


def _cmd_item(
    *,
    position: int,
    thread_id: str,
    run_id: str,
    item_id: str,
    payload_obj: dict,
    status: str = "completed",
    item_type: str = "command_execution",
    exit_code_line: str = "Command exited with code 0.",
    extra_prefix: str = "",
) -> dict:
    body = json.dumps(payload_obj, separators=(",", ":"))
    cmd_out = f"{exit_code_line}\n\nCommand output:\n{extra_prefix}{body}\r\n"
    text = f"$ python3 verification/artifact_export.py ...\n{cmd_out}"
    return {
        "position": position,
        "sourceThreadId": thread_id,
        "itemId": item_id,
        "runId": run_id,
        "type": item_type,
        "status": status,
        "text": text,
        "commandOutput": cmd_out,
        "textTruncated": False,
    }


def _make_fake_t3_dispatcher(
    *,
    thread_id: str,
    items: list[dict],
    slice_size: int | None = None,
    page_size: int = 10,
):
    """Simulate read-only t3_thread_read with pagination and itemId/textOffset slicing."""
    by_id = {it["itemId"]: it for it in items}
    calls: list[tuple[str, dict]] = []

    def dispatch(tool_name: str, args: dict) -> dict:
        calls.append((tool_name, dict(args)))
        if args.get("threadId") != thread_id:
            raise AssertionError(f"unexpected threadId: {args.get('threadId')}")
        if "itemId" in args:
            full = by_id[args["itemId"]]
            offset = int(args.get("textOffset", 0))
            full_text = full["text"]
            limit = slice_size or int(args.get("maxCharsPerItem", 20000))
            chunk = full_text[offset : offset + limit]
            end = offset + len(chunk)
            truncated = end < len(full_text)
            item = dict(full)
            item["text"] = chunk
            item["commandOutput"] = chunk
            item["textTruncated"] = truncated
            if truncated:
                item["nextTextOffset"] = end
            else:
                item["nextTextOffset"] = None
            return {
                "thread": {"threadId": thread_id},
                "items": [item],
                "nextPosition": full["position"],
                "hasMore": False,
            }

        after = int(args.get("afterPosition", -1))
        matching = [it for it in items if it["position"] > after]
        page = matching[:page_size]
        out_items = []
        for it in page:
            item = dict(it)
            if slice_size is not None and len(item["text"]) > slice_size:
                item["text"] = item["text"][:slice_size]
                item["commandOutput"] = item["text"]
                item["textTruncated"] = True
                item["nextTextOffset"] = slice_size
            out_items.append(item)
        has_more = len(matching) > page_size
        next_pos = page[-1]["position"] if page else after
        return {
            "thread": {"threadId": thread_id},
            "items": out_items,
            "nextPosition": next_pos,
            "hasMore": has_more,
        }

    return dispatch, calls


class ExporterTests(unittest.TestCase):
    def test_parses_png_and_webp_headers(self):
        self.assertEqual(artifact_export.inspect_image_bytes(make_png(17, 29)), ("image/png", 17, 29))
        self.assertEqual(artifact_export.inspect_image_bytes(make_vp8l_webp(31, 43)), ("image/webp", 31, 43))
        self.assertEqual(artifact_export.inspect_image_bytes(make_vp8x_webp(640, 400)), ("image/webp", 640, 400))
        self.assertEqual(artifact_export.inspect_image_bytes(make_vp8_webp(120, 80)), ("image/webp", 120, 80))

        with self.assertRaises(ValueError):
            artifact_export.inspect_image_bytes(b"not an image")
        with self.assertRaises(ValueError):
            artifact_export.inspect_image_bytes(make_png(0, 10))

    def test_exports_compact_manifest_and_parts_bounded_to_6800_b64_chars(self):
        data = make_png(64, 64) + b"\x00" * 12000  # forces multiple parts
        # Keep valid PNG by embedding extra data inside an ancillary chunk before IEND
        sig = b"\x89PNG\r\n\x1a\n"
        ihdr_data = struct.pack(">IIBBBBB", 64, 64, 8, 2, 0, 0, 0)

        def mk(ctype: bytes, payload: bytes) -> bytes:
            return struct.pack(">I", len(payload)) + ctype + payload + struct.pack(">I", zlib.crc32(ctype + payload) & 0xFFFFFFFF)

        raw = b"".join(b"\x00" + (b"\x01\x02\x03" * 64) for _ in range(64))
        png = sig + mk(b"IHDR", ihdr_data) + mk(b"tEXt", b"pad\x00" + b"A" * 12000) + mk(b"IDAT", zlib.compress(raw)) + mk(b"IEND", b"")

        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "sample.png"
            src.write_bytes(png)
            bundle = artifact_export.export_bundle(src, source="run-1/sample.png")
            manifest = bundle["manifest"]
            parts = bundle["parts"]

            self.assertEqual(set(manifest.keys()), set(artifact_export.MANIFEST_KEYS))
            self.assertEqual(manifest["name"], "sample.png")
            self.assertEqual(manifest["source"], "run-1/sample.png")
            self.assertEqual((manifest["width"], manifest["height"]), (64, 64))
            self.assertEqual(manifest["size"], len(png))
            self.assertEqual(manifest["sha256"], hashlib.sha256(png).hexdigest())
            self.assertGreater(manifest["parts"], 1)
            self.assertEqual(len(parts), manifest["parts"])
            for idx, part in enumerate(parts, start=1):
                self.assertEqual(set(part.keys()), set(artifact_export.PART_KEYS))
                self.assertEqual(part["part"], idx)
                self.assertLessEqual(len(part["b64"]), 6800)

            rebuilt = base64.b64decode("".join(p["b64"] for p in parts), validate=True)
            self.assertEqual(rebuilt, png)

    def test_rejects_unsafe_names_sources_and_oversized_part_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "ok.png"
            src.write_bytes(make_png(4, 4))
            for bad_name in ("../escape.png", "/abs.png", "sub/a.png", ".dot.png", "bad.txt", "a\\b.png"):
                with self.assertRaises(ValueError, msg=bad_name):
                    artifact_export.build_manifest(src, source="run/ok.png", name=bad_name)
            for bad_source in ("/etc/passwd", "../secret/ok.png", "a\\b.png", ""):
                with self.assertRaises(ValueError, msg=bad_source):
                    artifact_export.build_manifest(src, source=bad_source)
            for bad_limit in (0, -4, 6801, 6802):
                with self.assertRaises(ValueError, msg=str(bad_limit)):
                    artifact_export.build_manifest(src, source="run/ok.png", max_part_b64_chars=bad_limit)


class ReceiverTests(unittest.TestCase):
    def test_portable_json_roundtrip_png_and_webp_with_restrictive_perms(self):
        for fname, content, expected_dims in (
            ("shot.png", make_png(12, 8), (12, 8)),
            ("shot.webp", make_valid_webp_12x8(), (12, 8)),
        ):
            with tempfile.TemporaryDirectory() as tmp:
                tmp_path = Path(tmp)
                src = tmp_path / fname
                src.write_bytes(content)
                bundle_path = tmp_path / f"{fname}.bundle.json"
                artifact_export.write_bundle_json(src, bundle_path, source=f"candidate/{fname}")
                self.assertEqual(stat.S_IMODE(bundle_path.stat().st_mode), 0o600)

                out_dir = tmp_path / "received"
                result = artifact_receive.receive_from_exported_json(bundle_path, out_dir)
                out_file = Path(result["output_path"])
                self.assertEqual(out_file, out_dir / fname)
                self.assertEqual(out_file.read_bytes(), content)
                self.assertEqual(stat.S_IMODE(out_file.stat().st_mode), 0o600)
                self.assertEqual(stat.S_IMODE(out_dir.stat().st_mode), 0o700)
                self.assertEqual((result["width"], result["height"]), expected_dims)
                # No stray temp files
                self.assertEqual(sorted(p.name for p in out_dir.iterdir()), [fname])

    def test_t3_thread_read_reassembles_sliced_paginated_completed_commands_and_saves_receipts(self):
        png = make_png(20, 10)
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            src = tmp_path / "shot.png"
            src.write_bytes(png)
            bundle = artifact_export.export_bundle(src, source="cand/shot.png", max_part_b64_chars=32)
            self.assertGreater(len(bundle["parts"]), 2)

            thread_id = "mcp:launch:test-thread-1"
            run_id = "run:thread:test:ordinal:1"
            items = [
                {
                    "position": 1,
                    "sourceThreadId": thread_id,
                    "itemId": "item-noise-1",
                    "runId": run_id,
                    "type": "assistant_message",
                    "status": "completed",
                    "text": "Status update only.",
                    "textTruncated": False,
                },
                _cmd_item(
                    position=2,
                    thread_id=thread_id,
                    run_id=run_id,
                    item_id="item-manifest",
                    payload_obj=bundle["manifest"],
                ),
            ]
            for idx, part in enumerate(bundle["parts"], start=1):
                items.append(
                    _cmd_item(
                        position=2 + idx,
                        thread_id=thread_id,
                        run_id=run_id,
                        item_id=f"item-part-{idx}",
                        payload_obj=part,
                    )
                )

            dispatcher, calls = _make_fake_t3_dispatcher(
                thread_id=thread_id,
                items=items,
                slice_size=40,
                page_size=2,
            )
            out_dir = tmp_path / "out"
            receipts_dir = tmp_path / "receipts"
            res = artifact_receive.receive_from_t3_thread(
                thread_id=thread_id,
                out_dir=out_dir,
                receipts_dir=receipts_dir,
                dispatch=dispatcher,
                tool_name="mcp_example_t3_t3_thread_read",
                run_id=run_id,
            )
            self.assertEqual((out_dir / "shot.png").read_bytes(), png)
            self.assertGreater(res["read_calls"], 3)
            self.assertGreater(res["raw_bytes"], 0)
            self.assertGreaterEqual(res["elapsed_s"], 0.0)
            # Only the exact read-only t3_thread_read tool was ever dispatched
            self.assertTrue(all(name == "mcp_example_t3_t3_thread_read" for name, _ in calls))
            # Private raw receipts saved with restrictive permissions
            self.assertEqual(stat.S_IMODE(receipts_dir.stat().st_mode), 0o700)
            receipt_files = sorted(receipts_dir.glob("*.json"))
            self.assertTrue(receipt_files)
            for rf in receipt_files:
                self.assertEqual(stat.S_IMODE(rf.stat().st_mode), 0o600)

    def test_rejects_upstream_earlier_output_truncated_even_when_textTruncated_false(self):
        png = make_png(8, 8)
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            src = tmp_path / "shot.png"
            src.write_bytes(png)
            bundle = artifact_export.export_bundle(src, source="cand/shot.png")
            thread_id = "mcp:launch:test-trunc"
            run_id = "run:1"
            items = [
                _cmd_item(position=1, thread_id=thread_id, run_id=run_id, item_id="m", payload_obj=bundle["manifest"]),
                _cmd_item(
                    position=2,
                    thread_id=thread_id,
                    run_id=run_id,
                    item_id="p1",
                    payload_obj=bundle["parts"][0],
                    extra_prefix="[Earlier output truncated]\n",
                ),
            ]
            dispatcher, _ = _make_fake_t3_dispatcher(thread_id=thread_id, items=items)
            out_dir = tmp_path / "out"
            with self.assertRaises(artifact_receive.ReceiveError) as ctx:
                artifact_receive.receive_from_t3_thread(
                    thread_id=thread_id,
                    out_dir=out_dir,
                    receipts_dir=tmp_path / "receipts",
                    dispatch=dispatcher,
                    tool_name="t3_thread_read",
                )
            self.assertIn("Earlier output truncated", str(ctx.exception))
            self.assertFalse(out_dir.exists() and list(out_dir.iterdir()))

    def test_rejects_noncontiguous_offset_and_missing_terminal_null(self):
        png = make_png(8, 8)
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            src = tmp_path / "shot.png"
            src.write_bytes(png)
            bundle = artifact_export.export_bundle(src, source="cand/shot.png")
            thread_id = "mcp:launch:test-offset"
            run_id = "run:1"
            manifest_item = _cmd_item(
                position=1, thread_id=thread_id, run_id=run_id, item_id="m", payload_obj=bundle["manifest"]
            )

            # Case 1: textTruncated=False but nextTextOffset is not null
            bad_terminal = dict(manifest_item)
            bad_terminal["textTruncated"] = False
            bad_terminal["nextTextOffset"] = 123
            out_dir = tmp_path / "out1"
            with self.assertRaises(artifact_receive.ReceiveError):
                artifact_receive.receive_from_t3_thread(
                    thread_id=thread_id,
                    out_dir=out_dir,
                    receipts_dir=tmp_path / "r1",
                    dispatch=lambda _t, _a: {"thread": {"threadId": thread_id}, "items": [bad_terminal], "hasMore": False},
                    tool_name="t3_thread_read",
                )
            self.assertFalse(out_dir.exists() and list(out_dir.iterdir()))

            # Case 2: textTruncated=True with gap in nextTextOffset
            gap_item = dict(manifest_item)
            gap_item["text"] = manifest_item["text"][:30]
            gap_item["textTruncated"] = True
            gap_item["nextTextOffset"] = 35  # gap of 5 chars!
            out_dir2 = tmp_path / "out2"
            with self.assertRaises(artifact_receive.ReceiveError):
                artifact_receive.receive_from_t3_thread(
                    thread_id=thread_id,
                    out_dir=out_dir2,
                    receipts_dir=tmp_path / "r2",
                    dispatch=lambda _t, _a: {"thread": {"threadId": thread_id}, "items": [gap_item], "hasMore": False},
                    tool_name="t3_thread_read",
                )
            self.assertFalse(out_dir2.exists() and list(out_dir2.iterdir()))

    def test_rejects_thread_mismatch_nonzero_exit_noncommand_and_incomplete_status(self):
        png = make_png(8, 8)
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            src = tmp_path / "shot.png"
            src.write_bytes(png)
            bundle = artifact_export.export_bundle(src, source="cand/shot.png")
            thread_id = "mcp:launch:expected"
            run_id = "run:1"

            # Wrong threadId in response
            m_item = _cmd_item(position=1, thread_id="mcp:launch:other", run_id=run_id, item_id="m", payload_obj=bundle["manifest"])
            with self.assertRaises(artifact_receive.ReceiveError):
                artifact_receive.receive_from_t3_thread(
                    thread_id=thread_id,
                    out_dir=tmp_path / "o1",
                    receipts_dir=tmp_path / "r1",
                    dispatch=lambda _t, _a: {"thread": {"threadId": "mcp:launch:other"}, "items": [m_item], "hasMore": False},
                    tool_name="t3_thread_read",
                )

            # Non-zero exit code command
            bad_exit = _cmd_item(
                position=1,
                thread_id=thread_id,
                run_id=run_id,
                item_id="m",
                payload_obj=bundle["manifest"],
                exit_code_line="Command exited with code 1.",
            )
            with self.assertRaises(artifact_receive.ReceiveError):
                artifact_receive.receive_from_t3_thread(
                    thread_id=thread_id,
                    out_dir=tmp_path / "o2",
                    receipts_dir=tmp_path / "r2",
                    dispatch=lambda _t, _a: {"thread": {"threadId": thread_id}, "items": [bad_exit], "hasMore": False},
                    tool_name="t3_thread_read",
                )

            # Incomplete command status
            running_item = _cmd_item(
                position=1,
                thread_id=thread_id,
                run_id=run_id,
                item_id="m",
                payload_obj=bundle["manifest"],
                status="running",
            )
            with self.assertRaises(artifact_receive.ReceiveError):
                artifact_receive.receive_from_t3_thread(
                    thread_id=thread_id,
                    out_dir=tmp_path / "o3",
                    receipts_dir=tmp_path / "r3",
                    dispatch=lambda _t, _a: {"thread": {"threadId": thread_id}, "items": [running_item], "hasMore": False},
                    tool_name="t3_thread_read",
                )

            # Non-command item smuggling artifact JSON is ignored -> no manifest found -> fails closed
            smuggled = _cmd_item(
                position=1,
                thread_id=thread_id,
                run_id=run_id,
                item_id="m",
                payload_obj=bundle["manifest"],
                item_type="assistant_message",
            )
            with self.assertRaises(artifact_receive.ReceiveError):
                artifact_receive.receive_from_t3_thread(
                    thread_id=thread_id,
                    out_dir=tmp_path / "o4",
                    receipts_dir=tmp_path / "r4",
                    dispatch=lambda _t, _a: {"thread": {"threadId": thread_id}, "items": [smuggled], "hasMore": False},
                    tool_name="t3_thread_read",
                )

    def test_fail_closed_manifest_hash_dimensions_base64_and_no_files_written(self):
        png = make_png(10, 12)
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            src = tmp_path / "shot.png"
            src.write_bytes(png)
            base_bundle = artifact_export.export_bundle(src, source="cand/shot.png")

            mutations = [
                ("extra_key", lambda b: b["manifest"].update({"unexpected": 1})),
                ("bad_sha", lambda b: b["manifest"].update({"sha256": "0" * 64})),
                ("bad_size", lambda b: b["manifest"].update({"size": b["manifest"]["size"] + 1})),
                ("bad_dims", lambda b: b["manifest"].update({"width": 999})),
                ("bad_name_traversal", lambda b: b["manifest"].update({"name": "../evil.png"})),
                ("bad_part_limit", lambda b: b["manifest"].update({"max_part_b64_chars": 6804})),
                ("bad_base64", lambda b: b["parts"][0].update({"b64": "!!!not-base64!!!"})),
                ("missing_part", lambda b: b["parts"].clear()),
                ("wrong_media_type", lambda b: b["manifest"].update({"media_type": "image/webp", "name": "shot.webp"})),
            ]
            for label, mutate in mutations:
                bundle = json.loads(json.dumps(base_bundle))
                mutate(bundle)
                bpath = tmp_path / f"{label}.json"
                bpath.write_text(json.dumps(bundle))
                out_dir = tmp_path / f"out_{label}"
                with self.assertRaises(artifact_receive.ReceiveError, msg=label):
                    artifact_receive.receive_from_exported_json(bpath, out_dir)
                self.assertFalse(out_dir.exists() and list(out_dir.iterdir()), msg=f"files leaked on {label}")

    def test_rejects_non_readonly_tool_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(artifact_receive.ReceiveError):
                artifact_receive.receive_from_t3_thread(
                    thread_id="mcp:launch:t",
                    out_dir=Path(tmp) / "out",
                    receipts_dir=Path(tmp) / "r",
                    dispatch=lambda _t, _a: {},
                    tool_name="t3_thread_send",
                )

    def test_stock_hermes_registry_discovery_selects_only_readonly_t3_thread_read(self):
        import sys
        import types
        from unittest import mock

        discovered_args = []
        dispatched = []

        def fake_discover(*, allowed_mcp_names=None):
            discovered_args.append(allowed_mcp_names)
            return [
                {"name": "mcp_example_t3_t3_thread_send"},
                {"name": "mcp_example_t3_t3_thread_read"},
                {"name": "mcp_example_t3_delegate_task"},
            ]

        fake_tools = types.ModuleType("tools")
        fake_mcp = types.ModuleType("tools.mcp")
        fake_mgr = types.ModuleType("tools.mcp.manager")
        fake_mgr.discover_mcp_tools = fake_discover
        fake_reg_mod = types.ModuleType("tools.registry")
        fake_reg = types.SimpleNamespace(dispatch=lambda name, args: dispatched.append((name, args)))
        fake_reg_mod.registry = fake_reg

        with mock.patch.dict(
            sys.modules,
            {
                "tools": fake_tools,
                "tools.mcp": fake_mcp,
                "tools.mcp.manager": fake_mgr,
                "tools.registry": fake_reg_mod,
            },
        ):
            tool_name, dispatch = artifact_receive.discover_hermes_thread_read_tool("example_t3")
            self.assertEqual(discovered_args, [["example_t3"]])
            self.assertEqual(tool_name, "mcp_example_t3_t3_thread_read")
            dispatch(tool_name, {"threadId": "t1"})
            self.assertEqual(dispatched, [("mcp_example_t3_t3_thread_read", {"threadId": "t1"})])

    def test_refuses_slice_run_id_conflict_and_symlink_destination(self):
        png = make_png(8, 8)
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            src = tmp_path / "shot.png"
            src.write_bytes(png)
            bundle = artifact_export.export_bundle(src, source="cand/shot.png")
            thread_id = "mcp:launch:test-slice-run"
            m_item = _cmd_item(
                position=1, thread_id=thread_id, run_id="run:1", item_id="m", payload_obj=bundle["manifest"]
            )
            full_text = m_item["text"]

            def bad_run_dispatch(_tool: str, args: dict) -> dict:
                if "itemId" in args:
                    s = dict(m_item)
                    s["runId"] = "run:2"  # conflicting runId on slice!
                    s["text"] = full_text[20:]
                    s["textTruncated"] = False
                    s["nextTextOffset"] = None
                    return {"thread": {"threadId": thread_id}, "items": [s], "hasMore": False}
                p = dict(m_item)
                p["text"] = full_text[:20]
                p["textTruncated"] = True
                p["nextTextOffset"] = 20
                return {"thread": {"threadId": thread_id}, "items": [p], "hasMore": False}

            with self.assertRaises(artifact_receive.ReceiveError):
                artifact_receive.receive_from_t3_thread(
                    thread_id=thread_id,
                    out_dir=tmp_path / "out",
                    receipts_dir=tmp_path / "r",
                    dispatch=bad_run_dispatch,
                    tool_name="t3_thread_read",
                )

            # Symlink destination refused
            bpath = tmp_path / "b.json"
            bpath.write_text(json.dumps(bundle))
            out_dir = tmp_path / "symout"
            out_dir.mkdir(mode=0o700)
            victim = tmp_path / "victim.png"
            victim.write_bytes(b"keep")
            (out_dir / "shot.png").symlink_to(victim)
            with self.assertRaises(artifact_receive.ReceiveError):
                artifact_receive.receive_from_exported_json(bpath, out_dir, overwrite=True)
            self.assertEqual(victim.read_bytes(), b"keep")

    def test_derive_webp_refuses_in_place_overwrite_of_source_png(self):
        png = make_png(8, 8)
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "shot.png"
            src.write_bytes(png)
            with self.assertRaises(ValueError):
                artifact_export.derive_webp_via_playwright(
                    src,
                    src,
                    playwright_core=Path(tmp) / "unused-pw",
                    chromium=Path(tmp) / "unused-chrome",
                    overwrite=True,
                )
            self.assertEqual(src.read_bytes(), png)

    def test_rejects_returned_slice_textOffset_mismatch(self):
        png = make_png(8, 8)
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            src = tmp_path / "shot.png"
            src.write_bytes(png)
            bundle = artifact_export.export_bundle(src, source="cand/shot.png")
            thread_id = "mcp:launch:test-slice-offset"
            m_item = _cmd_item(
                position=1, thread_id=thread_id, run_id="run:1", item_id="m", payload_obj=bundle["manifest"]
            )
            p_item = _cmd_item(
                position=2, thread_id=thread_id, run_id="run:1", item_id="p1", payload_obj=bundle["parts"][0]
            )
            full_text = m_item["text"]

            def bad_offset_dispatch(_tool: str, args: dict) -> dict:
                if "itemId" in args:
                    s = dict(m_item)
                    s["textOffset"] = 999  # conflicting offset on terminal slice!
                    s["text"] = full_text[10:]
                    s["textTruncated"] = False
                    s["nextTextOffset"] = None
                    return {"thread": {"threadId": thread_id}, "items": [s], "hasMore": False}
                p = dict(m_item)
                p["textOffset"] = 0
                p["text"] = full_text[:10]
                p["textTruncated"] = True
                p["nextTextOffset"] = 10
                return {"thread": {"threadId": thread_id}, "items": [p, p_item], "hasMore": False}

            out_dir = tmp_path / "out"
            with self.assertRaises(artifact_receive.ReceiveError) as ctx:
                artifact_receive.receive_from_t3_thread(
                    thread_id=thread_id,
                    out_dir=out_dir,
                    receipts_dir=tmp_path / "r",
                    dispatch=bad_offset_dispatch,
                    tool_name="t3_thread_read",
                )
            self.assertIn("textOffset", str(ctx.exception))
            self.assertFalse(out_dir.exists() and list(out_dir.iterdir()))

    def test_rejects_truncation_marker_split_across_slice_boundary(self):
        png = make_png(8, 8)
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            src = tmp_path / "shot.png"
            src.write_bytes(png)
            bundle = artifact_export.export_bundle(src, source="cand/shot.png")
            thread_id = "mcp:launch:test-split-trunc"
            m_item = _cmd_item(
                position=1,
                thread_id=thread_id,
                run_id="run:1",
                item_id="m",
                payload_obj=bundle["manifest"],
                extra_prefix="[Earlier output truncated]\n",
            )
            full_text = m_item["text"]
            split_at = full_text.index("output truncated]")  # splits "[Earlier " and "output truncated]"

            def split_dispatch(_tool: str, args: dict) -> dict:
                if "itemId" in args:
                    s = dict(m_item)
                    s["textOffset"] = split_at
                    s["text"] = full_text[split_at:]
                    s["commandOutput"] = s["text"]
                    s["textTruncated"] = False
                    s["nextTextOffset"] = None
                    return {"thread": {"threadId": thread_id}, "items": [s], "hasMore": False}
                p = dict(m_item)
                p["textOffset"] = 0
                p["text"] = full_text[:split_at]
                p["commandOutput"] = p["text"]
                p["textTruncated"] = True
                p["nextTextOffset"] = split_at
                return {"thread": {"threadId": thread_id}, "items": [p], "hasMore": False}

            out_dir = tmp_path / "out"
            with self.assertRaises(artifact_receive.ReceiveError) as ctx:
                artifact_receive.receive_from_t3_thread(
                    thread_id=thread_id,
                    out_dir=out_dir,
                    receipts_dir=tmp_path / "r",
                    dispatch=split_dispatch,
                    tool_name="t3_thread_read",
                )
            self.assertIn("Earlier output truncated", str(ctx.exception))
            self.assertFalse(out_dir.exists() and list(out_dir.iterdir()))

    def test_refuses_ancestor_symlink_for_output_and_receipts_dirs(self):
        png = make_png(8, 8)
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            src = tmp_path / "shot.png"
            src.write_bytes(png)
            bundle = artifact_export.export_bundle(src, source="cand/shot.png")
            bpath = tmp_path / "b.json"
            bpath.write_text(json.dumps(bundle))

            real_target = tmp_path / "real_target"
            real_target.mkdir()
            sym_parent = tmp_path / "link_parent"
            sym_parent.symlink_to(real_target)

            # Ancestor symlink on out_dir refused
            with self.assertRaises(artifact_receive.ReceiveError):
                artifact_receive.receive_from_exported_json(bpath, sym_parent / "out")
            self.assertEqual(list(real_target.iterdir()), [])

            # Dot-dot through symlink refused (link_parent/../escaped.bin)
            escaped = sym_parent / ".." / "escaped.bin"
            with self.assertRaises(ValueError):
                artifact_export.atomic_write_bytes(escaped, b"data")
            self.assertFalse((tmp_path / "escaped.bin").exists())
            with self.assertRaises(artifact_receive.ReceiveError):
                artifact_receive.receive_from_exported_json(bpath, sym_parent / ".." / "out_escaped")
            self.assertFalse((tmp_path / "out_escaped").exists())

            # Ancestor symlink on receipts_dir refused
            with self.assertRaises(artifact_receive.ReceiveError):
                artifact_receive.receive_from_t3_thread(
                    thread_id="mcp:launch:sym",
                    out_dir=tmp_path / "safe_out",
                    receipts_dir=sym_parent / "receipts",
                    dispatch=lambda _t, _a: {"thread": {"threadId": "mcp:launch:sym"}, "items": [], "hasMore": False},
                    tool_name="t3_thread_read",
                )
            self.assertEqual(list(real_target.iterdir()), [])

    def test_pillow_decode_failure_fails_closed_with_no_files_written(self):
        import sys
        import types
        from unittest import mock

        class _FailingImage:
            format = "WEBP"
            size = (12, 8)

            def __enter__(self):
                return self

            def __exit__(self, *_exc):
                return False

            def load(self):
                raise OSError("failed to read next frame")

        fake_pil = types.ModuleType("PIL")
        fake_image = types.ModuleType("PIL.Image")
        fake_image.open = lambda _bio: _FailingImage()
        fake_pil.Image = fake_image

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            src = tmp_path / "header_only.webp"
            src.write_bytes(make_vp8l_webp(12, 8))
            bpath = tmp_path / "header_only.bundle.json"
            artifact_export.write_bundle_json(src, bpath, source="cand/header_only.webp")
            out_dir = tmp_path / "out"
            with mock.patch.dict(sys.modules, {"PIL": fake_pil, "PIL.Image": fake_image}):
                with self.assertRaises(artifact_receive.ReceiveError) as ctx:
                    artifact_receive.receive_from_exported_json(bpath, out_dir)
            self.assertIn("Pillow decode verification failed", str(ctx.exception))
            self.assertFalse(out_dir.exists() and list(out_dir.iterdir()))

    def test_hermes_dispatch_string_result_wrapper_unwraps_and_preserves_raw_receipt(self):
        png = make_png(12, 8)
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            src = tmp_path / "shot.png"
            src.write_bytes(png)
            bundle = artifact_export.export_bundle(src, source="cand/shot.png")
            thread_id = "mcp:launch:hermes-wrap"
            run_id = "run:wrap:1"
            items = [
                _cmd_item(position=165, thread_id=thread_id, run_id=run_id, item_id="m", payload_obj=bundle["manifest"]),
                _cmd_item(position=166, thread_id=thread_id, run_id=run_id, item_id="p1", payload_obj=bundle["parts"][0]),
            ]
            inner_dispatch, _ = _make_fake_t3_dispatcher(thread_id=thread_id, items=items)
            emitted_raw: list[str] = []

            def wrapped_dispatch(tool: str, args: dict) -> str:
                inner_json = json.dumps(inner_dispatch(tool, args), separators=(",", ":"))
                outer = json.dumps({"result": inner_json}, separators=(",", ":"))
                emitted_raw.append(outer)
                return outer

            out_dir = tmp_path / "out"
            receipts_dir = tmp_path / "receipts"
            res = artifact_receive.receive_from_t3_thread(
                thread_id=thread_id,
                out_dir=out_dir,
                receipts_dir=receipts_dir,
                dispatch=wrapped_dispatch,
                tool_name="mcp_example_t3_t3_thread_read",
                run_id=run_id,
            )
            self.assertEqual((out_dir / "shot.png").read_bytes(), png)
            self.assertEqual(res["read_calls"], 1)
            raw_receipt = (receipts_dir / "read-0001-page-001.json").read_text(encoding="utf-8")
            # Raw receipt must be preserved byte-for-byte unmodified!
            self.assertEqual(raw_receipt, emitted_raw[0])

    def test_hermes_dispatch_rejects_error_and_unknown_wrappers_fail_closed(self):
        thread_id = "mcp:launch:bad-wrap"
        bad_payloads = [
            json.dumps({"error": "upstream denied"}),
            json.dumps({"result": json.dumps({"thread": {"threadId": thread_id}, "items": [], "hasMore": False}), "extra": 1}),
            json.dumps({"result": "not-json"}),
            json.dumps({"result": 12345}),
            json.dumps({"unexpected": {"thread": {"threadId": thread_id}, "items": [], "hasMore": False}}),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            for idx, payload in enumerate(bad_payloads):
                out_dir = tmp_path / f"out_{idx}"
                with self.assertRaises(artifact_receive.ReceiveError, msg=payload):
                    artifact_receive.receive_from_t3_thread(
                        thread_id=thread_id,
                        out_dir=out_dir,
                        receipts_dir=tmp_path / f"r_{idx}",
                        dispatch=lambda _t, _a, p=payload: p,
                        tool_name="t3_thread_read",
                    )
                self.assertFalse(out_dir.exists() and list(out_dir.iterdir()))

    def test_after_position_skips_bootstrap_source_literals_and_validates_bounds(self):
        png = make_png(12, 8)
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            src = tmp_path / "shot.png"
            src.write_bytes(png)
            bundle = artifact_export.export_bundle(src, source="cand/shot.png")
            thread_id = "mcp:launch:after-pos"
            run_id = "run:after:1"
            items = [
                # Earlier bootstrap command containing literal '"artifact_manifest"' in Python source
                {
                    "position": 122,
                    "sourceThreadId": thread_id,
                    "itemId": "bootstrap-1",
                    "runId": run_id,
                    "type": "command_execution",
                    "status": "completed",
                    "text": '$ python3 -c "..."\nCommand exited with code 0.\n\nCommand output:\n{"type":"bootstrap_file","content":"\\"artifact_manifest\\""}\r\n',
                    "commandOutput": 'Command exited with code 0.\n\nCommand output:\n{"type":"bootstrap_file","content":"\\"artifact_manifest\\""}\r\n',
                    "textTruncated": False,
                },
                _cmd_item(position=165, thread_id=thread_id, run_id=run_id, item_id="m", payload_obj=bundle["manifest"]),
                _cmd_item(position=166, thread_id=thread_id, run_id=run_id, item_id="p1", payload_obj=bundle["parts"][0]),
            ]
            dispatcher, calls = _make_fake_t3_dispatcher(thread_id=thread_id, items=items)
            out_dir = tmp_path / "out"
            res = artifact_receive.receive_from_t3_thread(
                thread_id=thread_id,
                out_dir=out_dir,
                receipts_dir=tmp_path / "receipts",
                dispatch=dispatcher,
                tool_name="t3_thread_read",
                run_id=run_id,
                after_position=164,
            )
            self.assertEqual((out_dir / "shot.png").read_bytes(), png)
            self.assertEqual(calls[0][1]["afterPosition"], 164)
            self.assertEqual(res["after_position"], 164)

            for bad_pos in (-2, True):
                with self.assertRaises(artifact_receive.ReceiveError):
                    artifact_receive.receive_from_t3_thread(
                        thread_id=thread_id,
                        out_dir=tmp_path / "bad_out",
                        receipts_dir=tmp_path / "bad_r",
                        dispatch=dispatcher,
                        tool_name="t3_thread_read",
                        after_position=bad_pos,
                    )

            # Unfiltered upstream response: receiver itself must skip old positions and reject missing/malformed positions
            def unfiltered_dispatch(_tool: str, _args: dict) -> dict:
                return {"thread": {"threadId": thread_id}, "items": items, "nextPosition": 166, "hasMore": False}

            unfilt_out = tmp_path / "unfilt_out"
            res_unfilt = artifact_receive.receive_from_t3_thread(
                thread_id=thread_id,
                out_dir=unfilt_out,
                receipts_dir=tmp_path / "unfilt_r",
                dispatch=unfiltered_dispatch,
                tool_name="t3_thread_read",
                run_id=run_id,
                after_position=164,
            )
            self.assertEqual((unfilt_out / "shot.png").read_bytes(), png)
            self.assertEqual(res_unfilt["after_position"], 164)

            for bad_item_pos in (None, "165", True):
                bad_manifest = dict(items[1])
                if bad_item_pos is None:
                    bad_manifest.pop("position", None)
                else:
                    bad_manifest["position"] = bad_item_pos
                bad_out_pos = tmp_path / f"bad_pos_{bad_item_pos}"
                with self.assertRaises(artifact_receive.ReceiveError):
                    artifact_receive.receive_from_t3_thread(
                        thread_id=thread_id,
                        out_dir=bad_out_pos,
                        receipts_dir=tmp_path / f"bad_pos_r_{bad_item_pos}",
                        dispatch=lambda _t, _a, bm=bad_manifest: {
                            "thread": {"threadId": thread_id},
                            "items": [bm, items[2]],
                            "hasMore": False,
                        },
                        tool_name="t3_thread_read",
                        run_id=run_id,
                        after_position=164,
                    )
                self.assertFalse(bad_out_pos.exists() and list(bad_out_pos.iterdir()))

    def test_expected_source_pins_manifest_source_and_fails_closed_on_mismatch(self):
        png = make_png(12, 8)
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            src = tmp_path / "shot.png"
            src.write_bytes(png)
            bpath = tmp_path / "bundle.json"
            artifact_export.write_bundle_json(src, bpath, source="run-1/shot.png")

            ok_out = tmp_path / "ok_out"
            res = artifact_receive.receive_from_exported_json(bpath, ok_out, expected_source="run-1/shot.png")
            self.assertEqual(res["source"], "run-1/shot.png")
            self.assertEqual((ok_out / "shot.png").read_bytes(), png)

            bad_out = tmp_path / "bad_out"
            with self.assertRaises(artifact_receive.ReceiveError):
                artifact_receive.receive_from_exported_json(bpath, bad_out, expected_source="run-2/shot.png")
            self.assertFalse(bad_out.exists() and list(bad_out.iterdir()))

    def test_both_command_line_entry_points_start(self):
        root = Path(__file__).resolve().parents[2]
        for name in ("artifact_export", "artifact_receive"):
            for argv in ([f"verification/{name}.py"], ["-m", f"verification.{name}"]):
                with self.subTest(argv=argv):
                    proc = subprocess.run([sys.executable, "-B", *argv, "--help"], cwd=root, capture_output=True, text=True)
                    self.assertEqual(proc.returncode, 0, proc.stderr)
                    self.assertIn("usage:", proc.stdout)


if __name__ == "__main__":
    unittest.main()
