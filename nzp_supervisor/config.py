"""Container options, read once from the environment at start.

Every option is documented in README.md ("Options"). Values are validated
here so a typo stops the container with a clear message instead of producing a
gateway that silently rejects every browser.
"""
from __future__ import annotations

import ipaddress
import os
import re
import tempfile
import urllib.parse
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Mapping

MAP_NAME = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
GAME_PORT = 27500
DEFAULT_MAX_PLAYERS = 8
CLASSIC_MAX_PLAYERS = 4
MAX_PLAYERS = 8
PLAYER_LIMIT_MODES = (CLASSIC_MAX_PLAYERS, MAX_PLAYERS)
# The browser engine truncates server addresses at 63 characters, and the
# launcher connects to <ws|wss>://<host>/socket?r=<12 hex digits>.
ENGINE_ADDRESS_LIMIT = 63
_HOST = re.compile(r"^(?:\[[0-9a-f:.]+\]|[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?)$")
_SERVER_NAME = re.compile(r"^[A-Za-z0-9 .,:!?'()_+-]{1,40}$")
_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"0", "false", "no", "off", ""}
OWNER_PASSWORD_MIN = 12
PLAYER_PASSWORD_MIN = 8


class ConfigError(ValueError):
    """One or more options are invalid; the message lists every problem."""


@dataclass(frozen=True)
class Config:
    public_origins: tuple[str, ...]
    owner_origins: tuple[str, ...]
    player_port: int
    owner_port: int
    trusted_proxies: tuple[str, ...]
    player_cookie_secure: bool
    owner_cookie_secure: bool
    server_name: str
    max_players: int
    default_map: str
    autostart: bool
    owner_password: str | None
    player_password: str | None
    # Set only by the candidate verification harness (web/fixtures.py); not a user option.
    verification_fixtures: str | None = None


def _origin(value: str) -> str:
    """Normalise an origin the way browsers send it in the Origin header."""
    if any(ch in value for ch in '"\'\\ \t<>{};$`'):
        raise ValueError("contains characters that are not allowed in an origin")
    text = value.strip()
    if text.endswith("/") and text.count("/") == 3:
        text = text[:-1]
    parts = urllib.parse.urlsplit(text)
    if parts.scheme not in {"http", "https"}:
        raise ValueError("must start with http:// or https://")
    if parts.path or parts.query or parts.fragment or "@" in parts.netloc:
        raise ValueError("must be scheme://host[:port] with no path, query or user")
    host = (parts.hostname or "").lower()
    if parts.netloc.startswith("["):
        host = f"[{host}]"
    if not host or not _HOST.match(host):
        raise ValueError("has no valid host name")
    try:
        port = parts.port
    except ValueError:
        raise ValueError("has an invalid port") from None
    if port == 0 or parts.netloc.endswith(":"):
        raise ValueError("has an invalid port")
    default = {"http": 80, "https": 443}[parts.scheme]
    netloc = host if port in (None, default) else f"{host}:{port}"
    return f"{parts.scheme}://{netloc}"


def _split(value: str) -> list[str]:
    return [item for item in re.split(r"[\s,]+", value.strip()) if item]


def _read_secret(env: Mapping[str, str], name: str, minimum: int, errors: list[str],
                 read_file: Callable[[str], str]) -> str | None:
    direct, file_name = env.get(name), env.get(name + "_FILE")
    if direct and file_name:
        errors.append(f"{name}: set {name} or {name}_FILE, not both")
        return None
    if file_name:
        try:
            value = read_file(file_name)
        except OSError:
            errors.append(f"{name}_FILE: cannot read the file it names")
            return None
        value = value[:-1] if value.endswith("\n") else value
        value = value[:-1] if value.endswith("\r") else value
    elif direct:
        value = direct
    else:
        return None
    if len(value) < minimum or len(value) > 256 or not value.isprintable():
        errors.append(f"{name}: must be {minimum} to 256 printable characters")
        return None
    if value != value.strip():
        # Almost always a copy-paste slip; refusing it keeps every stored copy exact.
        errors.append(f"{name}: must not start or end with spaces")
        return None
    return value


def _read_text(path: str) -> str:
    with open(path, encoding="utf-8") as handle:
        return handle.read(4096)


def load_config(env: Mapping[str, str], read_file: Callable[[str], str] = _read_text) -> Config:
    errors: list[str] = []

    def origins(name: str, default: str, player: bool) -> tuple[str, ...]:
        values = _split(env.get(name, "") or default)
        out: list[str] = []
        for raw in values:
            try:
                origin = _origin(raw)
            except ValueError as problem:
                errors.append(f"{name}: {raw!r} {problem}")
                continue
            if player:
                scheme, netloc = origin.split("://", 1)
                address = f"{'wss' if scheme == 'https' else 'ws'}://{netloc}/socket?r=" + "0" * 12
                if len(address) > ENGINE_ADDRESS_LIMIT:
                    errors.append(f"{name}: {origin} is too long: the game connects to {address} and the "
                                  f"engine truncates addresses at {ENGINE_ADDRESS_LIMIT} characters")
                    continue
            if origin not in out:
                out.append(origin)
        if not out and not any(name in e for e in errors):
            errors.append(f"{name}: needs at least one origin")
        return tuple(out)

    def port(name: str, default: int) -> int:
        raw = env.get(name, "") or str(default)
        if not raw.isdigit() or not 1 <= int(raw) <= 65535:
            errors.append(f"{name}: {raw!r} is not a port number (1-65535)")
            return default
        if int(raw) == GAME_PORT:
            errors.append(f"{name}: {GAME_PORT} is reserved for the game inside the container")
        return int(raw)

    def boolean(name: str, default: bool) -> bool:
        raw = env.get(name, "").strip().lower()
        if not raw:
            return default
        if raw in _TRUE:
            return True
        if raw in _FALSE:
            return False
        errors.append(f"{name}: {raw!r} is not true or false")
        return default

    player_port = port("NZP_PLAYER_PORT", 8080)
    owner_port = port("NZP_OWNER_PORT", 8081)
    if player_port == owner_port:
        errors.append("NZP_PLAYER_PORT and NZP_OWNER_PORT must differ")
    public = origins("NZP_PUBLIC_ORIGIN", f"http://localhost:{player_port}", True)
    owner = origins("NZP_OWNER_ORIGIN", f"http://localhost:{owner_port}", False)

    proxies: list[str] = []
    for raw in _split(env.get("NZP_TRUSTED_PROXIES", "")):
        try:
            proxies.append(str(ipaddress.ip_network(raw, strict=False)))
        except ValueError:
            errors.append(f"NZP_TRUSTED_PROXIES: {raw!r} is not an IP address or network")

    secure_mode = env.get("NZP_COOKIE_SECURE", "auto").strip().lower() or "auto"
    if secure_mode == "auto":
        player_secure = bool(public) and all(o.startswith("https://") for o in public)
        owner_secure = bool(owner) and all(o.startswith("https://") for o in owner)
    elif secure_mode in _TRUE or secure_mode in _FALSE:
        player_secure = owner_secure = secure_mode in _TRUE
    else:
        errors.append(f"NZP_COOKIE_SECURE: {secure_mode!r} is not auto, true or false")
        player_secure = owner_secure = True

    name = " ".join((env.get("NZP_SERVER_NAME") or "NZP Co-op").split())
    if "\n" in (env.get("NZP_SERVER_NAME") or "") or not _SERVER_NAME.match(name):
        errors.append("NZP_SERVER_NAME: use 1-40 letters, digits, spaces and . , : ! ? ' ( ) _ + -")

    raw_players = env.get("NZP_MAX_PLAYERS", "") or str(DEFAULT_MAX_PLAYERS)
    max_players = int(raw_players) if raw_players.isdigit() else 0
    if not 1 <= max_players <= MAX_PLAYERS:
        errors.append(f"NZP_MAX_PLAYERS: {raw_players!r} must be 1 to {MAX_PLAYERS}")
        max_players = DEFAULT_MAX_PLAYERS

    default_map = env.get("NZP_DEFAULT_MAP", "") or "ndu"
    if not MAP_NAME.match(default_map):
        errors.append("NZP_DEFAULT_MAP: use 1-32 letters, digits, _ or -")
        default_map = "ndu"

    autostart = boolean("NZP_AUTOSTART", False)
    owner_password = _read_secret(env, "NZP_OWNER_PASSWORD", OWNER_PASSWORD_MIN, errors, read_file)
    player_password = _read_secret(env, "NZP_PLAYER_PASSWORD", PLAYER_PASSWORD_MIN, errors, read_file)

    fixtures = env.get("NZP_VERIFICATION_FIXTURES", "") or None
    if fixtures is not None and not (fixtures.startswith("/") and fixtures.isprintable()):
        errors.append("NZP_VERIFICATION_FIXTURES: must be an absolute path (verification instances only)")

    if errors:
        raise ConfigError("invalid options:\n  - " + "\n  - ".join(errors))
    return Config(
        public_origins=public, owner_origins=owner, player_port=player_port, owner_port=owner_port,
        trusted_proxies=tuple(proxies), player_cookie_secure=player_secure, owner_cookie_secure=owner_secure,
        server_name=name, max_players=max_players, default_map=default_map, autostart=autostart,
        owner_password=owner_password, player_password=player_password,
        verification_fixtures=fixtures,
    )


def effective_max_players(saved_limit: int, ceiling: int) -> int:
    """Effective active player cap: owner's 8 vs classic 4 mode, clamped by NZP_MAX_PLAYERS ceiling."""
    limit = saved_limit if type(saved_limit) is int and saved_limit in PLAYER_LIMIT_MODES else DEFAULT_MAX_PLAYERS
    cap = max(1, min(MAX_PLAYERS, ceiling if type(ceiling) is int else DEFAULT_MAX_PLAYERS))
    return min(limit, cap)


def read_player_limit(path: str | Path) -> int:
    """Persisted owner player-limit mode (8 or classic 4); defaults to 8 when absent or invalid."""
    try:
        raw = Path(path).read_text(encoding="ascii")[:32].strip()
    except (OSError, UnicodeDecodeError):
        return DEFAULT_MAX_PLAYERS
    if raw == str(CLASSIC_MAX_PLAYERS):
        return CLASSIC_MAX_PLAYERS
    if raw == str(MAX_PLAYERS):
        return MAX_PLAYERS
    return DEFAULT_MAX_PLAYERS


def write_player_limit(path: str | Path, limit: int, uid: int | None = None, gid: int | None = None) -> None:
    """Atomically persist the owner player-limit mode (4 or 8) in the data volume."""
    if type(limit) is not int or limit not in PLAYER_LIMIT_MODES:
        raise ValueError("player limit must be 4 or 8")
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".limit-", dir=target.parent)
    try:
        with os.fdopen(fd, "w", encoding="ascii") as handle:
            os.fchmod(handle.fileno(), 0o640)
            handle.write(f"{limit}\n")
            handle.flush()
            os.fsync(handle.fileno())
            if uid is not None or gid is not None:
                os.fchown(handle.fileno(), -1 if uid is None else uid, -1 if gid is None else gid)
        os.replace(tmp, target)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
