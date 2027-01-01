import os
import re
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
RESTART_SCRIPT = REPO_ROOT / "scripts" / "restart-internal.sh"
MAKEFILE = REPO_ROOT / "Makefile"


def test_restart_internal_dumps_compose_stderr_on_failure():
    """A failed 'up -d' must print the captured compose stderr and abort:
    there is no 'set -e' here, so a bare failure falls through to the success
    banner."""
    content = RESTART_SCRIPT.read_text(encoding="utf-8")
    assert '2>"$UP_ERROR_FILE"' in content, "compose stderr must be captured to a file"
    assert "Failed to apply stack configuration" in content, "the failure path must be loud"
    assert "exit 1" in content


def _extract_tag_resolver_snippet() -> str:
    content = RESTART_SCRIPT.read_text(encoding="utf-8")
    start = content.index('for _svc_pair in "dashboard:STACK_DASHBOARD_TAG"')
    end = content.index("\n# Audit config for drift", start)
    return content[start:end]


def test_restart_internal_passes_no_build():
    content = RESTART_SCRIPT.read_text(encoding="utf-8")
    up_lines = [
        line.strip()
        for line in content.splitlines()
        if "up -d" in line and not line.strip().startswith("#")
    ]
    assert len(up_lines) == 1
    assert "--no-build" in up_lines[0]
    assert "--no-recreate" in up_lines[0]
    assert "--remove-orphans" in up_lines[0]


def test_tag_resolver_uses_running_container_image_when_env_tag_missing(tmp_path):
    snippet = _extract_tag_resolver_snippet()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_docker = bin_dir / "docker"
    fake_docker.write_text(
        "#!/usr/bin/env bash\n"
        "if [ \"$1\" = \"image\" ] && [ \"$2\" = \"inspect\" ]; then\n"
        "    exit 1\n"
        "fi\n"
        "if [ \"$1\" = \"ps\" ]; then\n"
        "    if [[ \"$*\" == *\"service=dashboard\"* ]]; then\n"
        "        echo 'stack-dashboard:v2026.11.26-abc1234'\n"
        "    elif [[ \"$*\" == *\"service=watchdog\"* ]]; then\n"
        "        echo 'stack-watchdog:v2026.11.26-abc1234'\n"
        "    fi\n"
        "    exit 0\n"
        "fi\n"
        "exit 1\n",
        encoding="utf-8",
    )
    fake_docker.chmod(0o755)

    env = os.environ.copy()
    # No docker containers exist under the test project name: pin the bouncer
    # hosts so the generator doesn't abort on unresolvable crowdsec/redis IPs.
    env['CROWDSEC_PINNED_IP'] = '172.26.0.3'
    env["PATH"] = f"{bin_dir}:{env['PATH']}"
    env.pop("STACK_DASHBOARD_TAG", None)
    env.pop("STACK_WATCHDOG_TAG", None)

    proc = subprocess.run(
        [
            "bash",
            "-eo",
            "pipefail",
            "-c",
            snippet + '\necho "DASH=$STACK_DASHBOARD_TAG|WATCH=$STACK_WATCHDOG_TAG"',
        ],
        env=env,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr
    assert "DASH=v2026.11.26-abc1234|WATCH=v2026.11.26-abc1234" in proc.stdout


def test_tag_resolver_falls_back_to_docker_images_when_no_container(tmp_path):
    snippet = _extract_tag_resolver_snippet()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_docker = bin_dir / "docker"
    fake_docker.write_text(
        "#!/usr/bin/env bash\n"
        "if [ \"$1\" = \"image\" ] && [ \"$2\" = \"inspect\" ]; then\n"
        "    exit 1\n"
        "fi\n"
        "if [ \"$1\" = \"ps\" ]; then\n"
        "    exit 0\n"
        "fi\n"
        "if [ \"$1\" = \"images\" ]; then\n"
        "    echo '<none>'\n"
        "    echo 'v2026.11.26-def5678'\n"
        "    exit 0\n"
        "fi\n"
        "exit 1\n",
        encoding="utf-8",
    )
    fake_docker.chmod(0o755)

    env = os.environ.copy()
    # No docker containers exist under the test project name: pin the bouncer
    # hosts so the generator doesn't abort on unresolvable crowdsec/redis IPs.
    env['CROWDSEC_PINNED_IP'] = '172.26.0.3'
    env["PATH"] = f"{bin_dir}:{env['PATH']}"
    env["STACK_DASHBOARD_TAG"] = "stale-tag"
    env.pop("STACK_WATCHDOG_TAG", None)

    proc = subprocess.run(
        [
            "bash",
            "-eo",
            "pipefail",
            "-c",
            snippet + '\necho "DASH=$STACK_DASHBOARD_TAG|WATCH=$STACK_WATCHDOG_TAG"',
        ],
        env=env,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr
    assert "DASH=v2026.11.26-def5678|WATCH=v2026.11.26-def5678" in proc.stdout


def test_tag_resolver_keeps_existing_valid_tag(tmp_path):
    snippet = _extract_tag_resolver_snippet()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_docker = bin_dir / "docker"
    fake_docker.write_text(
        "#!/usr/bin/env bash\n"
        "if [ \"$1\" = \"image\" ] && [ \"$2\" = \"inspect\" ] && [ \"$3\" = \"stack-dashboard:v2026.11.26-good\" ]; then\n"
        "    exit 0\n"
        "fi\n"
        "exit 1\n",
        encoding="utf-8",
    )
    fake_docker.chmod(0o755)

    env = os.environ.copy()
    # No docker containers exist under the test project name: pin the bouncer
    # hosts so the generator doesn't abort on unresolvable crowdsec/redis IPs.
    env['CROWDSEC_PINNED_IP'] = '172.26.0.3'
    env["PATH"] = f"{bin_dir}:{env['PATH']}"
    env["STACK_DASHBOARD_TAG"] = "v2026.11.26-good"
    env.pop("STACK_WATCHDOG_TAG", None)

    proc = subprocess.run(
        [
            "bash",
            "-eo",
            "pipefail",
            "-c",
            snippet + '\necho "DASH=$STACK_DASHBOARD_TAG"',
        ],
        env=env,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr
    assert "DASH=v2026.11.26-good" in proc.stdout


def test_makefile_rebuild_preserves_env_inode_and_builds_before_up(tmp_path):
    makefile_text = MAKEFILE.read_text(encoding="utf-8")
    assert "sed -i" not in makefile_text
    assert "$(DOCKER_COMPOSE) build $$SVCS" in makefile_text
    assert "$(DOCKER_COMPOSE) up -d --no-build --force-recreate $$SVCS" in makefile_text
    assert makefile_text.index("$(DOCKER_COMPOSE) build $$SVCS") < makefile_text.index(
        "$(DOCKER_COMPOSE) up -d --no-build --force-recreate $$SVCS"
    )

    # Extract and run the exact Python one-liner used in Makefile against a temp .env
    m = re.search(r"python3 -c '([^']+)'", makefile_text)
    assert m is not None
    py_code = m.group(1).replace("$$", "$")

    env_file = tmp_path / ".env"
    env_file.write_text("DOMAIN=example.com\nSTACK_DASHBOARD_TAG=old-tag\n", encoding="utf-8")
    inode_before = env_file.stat().st_ino

    proc = subprocess.run(
        ["python3", "-c", py_code, "STACK_DASHBOARD_TAG", "v2026.11.26-newsha"],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr
    assert env_file.stat().st_ino == inode_before
    assert "STACK_DASHBOARD_TAG=v2026.11.26-newsha" in env_file.read_text(encoding="utf-8")

    # Also test appending when variable is absent
    proc2 = subprocess.run(
        ["python3", "-c", py_code, "STACK_WATCHDOG_TAG", "v2026.11.26-newsha"],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
    )
    assert proc2.returncode == 0, proc2.stderr
    assert env_file.stat().st_ino == inode_before
    content = env_file.read_text(encoding="utf-8")
    assert "STACK_DASHBOARD_TAG=v2026.11.26-newsha" in content
    assert "STACK_WATCHDOG_TAG=v2026.11.26-newsha" in content


def _setup_restart_workspace(
    tmp_path: Path,
    *,
    crowdsec_enable: str = "true",
    grafana_enabled: str = "true",
    watchdog_enable: str = "false",
    domains_csv: str = "app.example.com,,web-app,,,,\n",
    captcha_csv: str | None = "example.com,turnstile,0x4AAAAA,0x4BBBBB\n",
    whitelist_csv: str | None = "203.0.113.10,Office VPN\n",
    ps_mode: str = "healthy",
):
    import shutil
    import sys

    scripts_dst = tmp_path / "scripts"
    scripts_dst.mkdir()
    for name in (
        "generate-config.py",
        "crowdsec-whitelist.py",
        "compose-files.sh",
        "ensure-networks.sh",
        "ensure-security-tier.sh",
        "restart-internal.sh",
    ):
        src = REPO_ROOT / "scripts" / name
        dst = scripts_dst / name
        shutil.copy2(src, dst)
        if name.endswith(".sh"):
            dst.chmod(0o755)

    (tmp_path / "config" / "crowdsec" / "s02-enrich").mkdir(parents=True)
    (tmp_path / "config" / "anubis").mkdir(parents=True)
    (tmp_path / "config" / "traefik" / "dynamic-config").mkdir(parents=True)

    shutil.copy2(REPO_ROOT / "config" / "crowdsec" / "profiles-base.yaml", tmp_path / "config" / "crowdsec" / "profiles-base.yaml")
    shutil.copy2(REPO_ROOT / "config" / "anubis" / "botPolicy.yaml", tmp_path / "config" / "anubis" / "botPolicy.yaml")
    shutil.copy2(REPO_ROOT / "docker-compose-anubis-base.yaml", tmp_path / "docker-compose-anubis-base.yaml")
    shutil.copy2(REPO_ROOT / "docker-compose-dashboard.yaml", tmp_path / "docker-compose-dashboard.yaml")

    for cf in ("docker-compose-edge.yaml", "docker-compose-security.yaml", "docker-compose-anubis-assets.yaml"):
        (tmp_path / cf).write_text("services: {}\n", encoding="utf-8")

    (tmp_path / ".env").write_text(
        f"DOMAIN=example.com\n"
        f"PROJECT_NAME=stack\n"
        f"TRAEFIK_ACME_ENV_TYPE=local\n"
        f"TRAEFIK_CERT_RESOLVER=\n"
        f"CROWDSEC_ENABLED={crowdsec_enable}\n"
        f"CROWDSEC_LAPI_KEY=test-lapi-key\n"
        f"REDIS_PASSWORD=test-redis-pw\n"
        f"GRAFANA_ENABLED={grafana_enabled}\n"
        f"WATCHDOG_ENABLED={watchdog_enable}\n",
        encoding="utf-8",
    )
    (tmp_path / "domains.csv").write_text(domains_csv, encoding="utf-8")
    if captcha_csv is not None:
        p = tmp_path / "config" / "crowdsec" / "captcha_keys.csv"
        p.write_text("# root_domain, provider, site_key, secret_key\n" + captcha_csv, encoding="utf-8")
        p.chmod(0o644)
    if whitelist_csv is not None:
        (tmp_path / "config" / "crowdsec" / "whitelist.csv").write_text(
            "# ip_or_cidr, comment\n" + whitelist_csv, encoding="utf-8"
        )

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    py_wrapper = bin_dir / "python3"
    py_wrapper.write_text(f"#!/usr/bin/env bash\nexec \"{sys.executable}\" \"$@\"\n", encoding="utf-8")
    py_wrapper.chmod(0o755)
    log_file = tmp_path / "docker_calls.log"
    fake_docker = bin_dir / "docker"
    fake_docker.write_text(
        "#!/usr/bin/env bash\n"
        "echo \"$*\" >> \"$DOCKER_CALLS_LOG\"\n"
        "case \"$1\" in\n"
        "  image)\n"
        "    exit 0\n"
        "    ;;\n"
        "  ps)\n"
        "    if [ \"${FAKE_PS_MODE}\" = \"healthy\" ] && [[ \"$*\" == *\"service=crowdsec\"* ]]; then\n"
        "      echo \"cs-123\"\n"
        "    elif [ \"${FAKE_PS_MODE}\" = \"cleanup\" ]; then\n"
        "      for svc in crowdsec grafana watchdog anubis-base anubis-my-dom; do\n"
        "        if [[ \"$*\" == *\"$svc\"* ]] || [[ \"$*\" == *\"name=anubis-\"* ]]; then\n"
        "          echo \"stale-$svc\"\n"
        "          break\n"
        "        fi\n"
        "      done\n"
        "    fi\n"
        "    exit 0\n"
        "    ;;\n"
        "  rm|exec|compose|network)\n"
        "    exit 0\n"
        "    ;;\n"
        "esac\n"
        "exit 0\n",
        encoding="utf-8",
    )
    fake_docker.chmod(0o755)

    lock_dir = tmp_path / "lock"
    lock_dir.mkdir()

    env = {
        "PATH": f"{bin_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}",
        "DOCKER_CALLS_LOG": str(log_file),
        "FAKE_PS_MODE": ps_mode,
        "STACK_RESTART_LOCK_DIR": str(lock_dir),
        # The fake docker cannot answer `docker inspect` for real: pin the
        # bouncer hosts so the generator doesn't abort (yaegi guard).
        "CROWDSEC_PINNED_IP": "172.26.0.3",
    }
    return env, log_file, lock_dir


def test_restart_internal_full_end_to_end_and_idempotent_reload(tmp_path):
    env, log_file, _ = _setup_restart_workspace(
        tmp_path,
        domains_csv="app.example.com,,web-app,pow,,,\n",
    )

    # First run: generates all configs, fixes permissions, reloads CrowdSec via SIGHUP, calls compose up --no-build
    res1 = subprocess.run(
        ["/bin/bash", str(tmp_path / "scripts" / "restart-internal.sh")],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
    )
    assert res1.returncode == 0, res1.stdout + "\n" + res1.stderr
    assert "CONFIGURATION APPLIED SUCCESSFULLY" in res1.stdout

    assert (tmp_path / "config" / "traefik" / "dynamic-config" / "routers-generated.yaml").exists()
    profiles_text = (tmp_path / "config" / "crowdsec" / "profiles.yaml").read_text(encoding="utf-8")
    assert "name: captcha_remediation" in profiles_text
    wl_yaml = (tmp_path / "config" / "crowdsec" / "s02-enrich" / "ip-whitelist.yaml").read_text(encoding="utf-8")
    assert "203.0.113.10" in wl_yaml
    assert (tmp_path / "docker-compose-anubis-generated.yaml").exists()
    assert ((tmp_path / "config" / "crowdsec" / "captcha_keys.csv").stat().st_mode & 0o777) == 0o600
    assert ((tmp_path / "config" / "crowdsec" / "s02-enrich" / "ip-whitelist.yaml").stat().st_mode & 0o777) == 0o644

    calls1 = log_file.read_text(encoding="utf-8").splitlines()
    assert any("exec cs-123 kill -HUP 1" in c for c in calls1)
    assert any("compose " in c and "up -d --no-build --no-recreate --remove-orphans" in c for c in calls1)
    assert any("--profile crowdsec" in c for c in calls1)
    assert not any("compose " in c and " build" in c for c in calls1)

    # Second run with unchanged files: idempotent, skips CrowdSec SIGHUP
    log_file.unlink()
    res2 = subprocess.run(
        ["/bin/bash", str(tmp_path / "scripts" / "restart-internal.sh")],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
    )
    assert res2.returncode == 0, res2.stderr
    calls2 = log_file.read_text(encoding="utf-8").splitlines()
    assert not any("kill -HUP 1" in c for c in calls2)


def test_restart_internal_mutex_returns_75_on_concurrent_run(tmp_path):
    import fcntl
    import shutil

    env, log_file, lock_dir = _setup_restart_workspace(tmp_path)

    held_fd = None
    try:
        if shutil.which("flock"):
            lock_file = lock_dir / "stack-restart.lock"
            held_fd = open(lock_file, "a+")
            fcntl.flock(held_fd.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        else:
            (lock_dir / "stack-restart.lockdir").mkdir()

        res = subprocess.run(
            ["/bin/bash", str(tmp_path / "scripts" / "restart-internal.sh")],
            cwd=str(tmp_path),
            env=env,
            capture_output=True,
            text=True,
        )
        assert res.returncode == 75, res.stdout + "\n" + res.stderr
        assert "already running" in res.stdout.lower()
        assert not (tmp_path / "config" / "traefik" / "dynamic-config" / "routers-generated.yaml").exists()
        assert not log_file.exists()
    finally:
        if held_fd is not None:
            fcntl.flock(held_fd.fileno(), fcntl.LOCK_UN)
            held_fd.close()


def test_restart_internal_cleans_disabled_services_only(tmp_path):
    env, log_file, _ = _setup_restart_workspace(
        tmp_path,
        crowdsec_enable="false",
        grafana_enabled="false",
        watchdog_enable="false",
        domains_csv="app.example.com,,web-app,,,,\n",
        ps_mode="cleanup",
    )

    res = subprocess.run(
        ["/bin/bash", str(tmp_path / "scripts" / "restart-internal.sh")],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0, res.stderr
    calls = log_file.read_text(encoding="utf-8").splitlines()
    up_calls = [c for c in calls if "up -d --no-build --no-recreate --remove-orphans" in c]
    assert len(up_calls) == 1
    assert "--profile crowdsec" not in up_calls[0]
    assert any("rm -f stale-crowdsec" in c for c in calls)
    assert any("rm -f stale-grafana" in c for c in calls)
    assert any("rm -f stale-watchdog" in c for c in calls)
    assert any("rm -f stale-anubis-base" in c for c in calls)


def test_restart_internal_socket_proxy_contract():
    import yaml

    compose = yaml.safe_load((REPO_ROOT / "docker-compose-dashboard.yaml").read_text(encoding="utf-8"))
    env_list = compose["services"]["docker-socket-proxy-dashboard"]["environment"]
    grants = dict(item.split("=", 1) for item in env_list)
    for required_one in ("CONTAINERS", "POST", "DELETE", "EXEC", "IMAGES", "VOLUMES"):
        assert str(grants.get(required_one)) == "1"
    for forbidden_zero in ("BUILD", "SWARM", "SECRETS", "CONFIGS"):
        assert str(grants.get(forbidden_zero, "0")) == "0"
