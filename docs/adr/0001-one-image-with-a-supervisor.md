# 1. One image, with our own supervisor in place of systemd

Status: accepted

## Context

NZP Co-op was first built for one host: systemd units for the game and the two web
apps, polkit rules so the owner panel could start and stop the game, a timer for
readiness, journald for logs and a self-update script. A container has none of that,
and the port must keep what those pieces did: the game stopped until the owner starts
it, bounded owner commands, readiness that does not upset FTE's query ban, and clean
shutdown.

## Decision

Ship one image. `tini` is PID 1 and runs `nzp-supervisor`, a small Python asyncio
process that is the only root process. It prepares `/data` and `/run/nzp`, renders the
Nginx and FTE configs from `NZP_*` options, starts Nginx and the two gunicorn apps as
separate accounts, and owns the game's lifecycle. The owner app reaches it through a
Unix control socket with a fixed command list, checked with `SO_PEERCRED`, instead of
polkit and `systemctl`. The game is stopped at every container start
(`NZP_AUTOSTART` opts in). The self-update system is removed: images are rebuilt and
replaced, and rollback is starting the previous tag.

## Consequences

- No init system, D-Bus or privileged container; `--user` is not supported because
  the supervisor must start as root to hand each part its own account.
- One container to run and back up, at the cost of the parts not being separately
  scalable (they never needed to be).
- The supervisor is our code to test: its game controller, control socket,
  credentials and rendering have unit tests, and the image build runs them.
- Logs go to `docker logs`; the owner panel shows a bounded in-memory tail.
