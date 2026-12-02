"""Run the real shared installer/lifecycle with disposable files and fake host services.

No container engine, user systemd, secrets or installed product are contacted.
Rendering, env edits, manifests, backup checksums and auth rotation use the real code.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import textwrap

import pytest

ROOT = Path(__file__).resolve().parents[4]


def executable(path: Path, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(body).lstrip())
    path.chmod(0o700)


class Host:
    def __init__(self, root: Path, product: str = "odoo") -> None:
        self.root, self.product = root, product
        self.app = f"{product}-mcp-admin"
        self.deploy = root / "repo/products/deploy"
        paths = ["products/deploy/manage.sh", "products/deploy/catalog.json",
                 "products/deploy/shared/lifecycle.sh", "products/deploy/shared/catalog.py",
                 "products/deploy/shared/validate_env.py", "products/deploy/shared/rotate-restored-auth.py",
                 "scripts/lib/quadlet-lib.sh"]
        paths += [str(p.relative_to(ROOT)) for p in (ROOT / "products/deploy/shared/quadlet").iterdir()]
        for relative in paths:
            target = root / "repo" / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(ROOT / relative, target)
        catalog = json.loads((self.deploy / "catalog.json").read_text())
        for name in catalog["products"]:
            if name != "headscale":
                app = root / "repo/products/apps" / name
                app.mkdir(parents=True)
                (app / "Dockerfile").write_text("FROM scratch\n")
        # Only host boundaries are replaced; no installer or lifecycle logic is rewritten.
        library = root / "repo/scripts/lib/quadlet-lib.sh"
        with library.open("a") as stream:
            stream.write(textwrap.dedent('''
                ql_require_rootless() { :; }
                ql_require_user_systemd() { :; }
                ql_preflight() { :; }
                ql_dryrun() { :; }
                ql_check_container_collision() { :; }
                ql_check_unit_shadow() { :; }
                ql_enable_linger() { :; }
                ql_pull_images() {
                  [[ ${QA_FAIL_BEFORE_UNITS:-0} != 1 ]] || ql_die 'synthetic failure after env write'
                }
                ql_secret_ensure() { :; }
                ql_wait_http() { :; }
                ql_wait_container_healthy() { :; }
                ql_apply_units() {
                  systemctl --user start "$UNIT"
                  if [[ ${QA_FAIL_INSTALL:-0} == 1 ]]; then
                    printf 'mutated' > "$QA_VOLUME/payload.txt"
                    printf '{"admin_password":"mutated-password"}' > "$QA_VOLUME/config.json"
                    ql_die 'synthetic post-install failure'
                  fi
                }
            '''))
        executable(self.deploy / "release-gate.sh", '''
            #!/usr/bin/env bash
            mcp_release_gate() { RELEASE_IMAGE_ID="sha256:$QA_IMAGE"; }
            mcp_release_recheck() { :; }
            mcp_release_check_active_collision() { :; }
        ''')
        executable(self.deploy / "shared/smoke.py", "#!/usr/bin/env python3\n# synthetic host health check\n")
        executable(root / "bin/ss", "#!/bin/sh\nexit 0\n")
        executable(root / "bin/systemctl", '''
            #!/usr/bin/env python3
            import os, pathlib, sys
            args = sys.argv[1:]
            assert args.pop(0) == '--user'
            action = args[0]
            state = pathlib.Path(os.environ['QA_SERVICE'])
            with open(os.environ['QA_HOST_CALLS'], 'a') as f: f.write(action + '\\n')
            if action == 'is-active':
                if state.read_text() == 'active':
                    if '--quiet' not in args: print('active')
                    sys.exit(0)
                sys.exit(3)
            if action == 'stop': state.write_text('inactive')
            elif action in ('start', 'restart'):
                if args[-1].endswith('-volume.service'):
                    pathlib.Path(os.environ['QA_VOLUME']).mkdir(exist_ok=True)
                else: state.write_text('active')
            elif action == 'show': print('loaded')
            elif action != 'daemon-reload': sys.exit('unexpected systemctl call')
        ''')
        executable(root / "bin/podman", '''
            #!/usr/bin/env python3
            import os, pathlib, shutil, subprocess, sys
            args = sys.argv[1:]
            volume = pathlib.Path(os.environ['QA_VOLUME'])
            with open(os.environ['QA_HOST_CALLS'], 'a') as f: f.write('podman ' + args[0] + '\\n')
            if args[0] == 'unshare':
                sys.exit(subprocess.run(args[1:]).returncode)
            if args[0] == 'ps': sys.exit(0)
            assert args[0] == 'volume', args
            action = args[1]
            if action == 'exists': sys.exit(0 if volume.exists() else 1)
            if action == 'inspect': print(volume)
            elif action == 'export':
                subprocess.run(['tar', '-cf', args[args.index('-o') + 1], '-C', str(volume), '.'], check=True)
            elif action == 'import':
                subprocess.run(['tar', '-xf', args[3], '-C', str(volume)], check=True)
            elif action == 'rm': shutil.rmtree(volume)
            else: sys.exit('unexpected podman call')
        ''')
        self.env_file = root / f"home/.config/{self.app}/{self.app}.env"
        self.unit = root / f"units/{self.app}.container"
        self.state = root / "state" / self.app
        self.volume = root / "volume"
        self.volume.mkdir()
        self.service = root / "service"
        self.service.write_text("inactive")
        (root / "home").mkdir()
        self.env = dict(os.environ, HOME=str(root / "home"),
                        PATH=str(root / "bin") + os.pathsep + os.environ["PATH"],
                        QL_QUADLET_DIR=str(root / "units"), QL_STATE_ROOT=str(root / "state"),
                        QA_IMAGE="a" * 64, QA_VOLUME=str(self.volume), QA_SERVICE=str(self.service),
                        QA_HOST_CALLS=str(root / "host-calls"))

    def run(self, action: str, *args: str, success: bool = True):
        result = subprocess.run([str(self.deploy / "manage.sh"), self.product, action,
                                 "--skip-release-signature", *args], env=self.env,
                                capture_output=True, text=True, timeout=30)
        if success:
            assert result.returncode == 0, result.stderr
        else:
            assert result.returncode != 0, result.stdout
        return result

    def seed_env(self, memory: str | None) -> bytes:
        self.env_file.parent.mkdir(parents=True, exist_ok=True)
        text = "# operator settings\nMCP_ADMIN_BIND=127.0.0.1\nMCP_ADMIN_PORT=18504\n"
        text += "MCP_ADMIN_ORIGIN_MODE=enforce\nMCP_ADMIN_ALLOWED_ORIGINS=https://admin.example\n"
        if memory is not None:
            text += f"MCP_MEMORY_LIMIT={memory}\n"
        self.env_file.write_text(text)
        self.env_file.chmod(0o600)
        return self.env_file.read_bytes()

    def assert_memory(self, expected: str) -> None:
        assert f"MCP_MEMORY_LIMIT={expected}\n" in self.env_file.read_text()
        assert f"PodmanArgs=--memory={expected}\n" in self.unit.read_text()
        assert self.env_file.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("product", ["odoo", "emqx", "hermes", "n8n", "litellm", "nextcloud", "opendesign", "k8s"])
def test_new_install_defaults_only_odoo_to_three_gib(tmp_path, product):
    host = Host(tmp_path, product)
    host.run("install", "--no-start")
    host.assert_memory("3g" if product == "odoo" else "1g")


@pytest.mark.parametrize("memory", [None, "768m", "1g", "2g", "4g"])
def test_upgrade_without_memory_preserves_the_existing_limit(tmp_path, memory):
    host = Host(tmp_path)
    host.seed_env(memory)
    host.run("install", "--no-start")
    if memory is None:
        host.seed_env(None)  # exercise an actual legacy upgrade, not just legacy install
    original = host.env_file.read_bytes()
    host.env["QA_IMAGE"] = "b" * 64
    host.run("upgrade")
    host.assert_memory(memory or "1g")
    assert host.env_file.read_bytes() == original + (b"MCP_MEMORY_LIMIT=1g\n" if memory is None else b"")
    assert "Image=sha256:" + "b" * 64 in host.unit.read_text()


def test_explicit_upgrade_memory_changes_env_and_unit(tmp_path):
    host = Host(tmp_path)
    host.seed_env("1g")
    host.run("install", "--no-start")
    host.run("upgrade", "--memory", "3g")
    host.assert_memory("3g")
    assert "MCP_ADMIN_ORIGIN_MODE=enforce" in host.env_file.read_text()


def test_two_upgrades_in_one_second_keep_separate_environment_snapshots(tmp_path):
    host = Host(tmp_path)
    host.seed_env("1g")
    host.run("install", "--no-start")
    executable(tmp_path / "bin/date", "#!/bin/sh\nprintf '20261202-120000\\n'\n")
    host.run("upgrade", "--memory", "3g")
    host.run("upgrade", "--memory", "4g")
    host.assert_memory("4g")
    previous = list((host.state / "rollback").glob("*/previous.env"))
    assert len(previous) == 2
    assert {line for p in previous for line in p.read_text().splitlines()
            if line.startswith("MCP_MEMORY_LIMIT=")} == {"MCP_MEMORY_LIMIT=1g", "MCP_MEMORY_LIMIT=3g"}


@pytest.mark.parametrize("memory", ["256m", "1.5g", "3G", "0g", "--no-start"])
def test_invalid_upgrade_memory_changes_nothing(tmp_path, memory):
    host = Host(tmp_path)
    original = host.seed_env("1g")
    result = host.run("upgrade", "--memory", memory, success=False)
    assert "invalid upgrade memory" in result.stderr
    assert host.env_file.read_bytes() == original
    assert not host.state.exists()
    assert not (tmp_path / "host-calls").exists()
    assert not (tmp_path / "home/backups").exists()


@pytest.mark.parametrize("original_env", ["1g", "2g", "legacy", "absent"])
@pytest.mark.parametrize("failure_stage", ["before_units", "after_units"])
def test_failed_upgrade_restores_memory_env_units_data_and_tokens(tmp_path, original_env, failure_stage):
    host = Host(tmp_path)
    host.seed_env("1g" if original_env in ("legacy", "absent") else original_env)
    host.run("install", "--no-start")
    if original_env == "legacy":
        host.seed_env(None)
    elif original_env == "absent":
        host.env_file.unlink()
    before_env = host.env_file.read_bytes() if host.env_file.exists() else None
    before_unit = host.unit.read_bytes()
    before_manifest = (host.state / "manifest").read_bytes()
    original = {"admin_password": "synthetic-admin-password", "admin_session_generation": "old-session",
                "mcp_auth_token": "synthetic-default-token", "mcp_auth_revoked": False,
                "profile_index": {}}
    for i in range(1, 20):
        pid = f"{i:024x}"
        original["profile_index"][pid] = {"label": str(i), "port": 18000 + i}
        directory = host.volume / "profiles" / pid
        directory.mkdir(parents=True)
        (directory / "config.json").write_text(json.dumps({
            "mcp_auth_token": f"synthetic-extra-{i}", "connection": {"odoo_username": f"user{i}"}}))
    (host.volume / "config.json").write_text(json.dumps(original))
    (host.volume / "payload.txt").write_text("original")
    extras = {p.relative_to(host.volume): hashlib.sha256(p.read_bytes()).hexdigest()
              for p in (host.volume / "profiles").rglob("config.json")}
    host.service.write_text("active")
    host.env.update(QA_IMAGE="b" * 64, QA_FAIL_INSTALL="1" if failure_stage == "after_units" else "0",
                    QA_FAIL_BEFORE_UNITS="1" if failure_stage == "before_units" else "0")
    result = host.run("upgrade", "--memory", "3g", success=False)
    if original_env == "absent":
        # An already broken installation stays missing its env; never keep the new 3g file
        # or claim the restored service is healthy when its settings are unavailable.
        assert "restored service failed smoke" in result.stderr
    else:
        assert "upgrade rolled back" in result.stderr
    assert (host.env_file.read_bytes() if host.env_file.exists() else None) == before_env
    if before_env is not None:
        assert host.env_file.stat().st_mode & 0o777 == 0o600
    assert host.unit.read_bytes() == before_unit
    assert (host.state / "manifest").read_bytes() == before_manifest
    assert (host.volume / "payload.txt").read_text() == "original"
    assert {p.relative_to(host.volume): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in (host.volume / "profiles").rglob("config.json")} == extras
    restored = json.loads((host.volume / "config.json").read_text())
    assert restored.pop("admin_session_generation") != original.pop("admin_session_generation")
    assert restored == original  # rollback retains every MCP token; only GUI sessions expire
    assert host.service.read_text() == "active"
