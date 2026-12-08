"""Co-op map catalogue read from the release's game.pk3, and the owner's choice.

Nothing here is hard-coded: a map is offered when the pk3 has maps/<name>.bsp.
Its title, description and author come from NZP's own maps/<name>.txt menu
file, and its picture from the menu thumbnail gfx/menu/custom/<name>.png.
scripts/nzp-start applies the same name rule before starting the server.
"""

from __future__ import annotations

import os
import re
import tempfile
import zipfile
from dataclasses import dataclass
from functools import lru_cache

MAP_NAME = re.compile(r"^[a-z0-9_-]{1,32}$")
DEFAULT_MAP = "ndu"
_TEXT_MAX = 2048
_IMAGE_MAX = 1024 * 1024
_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


@dataclass(frozen=True)
class MapInfo:
    name: str
    title: str
    description: str
    author: str
    image: str | None  # member path inside the pk3


def _clean(text: str, limit: int) -> str:
    text = "".join(ch for ch in text if ch.isprintable())
    return " ".join(text.split())[:limit]


def _description(lines: list[str]) -> str:
    # NZP wraps descriptions at a fixed width, splitting words with "-"
    # ("Ge-" / "rman"). Rejoin those, then join the rest with spaces.
    out = ""
    for raw in lines:
        line = raw.strip()
        if not line:
            continue
        if out.endswith("-") and len(out) > 1 and out[-2].isalpha() and line[:1].islower():
            out = out[:-1] + line
        else:
            out = f"{out} {line}" if out else line
    return _clean(out, 400)


def _parse_text(name: str, raw: bytes) -> tuple[str, str, str]:
    lines = raw[:_TEXT_MAX].decode("latin-1").splitlines()
    title = _clean(lines[0], 48) if lines else ""
    description = _description(lines[1:9])
    author = _clean(lines[9], 60) if len(lines) > 9 else ""
    return title or name, description, author


@lru_cache(maxsize=4)
def _catalogue(pk3: str, _mtime_ns: int, _size: int) -> tuple[MapInfo, ...]:
    with zipfile.ZipFile(pk3) as archive:
        members = archive.namelist()
        images = {m[len("gfx/menu/custom/"):-len(".png")].lower(): m
                  for m in members
                  if m.lower().startswith("gfx/menu/custom/") and m.lower().endswith(".png")}
        maps = []
        for member in members:
            if not (member.startswith("maps/") and member.endswith(".bsp")):
                continue
            name = member[len("maps/"):-len(".bsp")]
            if not MAP_NAME.match(name):
                continue
            try:
                info = archive.getinfo(f"maps/{name}.txt")
                text = archive.read(info) if info.file_size <= _TEXT_MAX else b""
            except KeyError:
                text = b""
            title, description, author = _parse_text(name, text)
            maps.append(MapInfo(name, title, description, author, images.get(name)))
    # The default map first, then alphabetically by title.
    maps.sort(key=lambda m: (m.name != DEFAULT_MAP, m.title.lower()))
    return tuple(maps)


def available_maps(pk3: str) -> tuple[MapInfo, ...]:
    """Maps in the pk3, or an empty tuple when it can't be read."""
    try:
        stat = os.stat(pk3)
        return _catalogue(pk3, stat.st_mtime_ns, stat.st_size)
    except (OSError, zipfile.BadZipFile):
        return ()


def map_image(pk3: str, name: str) -> bytes | None:
    """The map's menu thumbnail as PNG bytes, only for a listed map."""
    info = next((m for m in available_maps(pk3) if m.name == name), None)
    if info is None or info.image is None:
        return None
    try:
        with zipfile.ZipFile(pk3) as archive:
            member = archive.getinfo(info.image)
            if member.file_size > _IMAGE_MAX:
                return None
            data = archive.read(member)
    except (OSError, KeyError, zipfile.BadZipFile):
        return None
    return data if data.startswith(_PNG_MAGIC) else None


def read_choice(path: str) -> str:
    try:
        with open(path, encoding="ascii") as handle:
            value = handle.read(64).strip()
    except (OSError, UnicodeDecodeError):
        return DEFAULT_MAP
    return value if MAP_NAME.match(value) else DEFAULT_MAP


def write_choice(path: str, name: str) -> None:
    """Atomically save the owner's choice (0640; the setgid directory gives it group nzp-game)."""
    if not MAP_NAME.match(name):
        raise ValueError("invalid map name")
    fd, tmp = tempfile.mkstemp(prefix=".map-", dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, "w", encoding="ascii") as handle:
            os.fchmod(handle.fileno(), 0o640)
            handle.write(name + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
