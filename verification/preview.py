#!/usr/bin/env python3
"""Manage isolated, disposable branch previews for NZP Co-op.

    python3 verification/preview.py start [--name SLUG] [--image TAG]
    python3 verification/preview.py list
    python3 verification/preview.py status <preview_id>
    python3 verification/preview.py stop <preview_id> [--purge]
    python3 verification/preview.py stop --all [--purge]

Every preview gets:
- a unique Compose project name (`nzp-prev-<preview_id>`)
- its own ephemeral data volume and bridge network
- loopback-only published ports (`127.0.0.1`), enforced by `compose.preview.yaml`
- freshly generated test-only credentials in `verification/out/previews/<id>/secrets/`
  (mode 0700/0600, mounted read-only; never echoed to stdout, JSON, logs, or env)
- exact source commit, branch, dirty status, and image identity recorded in metadata
  and Docker labels
- ownership-fenced deterministic stop/cleanup and automatic rollback on startup failure
  (never touches unrelated containers/volumes/networks, never runs Docker prune).
"""
from __future__ import annotations

import argparse
import contextlib
import datetime
import fcntl
import ipaddress
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator, Mapping, Protocol

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from verification import candidate, lanes  # noqa: E402

ROOT = lanes.ROOT
DEFAULT_STATE_ROOT = ROOT / "verification" / "out" / "previews"
COMPOSE_FILES = ("compose.yaml", "compose.preview.yaml")

PROJECT_PREFIX = "nzp-prev-"
PREVIEW_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,47}$")
MAP_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
OWNER_LABEL_RE = re.compile(r"^[A-Za-z0-9._-]{1,48}$")
SERVER_NAME_RE = re.compile(r"^[A-Za-z0-9 .,:!?'()_+-]{1,40}$")
HOST_RE = re.compile(r"^(?:\[[0-9a-f:.]+\]|[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?)$")

MANAGED_LABEL = "nzp.preview.managed"
ID_LABEL = "nzp.preview.id"
PROJECT_LABEL = "nzp.preview.project"
BRANCH_LABEL = "nzp.preview.branch"
COMMIT_LABEL = "nzp.preview.commit"
DIRTY_LABEL = "nzp.preview.dirty"
IMAGE_LABEL = "nzp.preview.image"
IMAGE_ID_LABEL = "nzp.preview.image_id"
IMAGE_HOW_LABEL = "nzp.preview.image_how"
OWNER_LABEL = "nzp.preview.owner"
COMPOSE_PROJECT_LABEL = "com.docker.compose.project"


class OwnershipError(RuntimeError):
    """Raised when a target resource or metadata fails strict ownership fencing."""


class DockerClient(Protocol):
    def compose_up(self, project: str, env_file: Path, *, labels: dict[str, str]) -> tuple[int, str]: ...
    def list_containers(self) -> list[dict]: ...
    def list_networks(self) -> list[dict]: ...
    def list_volumes(self) -> list[dict]: ...
    def container_logs(self, container_id: str) -> str: ...
    def stop_container(self, container_id: str, timeout: int = 30) -> int: ...
    def remove_container(self, container_id: str) -> int: ...
    def remove_network(self, network_id: str) -> int: ...
    def remove_volume(self, volume_name: str) -> int: ...
    def inspect_image_id(self, tag: str) -> str | None: ...


@dataclass(frozen=True)
class PreviewSpec:
    preview_id: str
    project: str
    owner: str
    git_branch: str
    git_commit: str
    git_dirty: bool
    image_tag: str
    image_id: str | None
    image_how: str
    player_port: int
    owner_port: int
    public_origin: str
    owner_origin: str
    trusted_proxies: str
    max_players: int
    default_map: str
    autostart: bool
    server_name: str
    state_dir: Path
    secrets_dir: Path

    @property
    def player_url(self) -> str:
        return f"http://127.0.0.1:{self.player_port}"

    @property
    def owner_url(self) -> str:
        return f"http://127.0.0.1:{self.owner_port}"

    @property
    def labels(self) -> dict[str, str]:
        return {
            MANAGED_LABEL: "true",
            ID_LABEL: self.preview_id,
            PROJECT_LABEL: self.project,
            BRANCH_LABEL: self.git_branch,
            COMMIT_LABEL: self.git_commit,
            DIRTY_LABEL: "true" if self.git_dirty else "false",
            IMAGE_LABEL: self.image_tag,
            IMAGE_ID_LABEL: self.image_id or "unknown",
            IMAGE_HOW_LABEL: self.image_how,
            OWNER_LABEL: self.owner,
        }


# ---- validation & naming -------------------------------------------------------------
def sanitize_slug(raw: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", raw.lower()).strip("-")
    slug = slug[:24].rstrip("-")
    return slug or "branch"


def new_preview_id(slug: str, *, now: str | None = None, token: str | None = None) -> str:
    clean = sanitize_slug(slug)
    stamp = now or time.strftime("%Y%m%d%H%M%S", time.gmtime())
    suffix = token or secrets.token_hex(3)
    preview_id = f"{clean}-{stamp}-{suffix}"
    if not PREVIEW_ID_RE.fullmatch(preview_id):
        raise ValueError(f"generated invalid preview id: {preview_id!r}")
    return preview_id


def validate_preview_id(preview_id: str) -> str:
    if not isinstance(preview_id, str) or not PREVIEW_ID_RE.fullmatch(preview_id):
        raise ValueError(
            f"invalid preview_id {preview_id!r}: must match {PREVIEW_ID_RE.pattern}"
        )
    return preview_id


def project_name_for(preview_id: str) -> str:
    validate_preview_id(preview_id)
    return f"{PROJECT_PREFIX}{preview_id}"


def validate_port(port: int, label: str) -> int:
    if isinstance(port, bool) or not isinstance(port, int) or not (1024 <= port <= 65535):
        raise ValueError(f"{label}: must be an unprivileged TCP port in 1024..65535, got {port!r}")
    return port


def validate_ports(player_port: int, owner_port: int) -> tuple[int, int]:
    p = validate_port(player_port, "player_port")
    o = validate_port(owner_port, "owner_port")
    if p == o:
        raise ValueError(f"player_port and owner_port must differ (both {p})")
    return p, o


def validate_max_players(value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not (1 <= value <= 4):
        raise ValueError(f"max_players: must be an integer in 1..4, got {value!r}")
    return value


def validate_map_name(value: str) -> str:
    if not isinstance(value, str) or not MAP_NAME_RE.fullmatch(value):
        raise ValueError(f"default_map: invalid map name {value!r}")
    return value


def validate_owner_label(value: str) -> str:
    if not isinstance(value, str) or not OWNER_LABEL_RE.fullmatch(value):
        raise ValueError(f"owner: must match {OWNER_LABEL_RE.pattern}, got {value!r}")
    return value


def validate_server_name(value: str) -> str:
    if not isinstance(value, str) or not SERVER_NAME_RE.fullmatch(value):
        raise ValueError(f"server_name: invalid server name {value!r}")
    return value


def _normalize_single_origin(raw: str) -> str:
    if any(ch in raw for ch in '"\'\\ \t\r\n<>{};$`'):
        raise ValueError("contains disallowed characters")
    text = raw.strip()
    if text.endswith("/") and text.count("/") == 3:
        text = text[:-1]
    parts = urllib.parse.urlsplit(text)
    if parts.scheme not in {"http", "https"}:
        raise ValueError("must start with http:// or https://")
    if parts.path or parts.query or parts.fragment or "@" in parts.netloc:
        raise ValueError("must be scheme://host[:port] with no path, query, fragment, or userinfo")
    host = (parts.hostname or "").lower()
    if parts.netloc.startswith("["):
        host = f"[{host}]"
    if not host or not HOST_RE.match(host):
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


def validate_origins(value: str, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label}: must be a non-empty list of origins")
    if "\n" in value or "\r" in value:
        raise ValueError(f"{label}: must not contain newlines")
    items = [tok for tok in re.split(r"[\s,]+", value.strip()) if tok]
    if not items:
        raise ValueError(f"{label}: must list at least one origin")
    normalized = []
    for item in items:
        try:
            normalized.append(_normalize_single_origin(item))
        except ValueError as exc:
            raise ValueError(f"{label}: invalid origin {item!r}: {exc}") from None
    return " ".join(dict.fromkeys(normalized))


def validate_trusted_proxies(value: str) -> str:
    if not value or not value.strip():
        return ""
    if "\n" in value or "\r" in value:
        raise ValueError("trusted_proxies: must not contain newlines")
    out = []
    for item in [tok for tok in re.split(r"[\s,]+", value.strip()) if tok]:
        try:
            net = ipaddress.ip_network(item, strict=False)
        except ValueError as exc:
            raise ValueError(f"trusted_proxies: invalid IP/CIDR {item!r}: {exc}") from None
        out.append(str(net))
    return " ".join(dict.fromkeys(out))


# ---- secrets, env, metadata & locking ------------------------------------------------
def write_preview_secrets(secrets_dir: Path) -> dict[str, Path]:
    """Generate fresh test-only credentials (0700 dir, 0600 files). Returns paths only."""
    secrets_dir = Path(secrets_dir)
    secrets_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(secrets_dir, 0o700)
    paths: dict[str, Path] = {}
    for name, nbytes in (("owner", 24), ("player", 18)):
        path = secrets_dir / name
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(secrets.token_urlsafe(nbytes) + "\n")
        except Exception:
            try:
                os.close(fd)
            except OSError:
                pass
            raise
        paths[name] = path
    return paths


def render_preview_env(spec: PreviewSpec) -> str:
    """Render Compose env file with NO secret values and loopback-only binding."""
    rows = [
        ("NZP_IMAGE", spec.image_tag),
        ("NZP_BIND_ADDRESS", "127.0.0.1"),
        ("NZP_PLAYER_HOST_PORT", str(spec.player_port)),
        ("NZP_OWNER_HOST_PORT", str(spec.owner_port)),
        ("NZP_PUBLIC_ORIGIN", spec.public_origin),
        ("NZP_OWNER_ORIGIN", spec.owner_origin),
        ("NZP_TRUSTED_PROXIES", spec.trusted_proxies),
        ("NZP_COOKIE_SECURE", "auto"),
        ("NZP_SERVER_NAME", spec.server_name),
        ("NZP_MAX_PLAYERS", str(spec.max_players)),
        ("NZP_DEFAULT_MAP", spec.default_map),
        ("NZP_AUTOSTART", "true" if spec.autostart else "false"),
        ("NZP_PREVIEW_SECRETS_DIR", str(spec.secrets_dir)),
        ("NZP_PREVIEW_ID", spec.preview_id),
        ("NZP_PREVIEW_PROJECT", spec.project),
        ("NZP_PREVIEW_BRANCH", spec.git_branch),
        ("NZP_PREVIEW_COMMIT", spec.git_commit),
        ("NZP_PREVIEW_DIRTY", "true" if spec.git_dirty else "false"),
        ("NZP_PREVIEW_IMAGE_ID", spec.image_id or "unknown"),
        ("NZP_PREVIEW_IMAGE_HOW", spec.image_how),
        ("NZP_PREVIEW_OWNER", spec.owner),
    ]
    for key, val in rows:
        if "\n" in val or "\r" in val:
            raise ValueError(f"env value for {key} contains a newline")
    return "".join(f"{k}={v}\n" for k, v in rows)


def _write_private_file(path: Path, content: str) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
    except Exception:
        try:
            os.close(fd)
        except OSError:
            pass
        raise


def _utc_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def build_metadata(spec: PreviewSpec, *, status: str, extra: Mapping[str, object] | None = None) -> dict:
    """Build JSON metadata for a preview. Never contains credential values."""
    data: dict[str, object] = {
        "schema_version": 1,
        "preview_id": spec.preview_id,
        "project": spec.project,
        "owner": spec.owner,
        "status": status,
        "created_at": _utc_now(),
        "git_branch": spec.git_branch,
        "git_commit": spec.git_commit,
        "git_dirty": spec.git_dirty,
        "image_tag": spec.image_tag,
        "image_id": spec.image_id,
        "image_how": spec.image_how,
        "bind_address": "127.0.0.1",
        "player_port": spec.player_port,
        "owner_port": spec.owner_port,
        "player_url": spec.player_url,
        "owner_url": spec.owner_url,
        "public_origin": spec.public_origin,
        "owner_origin": spec.owner_origin,
        "trusted_proxies": spec.trusted_proxies,
        "max_players": spec.max_players,
        "default_map": spec.default_map,
        "autostart": spec.autostart,
        "secrets_dir": str(spec.secrets_dir),
        "owner_password_file": str(spec.secrets_dir / "owner"),
        "player_password_file": str(spec.secrets_dir / "player"),
        "compose_files": list(COMPOSE_FILES),
        "labels": spec.labels,
    }
    if extra:
        data.update(extra)
    return data


def _write_json_atomic(path: Path, data: Mapping[str, object]) -> None:
    tmp = path.with_suffix(path.suffix + f".tmp-{os.getpid()}")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)


@contextlib.contextmanager
def _file_lock(lock_path: Path) -> Iterator[None]:
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


# ---- ownership fencing ---------------------------------------------------------------
def expected_fence_labels(preview_id: str, project: str) -> dict[str, str]:
    validate_preview_id(preview_id)
    if project != project_name_for(preview_id):
        raise OwnershipError(f"project {project!r} does not match preview_id {preview_id!r}")
    return {
        MANAGED_LABEL: "true",
        ID_LABEL: preview_id,
        PROJECT_LABEL: project,
    }


def verify_resource_ownership(
    kind: str,
    resource_id: str,
    labels: Mapping[str, str] | None,
    *,
    preview_id: str,
    project: str,
) -> tuple[bool, str]:
    """Verify a Docker resource carries exact preview ownership labels."""
    if not isinstance(labels, Mapping):
        return False, f"{kind} {resource_id}: missing labels"
    required = expected_fence_labels(preview_id, project)
    for key, want in required.items():
        got = labels.get(key)
        if got != want:
            return False, f"{kind} {resource_id}: label {key}={got!r}, expected {want!r}"
    compose_proj = labels.get(COMPOSE_PROJECT_LABEL)
    if compose_proj is not None and compose_proj != project:
        return False, f"{kind} {resource_id}: compose project {compose_proj!r} != {project!r}"
    return True, "ok"


def validate_metadata_against_id(preview_id: str, metadata: Mapping[str, object]) -> None:
    """Refuse tampered or mismatched metadata before trusting any field."""
    expected_project = project_name_for(preview_id)
    if not isinstance(metadata, Mapping):
        raise OwnershipError(f"metadata for {preview_id!r} is not a JSON object")
    if metadata.get("preview_id") != preview_id:
        raise OwnershipError(
            f"metadata preview_id {metadata.get('preview_id')!r} != requested {preview_id!r}"
        )
    if metadata.get("project") != expected_project:
        raise OwnershipError(
            f"metadata project {metadata.get('project')!r} != expected {expected_project!r}"
        )
    if metadata.get("bind_address") != "127.0.0.1":
        raise OwnershipError(
            f"metadata bind_address {metadata.get('bind_address')!r} is not loopback 127.0.0.1"
        )
    labels = metadata.get("labels")
    if not isinstance(labels, Mapping):
        raise OwnershipError("metadata labels missing or invalid")
    for key, want in expected_fence_labels(preview_id, expected_project).items():
        if labels.get(key) != want:
            raise OwnershipError(f"metadata label {key}={labels.get(key)!r} != {want!r}")


def _matches_scope(labels: Mapping[str, str] | None, preview_id: str, project: str) -> bool:
    if not isinstance(labels, Mapping):
        return False
    return (
        labels.get(COMPOSE_PROJECT_LABEL) == project
        or labels.get(ID_LABEL) == preview_id
        or labels.get(PROJECT_LABEL) == project
    )


def _safe_state_dir(state_root: Path, preview_id: str) -> Path:
    validate_preview_id(preview_id)
    root = Path(state_root).resolve()
    target = (root / preview_id).resolve()
    if target.parent != root:
        raise OwnershipError(f"state path {target} escapes state root {root}")
    return target


def compose_subprocess_env(environ: Mapping[str, str]) -> dict[str, str]:
    """Strip all ambient NZP_* and COMPOSE_* variables so preview.env and CLI flags are authoritative."""
    return {
        k: v for k, v in environ.items()
        if not k.startswith("NZP_") and not k.startswith("COMPOSE_")
    }


def _is_not_found_inspect_error(stderr: str) -> bool:
    low = stderr.lower()
    return any(
        needle in low
        for needle in (
            "no such object",
            "no such container",
            "no such network",
            "no such volume",
        )
    )


# ---- real Docker CLI adapter ---------------------------------------------------------
class SubprocessDocker:
    """Real Docker CLI adapter. Never calls any `docker * prune` command."""

    def __init__(self, root: Path = ROOT) -> None:
        self.root = Path(root)

    def _run(self, argv: list[str], *, env: Mapping[str, str] | None = None) -> subprocess.CompletedProcess:
        return subprocess.run(
            argv, cwd=self.root, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, errors="replace",
        )

    def compose_up(self, project: str, env_file: Path, *, labels: dict[str, str]) -> tuple[int, str]:
        del labels  # passed through compose.preview.yaml + env_file
        argv = [
            "docker", "compose",
            "-p", project,
            "-f", COMPOSE_FILES[0],
            "-f", COMPOSE_FILES[1],
            "--env-file", str(env_file),
            "up", "-d", "--no-build",
        ]
        proc = self._run(argv, env=compose_subprocess_env(os.environ))
        return proc.returncode, (proc.stdout + proc.stderr).strip()

    def _parse_inspect_json(self, kind: str, stdout: str) -> list[dict]:
        try:
            data = json.loads(stdout)
        except ValueError as exc:
            raise RuntimeError(f"docker {kind} inspect returned invalid JSON: {exc}") from None
        if not isinstance(data, list):
            raise RuntimeError(f"docker {kind} inspect returned unexpected payload type")
        return data

    def _inspect_ids(self, kind: str, ids: list[str]) -> list[dict]:
        if not ids:
            return []
        proc = self._run(["docker", kind, "inspect", *ids])
        if proc.returncode == 0:
            return self._parse_inspect_json(kind, proc.stdout)
        if not _is_not_found_inspect_error(proc.stderr):
            raise RuntimeError(f"docker {kind} inspect failed (exit {proc.returncode}): {proc.stderr.strip()}")
        # One or more resources disappeared concurrently; inspect individually and fail on any real error.
        items: list[dict] = []
        for item_id in ids:
            single = self._run(["docker", kind, "inspect", item_id])
            if single.returncode == 0:
                items.extend(self._parse_inspect_json(kind, single.stdout))
            elif _is_not_found_inspect_error(single.stderr):
                continue
            else:
                raise RuntimeError(
                    f"docker {kind} inspect {item_id} failed (exit {single.returncode}): {single.stderr.strip()}"
                )
        return items

    def list_containers(self) -> list[dict]:
        proc = self._run(["docker", "ps", "-aq", "--no-trunc"])
        if proc.returncode != 0:
            raise RuntimeError(f"docker ps failed: {proc.stderr.strip()}")
        ids = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
        out = []
        for item in self._inspect_ids("container", ids):
            out.append({
                "id": item.get("Id", ""),
                "name": str(item.get("Name", "")).lstrip("/"),
                "state": (item.get("State") or {}).get("Status", "unknown"),
                "labels": (item.get("Config") or {}).get("Labels") or {},
            })
        return out

    def list_networks(self) -> list[dict]:
        proc = self._run(["docker", "network", "ls", "-q", "--no-trunc"])
        if proc.returncode != 0:
            raise RuntimeError(f"docker network ls failed: {proc.stderr.strip()}")
        ids = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
        out = []
        for item in self._inspect_ids("network", ids):
            out.append({
                "id": item.get("Id", ""),
                "name": item.get("Name", ""),
                "labels": item.get("Labels") or {},
            })
        return out

    def list_volumes(self) -> list[dict]:
        proc = self._run(["docker", "volume", "ls", "-q"])
        if proc.returncode != 0:
            raise RuntimeError(f"docker volume ls failed: {proc.stderr.strip()}")
        names = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
        out = []
        for item in self._inspect_ids("volume", names):
            out.append({
                "name": item.get("Name", ""),
                "labels": item.get("Labels") or {},
            })
        return out

    def container_logs(self, container_id: str) -> str:
        proc = self._run(["docker", "logs", container_id])
        return proc.stdout + proc.stderr

    def stop_container(self, container_id: str, timeout: int = 30) -> int:
        return self._run(["docker", "stop", "-t", str(timeout), container_id]).returncode

    def remove_container(self, container_id: str) -> int:
        return self._run(["docker", "rm", "--force", container_id]).returncode

    def remove_network(self, network_id: str) -> int:
        return self._run(["docker", "network", "rm", network_id]).returncode

    def remove_volume(self, volume_name: str) -> int:
        return self._run(["docker", "volume", "rm", volume_name]).returncode

    def inspect_image_id(self, tag: str) -> str | None:
        proc = self._run(["docker", "image", "inspect", "--format", "{{.Id}}", tag])
        return proc.stdout.strip() if proc.returncode == 0 and proc.stdout.strip() else None


# ---- git, ports, image & readiness helpers -------------------------------------------
def collect_git_info(root: Path = ROOT) -> tuple[str, str, bool]:
    def cmd(*argv: str) -> str:
        proc = subprocess.run(argv, cwd=root, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        return proc.stdout.strip() if proc.returncode == 0 else ""

    branch = cmd("git", "rev-parse", "--abbrev-ref", "HEAD") or "detached"
    commit = cmd("git", "rev-parse", "HEAD") or "unknown"
    dirty = bool(cmd("git", "status", "--porcelain"))
    return branch, commit, dirty


def allocate_free_loopback_ports() -> tuple[int, int]:
    """Bind two distinct ephemeral loopback ports momentarily to pick free ports."""
    s1 = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s2 = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s1.bind(("127.0.0.1", 0))
        s2.bind(("127.0.0.1", 0))
        return s1.getsockname()[1], s2.getsockname()[1]
    finally:
        s1.close()
        s2.close()


def ensure_preview_image(
    docker: DockerClient,
    *,
    requested_image: str | None,
    force_build: bool,
    root: Path = ROOT,
) -> tuple[str, str | None, str]:
    if requested_image:
        image_id = docker.inspect_image_id(requested_image)
        if not image_id:
            raise RuntimeError(f"requested image {requested_image!r} is not available locally")
        return requested_image, image_id, "supplied"

    tag = candidate.candidate_tag(root, lanes.source_files(root))
    existing = docker.inspect_image_id(tag)
    if existing and not force_build:
        return tag, existing, "reused"

    proc = subprocess.run(
        ["docker", "build", "--progress=plain", "-t", tag, "."],
        cwd=root,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        errors="replace",
    )
    if proc.returncode != 0:
        tail = "\n".join(proc.stdout.splitlines()[-30:])
        raise RuntimeError(f"docker build failed (exit {proc.returncode}) for {tag}:\n{tail}")
    image_id = docker.inspect_image_id(tag)
    return tag, image_id, "built"


def _http_status(url: str, timeout: float = 3.0) -> int | None:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            return resp.status
    except urllib.error.HTTPError as err:
        return err.code
    except (OSError, ValueError):
        return None


def wait_for_preview_ready(
    container_id: str,
    player_port: int,
    owner_port: int,
    *,
    timeout: float = 180.0,
) -> None:
    """Wait until supervisor answers `nzp-ctl status` and both loopback /healthz endpoints return 200."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        insp = subprocess.run(
            ["docker", "inspect", "-f", "{{.State.Running}}", container_id],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        if insp.returncode != 0 or insp.stdout.strip() != "true":
            raise RuntimeError(f"preview container {container_id} stopped while starting")
        ctl = subprocess.run(
            ["docker", "exec", container_id, "nzp-ctl", "status"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        try:
            lanes.parse_ctl_status(ctl.stdout)
            p_code = _http_status(f"http://127.0.0.1:{player_port}/healthz")
            o_code = _http_status(f"http://127.0.0.1:{owner_port}/healthz")
            if p_code == 200 and o_code == 200:
                return
        except ValueError:
            pass
        time.sleep(1.5)
    raise RuntimeError(f"preview container {container_id} was not ready within {timeout:.0f} s")


# ---- lifecycle operations ------------------------------------------------------------
def fenced_cleanup(
    preview_id: str,
    *,
    state_root: Path = DEFAULT_STATE_ROOT,
    docker: DockerClient | None = None,
    purge: bool = False,
    keep_logs: bool = True,
    final_status: str = "stopped",
    extra_meta: Mapping[str, object] | None = None,
    _hold_lock: bool = True,
) -> dict:
    """Deterministically stop and remove ONLY ownership-verified resources for `preview_id`."""
    validate_preview_id(preview_id)
    project = project_name_for(preview_id)
    docker = docker or SubprocessDocker(ROOT)
    state_dir = _safe_state_dir(state_root, preview_id)

    lock_cm = _file_lock(state_root / f".{preview_id}.lock") if _hold_lock else contextlib.nullcontext()
    with lock_cm:
        metadata_path = state_dir / "metadata.json"
        existing_meta: dict | None = None
        if metadata_path.exists():
            try:
                loaded = json.loads(metadata_path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise OwnershipError(f"corrupt metadata at {metadata_path}: {exc}") from None
            validate_metadata_against_id(preview_id, loaded)
            existing_meta = dict(loaded)

        # Discover all candidate resources in this project/id scope.
        owned_containers: list[dict] = []
        owned_networks: list[dict] = []
        owned_volumes: list[dict] = []
        foreign_reasons: list[str] = []

        for c in docker.list_containers():
            if _matches_scope(c.get("labels"), preview_id, project):
                ok, reason = verify_resource_ownership(
                    "container", c.get("id", "?"), c.get("labels"), preview_id=preview_id, project=project,
                )
                if ok:
                    owned_containers.append(c)
                else:
                    foreign_reasons.append(reason)

        for n in docker.list_networks():
            if _matches_scope(n.get("labels"), preview_id, project):
                ok, reason = verify_resource_ownership(
                    "network", n.get("id", "?"), n.get("labels"), preview_id=preview_id, project=project,
                )
                if ok:
                    owned_networks.append(n)
                else:
                    foreign_reasons.append(reason)

        for v in docker.list_volumes():
            if _matches_scope(v.get("labels"), preview_id, project):
                ok, reason = verify_resource_ownership(
                    "volume", v.get("name", "?"), v.get("labels"), preview_id=preview_id, project=project,
                )
                if ok:
                    owned_volumes.append(v)
                else:
                    foreign_reasons.append(reason)

        removed = {"containers": [], "networks": [], "volumes": []}
        removal_errors: list[str] = []

        for c in owned_containers:
            cid = c["id"]
            if keep_logs and state_dir.exists():
                try:
                    log_text = docker.container_logs(cid)
                    if log_text:
                        (state_dir / "final-container.log").write_text(log_text, encoding="utf-8")
                except Exception:  # noqa: BLE001
                    pass
            docker.stop_container(cid, timeout=30)
            if docker.remove_container(cid) == 0:
                removed["containers"].append(cid)
            else:
                removal_errors.append(f"failed to remove container {cid}")

        for n in owned_networks:
            nid = n["id"]
            if docker.remove_network(nid) == 0:
                removed["networks"].append(nid)
            else:
                removal_errors.append(f"failed to remove network {nid}")

        for v in owned_volumes:
            vname = v["name"]
            if docker.remove_volume(vname) == 0:
                removed["volumes"].append(vname)
            else:
                removal_errors.append(f"failed to remove volume {vname}")

        # Always remove secret files and preview.env from this preview's own state_dir.
        if state_dir.exists():
            shutil.rmtree(state_dir / "secrets", ignore_errors=True)
            try:
                (state_dir / "preview.env").unlink(missing_ok=True)
            except OSError:
                pass

        if foreign_reasons:
            raise OwnershipError(
                "refused to remove resource(s) with mismatched ownership labels: "
                + "; ".join(foreign_reasons)
            )
        if removal_errors:
            raise RuntimeError("; ".join(removal_errors))

        # Re-verify zero owned resources remain.
        remaining = {
            "containers": [
                c["id"] for c in docker.list_containers()
                if verify_resource_ownership("container", c.get("id", ""), c.get("labels"),
                                             preview_id=preview_id, project=project)[0]
            ],
            "networks": [
                n["id"] for n in docker.list_networks()
                if verify_resource_ownership("network", n.get("id", ""), n.get("labels"),
                                             preview_id=preview_id, project=project)[0]
            ],
            "volumes": [
                v["name"] for v in docker.list_volumes()
                if verify_resource_ownership("volume", v.get("name", ""), v.get("labels"),
                                             preview_id=preview_id, project=project)[0]
            ],
        }
        if any(remaining.values()):
            raise RuntimeError(f"owned resources still remain after cleanup: {remaining}")

        if purge and state_dir.exists():
            shutil.rmtree(state_dir, ignore_errors=True)
        elif existing_meta is not None and state_dir.exists():
            existing_meta["status"] = final_status
            existing_meta["stopped_at"] = _utc_now()
            if extra_meta:
                existing_meta.update(extra_meta)
            _write_json_atomic(metadata_path, existing_meta)

        return {
            "ok": True,
            "preview_id": preview_id,
            "project": project,
            "removed": removed,
            "remaining": remaining,
            "purged": purge,
        }


def start_preview(
    *,
    name: str | None = None,
    image: str | None = None,
    force_build: bool = False,
    player_port: int | None = None,
    owner_port: int | None = None,
    public_origin: str | None = None,
    owner_origin: str | None = None,
    trusted_proxies: str = "",
    max_players: int = 4,
    default_map: str = "ndu",
    autostart: bool = False,
    server_name: str = "NZP Preview",
    owner: str = "local",
    wait_timeout: float = 180.0,
    state_root: Path = DEFAULT_STATE_ROOT,
    docker: DockerClient | None = None,
    wait_ready=wait_for_preview_ready,
    git_info: tuple[str, str, bool] | None = None,
) -> dict:
    """Start a fresh isolated branch preview, rolling back cleanly on any startup failure."""
    docker = docker or SubprocessDocker(ROOT)
    state_root = Path(state_root)
    state_root.mkdir(parents=True, exist_ok=True)

    validate_max_players(max_players)
    validate_map_name(default_map)
    validate_owner_label(owner)
    validate_server_name(server_name)
    clean_proxies = validate_trusted_proxies(trusted_proxies)

    git_branch, git_commit, git_dirty = git_info if git_info is not None else collect_git_info(ROOT)
    slug = name if name else git_branch

    image_tag, image_id, image_how = ensure_preview_image(
        docker, requested_image=image, force_build=force_build, root=ROOT,
    )

    with _file_lock(state_root / ".global.lock"):
        preview_id = new_preview_id(slug)
        project = project_name_for(preview_id)
        state_dir = _safe_state_dir(state_root, preview_id)
        state_dir.mkdir(parents=True, exist_ok=False)

        if player_port is None and owner_port is None:
            p_port, o_port = allocate_free_loopback_ports()
        elif player_port is None or owner_port is None:
            free_p, free_o = allocate_free_loopback_ports()
            p_port = player_port if player_port is not None else free_p
            o_port = owner_port if owner_port is not None else (free_o if free_o != p_port else free_p)
        else:
            p_port, o_port = player_port, owner_port
        p_port, o_port = validate_ports(p_port, o_port)

    pub_orig = validate_origins(public_origin or f"http://127.0.0.1:{p_port}", "public_origin")
    own_orig = validate_origins(owner_origin or f"http://127.0.0.1:{o_port}", "owner_origin")

    spec = PreviewSpec(
        preview_id=preview_id,
        project=project,
        owner=owner,
        git_branch=git_branch,
        git_commit=git_commit,
        git_dirty=git_dirty,
        image_tag=image_tag,
        image_id=image_id,
        image_how=image_how,
        player_port=p_port,
        owner_port=o_port,
        public_origin=pub_orig,
        owner_origin=own_orig,
        trusted_proxies=clean_proxies,
        max_players=max_players,
        default_map=default_map,
        autostart=autostart,
        server_name=server_name,
        state_dir=state_dir,
        secrets_dir=state_dir / "secrets",
    )

    with _file_lock(state_root / f".{preview_id}.lock"):
        write_preview_secrets(spec.secrets_dir)
        env_file = state_dir / "preview.env"
        _write_private_file(env_file, render_preview_env(spec))
        meta = build_metadata(spec, status="starting")
        meta_path = state_dir / "metadata.json"
        _write_json_atomic(meta_path, meta)

        try:
            code, output = docker.compose_up(project, env_file, labels=spec.labels)
            if code != 0:
                raise RuntimeError(f"docker compose up failed (exit {code}): {output}")

            owned = [
                c for c in docker.list_containers()
                if verify_resource_ownership("container", c.get("id", ""), c.get("labels"),
                                             preview_id=preview_id, project=project)[0]
            ]
            if not owned:
                raise RuntimeError(f"no ownership-verified container found for {project} after compose up")
            container = owned[0]
            wait_ready(container["id"], spec.player_port, spec.owner_port, timeout=wait_timeout)

            meta["status"] = "running"
            meta["ready_at"] = _utc_now()
            meta["container_id"] = container["id"]
            meta["container_name"] = container["name"]
            _write_json_atomic(meta_path, meta)
            return meta
        except Exception as exc:  # noqa: BLE001 - always roll back on startup failure
            # Capture container logs if any owned container was created before rolling back.
            try:
                for c in docker.list_containers():
                    if verify_resource_ownership("container", c.get("id", ""), c.get("labels"),
                                                 preview_id=preview_id, project=project)[0]:
                        logs = docker.container_logs(c["id"])
                        if logs:
                            (state_dir / "startup-failure.log").write_text(logs, encoding="utf-8")
            except Exception:  # noqa: BLE001
                pass
            fenced_cleanup(
                preview_id,
                state_root=state_root,
                docker=docker,
                purge=False,
                keep_logs=False,
                final_status="rolled_back",
                extra_meta={"error": str(exc)},
                _hold_lock=False,
            )
            raise


def list_previews(
    *,
    state_root: Path = DEFAULT_STATE_ROOT,
    docker: DockerClient | None = None,
) -> list[dict]:
    """List previews from both local metadata and live Docker ownership labels."""
    docker = docker or SubprocessDocker(ROOT)
    state_root = Path(state_root)
    by_id: dict[str, dict] = {}

    if state_root.exists():
        for entry in sorted(state_root.iterdir()):
            if not entry.is_dir():
                continue
            meta_file = entry / "metadata.json"
            if not meta_file.exists():
                continue
            try:
                meta = json.loads(meta_file.read_text(encoding="utf-8"))
                pid = str(meta.get("preview_id") or entry.name)
            except (OSError, ValueError):
                pid = entry.name
                meta = {"preview_id": pid, "status": "corrupt-metadata"}
            by_id[pid] = {
                **meta,
                "live_containers": [],
                "live_networks": [],
                "live_volumes": [],
            }

    def ensure_entry(pid: str, labels: Mapping[str, str]) -> dict:
        if pid not in by_id:
            by_id[pid] = {
                "preview_id": pid,
                "project": labels.get(PROJECT_LABEL, ""),
                "git_branch": labels.get(BRANCH_LABEL, ""),
                "git_commit": labels.get(COMMIT_LABEL, ""),
                "git_dirty": labels.get(DIRTY_LABEL) == "true",
                "image_tag": labels.get(IMAGE_LABEL, ""),
                "image_id": labels.get(IMAGE_ID_LABEL, ""),
                "image_how": labels.get(IMAGE_HOW_LABEL, ""),
                "owner": labels.get(OWNER_LABEL, ""),
                "status": "orphaned-no-metadata",
                "live_containers": [],
                "live_networks": [],
                "live_volumes": [],
            }
        return by_id[pid]

    for c in docker.list_containers():
        labels = c.get("labels") or {}
        if labels.get(MANAGED_LABEL) == "true" and labels.get(ID_LABEL):
            rec = ensure_entry(labels[ID_LABEL], labels)
            rec["live_containers"].append({"id": c["id"], "name": c["name"], "state": c["state"]})
    for n in docker.list_networks():
        labels = n.get("labels") or {}
        if labels.get(MANAGED_LABEL) == "true" and labels.get(ID_LABEL):
            rec = ensure_entry(labels[ID_LABEL], labels)
            rec["live_networks"].append({"id": n["id"], "name": n["name"]})
    for v in docker.list_volumes():
        labels = v.get("labels") or {}
        if labels.get(MANAGED_LABEL) == "true" and labels.get(ID_LABEL):
            rec = ensure_entry(labels[ID_LABEL], labels)
            rec["live_volumes"].append({"name": v["name"]})

    return [by_id[k] for k in sorted(by_id)]


# ---- CLI -----------------------------------------------------------------------------
def _print_start_human(meta: dict) -> None:
    print(f"Preview ready: {meta['preview_id']}")
    print(f"  Project:        {meta['project']}")
    print(f"  Container:      {meta.get('container_name', '')}")
    print(f"  Branch/Commit:  {meta['git_branch']} @ {meta['git_commit']}"
          + (" (dirty)" if meta.get("git_dirty") else ""))
    print(f"  Image:          {meta['image_tag']} ({meta.get('image_how')}, {meta.get('image_id')})")
    print(f"  Player URL:     {meta['player_url']} (origins: {meta['public_origin']})")
    print(f"  Owner URL:      {meta['owner_url']} (origins: {meta['owner_origin']})")
    print(f"  Owner secret:   {meta['owner_password_file']}  (read locally; never pasted to chat/PR)")
    print(f"  Player secret:  {meta['player_password_file']}  (read locally; never pasted to chat/PR)")
    print(f"  Stop command:   python3 verification/preview.py stop {meta['preview_id']}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--state-root", type=Path, default=DEFAULT_STATE_ROOT,
                    help="directory for preview metadata and ephemeral secret files")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_start = sub.add_parser("start", help="start a fresh isolated loopback branch preview")
    p_start.add_argument("--name", help="optional slug (defaults to sanitized git branch)")
    p_start.add_argument("--image", help="use an existing local image tag instead of building/reusing exact source")
    p_start.add_argument("--build", action="store_true", help="force rebuilding the exact-source image")
    p_start.add_argument("--player-port", type=int, help="explicit loopback player port (1024..65535)")
    p_start.add_argument("--owner-port", type=int, help="explicit loopback owner port (1024..65535)")
    p_start.add_argument("--public-origin", help="configured NZP_PUBLIC_ORIGIN (defaults to loopback player URL)")
    p_start.add_argument("--owner-origin", help="configured NZP_OWNER_ORIGIN (defaults to loopback owner URL)")
    p_start.add_argument("--trusted-proxies", default="", help="optional NZP_TRUSTED_PROXIES CIDR/IP list")
    p_start.add_argument("--max-players", type=int, default=4, help="1..4 (default 4)")
    p_start.add_argument("--default-map", default="ndu", help="initial map (default ndu)")
    p_start.add_argument("--autostart", action="store_true", help="start the game process automatically")
    p_start.add_argument("--server-name", default="NZP Preview", help="in-game server name")
    p_start.add_argument("--owner", default="local", help="ownership label (default local)")
    p_start.add_argument("--wait-timeout", type=float, default=180.0, help="readiness wait timeout in seconds")
    p_start.add_argument("--json", action="store_true", help="print JSON metadata (contains no secrets)")

    p_list = sub.add_parser("list", help="list managed previews and live owned Docker resources")
    p_list.add_argument("--json", action="store_true")

    p_status = sub.add_parser("status", help="show status of one managed preview")
    p_status.add_argument("preview_id")
    p_status.add_argument("--json", action="store_true")

    p_stop = sub.add_parser("stop", help="ownership-fenced deterministic stop and cleanup")
    p_stop.add_argument("preview_id", nargs="?", help="preview ID to stop")
    p_stop.add_argument("--all", action="store_true", help="stop all managed previews with live Docker resources")
    p_stop.add_argument("--purge", action="store_true", help="also remove the preview's metadata/log directory")
    p_stop.add_argument("--json", action="store_true")

    args = ap.parse_args(argv)
    try:
        if args.cmd == "start":
            meta = start_preview(
                name=args.name,
                image=args.image,
                force_build=args.build,
                player_port=args.player_port,
                owner_port=args.owner_port,
                public_origin=args.public_origin,
                owner_origin=args.owner_origin,
                trusted_proxies=args.trusted_proxies,
                max_players=args.max_players,
                default_map=args.default_map,
                autostart=args.autostart,
                server_name=args.server_name,
                owner=args.owner,
                wait_timeout=args.wait_timeout,
                state_root=args.state_root,
            )
            if args.json:
                print(json.dumps(meta, indent=2, sort_keys=True))
            else:
                _print_start_human(meta)
            return 0

        if args.cmd == "list":
            rows = list_previews(state_root=args.state_root)
            if args.json:
                print(json.dumps(rows, indent=2, sort_keys=True))
            elif not rows:
                print("No managed previews found.")
            else:
                for r in rows:
                    live = len(r.get("live_containers", []))
                    print(
                        f"{r['preview_id']}  status={r.get('status')}  live_containers={live}"
                        f"  player={r.get('player_url', '-')}  owner={r.get('owner_url', '-')}"
                        f"  commit={str(r.get('git_commit', ''))[:12]}"
                    )
            return 0

        if args.cmd == "status":
            validate_preview_id(args.preview_id)
            rows = [r for r in list_previews(state_root=args.state_root) if r["preview_id"] == args.preview_id]
            if not rows:
                print(f"preview: unknown preview_id {args.preview_id!r}", file=sys.stderr)
                return 1
            if args.json:
                print(json.dumps(rows[0], indent=2, sort_keys=True))
            else:
                print(json.dumps(rows[0], indent=2, sort_keys=True))
            return 0

        if args.cmd == "stop":
            if bool(args.preview_id) == bool(args.all):
                print("preview stop: pass either <preview_id> or --all", file=sys.stderr)
                return 2
            if args.all:
                with _file_lock(args.state_root / ".global.lock"):
                    rows = list_previews(state_root=args.state_root)
                    targets = [
                        r["preview_id"] for r in rows
                        if r.get("live_containers") or r.get("live_networks") or r.get("live_volumes")
                        or (args.purge and (args.state_root / r["preview_id"]).exists())
                    ]
                results = [
                    fenced_cleanup(pid, state_root=args.state_root, purge=args.purge)
                    for pid in targets
                ]
                if args.json:
                    print(json.dumps(results, indent=2, sort_keys=True))
                else:
                    print(f"Stopped {len(results)} managed preview(s).")
                return 0
            res = fenced_cleanup(args.preview_id, state_root=args.state_root, purge=args.purge)
            if args.json:
                print(json.dumps(res, indent=2, sort_keys=True))
            else:
                rem = res["removed"]
                print(
                    f"Stopped preview {res['preview_id']} ({res['project']}): "
                    f"removed {len(rem['containers'])} container(s), "
                    f"{len(rem['networks'])} network(s), {len(rem['volumes'])} volume(s)."
                )
            return 0
    except (ValueError, OwnershipError, RuntimeError) as exc:
        print(f"preview: {exc}", file=sys.stderr)
        return 1
    return 2


if __name__ == "__main__":
    sys.exit(main())
