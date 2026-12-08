"""Owner and player passwords and the session keys tied to them.

Layout under the data volume (see docs/architecture.md):

  owner/password-hash.json   root:nzp-admin 0640  owner password hash (panel checks sign-in)
  owner/session-key          root:nzp-admin 0640  signs owner sessions; replaced when the owner password changes
  player/current             symlink to the active player set, set-<random>/, root 0755:
    credentials.json         root:nzp-auth  0640  player password hash + player session key (login app)
    password                 root:nzp-admin 0640  plaintext player password (panel Show/Copy only)
  secrets/owner-password     root:root      0600  only when no owner password was supplied (generated)
  secrets/player-variable.json root:root    0600  hash of the last NZP_PLAYER_PASSWORD value applied

Rules:
  * A supplied owner password (NZP_OWNER_PASSWORD[_FILE]) is applied on every
    start. Changing it signs out owner sessions. Without one, a password is
    generated once and kept in secrets/owner-password.
  * NZP_PLAYER_PASSWORD[_FILE] is applied when its value differs from the last
    value applied. Otherwise the stored password wins, so a password rotated
    in the panel survives restarts. Without a variable, one is generated once.
  * Every change of the player password also replaces the player session key,
    which signs every player out.
  * A change of the player password writes a complete new set directory, then
    moves the `current` symlink with one rename. That rename is the only
    commit: before it the old set is active, after it the new one, never a mix.
    The apps open both files through `current`.
  * At start, a set whose plaintext copy does not match its hash (for example
    from the earlier two-file layout) is replaced ("repaired"), and sets and
    links left by an interrupted change are removed.
"""
from __future__ import annotations

import json
import os
import secrets
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from werkzeug.security import check_password_hash, generate_password_hash

HASH_METHOD = "pbkdf2:sha256:600000"
Chown = Callable[[str, int, int], None]


@dataclass(frozen=True)
class Ids:
    auth_gid: int
    admin_gid: int


class Paths:
    def __init__(self, data: Path):
        self.data = Path(data)
        self.owner_dir = self.data / "owner"
        self.owner_hash = self.owner_dir / "password-hash.json"
        self.owner_session_key = self.owner_dir / "session-key"
        self.player_dir = self.data / "player"
        self.player_pointer = self.player_dir / "current"
        self.player_credentials = self.player_pointer / "credentials.json"
        self.player_password = self.player_pointer / "password"
        # The earlier layout kept the two files directly in player/ (migrated at start).
        self.legacy_player_credentials = self.player_dir / "credentials.json"
        self.legacy_player_password = self.player_dir / "password"
        self.secrets_dir = self.data / "secrets"
        self.owner_generated = self.secrets_dir / "owner-password"
        self.player_seed = self.secrets_dir / "player-variable.json"


@dataclass(frozen=True)
class OwnerResult:
    generated: bool
    changed: bool


@dataclass(frozen=True)
class PlayerResult:
    source: str  # "generated", "variable", "stored" or "repaired"


def new_password() -> str:
    return secrets.token_urlsafe(24)


def new_key() -> str:
    return secrets.token_urlsafe(48)


def _hash(password: str) -> str:
    return generate_password_hash(password, method=HASH_METHOD)


def _verifies(stored: object, password: str) -> bool:
    if not isinstance(stored, str) or not stored:
        return False
    try:
        return check_password_hash(stored, password)
    except (ValueError, TypeError):
        return False


def _read_json(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8")[:16384])
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _stage(path: Path, text: str, uid: int, gid: int, mode: int, chown: Chown) -> Path:
    """Write a hidden temporary file beside path with its final owner and mode."""
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            os.fchmod(handle.fileno(), mode)
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        chown(tmp, uid, gid)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return Path(tmp)


def _write(path: Path, text: str, uid: int, gid: int, mode: int, chown: Chown) -> None:
    os.replace(_stage(path, text, uid, gid, mode, chown), path)


def _dirs(paths: Paths, ids: Ids, chown: Chown) -> None:
    for directory, gid, mode in ((paths.owner_dir, ids.admin_gid, 0o750), (paths.player_dir, 0, 0o755),
                                 (paths.secrets_dir, 0, 0o700)):
        directory.mkdir(parents=True, exist_ok=True)
        chown(str(directory), 0, gid)
        directory.chmod(mode)


def _fix(path: Path, gid: int, mode: int, chown: Chown) -> None:
    if path.exists():
        chown(str(path), 0, gid)
        path.chmod(mode)


def ensure_owner(paths: Paths, supplied: str | None, ids: Ids, chown: Chown = os.chown) -> OwnerResult:
    _dirs(paths, ids, chown)
    record = _read_json(paths.owner_hash) or {}
    generated = False
    if supplied is None:
        try:
            secret = paths.owner_generated.read_text(encoding="utf-8").strip()
        except OSError:
            secret = ""
        if secret:
            generated = True
            password = secret
        elif record.get("hash"):
            password = None  # a previously supplied password stays valid
        else:
            password = new_password()
            _write(paths.owner_generated, password + "\n", 0, 0, 0o600, chown)
            generated = True
    else:
        password = supplied
        paths.owner_generated.unlink(missing_ok=True)
    changed = False
    if password is not None and not _verifies(record.get("hash"), password):
        # The key first: if the hash write fails, owners are already signed out and
        # the next start finds the old hash and applies the password again.
        _write(paths.owner_session_key, new_key() + "\n", 0, ids.admin_gid, 0o640, chown)
        _write(paths.owner_hash, json.dumps({"hash": _hash(password)}) + "\n", 0, ids.admin_gid, 0o640, chown)
        changed = bool(record.get("hash"))  # a first password has no sessions to sign out
    if not paths.owner_session_key.exists():
        _write(paths.owner_session_key, new_key() + "\n", 0, ids.admin_gid, 0o640, chown)
    _fix(paths.owner_hash, ids.admin_gid, 0o640, chown)
    _fix(paths.owner_session_key, ids.admin_gid, 0o640, chown)
    _fix(paths.owner_generated, 0, 0o600, chown)
    return OwnerResult(generated=generated, changed=changed)


SET_PREFIX = "set-"
POINTER_TEMP_PREFIX = ".current."


def _fsync_dir(directory: Path) -> None:
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _create(path: Path, text: str, uid: int, gid: int, mode: int, chown: Chown) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        os.fchmod(handle.fileno(), mode)
        handle.write(text)
        handle.flush()
        os.fsync(handle.fileno())
    chown(str(path), uid, gid)


def _remove_set(directory: Path) -> None:
    """Best effort; a leftover set is removed at the next start."""
    try:
        for child in directory.iterdir():
            child.unlink(missing_ok=True)
        directory.rmdir()
    except OSError:
        pass


def _new_set(paths: Paths, password: str, ids: Ids, chown: Chown, session_key: str | None = None,
             password_hash: str | None = None) -> Path:
    """A complete, flushed set directory that nothing reads yet."""
    directory = Path(tempfile.mkdtemp(prefix=SET_PREFIX, dir=paths.player_dir))
    try:
        directory.chmod(0o755)
        chown(str(directory), 0, 0)
        record = {"hash": password_hash or _hash(password), "session_key": session_key or new_key()}
        _create(directory / "credentials.json", json.dumps(record) + "\n", 0, ids.auth_gid, 0o640, chown)
        _create(directory / "password", password + "\n", 0, ids.admin_gid, 0o640, chown)
        _fsync_dir(directory)
    except BaseException:
        _remove_set(directory)
        raise
    return directory


def _activate(paths: Paths, directory: Path) -> None:
    """Point `current` at directory with one rename (the commit); raises only if it did not move."""
    temporary = paths.player_dir / f"{POINTER_TEMP_PREFIX}{secrets.token_hex(6)}"
    try:
        os.symlink(directory.name, temporary)
        os.replace(temporary, paths.player_pointer)
    except BaseException:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass
        _remove_set(directory)
        raise
    try:
        _fsync_dir(paths.player_dir)
    except OSError:
        pass  # committed; only durability across a power cut is less certain


def _discard_unused(paths: Paths) -> None:
    """Remove sets and pointer links that are not active (best effort)."""
    try:
        active = os.readlink(paths.player_pointer) if paths.player_pointer.is_symlink() else None
        entries = list(paths.player_dir.iterdir())
    except OSError:
        return
    for entry in entries:
        try:
            if entry.name.startswith(POINTER_TEMP_PREFIX):
                entry.unlink(missing_ok=True)
            elif entry.name.startswith(SET_PREFIX) and entry.name != active and not entry.is_symlink():
                _remove_set(entry)
        except OSError:
            pass


def _read_set(credentials_file: Path, password_file: Path) -> tuple[dict, str] | None:
    """The set's record and plaintext if both exist and match; otherwise None."""
    record = _read_json(credentials_file)
    try:
        password = password_file.read_text(encoding="utf-8")[:512].removesuffix("\n")
    except (OSError, ValueError):
        return None
    if (not record or not isinstance(record.get("session_key"), str) or len(record["session_key"]) < 16
            or not password or not _verifies(record.get("hash"), password)):
        return None
    return record, password


def ensure_player(paths: Paths, supplied: str | None, ids: Ids, chown: Chown = os.chown) -> PlayerResult:
    _dirs(paths, ids, chown)
    _discard_unused(paths)
    legacy_present = paths.legacy_player_credentials.exists() or paths.legacy_player_password.exists()
    damaged = paths.player_pointer.is_symlink() or legacy_present
    active = _read_set(paths.player_credentials, paths.player_password) if paths.player_pointer.is_symlink() else None
    if active is None and legacy_present:
        legacy = _read_set(paths.legacy_player_credentials, paths.legacy_player_password)
        if legacy is not None:  # move the earlier layout's set over, keeping its sessions
            record, password = legacy
            _activate(paths, _new_set(paths, password, ids, chown, record["session_key"], record["hash"]))
            active = legacy
    if supplied is not None:
        seed = _read_json(paths.player_seed) or {}
        if active is not None and _verifies(seed.get("hash"), supplied):
            source = "stored"
        else:
            _activate(paths, _new_set(paths, supplied, ids, chown))
            # After the commit: if this write fails, the next start applies the variable again.
            _write(paths.player_seed, json.dumps({"hash": _hash(supplied)}) + "\n", 0, 0, 0o600, chown)
            source = "variable"
    elif active is not None:
        source = "stored"
    else:
        _activate(paths, _new_set(paths, new_password(), ids, chown))
        source = "repaired" if damaged else "generated"
    paths.legacy_player_credentials.unlink(missing_ok=True)
    paths.legacy_player_password.unlink(missing_ok=True)
    _fix(paths.player_credentials, ids.auth_gid, 0o640, chown)
    _fix(paths.player_password, ids.admin_gid, 0o640, chown)
    _fix(paths.player_seed, 0, 0o600, chown)
    _discard_unused(paths)
    return PlayerResult(source=source)


def rotate_player(paths: Paths, ids: Ids, chown: Chown = os.chown) -> str:
    """Replace the player password and session key: the whole set or nothing.

    Raises only when the old set is still active.
    """
    password = new_password()
    _activate(paths, _new_set(paths, password, ids, chown))
    _discard_unused(paths)
    return password
