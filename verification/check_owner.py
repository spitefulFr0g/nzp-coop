#!/usr/bin/env python3
"""Exercise a running container's owner port end to end without printing secrets.

Checks, in order:
  * signed out: the panel redirects to /login, every API answers 401 JSON;
  * sign-in: wrong password 401, missing CSRF 403, then a session cookie that is
    HttpOnly, SameSite=Strict, host-only and Secure exactly for HTTPS origins;
  * port separation: the owner cookie opens nothing on the player port;
  * request guards: GET cannot act, missing/foreign Origin and bad CSRF are 403,
    unlisted actions are 404;
  * game controls: stop, start (waits for readiness), restart (new run), logs;
  * optional --map: an unknown map is refused, a listed one is saved and applied
    (then the previous map is restored);
  * optional --rotate: a signed-in player with an open game WebSocket is signed
    out and disconnected by Rotate, the old password stops working and the new
    one works;
  * sign-out.

Example (plain HTTP, both ports published on loopback):
  python3 verification/check_owner.py --owner-connect 127.0.0.1:8081 --owner-origin http://localhost:8081 \\
      --player-connect 127.0.0.1:8080 --player-origin http://localhost:8080 \\
      --owner-password-file owner-password.txt --manifest manifest.json --map nzp_warehouse --rotate
Results go to verification/out/owner.json. Starting, restarting and rotating
count towards the supervisor's start limit (6 starts in 5 minutes).
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import socket
import time
import urllib.parse
from http.cookies import SimpleCookie
from pathlib import Path

from check_gateway import Gateway, csrf_from

FORM = 'application/x-www-form-urlencoded'


class Client(Gateway):
    """Gateway with a named session cookie."""

    def __init__(self, connect, origin, cookie_name):
        super().__init__(connect, origin)
        self.cookie_name = cookie_name

    def take(self, set_cookies):
        raw = None
        for header in set_cookies:
            jar = SimpleCookie()
            jar.load(header)
            if self.cookie_name in jar:
                value = jar[self.cookie_name].value
                self.cookie = f'{self.cookie_name}={value}' if value else ''
                raw = header
        return raw

    def form(self, path, fields, origin='', accept='text/html'):
        headers = {'Content-Type': FORM, 'Accept': accept}
        if origin is not None:
            headers['Origin'] = origin or self.origin
        status, headers, cookies, body = self.request(path, 'POST', headers, urllib.parse.urlencode(fields))
        self.take(cookies)
        return status, headers, body

    def get(self, path, accept='application/json'):
        status, headers, cookies, body = self.request(path, headers={'Accept': accept})
        self.take(cookies)
        return status, headers, body


def cookie_flags(raw, origin):
    attrs = [a.strip() for a in raw.lower().split(';')]
    for required in ('httponly', 'samesite=strict', 'path=/'):
        assert required in attrs, (required, attrs)
    assert ('secure' in attrs) == origin.startswith('https://'), attrs
    assert not any(a.startswith('domain=') for a in attrs), attrs


def player_sign_in(player, password):
    status, _, cookies, body = player.request('/auth/login')
    player.take(cookies)
    status, headers, _ = player.form('/auth/login', {'csrf_token': csrf_from(body), 'password': password})
    return status, headers


def open_socket(player, release):
    """Upgrade /socket and return the open socket (or the failing status)."""
    tag = hashlib.sha256(release.encode()).hexdigest()[:12]
    key = base64.b64encode(os.urandom(16)).decode()
    lines = [f'GET /socket?r={tag} HTTP/1.1', f'Host: {player.netloc}', 'Upgrade: websocket', 'Connection: Upgrade',
             f'Sec-WebSocket-Key: {key}', 'Sec-WebSocket-Version: 13', 'Sec-WebSocket-Protocol: fteqw',
             f'Origin: {player.origin}', f'Cookie: {player.cookie}']
    s = socket.create_connection((player.host, player.port), timeout=15)
    s.sendall(('\r\n'.join(lines) + '\r\n\r\n').encode())
    head = b''
    while b'\r\n\r\n' not in head and len(head) < 8192:
        chunk = s.recv(1)
        if not chunk:
            break
        head += chunk
    status = int(head.split(b' ', 2)[1]) if head else 0
    if status != 101:
        s.close()
        return status, None
    return status, s


def closed_within(s, seconds):
    """Seconds until the server closes the connection, or None."""
    start = time.monotonic()
    s.settimeout(1)
    while time.monotonic() - start < seconds:
        try:
            if not s.recv(65536):
                return round(time.monotonic() - start, 1)
        except socket.timeout:
            continue
        except OSError:
            return round(time.monotonic() - start, 1)
    return None


def wait_state(owner, want, seconds=120):
    deadline = time.monotonic() + seconds
    while True:
        status, _, body = owner.get('/api/status')
        state = json.loads(body) if status == 200 else {}
        if state.get('state') == want or time.monotonic() > deadline:
            return state
        time.sleep(2)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--owner-connect', default='127.0.0.1:8081')
    ap.add_argument('--owner-origin', required=True, help='a configured owner origin (NZP_OWNER_ORIGIN)')
    ap.add_argument('--player-connect', default='127.0.0.1:8080')
    ap.add_argument('--player-origin', required=True, help='a configured player origin (NZP_PUBLIC_ORIGIN)')
    ap.add_argument('--owner-password-file', type=Path, required=True)
    ap.add_argument('--manifest', type=Path, required=True, help='the image manifest (/opt/nzp/manifest.json)')
    ap.add_argument('--map', help='switch to this map (the choice persists)')
    ap.add_argument('--rotate', action='store_true', help='rotate the player password (signs every player out)')
    ap.add_argument('--output', type=Path, default=Path('verification/out/owner.json'))
    args = ap.parse_args()
    release = json.loads(args.manifest.read_text())['release_id']
    owner = Client(args.owner_connect, args.owner_origin, 'nzp_admin_session')
    player = Client(args.player_connect, args.player_origin, 'nzp_player_session')
    results = []

    def record(check, **detail):
        results.append({'check': check, **detail})
        print('ok', check, json.dumps(detail) if detail else '')

    # --- signed out ---
    status, headers, _ = owner.get('/', accept='text/html')
    assert status == 303 and headers.get('location') == '/login', (status, headers.get('location'))
    record('panel redirects to /login', status=status)
    for path in ('/api/status', '/api/logs', '/admin.js', '/maps/ndu.png'):
        status, headers, body = owner.get(path)
        assert status == 401 and b'<html' not in body.lower(), (path, status)
        record('signed-out GET denied', path=path, status=status)
    for path in ('/api/start', '/api/stop', '/api/restart', '/api/map', '/api/max-players', '/api/password/reveal', '/api/password/rotate'):
        status, _, _ = owner.form(path, {})
        assert status == 401, (path, status)
        record('signed-out POST denied', path=path, status=status)
    status, _, _ = owner.get('/admin.css')
    assert status == 200, status
    record('sign-in stylesheet is public', status=status)

    # --- sign-in ---
    status, _, cookies, body = owner.request('/login')
    owner.take(cookies)
    token = csrf_from(body)
    status, _, _ = owner.form('/login', {'csrf_token': token, 'password': 'definitely-not-it'})
    assert status == 401, status
    record('wrong owner password rejected', status=status)
    status, _, _ = owner.form('/login', {'password': 'x'})
    assert status == 403, status
    record('sign-in without CSRF rejected', status=status)
    password = args.owner_password_file.read_text().strip()
    status, _, cookies, _ = owner.request('/login', 'POST', {'Content-Type': FORM, 'Origin': owner.origin},
                                          urllib.parse.urlencode({'csrf_token': token, 'password': password}))
    del password
    raw = owner.take(cookies)
    assert status == 303 and raw and owner.cookie, status
    cookie_flags(raw, owner.origin)
    record('owner signed in; cookie HttpOnly SameSite=Strict host-only'
           + (' Secure' if owner.origin.startswith('https://') else ' (plain HTTP: no Secure)'), status=status)
    status, _, body = owner.get('/', accept='text/html')
    assert status == 200 and b'csrf_token' in body, status
    token = csrf_from(body)
    record('dashboard served', status=status)

    # --- port separation ---
    status, *_ = player.request('/api/status', headers={'Cookie': owner.cookie}, cookie=False)
    assert status == 401, status
    record('owner cookie opens nothing on the player port', status=status)
    status, *_ = player.request('/login')
    assert status == 404, status
    record('owner sign-in is not served on the player port', status=status)

    # --- request guards ---
    status, _, _ = owner.get('/api/restart')
    assert status == 405, status
    record('GET cannot act', status=status)
    status, _, _ = owner.form('/api/stop', {'csrf_token': token}, origin=None)
    assert status == 403, status
    record('POST without Origin rejected', status=status)
    status, _, _ = owner.form('/api/stop', {'csrf_token': token}, origin=args.player_origin)
    assert status == 403, status
    record('POST from the player origin rejected', status=status)
    status, _, _ = owner.form('/api/stop', {'csrf_token': 'bad'}, accept='application/json')
    assert status == 403, status
    record('bad CSRF rejected', status=status)
    status, _, _ = owner.form('/api/daemon-reload', {'csrf_token': token}, accept='application/json')
    assert status == 404, status
    record('unlisted action not found', status=status)

    # --- game controls ---
    status, _, body = owner.form('/api/stop', {'csrf_token': token}, accept='application/json')
    assert status == 202, (status, body)
    state = wait_state(owner, 'stopped', 30)
    assert state.get('state') == 'stopped', state
    record('stop', status=status, state=state['state'])
    began = time.monotonic()
    status, _, body = owner.form('/api/start', {'csrf_token': token}, accept='application/json')
    assert status == 202, (status, body)
    state = wait_state(owner, 'ready')
    assert state.get('state') == 'ready', state
    record('start reaches ready', status=status, seconds=round(time.monotonic() - began, 1), map=state.get('map'))
    original_map = state.get('map')
    status, _, body = owner.form('/api/start', {'csrf_token': token}, accept='application/json')
    assert status == 202, (status, body)
    record('start while running is accepted and harmless', status=status)
    status, _, body = owner.form('/api/restart', {'csrf_token': token}, accept='application/json')
    assert status == 202, (status, body)
    state = wait_state(owner, 'ready')
    assert state.get('state') == 'ready', state
    record('restart reaches ready', status=status)
    status, headers, body = owner.form('/api/stop', {'csrf_token': token})
    assert status == 303 and headers.get('location') == '/', (status, headers.get('location'))
    record('form stop redirects to the dashboard', status=status)
    status, _, body = owner.form('/api/start', {'csrf_token': token}, accept='application/json')
    assert status == 202 and wait_state(owner, 'ready').get('state') == 'ready', (status, body)
    status, _, body = owner.get('/api/logs')
    logs = json.loads(body).get('logs', '')
    assert status == 200 and logs and len(logs.encode()) <= 32 * 1024, (status, len(logs))
    record('bounded logs', status=status, bytes=len(logs.encode()))

    # --- player limit toggle ---
    status, _, _ = owner.get('/api/max-players')
    assert status == 405, status
    status, _, _ = owner.form('/api/max-players', {'csrf_token': token, 'limit': '4'}, origin=None)
    assert status == 403, status
    status, _, _ = owner.form('/api/max-players', {'csrf_token': 'bad', 'limit': '4'}, accept='application/json')
    assert status == 403, status
    status, _, _ = owner.form('/api/max-players', {'csrf_token': token, 'limit': '9'}, accept='application/json')
    assert status == 400, status
    record('player limit guards reject GET, bad Origin/CSRF and invalid values')
    status, _, body = owner.get('/api/status')
    before_limit = json.loads(body)
    orig_saved = before_limit.get('saved_player_limit', 8)
    other_limit = 4 if orig_saved == 8 else 8
    status, _, body = owner.form('/api/max-players', {'csrf_token': token, 'limit': str(other_limit)}, accept='application/json')
    toggled = json.loads(body) if status == 200 else {}
    assert status == 200 and toggled.get('ok') is True and toggled.get('saved_limit') == other_limit, (status, body)
    # Toggling while running must not restart the server.
    status, _, body = owner.get('/api/status')
    after_toggle = json.loads(body)
    assert after_toggle.get('state') == 'ready' and after_toggle.get('saved_player_limit') == other_limit, after_toggle
    record('player limit toggle saves without restarting running game',
           saved=other_limit, running=after_toggle.get('max_players'), next_match=after_toggle.get('next_max_players'),
           pending=after_toggle.get('max_players_pending'))
    status, _, body = owner.form('/api/max-players', {'csrf_token': token, 'limit': str(orig_saved)}, accept='application/json')
    restored = json.loads(body) if status == 200 else {}
    assert status == 200 and restored.get('ok') is True and restored.get('saved_limit') == orig_saved and not restored.get('pending'), (status, body)
    record('player limit reversed cleanly with zero restarts', saved=orig_saved)

    # --- map ---
    if args.map:
        status, _, body = owner.form('/api/map', {'csrf_token': token, 'map': '../../etc/passwd'})
        assert status == 400, status
        record('unknown map refused', status=status)
        status, _, body = owner.form('/api/map', {'csrf_token': token, 'map': args.map})
        assert status == 200 and b'Switch' in body, (status, re.findall(rb'class="notice[^"]*">([^<]*)', body))
        state = wait_state(owner, 'ready')
        assert state.get('state') == 'ready' and state.get('map') == args.map, state
        record('map switched and the game restarted on it', status=status, map=state['map'])
        if original_map and original_map != args.map:
            # Put the owner's choice back: later checks (browser s2) depend on the map.
            status, _, body = owner.form('/api/map', {'csrf_token': token, 'map': original_map})
            state = wait_state(owner, 'ready')
            assert status == 200 and state.get('map') == original_map, (status, state)
            record('previous map restored', status=status, map=state['map'])

    # --- password reveal ---
    status, _, body = owner.form('/api/password/reveal', {'csrf_token': token}, accept='application/json')
    first = json.loads(body).get('password', '')
    assert status == 200 and len(first) >= 8, status
    record('player password available to the owner (not recorded)', status=status)
    status, _, body = owner.get('/', accept='text/html')
    assert first.encode() not in body, 'the dashboard must not embed the password'
    record('dashboard does not embed the player password')

    # --- rotation ---
    if args.rotate:
        status, headers = player_sign_in(player, first)
        assert status == 303, status
        status, _, _ = player.get('/api/status')
        assert status == 200, status
        status, ws = open_socket(player, release)
        assert status == 101 and ws, status
        record('player signed in with an open game WebSocket', status=status)
        began = time.monotonic()
        status, _, body = owner.form('/api/password/rotate', {'csrf_token': token, 'confirm': 'yes'})
        assert status == 200 and b'Every player has been signed out' in body, status
        record('rotate', status=status, seconds=round(time.monotonic() - began, 1))
        closed = closed_within(ws, 30)
        ws.close()
        assert closed is not None, 'the game WebSocket stayed open'
        record('open game WebSocket closed by rotation', seconds_after_reply=closed)
        status, _, _ = player.get('/api/status')
        assert status == 401, status
        record('old player session signed out', status=status)
        stale = Client(args.player_connect, args.player_origin, 'nzp_player_session')
        status, _ = player_sign_in(stale, first)
        assert status == 401, status
        record('old player password refused', status=status)
        status, _, body = owner.form('/api/password/reveal', {'csrf_token': token}, accept='application/json')
        second = json.loads(body).get('password', '')
        assert status == 200 and second and second != first
        fresh = Client(args.player_connect, args.player_origin, 'nzp_player_session')
        status, _ = player_sign_in(fresh, second)
        assert status == 303, status
        record('new player password works', status=status)
        state = wait_state(owner, 'ready')
        assert state.get('state') == 'ready', state
        record('game ready again after rotation')
        del second
    del first

    # --- sign-out ---
    status, _, _ = owner.form('/logout', {'csrf_token': 'bad'})
    assert status == 403, status
    status, headers, _ = owner.form('/logout', {'csrf_token': token})
    assert status == 303 and headers.get('location') == '/login', (status, headers.get('location'))
    status, _, _ = owner.get('/api/status')
    assert status == 401, status
    record('sign-out ends the owner session', status=status)

    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps({'owner': args.owner_connect, 'player': args.player_connect, 'release': release,
                                       'checks': results, 'passed': True}, indent=2) + '\n')
    print(f'Owner checks passed: {len(results)}')


if __name__ == '__main__':
    main()
