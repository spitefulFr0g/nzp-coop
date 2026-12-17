# Tailscale publication research

Checked 2026-12-08 against official documentation and first-party source. Planning evidence only; no Tailscale commands or deployment changes were performed. Examples assume the existing local HTTP reverse proxy listens at `localhost:8080`.

## Exposure and authorization

- **Serve:** private tailnet access, subject to tailnet network access rules. It can supply `Tailscale-User-Login`, `Tailscale-User-Name`, and `Tailscale-User-Profile-Pic` identity headers; incoming copies are removed to prevent spoofing. Tagged clients do not receive user identity headers. Device-sharing visitors can receive them. Keep an identity-trusting backend on localhost to prevent direct header forgery. **Public Funnel traffic has no Tailscale user identity.** [Serve documentation](https://tailscale.com/docs/features/tailscale-serve#identity-headers)
- **Funnel:** anyone with its URL can reach the published service. Tailscale explicitly says Funnel does not work with tailnet access controls. Consequently, the password/session gate must remain in the local proxy/application, including the WebSocket handshake; Funnel does not turn public visitors into authenticated tailnet members. This is an application security responsibility, not a protection demonstrated by these docs. [Funnel versus device sharing](https://tailscale.com/docs/reference/funnel-vs-sharing#funnel)
- **`nodeAttrs` enables publication, not visitor authorization.** The `funnel` attribute attaches to a device, independently of any source/destination connection. A grant instead describes a source-to-destination relationship. Restrict publication eligibility to the intended device identity/tag; do not interpret that restriction as a public visitor allowlist. [Node attributes versus grant capabilities](https://tailscale.com/docs/reference/node-attributes-vs-app-capabilities)

## Prerequisites, transport, and limits

Funnel requires Tailscale 1.38.3+, MagicDNS, enabled HTTPS with valid certificates, and the `funnel` node attribute. The interactive enablement flow can provision certificates and update policy, initially permitting `autogroup:member`; inspect the resulting scope. Funnel remains documented as beta, available on all plans. Its public names must be in the tailnet's `ts.net` domain; `example.com` below is only a conceptual browser placeholder, not a supported custom Funnel domain. Public listeners are **443, 8443, or 10000**, TLS only. Local target ports need not match. Bandwidth limits are non-configurable; the page publishes no numeric allowance or game-performance guarantee. [Funnel requirements](https://tailscale.com/docs/features/tailscale-funnel#requirements-and-limitations)

The public relay forwards encrypted TCP to the node; TLS terminates at the node's daemon before forwarding to local HTTP. Relay DNS conceals the node's public IP, but this is not application authentication. On a given port, the latest Serve/Funnel configuration selects private/public exposure for that port; do not expect a private path on an otherwise public Funnel listener. [Funnel operation and port scope](https://tailscale.com/docs/features/tailscale-funnel)

The HTTP proxy examples target loopback. Both CLI references currently contain a restrictive loopback-HTTP sentence alongside HTTPS target examples; avoid extrapolating support for arbitrary LAN/container destinations. For this plan, make the local proxy reachable on the daemon's own localhost. [Serve targets](https://tailscale.com/docs/reference/tailscale-cli/serve#use-https-and-http-servers), [Funnel targets](https://tailscale.com/docs/reference/tailscale-cli/funnel#use-https-and-http-servers)

## Certificate transparency and discoverability

HTTPS certificates disclose the certificate's full machine/tailnet DNS name in public, append-only Certificate Transparency logs. Tailscale warns against sensitive machine names. A randomized tailnet name reduces owner disclosure but does not hide the machine name. Certificate issuance applies to private Serve too; CT disclosure alone does not make a private service reachable. Disabling HTTPS does not revoke existing certificates. Serve/Funnel provision certificates automatically, so manually running `tailscale cert` is unnecessary for these examples. [HTTPS and public-ledger documentation](https://tailscale.com/docs/how-to/set-up-https-certificates#machine-names-in-the-public-ledger), [Serve TLS provisioning](https://tailscale.com/docs/reference/tailscale-cli/serve#use-https-and-http-servers)

**Evidence versus inference:** public certificate names and public Funnel reachability are documented. The inference is that outsiders can discover a name and attempt requests without being given the link. These sources do not establish whether, when, or how frequently attackers will scan this particular service. Treat the URL as discoverable, not as a secret authentication factor.

## Current command forms

These are alternatives, not a sequence to execute together. Modern syntax dates from client 1.52; these commands were researched, not run. Foreground mode ends with Ctrl+C; `--bg` persists and resumes after reboot or Tailscale restart. For a matching `off`, keep the original flags; the target can be omitted. [Serve CLI](https://tailscale.com/docs/reference/tailscale-cli/serve), [Funnel CLI](https://tailscale.com/docs/reference/tailscale-cli/funnel)

```sh
# Private HTTPS, foreground
tailscale serve --https=443 http://localhost:8080
# Private HTTPS, persistent alternative
tailscale serve --bg --https=443 http://localhost:8080
tailscale serve status
tailscale serve status --json
tailscale serve --bg --https=443 off

# Public HTTPS, foreground
tailscale funnel --https=443 http://localhost:8080
# Public HTTPS, persistent alternative
tailscale funnel --bg --https=443 http://localhost:8080
tailscale funnel status
tailscale funnel status --json
tailscale funnel --bg --https=443 off
```

For foreground starts, Ctrl+C stops that session; omit `--bg` in a corresponding explicit `off` command. `tailscale serve reset` and `tailscale funnel reset` clear configuration more broadly; prefer the scoped `off` for routine shutdown and inspect status afterward. Do not use legacy `tailscale funnel 443 on` syntax. [Serve stop/reset](https://tailscale.com/docs/reference/tailscale-cli/serve#disable-tailscale-serve), [Funnel stop/reset](https://tailscale.com/docs/reference/tailscale-cli/funnel#turn-tailscale-funnel-off)

## WebSocket and trusted proxy details

The checked Tailscale implementation constructs Go's `httputil.ReverseProxy` for HTTP proxying. Go explicitly handles HTTP 101 upgrades, including WebSocket, and copies bidirectional upgraded traffic. Thus standard browser **WSS to `/socket` through the HTTPS listener**, with plain WebSocket on the local HTTP hop, is supported by the implementation path; the consulted Serve/Funnel docs provide no game-specific compatibility or long-lived-session guarantee. No separate Funnel WebSocket flag is documented. [Pinned Tailscale proxy implementation](https://github.com/tailscale/tailscale/blob/c8cc4c5739fbbd0cf492ce844cfdf61301bf5c0b/ipn/ipnlocal/serve.go#L1007), [Go upgrade implementation](https://go.dev/src/net/http/httputil/reverseproxy.go#L575)

That Tailscale snapshot preserves the incoming HTTP Host for normal HTTP targets, sets `X-Forwarded-Host`, sets `X-Forwarded-Proto: https` for TLS, and replaces `X-Forwarded-For` with the connection-context source IP. Funnel dispatch passes the original flow source, rather than the relay peer address. Public traffic gets `Tailscale-Funnel-Request: ?1`, not user identity. These are implementation observations from a pinned development revision, not a claim about the installed client. [Forwarded and identity headers](https://github.com/tailscale/tailscale/blob/c8cc4c5739fbbd0cf492ce844cfdf61301bf5c0b/ipn/ipnlocal/serve.go#L1173), [Funnel source dispatch](https://github.com/tailscale/tailscale/blob/c8cc4c5739fbbd0cf492ce844cfdf61301bf5c0b/ipn/ipnlocal/serve.go#L516), [Flow source definition](https://github.com/tailscale/tailscale/blob/c8cc4c5739fbbd0cf492ce844cfdf61301bf5c0b/ipn/ipnlocal/local.go#L300)

Go's Rewrite proxy path strips incoming forwarding headers before rewriting. This does not sanitize every arbitrary client-IP header a downstream framework might trust. Configure the local proxy to trust only the actual Tailscale ingress hop and the expected forwarding fields; explicitly verify the next proxy's overwrite/append behavior and the application's resulting client IP/scheme. Do not trust all forwarded headers merely because a request arrives locally. [Go proxy contract](https://pkg.go.dev/net/http/httputil#ReverseProxy)

For TCP forwarding, Serve/Funnel also offer `--proxy-protocol=1` or `2` to preserve source address/port. That is a separate wire protocol requiring a compatible backend, not an HTTP header option for the command examples above. [Funnel PROXY protocol](https://tailscale.com/docs/reference/tailscale-cli/funnel#use-the-proxy-protocol)

## Latency and relay considerations

FTE WebGL carries real-time co-op traffic over a single TCP WebSocket (`/socket`), with no UDP or WebRTC data channel. That makes gameplay latency sensitive to double-TCP relay hops:

- **Prefer direct tailnet peers (`tailscale serve` over direct UDP) or LAN (`192.168.1.20`) over relayed paths.** When two tailnet peers establish a direct WireGuard path, packets traverse one encrypted UDP tunnel without a relay server. When traffic falls back to a Tailscale DERP TCP relay or traverses public Tailscale Funnel (`TLS-TCP` → Funnel relay → node Go `ReverseProxy` → local Nginx → FTE), nested TCP streams compound head-of-line blocking and add significant RTT and jitter. Use `tailscale ping` between host and player devices to verify direct connectivity when troubleshooting lag.
- **External reverse proxy tuning for `/socket` and assets.** When terminating TLS in an external reverse proxy (such as Nginx in front of `http://localhost:8080`), set `tcp_nodelay on;`, `proxy_buffering off;`, and match-length WebSocket timeouts (`proxy_read_timeout 1h;`, `proxy_send_timeout 1h;`) on `/socket`, and enable HTTP/2 (`http2 on;`) over TLS so parallel asset downloads multiplex cleanly and browsers run in a secure context with `window.caches` available.

## Required integration validation

Before publication, validate on the intended client version and topology:

- Private Serve access under intended grants; public Funnel access from outside the tailnet; scoped shutdown, persistence, and absence of other exposed mounts on the port.
- HTTPS page loading and browser `wss://example.com/socket` handshake, binary traffic, reconnects, idle/long sessions, concurrent players, and asset throughput under Funnel limits. The actual URL must be the generated tailnet name.
- Missing/wrong password rejection for both HTTP and WebSocket before upgrade; valid browser authentication surviving the handshake; logout/session expiry behavior and Origin enforcement. Encryption alone proves none of these.
- Host, forwarded scheme, source IP, spoofed header handling, redirects/cookies, and any IP-based limits through every proxy hop. Confirm direct backend access cannot bypass the password gate.

Use the repository's prescribed integration lane and game start budget for any later game validation. Do not add game-status queries. These checks were not performed for this research artifact.
