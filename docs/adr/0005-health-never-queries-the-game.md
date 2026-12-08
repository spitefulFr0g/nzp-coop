# 5. The health check never queries the game

Status: accepted

## Context

FTE bans an address for 24 hours after more than 15 status queries in 30 seconds.
Inside the container every query comes from 127.0.0.1, which is also where the
supervisor's readiness probe and Nginx's WebSocket proxy connect from. A health
check that queried the game could lock everyone out.

## Decision

`nzp-ctl health` pings the supervisor and requests `/healthz` on both ports; each
`/healthz` goes through Nginx to that port's web app over its Unix socket. It never
touches port 27500. Readiness is the supervisor's job alone, through a limiter of 10
queries per 30 s. A stopped game is healthy: it is the normal state after a start.

## Consequences

- An unreachable web app (for example a socket Nginx cannot open) makes the container
  unhealthy; this was found and fixed during verification.
- The health status says nothing about whether the game is ready; the owner panel
  and `nzp-ctl status` do.
