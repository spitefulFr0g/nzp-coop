"""Render the Nginx gateway and the game server config from validated options."""
from __future__ import annotations

from .config import GAME_PORT, Config

RUN = "/run/nzp"
AUTH_SOCKET = f"{RUN}/auth/http.sock"
ADMIN_SOCKET = f"{RUN}/admin/http.sock"

# Values reaching these templates were validated by config.load_config, so
# they contain no quotes, spaces, semicolons or braces.

_NGINX = """# Rendered at container start by nzp-supervisor from the NZP_* options. Do not edit.
worker_processes 1;
pid {run}/nginx/nginx.pid;
error_log stderr warn;
events {{ worker_connections 1024; }}

http {{
    include /etc/nginx/mime.types;
    default_type application/octet-stream;
    sendfile on;
    sendfile_max_chunk 512k;
    # Compression is enabled per safe player location (never on sign-in pages
    # or the owner port). Pre-compressed .gz sidecars serve ftewebgl.wasm/.js.
    gzip off;
    gzip_vary on;
    gzip_proxied any;
    gzip_min_length 1024;
    gzip_types application/wasm application/javascript text/css application/json;
    server_tokens off;
    absolute_redirect off;
    client_max_body_size 16k;
    client_body_temp_path {run}/nginx/body;
    proxy_temp_path {run}/nginx/proxy;
    fastcgi_temp_path {run}/nginx/fastcgi;
    uwsgi_temp_path {run}/nginx/uwsgi;
    scgi_temp_path {run}/nginx/scgi;

    # Only refused or failed requests are logged; the launcher checks in every
    # second or two per open browser.
    map $status $nzp_loggable {{ ~^[23] 0; default 1; }}
    log_format nzp '$remote_addr [$time_local] "$request" $status $body_bytes_sent peer=$realip_remote_addr port=$server_port';
    access_log /dev/stdout nzp if=$nzp_loggable;

    map $http_upgrade $nzp_connection_upgrade {{ default upgrade; '' close; }}
    # Each app sees only its own cookie: browsers share cookies across the
    # ports of one host, so the player app must never receive the owner's.
    map $cookie_nzp_player_session $nzp_player_cookie {{ default "nzp_player_session=$cookie_nzp_player_session"; "" ""; }}
    map $cookie_nzp_admin_session $nzp_owner_cookie {{ default "nzp_admin_session=$cookie_nzp_admin_session"; "" ""; }}
    # The game WebSocket is accepted only from the configured player origins.
    map $http_origin $nzp_player_origin_ok {{
        default 0;
{origin_map}
    }}
    limit_req_zone $binary_remote_addr zone=nzp_login:1m rate=2r/s;
    limit_req_zone $binary_remote_addr zone=nzp_owner_login:1m rate=1r/s;
    limit_req_status 429;
    upstream nzp_auth {{ server unix:{auth_socket}; }}
    upstream nzp_admin {{ server unix:{admin_socket}; }}
    upstream nzp_game {{ server 127.0.0.1:{game_port}; }}

    server {{
        listen {player_port} default_server;
        listen [::]:{player_port} default_server;
        server_name _;
{real_ip}
        error_page 401 = @nzp_unauthorized;
        location @nzp_unauthorized {{ default_type application/json; return 401 '{{"error":"login_required"}}\\n'; }}
        location @nzp_login {{ return 303 /auth/login; }}
        # Container health: Nginx plus the login app over its socket; never the game.
        location = /healthz {{ access_log off; proxy_pass http://nzp_auth/auth/healthz; proxy_set_header Cookie ""; proxy_read_timeout 5s; }}
{favicon}

        location = /auth/login {{ limit_req zone=nzp_login burst=10 nodelay; proxy_pass http://nzp_auth/auth/login; proxy_set_header Cookie $nzp_player_cookie; proxy_set_header Host $host; proxy_set_header X-Real-IP $remote_addr; }}
        location = /auth/logout {{ auth_request /_auth_check; proxy_pass http://nzp_auth/auth/logout; proxy_set_header Cookie $nzp_player_cookie; proxy_set_header Host $host; }}
        location = /_auth_check {{ internal; proxy_pass http://nzp_auth/auth/check; proxy_pass_request_body off; proxy_set_header Content-Length ""; proxy_set_header Cookie $nzp_player_cookie; }}
        # WebSocket check: a session plus the release the client loaded (?r=<tag>).
        location = /_socket_check {{ internal; proxy_pass http://nzp_auth/auth/socket-check; proxy_pass_request_body off; proxy_set_header Content-Length ""; proxy_set_header Cookie $nzp_player_cookie; proxy_set_header X-Original-URI $request_uri; }}
        location = /api/status {{ auth_request /_auth_check; gzip on; proxy_pass http://nzp_auth/api/status; proxy_set_header Cookie $nzp_player_cookie; }}
        location = /api/lobby {{ auth_request /_auth_check; gzip on; proxy_pass http://nzp_auth/api/lobby; proxy_set_header Cookie $nzp_player_cookie; proxy_set_header Host $host; }}
        location ~ "^/api/lobby/map/[A-Za-z0-9_-]{{1,32}}\\.png$" {{ auth_request /_auth_check; proxy_pass http://nzp_auth; proxy_set_header Cookie $nzp_player_cookie; proxy_set_header Host $host; proxy_buffers 16 64k; proxy_busy_buffers_size 128k; }}

        # Every launcher and client file and the WebSocket need a session. A
        # failed check answers 401 (JSON) or redirects to sign-in, never HTML.
        # The game picker, then each game's own page.
        location = / {{ auth_request /_auth_check; error_page 401 = @nzp_login; gzip on; root {launcher_root}; try_files /home.html =404; }}
        location = /nzp {{ return 303 /nzp/; }}
        location = /nzp/ {{ auth_request /_auth_check; error_page 401 = @nzp_login; gzip on; root {launcher_root}; try_files /index.html =404; }}
        location = /launcher/home.css {{ auth_request /_auth_check; gzip on; alias {launcher_root}/home.css; }}
        location = /launcher/home.js {{ auth_request /_auth_check; gzip on; alias {launcher_root}/home.js; }}
        location = /launcher/style.css {{ auth_request /_auth_check; gzip on; alias {launcher_root}/style.css; }}
        location = /launcher/dispatch-yard.png {{ auth_request /_auth_check; alias {launcher_root}/dispatch-yard.png; }}
        location = /launcher/launcher.js {{ auth_request /_auth_check; gzip on; alias {launcher_root}/launcher.js; }}
        # client.json lists the files the launcher loads; nzp/map-<name>.pk3 are the community maps.
        location ~ "^/releases/([A-Za-z0-9][A-Za-z0-9._-]*)/(ftewebgl\\.js|ftewebgl\\.wasm|default\\.fmf|nzp/game\\.pk3|nzp/progs\\.pk3|nzportable\\.ico|client\\.json|nzp/map-[a-z0-9_-]{{1,32}}\\.pk3)$" {{
            auth_request /_auth_check;
            alias {release_root}/$1/client/$2;
            gzip on;
            gzip_static on;
            add_header Cache-Control "private, max-age=86400";
        }}

        location = /socket {{
            # The auth subrequest sees the original URI (with ?r=); the engine
            # upstream gets a bare /socket.
            auth_request /_socket_check;
            set $args "";
            if ($nzp_player_origin_ok = 0) {{ return 403; }}
            if ($http_upgrade !~* "^websocket$") {{ return 400; }}
            proxy_pass http://nzp_game/socket;
            proxy_http_version 1.1;
            tcp_nodelay on;
            proxy_buffering off;
            proxy_set_header Upgrade $http_upgrade;
            proxy_set_header Connection $nzp_connection_upgrade;
            proxy_set_header Sec-WebSocket-Protocol $http_sec_websocket_protocol;
            proxy_set_header Origin $http_origin;
            proxy_set_header Host $host;
            proxy_set_header Cookie "";
            proxy_set_header Authorization "";
            proxy_set_header X-Forwarded-User "";
            proxy_set_header Tailscale-User-Login "";
            proxy_set_header Tailscale-User-Name "";
            proxy_set_header Tailscale-User-Profile-Pic "";
            proxy_read_timeout 1h;
            proxy_send_timeout 1h;
        }}
        location / {{ return 404; }}
    }}

    server {{
        listen {owner_port};
        listen [::]:{owner_port};
        server_name _;
{real_ip}
        # Container health: Nginx plus the owner app over its socket; never the game.
        location = /healthz {{ access_log off; proxy_pass http://nzp_admin/healthz; proxy_set_header Cookie ""; proxy_read_timeout 5s; }}
{favicon}
        location = /login {{ limit_req zone=nzp_owner_login burst=5 nodelay; proxy_pass http://nzp_admin; proxy_set_header Cookie $nzp_owner_cookie; proxy_set_header Host $host; proxy_set_header X-Real-IP $remote_addr; proxy_set_header Authorization ""; proxy_set_header Tailscale-User-Login ""; }}
        location / {{ proxy_pass http://nzp_admin; proxy_set_header Cookie $nzp_owner_cookie; proxy_set_header Host $host; proxy_set_header X-Real-IP $remote_addr; proxy_set_header Authorization ""; proxy_set_header Tailscale-User-Login ""; proxy_read_timeout 120s; }}
    }}
}}
"""

_FTESRV = """// Rendered at container start by nzp-supervisor. Do not edit.
// The explicit tcp:// scheme is required: a bare IP is parsed as UDP. UDP is
// disabled with empty sv_port values here (not with +set arguments: FTE's
// command reconstruction loses empty quoted values).
sv_public "0"
sv_port ""
sv_port_ipv6 ""
sv_port_tcp "tcp://127.0.0.1:{game_port}"
sv_port_tcp6 ""
net_enable_websockets "1"
net_enable_http "0"
net_enable_tls "0"
net_enable_dtls "0"
net_enable_rtcbroker "0"
com_protocolname "NZP-REBOOT-WEB"
hostname "{server_name}"
sv_playerslots "{max_players}"
maxclients "{max_players}"
// Clients already load release-verified assets over HTTP (?r=<tag>); disable
// throttled WebSocket re-downloads and tune network pacing and lag compensation.
allow_download "0"
sv_maxrate "100000"
sv_mintic "0.015"
sv_antilag "1"
"""


def render_nginx(config: Config, release_root: str = "/opt/nzp/releases",
                 launcher_root: str = "/opt/nzp/app/launcher", *, release_id: str) -> str:
    origin_map = "\n".join(f'        "{origin}" 1;' for origin in config.public_origins)
    if config.trusted_proxies:
        lines = [f"        set_real_ip_from {network};" for network in config.trusted_proxies]
        lines += ["        real_ip_header X-Forwarded-For;", "        real_ip_recursive on;"]
        real_ip = "\n".join(lines)
    else:
        real_ip = "        # NZP_TRUSTED_PROXIES is empty: the client IP is the TCP peer."
    # The game's own icon, public: browsers ask for it on the sign-in pages too.
    favicon = (f"        location = /favicon.ico {{ alias {release_root}/{release_id}/client/nzportable.ico; "
               f'add_header Cache-Control "public, max-age=86400"; }}')
    return _NGINX.format(
        favicon=favicon, run=RUN, origin_map=origin_map, auth_socket=AUTH_SOCKET, admin_socket=ADMIN_SOCKET,
        game_port=GAME_PORT, player_port=config.player_port, owner_port=config.owner_port,
        real_ip=real_ip, launcher_root=launcher_root, release_root=release_root,
    )


def render_ftesrv_cfg(config: Config, max_players: int | None = None) -> str:
    effective = config.max_players if max_players is None else max(1, min(config.max_players, max_players))
    return _FTESRV.format(game_port=GAME_PORT, server_name=config.server_name, max_players=effective)
