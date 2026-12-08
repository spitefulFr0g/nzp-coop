# 2. Plain HTTP on two ports; TLS and proxies stay outside

Status: accepted

## Context

The original install sat behind Tailscale Serve and Funnel, which supplied HTTPS and
the owner's identity. A portable image cannot assume either. Players may connect
directly on a LAN or VPN, or through any reverse proxy, and browsers share cookies
between ports of one host.

## Decision

- The container serves plain HTTP only: the player site on one port (8080) and the
  owner panel on another (8081). It never terminates TLS.
- The allowed browser origins are explicit lists (`NZP_PUBLIC_ORIGIN`,
  `NZP_OWNER_ORIGIN`), used for the WebSocket Origin check and for CSRF-protected
  POSTs. Defaults are `http://localhost:<port>`.
- Each port forwards only its own session cookie to its app; proxy identity headers
  are stripped.
- Cookies are Secure only when every origin is HTTPS (`NZP_COOKIE_SECURE=auto`).
- The launcher derives `ws://`/`wss://` from the page and gets the release tag from
  the server, so it works on insecure (plain HTTP, non-localhost) pages where
  `crypto.subtle` is missing.
- Client addresses come from the TCP peer unless `NZP_TRUSTED_PROXIES` lists the
  proxy.

## Consequences

- Works with no proxy at all, which the browser tests exercise (non-localhost plain
  HTTP), and behind any proxy that passes WebSockets and `Host`/`Origin`.
- Over plain HTTP, passwords and cookies cross the network unencrypted; the README
  says to use plain HTTP only on trusted networks.
- The owner panel's Copy button is unavailable on insecure pages (browsers withhold
  the clipboard API); Show password remains.
- Each origin must fit FTE's 63-character server address limit; the container refuses
  longer ones at start.
