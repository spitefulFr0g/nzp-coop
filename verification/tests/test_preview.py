"""Unit tests for verification/preview.py and compose.preview.yaml."""
from __future__ import annotations

import json
import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from verification import candidate, preview

ROOT = Path(__file__).resolve().parents[2]


class FakeDocker:
    """In-memory Docker engine fake for ownership-fencing, rollback, and lost-state tests."""

    def __init__(self) -> None:
        self.containers: dict[str, dict] = {}
        self.networks: dict[str, dict] = {}
        self.volumes: dict[str, dict] = {}
        self.actions: list[tuple[str, str]] = []
        self.fail_up = False
        self.partial_up = False
        self.fail_ready = False

    def compose_up(self, project: str, env_file: Path, *, labels: dict[str, str]) -> tuple[int, str]:
        self.actions.append(("compose_up", project))
        if self.partial_up:
            cid = f"cid-{project}"
            self.containers[cid] = {"id": cid, "name": f"{project}-nzp-1", "state": "created",
                                    "labels": {**labels, "com.docker.compose.project": project}}
            self.networks[f"nid-{project}"] = {"id": f"nid-{project}", "name": f"{project}_default",
                                               "labels": {**labels, "com.docker.compose.project": project}}
            self.volumes[f"{project}_nzp-data"] = {"name": f"{project}_nzp-data",
                                                   "labels": {**labels, "com.docker.compose.project": project}}
            return 1, "simulated partial compose up failure"
        if self.fail_up:
            return 1, "simulated compose up failure"
        cid = f"cid-{project}"
        self.containers[cid] = {"id": cid, "name": f"{project}-nzp-1", "state": "running",
                                "labels": {**labels, "com.docker.compose.project": project}}
        self.networks[f"nid-{project}"] = {"id": f"nid-{project}", "name": f"{project}_default",
                                           "labels": {**labels, "com.docker.compose.project": project}}
        self.volumes[f"{project}_nzp-data"] = {"name": f"{project}_nzp-data",
                                               "labels": {**labels, "com.docker.compose.project": project}}
        return 0, ""

    def list_containers(self) -> list[dict]:
        return list(self.containers.values())

    def list_networks(self) -> list[dict]:
        return list(self.networks.values())

    def list_volumes(self) -> list[dict]:
        return list(self.volumes.values())

    def container_logs(self, container_id: str) -> str:
        return f"logs for {container_id}\n"

    def stop_container(self, container_id: str, timeout: int = 30) -> int:
        self.actions.append(("stop_container", container_id))
        if container_id in self.containers:
            self.containers[container_id]["state"] = "exited"
        return 0

    def remove_container(self, container_id: str) -> int:
        self.actions.append(("remove_container", container_id))
        self.containers.pop(container_id, None)
        return 0

    def remove_network(self, network_id: str) -> int:
        self.actions.append(("remove_network", network_id))
        self.networks.pop(network_id, None)
        return 0

    def remove_volume(self, volume_name: str) -> int:
        self.actions.append(("remove_volume", volume_name))
        self.volumes.pop(volume_name, None)
        return 0

    def inspect_image_id(self, tag: str) -> str | None:
        return f"sha256:fake-{tag}"


class NamingAndValidationTests(unittest.TestCase):
    def test_sanitize_slug_and_unique_project_names(self):
        self.assertEqual(preview.sanitize_slug("sam/disposable-branch-previews"), "sam-disposable-branch-pr")
        self.assertEqual(preview.sanitize_slug("///..."), "branch")
        id1 = preview.new_preview_id("feat/demo", now="20261220033000", token="a1b2c3")
        id2 = preview.new_preview_id("feat/demo", now="20261220033000", token="d4e5f6")
        self.assertNotEqual(id1, id2)
        self.assertTrue(preview.project_name_for(id1).startswith("nzp-prev-"))
        self.assertEqual(preview.project_name_for(id1), f"nzp-prev-{id1}")

    def test_invalid_preview_ids_refused(self):
        for bad in ("", "../etc", "a/b", "UPPER", "has space", "-leading", "a" * 60):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    preview.project_name_for(bad)

    def test_port_and_capacity_validation(self):
        self.assertEqual(preview.validate_ports(19100, 19101), (19100, 19101))
        for bad_pair in ((80, 19101), (19100, 80), (19100, 19100), (70000, 19101)):
            with self.subTest(bad_pair=bad_pair):
                with self.assertRaises(ValueError):
                    preview.validate_ports(*bad_pair)
        for valid in (1, 2, 3, 4, 5, 6, 7, 8):
            self.assertEqual(preview.validate_max_players(valid), valid)
        for invalid in (0, -1, 9, 16, True):
            with self.subTest(invalid=invalid):
                with self.assertRaises(ValueError):
                    preview.validate_max_players(invalid)

    def test_origin_and_trusted_proxy_validation(self):
        self.assertEqual(
            preview.validate_origins("https://preview.example.com:8443", "public_origin"),
            "https://preview.example.com:8443",
        )
        with self.assertRaises(ValueError):
            preview.validate_origins("ftp://example.com", "public_origin")
        with self.assertRaises(ValueError):
            preview.validate_origins("http://example.com/path", "public_origin")
        self.assertEqual(preview.validate_trusted_proxies("127.0.0.1/32"), "127.0.0.1/32")
        with self.assertRaises(ValueError):
            preview.validate_trusted_proxies("not-an-ip")


class SecretAndBuildContextHygieneTests(unittest.TestCase):
    def test_secrets_are_fresh_0600_and_never_in_env_or_metadata(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            s1 = preview.write_preview_secrets(root / "p1" / "secrets")
            s2 = preview.write_preview_secrets(root / "p2" / "secrets")
            self.assertEqual(stat.S_IMODE((root / "p1" / "secrets").stat().st_mode), 0o700)
            owner1 = s1["owner"].read_text().strip()
            player1 = s1["player"].read_text().strip()
            owner2 = s2["owner"].read_text().strip()
            player2 = s2["player"].read_text().strip()
            self.assertEqual(stat.S_IMODE(s1["owner"].stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(s1["player"].stat().st_mode), 0o600)
            self.assertGreaterEqual(len(owner1), 12)
            self.assertGreaterEqual(len(player1), 8)
            self.assertNotEqual(owner1, owner2)
            self.assertNotEqual(player1, player2)
            self.assertNotEqual(owner1, player1)

            spec = preview.PreviewSpec(
                preview_id="demo-1",
                project="nzp-prev-demo-1",
                owner="local",
                git_branch="sam/demo",
                git_commit="0123456789abcdef0123456789abcdef01234567",
                git_dirty=False,
                image_tag="nzp-coop:candidate-0123456789ab",
                image_id="sha256:abc",
                image_how="reused",
                player_port=19100,
                owner_port=19101,
                public_origin="http://127.0.0.1:19100",
                owner_origin="http://127.0.0.1:19101",
                trusted_proxies="",
                max_players=4,
                default_map="ndu",
                autostart=False,
                server_name="NZP Preview",
                state_dir=root / "p1",
                secrets_dir=root / "p1" / "secrets",
            )
            env_text = preview.render_preview_env(spec)
            meta_text = json.dumps(preview.build_metadata(spec, status="running"))
            for secret in (owner1, player1):
                self.assertNotIn(secret, env_text)
                self.assertNotIn(secret, meta_text)
            self.assertIn("NZP_BIND_ADDRESS=127.0.0.1", env_text)
            self.assertIn("NZP_PREVIEW_COMMIT=0123456789abcdef0123456789abcdef01234567", env_text)

    def test_preview_secrets_and_evidence_excluded_from_docker_build_context(self):
        dockerignore = (ROOT / ".dockerignore").read_text()
        files = [
            "Dockerfile",
            "compose.preview.yaml",
            "verification/preview.py",
            "verification/out/previews/demo-1/secrets/owner",
            "verification/out/previews/demo-1/secrets/player",
            "verification/out/previews/demo-1/metadata.json",
            "verification/out/previews/demo-1/preview.env",
            "verification/out/previews/demo-1/screenshot.png",
            "web/auth.py",
        ]
        sent = candidate.build_context(dockerignore, files)
        self.assertIn("web/auth.py", sent)
        for excluded in (
            "compose.preview.yaml",
            "verification/preview.py",
            "verification/out/previews/demo-1/secrets/owner",
            "verification/out/previews/demo-1/secrets/player",
            "verification/out/previews/demo-1/metadata.json",
            "verification/out/previews/demo-1/preview.env",
            "verification/out/previews/demo-1/screenshot.png",
        ):
            self.assertNotIn(excluded, sent)


class OwnershipFencingAndRollbackTests(unittest.TestCase):
    def test_stop_refuses_unrelated_and_mismatched_label_resources(self):
        docker = FakeDocker()
        # Unrelated existing personal container and volume must never be touched
        docker.containers["cid-personal"] = {
            "id": "cid-personal", "name": "nzp-personal", "state": "exited", "labels": {},
        }
        docker.volumes["nzp-personal-data"] = {"name": "nzp-personal-data", "labels": {}}

        # A container in the preview project whose labels were mismatched/stripped
        docker.containers["cid-foreign"] = {
            "id": "cid-foreign", "name": "nzp-prev-demo-1-nzp-1", "state": "running",
            "labels": {"com.docker.compose.project": "nzp-prev-demo-1", "nzp.preview.managed": "false"},
        }
        # An owned volume in the same project
        owned_labels = {
            "nzp.preview.managed": "true",
            "nzp.preview.id": "demo-1",
            "nzp.preview.project": "nzp-prev-demo-1",
            "com.docker.compose.project": "nzp-prev-demo-1",
        }
        docker.volumes["nzp-prev-demo-1_nzp-data"] = {
            "name": "nzp-prev-demo-1_nzp-data", "labels": owned_labels,
        }

        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(preview.OwnershipError) as ctx:
                preview.fenced_cleanup("demo-1", state_root=Path(tmp), docker=docker)
            self.assertIn("cid-foreign", str(ctx.exception))
        # Foreign container and personal resources untouched; owned volume removed
        self.assertIn("cid-personal", docker.containers)
        self.assertIn("nzp-personal-data", docker.volumes)
        self.assertIn("cid-foreign", docker.containers)
        self.assertNotIn("nzp-prev-demo-1_nzp-data", docker.volumes)

    def test_stop_refuses_tampered_metadata(self):
        docker = FakeDocker()
        docker.containers["cid-personal"] = {
            "id": "cid-personal", "name": "nzp-personal", "state": "running", "labels": {},
        }
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "demo-1"
            state_dir.mkdir(parents=True)
            # Tampered metadata pointing to an unrelated project
            (state_dir / "metadata.json").write_text(json.dumps({
                "preview_id": "demo-1",
                "project": "nzp-personal",
                "bind_address": "0.0.0.0",
                "labels": {"nzp.preview.managed": "true", "nzp.preview.id": "demo-1", "nzp.preview.project": "nzp-personal"},
            }))
            with self.assertRaises(preview.OwnershipError):
                preview.fenced_cleanup("demo-1", state_root=Path(tmp), docker=docker)
        self.assertIn("cid-personal", docker.containers)

    def test_stop_succeeds_when_metadata_state_is_lost(self):
        docker = FakeDocker()
        labels = {
            "nzp.preview.managed": "true",
            "nzp.preview.id": "lost-1",
            "nzp.preview.project": "nzp-prev-lost-1",
            "com.docker.compose.project": "nzp-prev-lost-1",
        }
        docker.containers["cid-lost"] = {"id": "cid-lost", "name": "nzp-prev-lost-1-nzp-1", "state": "running", "labels": labels}
        docker.networks["nid-lost"] = {"id": "nid-lost", "name": "nzp-prev-lost-1_default", "labels": labels}
        docker.volumes["nzp-prev-lost-1_nzp-data"] = {"name": "nzp-prev-lost-1_nzp-data", "labels": labels}

        with tempfile.TemporaryDirectory() as tmp:
            result = preview.fenced_cleanup("lost-1", state_root=Path(tmp), docker=docker)
        self.assertTrue(result["ok"])
        self.assertEqual(result["removed"]["containers"], ["cid-lost"])
        self.assertEqual(result["removed"]["networks"], ["nid-lost"])
        self.assertEqual(result["removed"]["volumes"], ["nzp-prev-lost-1_nzp-data"])
        self.assertEqual(docker.containers, {})
        self.assertEqual(docker.networks, {})
        self.assertEqual(docker.volumes, {})

    def test_partial_startup_rolls_back_all_owned_resources_and_secrets(self):
        docker = FakeDocker()
        docker.partial_up = True
        with tempfile.TemporaryDirectory() as tmp:
            state_root = Path(tmp)
            with self.assertRaises(RuntimeError):
                preview.start_preview(
                    name="partial",
                    image="nzp-coop:test",
                    player_port=19200,
                    owner_port=19201,
                    state_root=state_root,
                    docker=docker,
                    wait_ready=lambda *a, **k: None,
                    git_info=("sam/test", "0123456789abcdef0123456789abcdef01234567", False),
                )
            self.assertEqual(docker.containers, {})
            self.assertEqual(docker.networks, {})
            self.assertEqual(docker.volumes, {})
            dirs = [p for p in state_root.iterdir() if p.is_dir()]
            self.assertEqual(len(dirs), 1)
            meta = json.loads((dirs[0] / "metadata.json").read_text())
            self.assertEqual(meta["status"], "rolled_back")
            self.assertFalse((dirs[0] / "secrets").exists())
            self.assertFalse((dirs[0] / "preview.env").exists())

    def test_readiness_failure_rolls_back_and_records_logs(self):
        docker = FakeDocker()
        with tempfile.TemporaryDirectory() as tmp:
            state_root = Path(tmp)
            with self.assertRaises(RuntimeError):
                preview.start_preview(
                    name="readyfail",
                    image="nzp-coop:test",
                    player_port=19210,
                    owner_port=19211,
                    state_root=state_root,
                    docker=docker,
                    wait_ready=mock.Mock(side_effect=RuntimeError("not ready")),
                    git_info=("sam/test", "0123456789abcdef0123456789abcdef01234567", False),
                )
            self.assertEqual(docker.containers, {})
            self.assertEqual(docker.networks, {})
            self.assertEqual(docker.volumes, {})
            dirs = [p for p in state_root.iterdir() if p.is_dir()]
            meta = json.loads((dirs[0] / "metadata.json").read_text())
            self.assertEqual(meta["status"], "rolled_back")
            self.assertTrue((dirs[0] / "startup-failure.log").exists())
            self.assertFalse((dirs[0] / "secrets").exists())

    def test_corrupt_metadata_is_refused(self):
        docker = FakeDocker()
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "corrupt-1"
            state_dir.mkdir(parents=True)
            (state_dir / "metadata.json").write_text("{not valid json")
            with self.assertRaises(preview.OwnershipError):
                preview.fenced_cleanup("corrupt-1", state_root=Path(tmp), docker=docker)

    def test_concurrent_duplicate_stop_commands_serialize_cleanly(self):
        import concurrent.futures

        docker = FakeDocker()
        labels = {
            "nzp.preview.managed": "true",
            "nzp.preview.id": "race-1",
            "nzp.preview.project": "nzp-prev-race-1",
            "com.docker.compose.project": "nzp-prev-race-1",
        }
        docker.containers["cid-race"] = {"id": "cid-race", "name": "nzp-prev-race-1-nzp-1", "state": "running", "labels": labels}
        docker.networks["nid-race"] = {"id": "nid-race", "name": "nzp-prev-race-1_default", "labels": labels}
        docker.volumes["nzp-prev-race-1_nzp-data"] = {"name": "nzp-prev-race-1_nzp-data", "labels": labels}

        with tempfile.TemporaryDirectory() as tmp:
            state_root = Path(tmp)
            with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
                futs = [pool.submit(preview.fenced_cleanup, "race-1", state_root=state_root, docker=docker) for _ in range(4)]
                results = [f.result() for f in futs]
            self.assertTrue(all(r["ok"] for r in results))
            total_removed_containers = sum(len(r["removed"]["containers"]) for r in results)
            self.assertEqual(total_removed_containers, 1)
            self.assertEqual(docker.containers, {})
            self.assertEqual(docker.networks, {})
            self.assertEqual(docker.volumes, {})

    def test_two_starts_produce_fresh_isolated_projects_and_credentials(self):
        docker = FakeDocker()
        with tempfile.TemporaryDirectory() as tmp:
            state_root = Path(tmp)
            m1 = preview.start_preview(
                name="iso", image="nzp-coop:test", state_root=state_root, docker=docker,
                wait_ready=lambda *a, **k: None,
                git_info=("sam/iso", "1111111111111111111111111111111111111111", False),
            )
            p1_owner = Path(m1["owner_password_file"]).read_text().strip()
            p1_player = Path(m1["player_password_file"]).read_text().strip()
            preview.fenced_cleanup(m1["preview_id"], state_root=state_root, docker=docker)
            self.assertFalse(Path(m1["owner_password_file"]).exists())

            m2 = preview.start_preview(
                name="iso", image="nzp-coop:test", state_root=state_root, docker=docker,
                wait_ready=lambda *a, **k: None,
                git_info=("sam/iso", "1111111111111111111111111111111111111111", False),
            )
            p2_owner = Path(m2["owner_password_file"]).read_text().strip()
            p2_player = Path(m2["player_password_file"]).read_text().strip()
            self.assertEqual(m1["max_players"], 8)
            self.assertEqual(m2["max_players"], 8)
            self.assertNotEqual(m1["preview_id"], m2["preview_id"])
            self.assertNotEqual(m1["project"], m2["project"])
            self.assertNotEqual(p1_owner, p2_owner)
            self.assertNotEqual(p1_player, p2_player)
            preview.fenced_cleanup(m2["preview_id"], state_root=state_root, docker=docker)

    def test_list_previews_surfaces_orphaned_live_resources(self):
        docker = FakeDocker()
        docker.containers["cid-orphan"] = {
            "id": "cid-orphan", "name": "nzp-prev-orphan-1-nzp-1", "state": "running",
            "labels": {
                "nzp.preview.managed": "true",
                "nzp.preview.id": "orphan-1",
                "nzp.preview.project": "nzp-prev-orphan-1",
                "nzp.preview.commit": "deadbeef",
            },
        }
        with tempfile.TemporaryDirectory() as tmp:
            rows = preview.list_previews(state_root=Path(tmp), docker=docker)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["preview_id"], "orphan-1")
        self.assertEqual(rows[0]["status"], "orphaned-no-metadata")
        self.assertEqual(len(rows[0]["live_containers"]), 1)


class ComposeConfigOverrideTests(unittest.TestCase):
    def test_compose_preview_forces_loopback_and_clears_plaintext_passwords(self):
        env = {
            **os.environ,
            "NZP_BIND_ADDRESS": "0.0.0.0",
            "NZP_OWNER_PASSWORD": "must-not-appear-in-config",
            "NZP_PLAYER_PASSWORD": "also-must-not-appear",
            "NZP_IMAGE": "nzp-coop:test-provenance",
            "NZP_PLAYER_HOST_PORT": "19300",
            "NZP_OWNER_HOST_PORT": "19301",
            "NZP_PREVIEW_SECRETS_DIR": "/tmp/nzp-preview-test-secrets",
            "NZP_PREVIEW_ID": "cfg-1",
            "NZP_PREVIEW_PROJECT": "nzp-prev-cfg-1",
            "NZP_PREVIEW_BRANCH": "sam/cfg",
            "NZP_PREVIEW_COMMIT": "abcdef0123456789",
            "NZP_PREVIEW_DIRTY": "true",
            "NZP_PREVIEW_IMAGE_ID": "sha256:deadbeef",
            "NZP_PREVIEW_IMAGE_HOW": "reused",
            "NZP_PREVIEW_OWNER": "tester",
        }
        proc = subprocess.run(
            ["docker", "compose", "-p", "nzp-prev-cfg-1", "-f", "compose.yaml", "-f", "compose.preview.yaml",
             "config", "--format", "json"],
            cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        cfg = json.loads(proc.stdout)
        svc = cfg["services"]["nzp"]
        self.assertEqual(svc["restart"], "no")
        self.assertEqual(svc["image"], "nzp-coop:test-provenance")
        self.assertEqual(svc["environment"]["NZP_MAX_PLAYERS"], "8")
        self.assertEqual(svc["environment"]["NZP_OWNER_PASSWORD"], "")
        self.assertEqual(svc["environment"]["NZP_PLAYER_PASSWORD"], "")
        self.assertEqual(svc["environment"]["NZP_OWNER_PASSWORD_FILE"], "/run/nzp-preview/secrets/owner")
        self.assertEqual(svc["environment"]["NZP_PLAYER_PASSWORD_FILE"], "/run/nzp-preview/secrets/player")
        self.assertEqual(len(svc["ports"]), 2)
        for port in svc["ports"]:
            self.assertEqual(port["host_ip"], "127.0.0.1")
        self.assertEqual(svc["labels"]["nzp.preview.managed"], "true")
        self.assertEqual(svc["labels"]["nzp.preview.id"], "cfg-1")
        self.assertEqual(svc["labels"]["nzp.preview.project"], "nzp-prev-cfg-1")
        self.assertEqual(svc["labels"]["nzp.preview.commit"], "abcdef0123456789")
        self.assertEqual(svc["labels"]["nzp.preview.dirty"], "true")
        self.assertEqual(svc["labels"]["nzp.preview.image_id"], "sha256:deadbeef")
        self.assertEqual(svc["labels"]["nzp.preview.image_how"], "reused")
        self.assertEqual(cfg["volumes"]["nzp-data"]["labels"]["nzp.preview.managed"], "true")
        self.assertEqual(cfg["volumes"]["nzp-data"]["labels"]["nzp.preview.dirty"], "true")
        self.assertEqual(cfg["volumes"]["nzp-data"]["labels"]["nzp.preview.image_id"], "sha256:deadbeef")
        self.assertEqual(cfg["volumes"]["nzp-data"]["labels"]["nzp.preview.image_how"], "reused")
        self.assertEqual(cfg["networks"]["default"]["labels"]["nzp.preview.managed"], "true")
        self.assertEqual(cfg["networks"]["default"]["labels"]["nzp.preview.dirty"], "true")
        self.assertEqual(cfg["networks"]["default"]["labels"]["nzp.preview.image_id"], "sha256:deadbeef")
        self.assertEqual(cfg["networks"]["default"]["labels"]["nzp.preview.image_how"], "reused")
        self.assertNotIn("must-not-appear-in-config", proc.stdout)
        self.assertNotIn("also-must-not-appear", proc.stdout)

    def test_ambient_nzp_and_compose_vars_are_stripped_before_compose_up(self):
        ambient = {
            "PATH": "/usr/bin",
            "DOCKER_HOST": "unix:///var/run/docker.sock",
            "NZP_MAX_PLAYERS": "8",
            "NZP_IMAGE": "evil:latest",
            "NZP_PLAYER_HOST_PORT": "9999",
            "NZP_PREVIEW_SECRETS_DIR": "/tmp/hijack",
            "NZP_PREVIEW_ID": "hijack",
            "NZP_PREVIEW_PROJECT": "nzp-personal",
            "COMPOSE_PROJECT_NAME": "nzp-personal",
            "COMPOSE_FILE": "other.yaml",
        }
        cleaned = preview.compose_subprocess_env(ambient)
        self.assertEqual(cleaned, {"PATH": "/usr/bin", "DOCKER_HOST": "unix:///var/run/docker.sock"})

        adapter = preview.SubprocessDocker(ROOT)
        captured = {}
        def fake_run(argv, *, env=None):
            captured["argv"] = argv
            captured["env"] = env
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
        with mock.patch.dict(os.environ, ambient, clear=True):
            with mock.patch.object(adapter, "_run", side_effect=fake_run):
                code, _ = adapter.compose_up("nzp-prev-demo-1", Path("/tmp/preview.env"), labels={})
        self.assertEqual(code, 0)
        self.assertEqual(captured["env"], {"PATH": "/usr/bin", "DOCKER_HOST": "unix:///var/run/docker.sock"})

        # Ambient NZP_MAX_PLAYERS=4 must also be stripped so default 8-player preview is isolated.
        cleaned_4 = preview.compose_subprocess_env({"PATH": "/usr/bin", "NZP_MAX_PLAYERS": "4"})
        self.assertEqual(cleaned_4, {"PATH": "/usr/bin"})

    def test_start_defaults_to_eight_players_and_supports_explicit_smaller_caps(self):
        docker = FakeDocker()
        with tempfile.TemporaryDirectory() as tmp:
            state_root = Path(tmp)
            m_default = preview.start_preview(
                name="cap-default", image="nzp-coop:test", state_root=state_root, docker=docker,
                wait_ready=lambda *a, **k: None,
                git_info=("sam/cap", "2222222222222222222222222222222222222222", False),
            )
            self.assertEqual(m_default["max_players"], 8)
            env_default = (state_root / m_default["preview_id"] / "preview.env").read_text()
            self.assertIn("NZP_MAX_PLAYERS=8\n", env_default)
            preview.fenced_cleanup(m_default["preview_id"], state_root=state_root, docker=docker)

            for cap in (4, 2):
                m_cap = preview.start_preview(
                    name=f"cap-{cap}", image="nzp-coop:test", max_players=cap,
                    state_root=state_root, docker=docker,
                    wait_ready=lambda *a, **k: None,
                    git_info=("sam/cap", "2222222222222222222222222222222222222222", False),
                )
                self.assertEqual(m_cap["max_players"], cap)
                env_cap = (state_root / m_cap["preview_id"] / "preview.env").read_text()
                self.assertIn(f"NZP_MAX_PLAYERS={cap}\n", env_cap)
                preview.fenced_cleanup(m_cap["preview_id"], state_root=state_root, docker=docker)

        # CLI --max-players defaults to 8 and accepts 1..8 while refusing 9.
        with mock.patch.object(preview, "start_preview", return_value={"preview_id": "x"}) as start_mock:
            rc = preview.main(["start", "--json"])
            self.assertEqual(rc, 0)
            self.assertEqual(start_mock.call_args.kwargs["max_players"], 8)

    def test_inspect_failure_raises_and_cannot_certify_cleanup_or_purge_metadata(self):
        adapter = preview.SubprocessDocker(ROOT)

        # Non-not-found daemon error must raise
        with mock.patch.object(
            adapter, "_run",
            return_value=subprocess.CompletedProcess([], 1, stdout="", stderr="permission denied"),
        ):
            with self.assertRaises(RuntimeError):
                adapter._inspect_ids("container", ["cid-1"])

        # Invalid JSON must raise
        with mock.patch.object(
            adapter, "_run",
            return_value=subprocess.CompletedProcess([], 0, stdout="{not-json", stderr=""),
        ):
            with self.assertRaises(RuntimeError):
                adapter._inspect_ids("container", ["cid-1"])

        # Concurrent disappearance of one ID still inspects remaining IDs cleanly
        def vanish_run(argv, *, env=None):
            if argv == ["docker", "container", "inspect", "cid-gone", "cid-live"]:
                return subprocess.CompletedProcess(argv, 1, stdout="", stderr="Error: No such container: cid-gone")
            if argv == ["docker", "container", "inspect", "cid-gone"]:
                return subprocess.CompletedProcess(argv, 1, stdout="", stderr="Error: No such container: cid-gone")
            if argv == ["docker", "container", "inspect", "cid-live"]:
                return subprocess.CompletedProcess(argv, 0, stdout='[{"Id": "cid-live"}]', stderr="")
            raise AssertionError(f"unexpected argv: {argv}")

        with mock.patch.object(adapter, "_run", side_effect=vanish_run):
            items = adapter._inspect_ids("container", ["cid-gone", "cid-live"])
        self.assertEqual(items, [{"Id": "cid-live"}])

        # Cleanup with failing inspect must raise and keep metadata intact (never purge)
        failing_docker = FakeDocker()
        failing_docker.list_containers = mock.Mock(side_effect=RuntimeError("docker container inspect failed"))
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "inspect-fail-1"
            state_dir.mkdir(parents=True)
            meta_path = state_dir / "metadata.json"
            meta_path.write_text(json.dumps({
                "preview_id": "inspect-fail-1",
                "project": "nzp-prev-inspect-fail-1",
                "bind_address": "127.0.0.1",
                "labels": {
                    "nzp.preview.managed": "true",
                    "nzp.preview.id": "inspect-fail-1",
                    "nzp.preview.project": "nzp-prev-inspect-fail-1",
                },
            }))
            with self.assertRaises(RuntimeError):
                preview.fenced_cleanup("inspect-fail-1", state_root=Path(tmp), docker=failing_docker, purge=True)
            self.assertTrue(meta_path.exists())


if __name__ == "__main__":
    unittest.main()
