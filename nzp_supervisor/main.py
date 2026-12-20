"""Container entrypoint (runs as root under tini, PID 1).

Sets up the data volume and runtime directories, applies the passwords,
renders the Nginx and game configs, then runs:

  nginx                      as nzp-web    player port + owner port
  gunicorn web.auth:app -w1  as nzp-auth   unix socket; the lobby lives in this process
  gunicorn web.admin:app -w1 as nzp-admin  unix socket
  the game server            as nzp-game   LD_PRELOAD shim; only when asked to start

If Nginx or either app exits unexpectedly, everything is stopped and the
container exits non-zero so Docker's restart policy can restart it. SIGTERM
(docker stop) stops the game first, then the gateway and the apps.
"""
from __future__ import annotations

import asyncio
import json
import os
import pwd
import signal
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from . import credentials, readiness
from .config import (
    ConfigError,
    DEFAULT_MAX_PLAYERS,
    effective_max_players,
    load_config,
    read_player_limit,
    write_player_limit,
)
from .control import ControlServer
from .game import GameController, GamePaths, Timing
from .readiness import ProbeLimiter
from .render import ADMIN_SOCKET, AUTH_SOCKET, render_ftesrv_cfg, render_nginx

DATA = Path(os.environ.get("NZP_DATA_DIR", "/data"))
RUN = Path("/run/nzp")
APP = Path("/opt/nzp/app")
RUNTIME = Path("/opt/nzp/runtime")
RELEASE_FILE = Path("/opt/nzp/release.json")
SHIM = "/opt/nzp/lib/nzp-reuseaddr.so"
DATA_LAYOUT = "1"


def say(message: str) -> None:
    print(f"nzp-supervisor: {message}", flush=True)


@dataclass(frozen=True)
class Account:
    uid: int
    gid: int


def account(name: str) -> Account:
    entry = pwd.getpwnam(name)
    return Account(entry.pw_uid, entry.pw_gid)


def make_dir(path: Path, uid: int, gid: int, mode: int) -> None:
    path.mkdir(parents=True, exist_ok=True)
    os.chown(path, uid, gid)
    path.chmod(mode)


def write_file(path: Path, text: str, mode: int = 0o644) -> None:
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.chmod(mode)
    os.replace(tmp, path)


class Service:
    """One long-running child (Nginx or a gunicorn app) with prefixed output."""

    def __init__(self, name: str, argv: list[str], user: Account, env: dict[str, str], cwd: str):
        self.name, self.argv, self.user, self.env, self.cwd = name, argv, user, env, cwd
        self.process: asyncio.subprocess.Process | None = None
        self.restarting = False
        self.pump: asyncio.Task | None = None

    async def start(self) -> None:
        read_fd, write_fd = os.pipe()
        # The child may reopen /dev/stdout (Nginx's access_log), which needs
        # the pipe to belong to the child's user.
        os.fchown(write_fd, self.user.uid, self.user.gid)
        try:
            self.process = await asyncio.create_subprocess_exec(
                *self.argv, stdin=asyncio.subprocess.DEVNULL, stdout=write_fd, stderr=write_fd, env=self.env,
                cwd=self.cwd, user=self.user.uid, group=self.user.gid, extra_groups=[], umask=0o027,
                start_new_session=True)
        finally:
            os.close(write_fd)
        self.pump = asyncio.create_task(self._pump(read_fd))

    async def _pump(self, read_fd: int) -> None:
        loop = asyncio.get_running_loop()
        reader = asyncio.StreamReader(limit=65536)
        transport, _ = await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), os.fdopen(read_fd, "rb", 0))
        try:
            while True:
                try:
                    line = await reader.readline()
                except (ValueError, asyncio.LimitOverrunError):
                    continue
                if not line:
                    break
                print(f"[{self.name}] {line.decode('utf-8', 'replace').rstrip()}", flush=True)
        finally:
            transport.close()

    def send(self, sig: int) -> None:
        if self.process and self.process.returncode is None:
            try:
                os.killpg(self.process.pid, sig)
            except ProcessLookupError:
                pass

    async def stop(self, sig: int = signal.SIGTERM, timeout: float = 8.0) -> None:
        if not self.process or self.process.returncode is not None:
            return
        self.send(sig)
        try:
            await asyncio.wait_for(self.process.wait(), timeout)
        except asyncio.TimeoutError:
            self.send(signal.SIGKILL)
            await self.process.wait()


def listening(path: str, table: str = "/proc/net/unix") -> bool:
    """True when a Unix socket is bound at path and listening (no connect, no permissions needed)."""
    try:
        with open(table, encoding="utf-8", errors="replace") as handle:
            next(handle, None)
            for line in handle:
                fields = line.split()
                # Num RefCount Protocol Flags Type St Inode Path; Flags 00010000 = accepting connections
                if len(fields) >= 8 and fields[7] == path and int(fields[3], 16) & 0x10000:
                    return True
    except (OSError, ValueError):
        return False
    return False


async def wait_for_socket(path: str, timeout: float, gid: int, chown: Callable[[str, int, int], None] = os.chown,
                          ready: Callable[[str], bool] = listening) -> bool:
    """Wait until an app listens on its Unix socket, then give the socket to Nginx's group.

    The socket's mode (0770, from gunicorn's umask) admits the app's own user and
    that group. Gunicorn chowns the socket to itself between bind and listen, so
    the handover waits for listen. A setgid directory alone is not enough: the
    kernel silently drops the setgid bit when the container lacks CAP_FSETID.
    """
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while loop.time() < end:
        if ready(path):
            chown(path, -1, gid)
            return True
        await asyncio.sleep(0.1)
    return False


async def rotate_and_disconnect(change: Callable[[], Any], game: Any) -> dict[str, Any]:
    """Run the password change, then restart a running game to drop its connections.

    Game connections are authenticated only when they open, so a running game is
    restarted whatever the change did. The reply says whether the change happened
    ("done" or "unchanged") and, as restart_error, why the game did not start again.
    """
    try:
        await asyncio.to_thread(change)
        outcome = "done"
        say("player password rotated; player sessions revoked")
    except Exception as exc:  # report without secrets; still disconnect players
        outcome = "unchanged"
        say(f"player password rotation failed before anything changed ({exc.__class__.__name__})")
    reply: dict[str, Any] = {"ok": outcome == "done", "outcome": outcome}
    if game.status()["active_state"] in {"activating", "active", "deactivating"}:
        await game.stop()
        if game.process is not None:
            return {"ok": False, "outcome": "players_not_disconnected"}
        started = await game.start(wait=False)
        if not started.get("ok"):
            reply["restart_error"] = str(started.get("error") or "unknown")
            say(f"the game did not start again after the rotation ({reply['restart_error']})")
    return reply


class Supervisor:
    def __init__(self) -> None:
        self.stopping = asyncio.Event()
        self.exit_code = 0
        self.services: dict[str, Service] = {}
        self.rotation_lock = asyncio.Lock()

    # ----- setup (root) -------------------------------------------------------
    def setup(self) -> None:
        self.config = load_config(os.environ)
        self.release = json.loads(RELEASE_FILE.read_text())
        self.game_user, self.auth_user = account("nzp-game"), account("nzp-auth")
        self.admin_user, self.web_user = account("nzp-admin"), account("nzp-web")
        ids = credentials.Ids(auth_gid=self.auth_user.gid, admin_gid=self.admin_user.gid)

        make_dir(RUN, 0, 0, 0o755)
        make_dir(RUN / "game", 0, 0, 0o755)
        make_dir(RUN / "auth", self.auth_user.uid, self.web_user.gid, 0o2750)
        make_dir(RUN / "admin", self.admin_user.uid, self.web_user.gid, 0o2750)
        make_dir(RUN / "nginx", self.web_user.uid, self.web_user.gid, 0o750)
        for sub in ("body", "proxy", "fastcgi", "uwsgi", "scgi"):
            make_dir(RUN / "nginx" / sub, self.web_user.uid, self.web_user.gid, 0o700)

        make_dir(DATA, 0, 0, 0o755)
        layout = DATA / ".layout-version"
        if layout.exists() and layout.read_text().strip() != DATA_LAYOUT:
            raise ConfigError(f"the data volume has layout {layout.read_text().strip()!r}; this image expects {DATA_LAYOUT}")
        write_file(layout, DATA_LAYOUT + "\n")
        make_dir(DATA / "game", self.game_user.uid, self.game_user.gid, 0o700)
        for sub in ("home", "logs", "tls"):
            make_dir(DATA / "game" / sub, self.game_user.uid, self.game_user.gid, 0o700)
        make_dir(DATA / "map", self.admin_user.uid, 0, 0o750)
        choice = DATA / "map" / "choice"
        if not choice.exists():
            write_file(choice, self.config.default_map + "\n", 0o640)
        os.chown(choice, self.admin_user.uid, 0)
        make_dir(DATA / "players", self.admin_user.uid, 0, 0o750)
        limit_file = DATA / "players" / "limit"
        if not limit_file.exists():
            write_file(limit_file, f"{DEFAULT_MAX_PLAYERS}\n", 0o640)
        os.chown(limit_file, self.admin_user.uid, 0)
        self.player_limit_file = limit_file
        self.saved_player_limit = read_player_limit(limit_file)
        self.initial_max_players = effective_max_players(self.saved_player_limit, self.config.max_players)

        paths = credentials.Paths(DATA)
        self.paths, self.ids = paths, ids
        owner = credentials.ensure_owner(paths, self.config.owner_password, ids)
        if owner.generated:
            say("owner password: generated on first start and kept in the data volume; "
                "read it with: docker exec <container> nzp-ctl owner-password")
        else:
            say("owner password: " + ("set from NZP_OWNER_PASSWORD(_FILE)" if self.config.owner_password else "kept from an earlier start"))
        if owner.changed:
            say("owner password changed: owner sessions were signed out")
        if os.environ.get("NZP_OWNER_PASSWORD") or os.environ.get("NZP_PLAYER_PASSWORD"):
            say("note: a password given as a plain environment variable is visible in `docker inspect`; prefer the _FILE form")
        player = credentials.ensure_player(paths, self.config.player_password, ids)
        say({"generated": "player password: generated on first start (see the owner panel)",
             "variable": "player password: applied from NZP_PLAYER_PASSWORD(_FILE); players were signed out",
             "stored": "player password: kept from the data volume",
             "repaired": "player password: the stored copy did not match its hash, so a new one was generated "
                         "(see the owner panel); players were signed out"}[player.source])

        write_file(RUN / "nginx" / "nginx.conf", render_nginx(self.config, release_root="/opt/nzp/releases",
                                                              launcher_root=str(APP / "launcher"),
                                                              release_id=self.release["release_id"]))
        write_file(RUN / "game" / "ftesrv.cfg", render_ftesrv_cfg(self.config, max_players=self.initial_max_players))
        say(f"player origins: {' '.join(self.config.public_origins)}; owner origins: {' '.join(self.config.owner_origins)}")
        say(f"player port {self.config.player_port}, owner port {self.config.owner_port}; "
            f"max players {self.initial_max_players} (mode {self.saved_player_limit}, ceiling {self.config.max_players}); "
            f"release {self.release['release_id']}")

    # ----- children ------------------------------------------------------------
    def game_paths(self) -> GamePaths:
        """The game's files: the stock game.pk3, then the release's community map pk3s."""
        return GamePaths(state_dir=RUN / "game", pk3=Path(self.release["game_pk3"]), choice=DATA / "map" / "choice",
                         default_map=self.config.default_map,
                         map_pk3s=tuple(Path(p) for p in self.release.get("map_pk3s", [])))

    def app_env(self, extra: dict[str, str]) -> dict[str, str]:
        config = self.config
        env = {
            "PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LANG": "C.UTF-8", "HOME": "/nonexistent",
            "PYTHONDONTWRITEBYTECODE": "1", "PYTHONUNBUFFERED": "1",
            "NZP_RELEASE_ID": self.release["release_id"],
            "NZP_PUBLIC_ORIGINS": " ".join(config.public_origins),
            "NZP_OWNER_ORIGINS": " ".join(config.owner_origins),
            "NZP_STATE_FILE": str(RUN / "game" / "state.json"),
            "NZP_READINESS_FILE": str(RUN / "game" / "readiness.json"),
            "NZP_STARTED_MAP_FILE": str(RUN / "game" / "map.json"),
            "NZP_MAPS_PK3": os.pathsep.join([self.release["game_pk3"], *self.release.get("map_pk3s", [])]),
            "NZP_MAX_PLAYERS": str(config.max_players),
        }
        if config.verification_fixtures:
            # Only an isolated verification instance names one (verification/candidate.py).
            env["NZP_VERIFICATION_FIXTURES"] = config.verification_fixtures
        env.update(extra)
        return env

    def gunicorn(self, module: str, socket: str) -> list[str]:
        return ["/usr/bin/gunicorn", "--workers", "1", "--bind", f"unix:{socket}", "--umask", "0o007",
                "--worker-tmp-dir", "/dev/shm", "--graceful-timeout", "5", "--error-logfile", "-",
                "--chdir", str(APP), module]

    async def start_services(self) -> None:
        config = self.config
        self.services["auth"] = Service("auth", self.gunicorn("web.auth:app", AUTH_SOCKET), self.auth_user, self.app_env({
            "NZP_PLAYER_CREDENTIALS": str(self.paths.player_credentials),
            "NZP_PLAYER_COOKIE_SECURE": "1" if config.player_cookie_secure else "0",
            "NZP_LOBBY_SOCKET": str(RUN / "lobby.sock"),
        }), str(APP))
        self.services["admin"] = Service("admin", self.gunicorn("web.admin:app", ADMIN_SOCKET), self.admin_user, self.app_env({
            "NZP_OWNER_HASH_FILE": str(self.paths.owner_hash),
            "NZP_OWNER_SESSION_KEY_FILE": str(self.paths.owner_session_key),
            "NZP_OWNER_COOKIE_SECURE": "1" if config.owner_cookie_secure else "0",
            "NZP_PLAYER_PASSWORD_FILE": str(self.paths.player_password),
            "NZP_MAP_CHOICE_FILE": str(DATA / "map" / "choice"),
            "NZP_PLAYER_LIMIT_FILE": str(self.player_limit_file),
            "NZP_CONTROL_SOCKET": str(RUN / "control.sock"),
        }), str(APP))
        self.services["nginx"] = Service("nginx", ["/usr/sbin/nginx", "-e", "stderr", "-c", str(RUN / "nginx" / "nginx.conf"), "-g", "daemon off;"],
                                         self.web_user, {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LANG": "C.UTF-8"}, "/")
        for name in ("auth", "admin"):
            await self.services[name].start()
        for socket in (AUTH_SOCKET, ADMIN_SOCKET):
            if not await wait_for_socket(socket, 20, self.web_user.gid):
                raise RuntimeError(f"{socket} did not appear")
        await self.services["nginx"].start()
        for service in self.services.values():
            asyncio.create_task(self.watch(service))

    async def watch(self, service: Service) -> None:
        while not self.stopping.is_set():
            process = service.process
            code = await process.wait()
            while service.restarting:
                await asyncio.sleep(0.1)
            if service.process is not process:
                continue  # restarted on purpose (restart-app); watch the new process
            if not self.stopping.is_set():
                say(f"{service.name} exited unexpectedly (status {code}); stopping the container")
                self.exit_code = 1
                self.stopping.set()
            return

    async def restart_app(self, name: str) -> dict[str, Any]:
        service = self.services[name]
        service.restarting = True
        try:
            await service.stop()
            await service.start()
            socket = AUTH_SOCKET if name == "auth" else ADMIN_SOCKET
            ok = await wait_for_socket(socket, 20, self.web_user.gid)
        finally:
            service.restarting = False
        say(f"{name} app restarted")
        return {"ok": ok}

    async def rotate(self) -> dict[str, Any]:
        """New player password + session key, then disconnect every game connection."""
        async with self.rotation_lock:
            return await rotate_and_disconnect(lambda: credentials.rotate_player(self.paths, self.ids), self.game)

    # ----- run ------------------------------------------------------------------
    async def run(self) -> int:
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            loop.add_signal_handler(sig, self.stopping.set)
        user = self.game_user
        self.game = GameController(
            argv_for=lambda name: [str(RUNTIME / "server" / "nzportable64"), "-dedicated", "-basedir", str(RUNTIME), "+map", name],
            env={"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "HOME": str(RUNTIME / "home"), "LD_PRELOAD": SHIM},
            paths=self.game_paths(),
            probe=readiness.probe, limiter=ProbeLimiter(max_probes=10, window=30.0),
            timing=Timing(restart_delay=10.0, stop_timeout=15.0),
            spawn_options={"user": user.uid, "group": user.gid, "extra_groups": [], "umask": 0o027, "cwd": str(RUNTIME)},
            log_sink=lambda line: print(f"[game] {line}", flush=True),
            max_players=self.initial_max_players,
            max_players_ceiling=self.config.max_players,
            saved_player_limit=self.saved_player_limit,
            on_before_launch=lambda cap: write_file(RUN / "game" / "ftesrv.cfg", render_ftesrv_cfg(self.config, max_players=cap)),
            save_player_limit=lambda limit: write_player_limit(self.player_limit_file, limit, uid=self.admin_user.uid, gid=0),
        )
        await self.game.publish_initial()
        control = ControlServer(str(RUN / "control.sock"), game=self.game, rotate=self.rotate, restart_app=self.restart_app,
                                owner_uids={self.admin_user.uid}, root_uids={0}, mode=0o660, gid=self.admin_user.gid)
        await control.start()
        # The player app's own socket: its peer may only ask for the Lobby's next map.
        lobby_control = ControlServer(str(RUN / "lobby.sock"), game=self.game, rotate=None, restart_app=None,
                                      owner_uids=set(), root_uids={0}, lobby_uids={self.auth_user.uid},
                                      mode=0o660, gid=self.auth_user.gid)
        await lobby_control.start()
        try:
            await self.start_services()
            say("ready; the game stays stopped until the owner presses Start" if not self.config.autostart
                else "ready; NZP_AUTOSTART is on, starting the game")
            if self.config.autostart:
                await self.game.start(wait=False)
            await self.stopping.wait()
        except Exception as exc:
            say(f"startup failed: {exc}")
            self.exit_code = 1
        say("stopping")
        await self.game.shutdown()
        await control.close()
        await lobby_control.close()
        nginx = self.services.get("nginx")
        if nginx:
            await nginx.stop(signal.SIGQUIT)
        await asyncio.gather(*(s.stop() for n, s in self.services.items() if n != "nginx"))
        say("stopped")
        return self.exit_code


def main() -> int:
    if os.geteuid() != 0:
        print("nzp-supervisor: the container must start as root (it drops privileges per process); "
              "`docker run --user` is not supported", file=sys.stderr)
        return 2
    supervisor = Supervisor()
    try:
        supervisor.setup()
    except ConfigError as exc:
        print(f"nzp-supervisor: {exc}", file=sys.stderr)
        return 2
    return asyncio.run(supervisor.run())


if __name__ == "__main__":
    sys.exit(main())
