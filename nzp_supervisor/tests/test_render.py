"""The Nginx gateway and the game server config are rendered from options."""
from __future__ import annotations

import re
import unittest

from nzp_supervisor.config import load_config
from nzp_supervisor.render import render_ftesrv_cfg, render_nginx


def blocks(conf: str) -> dict[str, str]:
    """Each server block's text, keyed by its listen port."""
    out = {}
    for match in re.finditer(r"\n    server \{(.*?)\n    \}", conf, re.S):
        port = re.search(r"listen (\d+)", match.group(1)).group(1)
        out[port] = match.group(1)
    return out


class NginxTests(unittest.TestCase):
    def render(self, **env):
        return render_nginx(load_config(env), release_root="/opt/nzp/releases", launcher_root="/opt/nzp/app/launcher",
                            release_id="webgl-abc.qc-def.r1")

    def test_both_ports_answer_the_favicon_with_the_games_icon_without_a_session(self):
        # Browsers ask for /favicon.ico on every page, the sign-in pages included.
        for port, block in blocks(self.render()).items():
            favicon = re.search(r"location = /favicon\.ico \{(.*?)\}", block, re.S)
            self.assertIsNotNone(favicon, port)
            self.assertIn("alias /opt/nzp/releases/webgl-abc.qc-def.r1/client/nzportable.ico;", favicon.group(1))
            self.assertNotIn("auth_request", favicon.group(1))
            self.assertNotIn("proxy_pass", favicon.group(1))

    def test_mime_types_come_from_the_distribution_without_duplicates(self):
        conf = self.render()
        self.assertIn("include /etc/nginx/mime.types;", conf)
        self.assertNotIn("types {", conf)  # Debian already maps wasm; a second entry makes Nginx warn

    def test_two_listeners_on_the_configured_ports_all_interfaces(self):
        conf = self.render(NZP_PLAYER_PORT="9080", NZP_OWNER_PORT="9081")
        self.assertEqual(sorted(blocks(conf)), ["9080", "9081"])
        self.assertNotIn("27500;", re.sub(r"server 127\.0\.0\.1:27500;", "", conf))  # the game is only an upstream

    def test_socket_origin_check_lists_exactly_the_configured_player_origins(self):
        conf = self.render(NZP_PUBLIC_ORIGIN="https://nzp.example.com,http://192.168.1.20:8080")
        origin_map = re.search(r"map \$http_origin \$nzp_player_origin_ok \{(.*?)\}", conf, re.S).group(1)
        self.assertIn('default 0;', origin_map)
        self.assertIn('"https://nzp.example.com" 1;', origin_map)
        self.assertIn('"http://192.168.1.20:8080" 1;', origin_map)
        player = blocks(conf)["8080"]
        socket = re.search(r"location = /socket \{(.*?)\n        \}", player, re.S).group(1)
        self.assertIn("auth_request /_socket_check;", socket)
        self.assertIn("if ($nzp_player_origin_ok = 0) { return 403; }", socket)
        self.assertIn("proxy_pass http://nzp_game/socket;", socket)
        self.assertIn("tcp_nodelay on;", socket)
        self.assertIn("proxy_buffering off;", socket)
        self.assertIn('proxy_set_header Cookie "";', socket)
        self.assertIn('proxy_set_header Authorization "";', socket)

    def test_each_port_forwards_only_its_own_session_cookie(self):
        # Browsers share cookies across ports of one host, so each block must
        # pass its app only that app's cookie.
        conf = self.render()
        player, owner = blocks(conf)["8080"], blocks(conf)["8081"]
        self.assertIn("$nzp_player_cookie", player)
        self.assertNotIn("$nzp_owner_cookie", player)
        self.assertNotIn("$http_cookie", player)
        self.assertIn("$nzp_owner_cookie", owner)
        self.assertNotIn("$nzp_player_cookie", owner)
        self.assertNotIn("$http_cookie", owner)
        self.assertEqual(player.count("proxy_pass http://nzp_admin"), 0)
        self.assertEqual(owner.count("proxy_pass http://nzp_auth"), 0)
        self.assertEqual(owner.count("proxy_pass http://nzp_game"), 0)

    def test_client_ip_comes_from_the_peer_unless_proxies_are_trusted(self):
        conf = self.render()
        self.assertNotIn("set_real_ip_from", conf)
        self.assertNotIn("real_ip_header", conf)
        conf = self.render(NZP_TRUSTED_PROXIES="172.16.0.0/12 10.1.2.3")
        self.assertIn("set_real_ip_from 172.16.0.0/12;", conf)
        self.assertIn("set_real_ip_from 10.1.2.3/32;", conf)
        self.assertIn("real_ip_header X-Forwarded-For;", conf)
        self.assertIn("real_ip_recursive on;", conf)

    def test_sign_in_routes_are_rate_limited_on_both_ports(self):
        conf = self.render()
        player, owner = blocks(conf)["8080"], blocks(conf)["8081"]
        self.assertRegex(player, r"location = /auth/login \{[^}]*limit_req zone=nzp_login")
        self.assertRegex(owner, r"location = /login \{[^}]*limit_req zone=nzp_owner_login")

    def test_health_endpoints_reach_each_ports_app_but_never_the_game(self):
        conf = blocks(self.render())
        player = re.search(r"location = /healthz \{([^}]*)\}", conf["8080"]).group(1)
        owner = re.search(r"location = /healthz \{([^}]*)\}", conf["8081"]).group(1)
        # Through the same Unix sockets as real requests, so a socket Nginx cannot open shows as unhealthy.
        self.assertIn("proxy_pass http://nzp_auth/auth/healthz;", player)
        self.assertIn("proxy_pass http://nzp_admin/healthz;", owner)
        for block in (player, owner):
            self.assertIn("access_log off;", block)
            self.assertIn('proxy_set_header Cookie "";', block)
            self.assertNotIn("nzp_game", block)

    def test_launcher_and_release_files_require_a_session(self):
        player = blocks(self.render())["8080"]
        for location in ("location = / ", "location = /nzp/ ", "location = /launcher/home.css", "location = /launcher/home.js",
                         "location = /launcher/launcher.js", "location = /launcher/dispatch-yard.png", "location ~ \"^/releases/"):
            start = player.index(" {", player.index(location))   # the block's brace, not a regex's {m,n}
            self.assertIn("auth_request /_auth_check;", player[start:player.index("}", start)])
        self.assertIn("/opt/nzp/releases/$1/client/$2", player)
        self.assertTrue(player.rstrip().endswith("location / { return 404; }"))

    def test_root_is_the_game_picker_and_the_launcher_lives_under_nzp(self):
        player = blocks(self.render())["8080"]
        picker = re.search(r"location = / \{([^}]*)\}", player).group(1)
        launcher = re.search(r"location = /nzp/ \{([^}]*)\}", player).group(1)
        self.assertIn("try_files /home.html =404;", picker)
        self.assertIn("try_files /index.html =404;", launcher)
        for block in (picker, launcher):   # a signed-out visitor goes to sign-in, not to a JSON 401
            self.assertIn("error_page 401 = @nzp_login;", block)
        self.assertRegex(player, r"location = /nzp \{ return 303 /nzp/; \}")
        # The engine's address and the APIs do not move with the launcher.
        self.assertIn("location = /socket {", player)
        self.assertNotIn("/nzp/socket", player)

    def route(self, prefix):
        """The regex of the player block's location that starts with prefix (nginx PCRE, read by re)."""
        player = blocks(self.render())["8080"]
        found = re.search(r'location ~ "?(\^' + re.escape(prefix) + r'[^" ]*)"? \{', player)
        self.assertIsNotNone(found, prefix)
        return re.compile(found.group(1).replace("{{", "{").replace("}}", "}"))

    def test_release_route_serves_the_client_files_and_community_map_pk3s_only(self):
        route = self.route("/releases/")
        rid = "webgl-abc-fte-1234567-maps-0123abcd.qc-def.r1"
        for path in ("ftewebgl.js", "ftewebgl.wasm", "default.fmf", "nzp/game.pk3", "nzp/progs.pk3", "nzportable.ico",
                     "client.json", "nzp/map-town.pk3", "nzp/map-tr2_manor.pk3", "nzp/map-nzp_kinodertoten.pk3"):
            match = route.fullmatch(f"/releases/{rid}/{path}")
            self.assertIsNotNone(match, path)
            self.assertEqual(match.group(2), path)
        for path in ("manifest.json", "nzp/qwprogs.dat", "nzp/map-.pk3", "nzp/map-Town.pk3", "nzp/map-../x.pk3",
                     "nzp/map-a/b.pk3", "nzp/other.pk3", "../release.json", "nzp/map-" + "a" * 33 + ".pk3"):
            self.assertIsNone(route.fullmatch(f"/releases/{rid}/{path}"), path)

    def test_lobby_map_pictures_take_mixed_case_map_names(self):
        route = self.route("/api/lobby/map/")
        for name in ("ndu", "TR2_Manor", "tink_HarvestFestival"):
            self.assertIsNotNone(route.fullmatch(f"/api/lobby/map/{name}.png"), name)
        for name in ("../x", "a b", "a" * 33):
            self.assertIsNone(route.fullmatch(f"/api/lobby/map/{name}.png"), name)

    def test_owner_block_has_no_game_or_release_routes(self):
        owner = blocks(self.render())["8081"]
        self.assertNotIn("/socket", owner)
        self.assertNotRegex(owner, r"location [^{]*/releases/")  # the favicon's file path is not a route
        self.assertIn("proxy_pass http://nzp_admin", owner)

    def test_sendfile_chunking_gzip_and_map_thumbnail_buffers(self):
        conf = self.render()
        self.assertIn("sendfile_max_chunk 512k;", conf)
        self.assertIn("gzip off;", conf)
        self.assertIn("gzip_vary on;", conf)
        for mime in ("application/wasm", "application/javascript", "text/css", "application/json"):
            self.assertIn(mime, conf)
        player = blocks(conf)["8080"]
        owner = blocks(conf)["8081"]
        # Release route serves pre-compressed .gz sidecars and dynamic gzip, without compressing login or owner port.
        rel_start = player.index('location ~ "^/releases/')
        rel_block = player[player.index(" {", rel_start):player.index("}", player.index(" {", rel_start))]
        self.assertIn("gzip on;", rel_block)
        self.assertIn("gzip_static on;", rel_block)
        for loc in ("location = /launcher/launcher.js", "location = /launcher/style.css", "location = /api/lobby"):
            start = player.index(" {", player.index(loc))
            self.assertIn("gzip on;", player[start:player.index("}", start)], loc)
        login_start = player.index(" {", player.index("location = /auth/login"))
        self.assertNotIn("gzip on;", player[login_start:player.index("}", login_start)])
        self.assertNotIn("gzip on;", owner)
        # Map thumbnail proxy buffers fit the largest community map PNG (~610 KiB) in memory.
        map_start = player.index('location ~ "^/api/lobby/map/')
        map_block = player[player.index(" {", map_start):player.index("}", player.index(" {", map_start))]
        self.assertIn("proxy_buffers 16 64k;", map_block)


class FteConfigTests(unittest.TestCase):
    def test_websocket_only_loopback_listener_and_options(self):
        cfg = render_ftesrv_cfg(load_config({"NZP_SERVER_NAME": "Friday Zombies", "NZP_MAX_PLAYERS": "3"}))
        self.assertIn('sv_port ""', cfg)
        self.assertIn('sv_port_ipv6 ""', cfg)
        self.assertIn('sv_port_tcp "tcp://127.0.0.1:27500"', cfg)
        self.assertIn('sv_port_tcp6 ""', cfg)
        self.assertIn('net_enable_tls "0"', cfg)
        self.assertIn('net_enable_dtls "0"', cfg)
        self.assertIn('sv_public "0"', cfg)
        self.assertIn('hostname "Friday Zombies"', cfg)
        self.assertIn('sv_playerslots "3"', cfg)
        self.assertIn('maxclients "3"', cfg)
        self.assertNotIn("0.0.0.0", cfg)

    def test_eight_player_default_and_override_set_both_playerslots_and_maxclients(self):
        default_cfg = render_ftesrv_cfg(load_config({}))
        self.assertIn('sv_playerslots "8"', default_cfg)
        self.assertIn('maxclients "8"', default_cfg)
        classic_cfg = render_ftesrv_cfg(load_config({}), max_players=4)
        self.assertIn('sv_playerslots "4"', classic_cfg)
        self.assertIn('maxclients "4"', classic_cfg)
        capped_cfg = render_ftesrv_cfg(load_config({"NZP_MAX_PLAYERS": "6"}))
        self.assertIn('sv_playerslots "6"', capped_cfg)
        self.assertIn('maxclients "6"', capped_cfg)

    def test_disables_ws_downloads_and_tunes_network_cvars(self):
        cfg = render_ftesrv_cfg(load_config({}))
        self.assertIn('allow_download "0"', cfg)
        self.assertIn('sv_maxrate "100000"', cfg)
        self.assertIn('sv_mintic "0.015"', cfg)
        self.assertIn('sv_antilag "1"', cfg)


if __name__ == "__main__":
    unittest.main()
