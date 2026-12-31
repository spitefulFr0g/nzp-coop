#!/usr/bin/env python3
"""Exercise a running container's player port end to end without printing credentials.

Negative checks: protected routes deny without a session and never return HTML,
no owner-panel or administrative route exists on the player port, the WebSocket
requires a session, a configured Origin and the current release tag.
Positive checks: login, cookie attributes (Secure exactly when the origin is
HTTPS), status, release assets against the image manifest, fteqw upgrade and
logout. The game must be running for the upgrade check.

Example (plain HTTP, ports published on loopback):
  python3 verification/check_gateway.py --connect 127.0.0.1:8080 --origin http://localhost:8080 \
      --password-file player-password.txt --manifest manifest.json
where manifest.json comes from `docker exec <container> cat /opt/nzp/manifest.json`
and the password from the owner panel. Results go to verification/out/gateway.json.
"""
import argparse
import base64
import hashlib
import http.client
import json
import os
import re
import socket
import ssl
import urllib.parse
from http.cookies import SimpleCookie
from pathlib import Path

ASSETS = {
    'ftewebgl.js': ('javascript', None),
    'ftewebgl.wasm': ('application/wasm', None),
    'default.fmf': (None, None),
    'nzp/game.pk3': (None, None),
    'nzp/progs.pk3': (None, None),
}


class Gateway:
    """HTTP to the loopback gateway, or HTTPS to the public origin with --public."""

    def __init__(self, connect, origin, public=False, via=None):
        self.public = public
        self.via = via  # dial this IP (e.g. a public Funnel relay) but keep SNI/Host
        if public:
            parts = urllib.parse.urlsplit(origin)
            self.host, self.port = parts.hostname, parts.port or 443
            self.tls = ssl.create_default_context()
        else:
            self.host, port = connect.rsplit(':', 1)
            self.port = int(port)
        self.origin = origin
        self.netloc = urllib.parse.urlsplit(origin).netloc
        self.cookie = ''

    def connection(self):
        if self.public:
            conn = http.client.HTTPSConnection(self.host, self.port, timeout=60, context=self.tls)
            if self.via:
                conn._create_connection = lambda addr, *a, **k: socket.create_connection((self.via, addr[1]), *a, **k)
            return conn
        return http.client.HTTPConnection(self.host, self.port, timeout=30)

    def raw_socket(self):
        s = socket.create_connection((self.via or self.host, self.port), timeout=15)
        return self.tls.wrap_socket(s, server_hostname=self.host) if self.public else s

    def request(self, path, method='GET', headers=None, body=None, cookie=True, limit=200_000_000):
        conn = self.connection()
        h = {'Host': self.netloc}
        if cookie and self.cookie:
            h['Cookie'] = self.cookie
        h.update(headers or {})
        conn.request(method, path, body=body, headers=h)
        r = conn.getresponse()
        data = r.read(limit)
        result = (r.status, {k.lower(): v for k, v in r.getheaders()}, r.headers.get_all('Set-Cookie') or [], data)
        conn.close()
        return result

    def upgrade(self, origin, cookie=True, release=None):
        key = base64.b64encode(os.urandom(16)).decode()
        tag = hashlib.sha256(release.encode()).hexdigest()[:12] if release else None
        path = '/socket' + (f'?r={tag}' if tag else '')
        lines = [f'GET {path} HTTP/1.1', f'Host: {self.netloc}', 'Upgrade: websocket', 'Connection: Upgrade',
                 f'Sec-WebSocket-Key: {key}', 'Sec-WebSocket-Version: 13', 'Sec-WebSocket-Protocol: fteqw',
                 f'Origin: {origin}']
        if cookie and self.cookie:
            lines.append(f'Cookie: {self.cookie}')
        with self.raw_socket() as s:
            s.sendall(('\r\n'.join(lines) + '\r\n\r\n').encode())
            head = b''
            while b'\r\n\r\n' not in head and len(head) < 8192:
                chunk = s.recv(1)
                if not chunk:
                    break
                head += chunk
        status_line, *rest = head.decode('iso-8859-1').split('\r\n')
        headers = {k.lower().strip(): v.strip() for k, sep, v in (l.partition(':') for l in rest) if sep}
        return int(status_line.split()[1]) if status_line else 0, headers


def csrf_from(body):
    m = re.search(rb'name="csrf_token" value="([^"]+)"', body)
    assert m, 'login form has no CSRF token'
    return m.group(1).decode()


def take_cookie(gw, set_cookies):
    for header in set_cookies:
        jar = SimpleCookie()
        jar.load(header)
        if 'nzp_player_session' in jar:
            morsel = jar['nzp_player_session']
            gw.cookie = '' if not morsel.value else f'nzp_player_session={morsel.value}'
            return header
    return None


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--connect', default='127.0.0.1:8080', help='host:port of the published player port')
    parser.add_argument('--origin', required=True, help='a configured player origin (NZP_PUBLIC_ORIGIN)')
    parser.add_argument('--release', help='release id (default: read from the image manifest)')
    parser.add_argument('--manifest', type=Path, help='the image manifest (/opt/nzp/manifest.json)')
    parser.add_argument('--public', action='store_true',
                        help='connect over HTTPS to --origin (through your proxy) instead of --connect')
    parser.add_argument('--via', help='with --public: connect to this IP but keep SNI/Host')
    parser.add_argument('--password-file', type=Path, help='enables the positive flow')
    parser.add_argument('--output', type=Path, default=Path('verification/out/gateway.json'))
    args = parser.parse_args()
    manifest = json.loads(args.manifest.read_text()) if args.manifest else None
    if not args.release:
        if not manifest:
            parser.error('give --release or --manifest')
        args.release = manifest['release_id']
    gw = Gateway(args.connect, args.origin, args.public, args.via)
    results = []

    def record(check, **detail):
        results.append({'check': check, **detail})

    # --- unauthenticated ---
    for page in ('/', '/nzp/'):
        status, headers, _, _ = gw.request(page)
        assert status == 303 and headers.get('location') == '/auth/login', (page, status, headers.get('location'))
        record('page redirects to relative /auth/login', path=page, status=status)
    root = f'/releases/{args.release}/'
    prefix = f'releases/{args.release}/client/'
    # Every browser file the image ships (community map pk3s and client.json too), from its manifest.
    served = {name[len(prefix):]: item for name, item in (manifest or {}).get('files', {}).items() if name.startswith(prefix)}
    extra = sorted(p for p in served if p not in ASSETS)
    for path in [root + a for a in [*ASSETS, *extra]] + ['/launcher/launcher.js', '/launcher/home.js', '/api/status']:
        status, headers, _, body = gw.request(path)
        assert status == 401, (path, status)
        assert 'html' not in headers.get('content-type', '') and b'<html' not in body.lower(), path
        record('unauthenticated access denied without HTML', path=path, status=status)
    for path in ('/api/start', '/api/stop', '/api/restart', '/api/logs', '/admin/', '/.env', '/etc/passwd',
                 '/login', '/logout', '/api/password/reveal', '/api/map', '/admin.js', '/maps/ndu.png',
                 f'/releases/{args.release}/manifest.json', f'/releases/{args.release}/../manifest.json',
                 f'/releases/{args.release}/nzp/qwprogs.dat', f'/releases/{args.release}/nzp/map-..%2fx.pk3'):
        status, *_ = gw.request(path)
        assert status in (400, 401, 403, 404, 405), (path, status)
        record('no public administrative or unlisted route', path=path, status=status)
    status, _ = gw.upgrade(args.origin, release=args.release)
    assert status == 401, status
    record('upgrade without session denied', status=status)

    if args.password_file:
        # --- login ---
        status, _, cookies, body = gw.request('/auth/login')
        take_cookie(gw, cookies)
        token = csrf_from(body)
        form = urllib.parse.urlencode({'csrf_token': token, 'password': 'definitely-wrong'})
        ctype = {'Content-Type': 'application/x-www-form-urlencoded', 'Origin': args.origin}
        status, *_ = gw.request('/auth/login', 'POST', ctype, form)
        assert status == 401, status
        record('wrong password rejected', status=status)
        status, *_ = gw.request('/auth/login', 'POST', ctype, urllib.parse.urlencode({'password': 'x'}))
        assert status == 403, status
        record('login without CSRF rejected', status=status)
        password = args.password_file.read_text().strip()
        form = urllib.parse.urlencode({'csrf_token': token, 'password': password})
        del password
        status, headers, cookies, _ = gw.request('/auth/login', 'POST', ctype, form)
        assert status == 303 and headers.get('location') == '/', (status, headers.get('location'))
        raw = take_cookie(gw, cookies)
        assert raw and gw.cookie, 'no session cookie issued'
        attrs = [a.strip() for a in raw.lower().split(';')]
        for required in ('httponly', 'samesite=strict', 'path=/'):
            assert required in attrs, required
        https = args.origin.startswith('https://')
        assert ('secure' in attrs) == https, ('Secure flag must match the origin scheme', attrs)
        assert not any(a.startswith('domain=') for a in attrs), 'cookie must be host-only'
        record('login issues HttpOnly SameSite=Strict host-only cookie' + (' with Secure' if https else ' (plain HTTP: no Secure)'), status=status)

        # --- authenticated ---
        status, headers, _, body = gw.request('/')
        assert status == 200 and b'href="/nzp/"' in body, status
        record('game picker served after login', status=status)
        status, headers, _, _ = gw.request('/nzp')
        assert status == 303 and headers.get('location') == '/nzp/', (status, headers.get('location'))
        status, headers, _, body = gw.request('/nzp/')
        assert status == 200 and b'launcher.js' in body, status
        record('launcher served after login', status=status)
        status, _, _, body = gw.request('/api/status')
        state = json.loads(body)
        assert status == 200 and state.get('release_id') == args.release, state
        assert state.get('release_tag') == hashlib.sha256(args.release.encode()).hexdigest()[:12], state
        record('status reachable after login, with the release tag', status=status, game_state=state.get('state'))
        expected = served
        for asset, (ctype_expect, _) in [*ASSETS.items(), *((p, (None, None)) for p in extra)]:
            status, headers, _, body = gw.request(root + asset)
            assert status == 200, (asset, status)
            if ctype_expect:
                assert ctype_expect in headers.get('content-type', ''), (asset, headers.get('content-type'))
            if expected:
                item = expected[asset]
                assert len(body) == item['bytes'] and hashlib.sha256(body).hexdigest() == item['sha256'], asset
            record('release asset served', path=root + asset, bytes=len(body), content_type=headers.get('content-type'))
        status, headers = gw.upgrade('https://wrong.invalid', release=args.release)
        assert status == 403, status
        record('authenticated upgrade with wrong Origin denied', status=status)
        for claimed in (None, args.release + '-other'):
            status, headers = gw.upgrade(args.origin, release=claimed)
            assert status == 403, (claimed, status)
            record('authenticated upgrade from a different or unnamed release denied', release=claimed, status=status)
        status, headers = gw.upgrade(args.origin, release=args.release)
        assert status == 101 and headers.get('sec-websocket-protocol') == 'fteqw', (status, headers)
        record('authenticated fteqw WebSocket upgrade', status=status)

        # --- logout ---
        status, _, _, body = gw.request('/auth/login')
        token = csrf_from(body)
        status, *_ = gw.request('/auth/logout', 'POST', ctype, urllib.parse.urlencode({'csrf_token': 'bad'}))
        assert status == 403, status
        record('logout without valid CSRF rejected', status=status)
        status, _, cookies, _ = gw.request('/auth/logout', 'POST', ctype, urllib.parse.urlencode({'csrf_token': token}))
        assert status == 303, status
        take_cookie(gw, cookies)
        status, *_ = gw.request('/api/status')
        assert status == 401, status
        record('logout clears session', status=status)

    scope = ('Gateway negative and positive HTTP/WebSocket checks. Does not establish browser gameplay.'
             if args.password_file else 'Negative access checks only.')
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps({'gateway': args.origin if args.public else args.connect, 'via': args.via, 'checks': results, 'passed': True, 'scope': scope}, indent=2) + '\n')
    print(f'Gateway checks passed: {len(results)}')


if __name__ == '__main__':
    main()
