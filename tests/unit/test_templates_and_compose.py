import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
TEMPLATES_DIR = REPO_ROOT / "config" / "dashboard" / "templates"


def test_traefik_mem_limit_is_a_per_host_knob():
    """The traefik memory ceiling must come from TRAEFIK_MEM_LIMIT with the
    historical 3G default: high-traffic hosts raise it (6G/8G) via .env,
    every other host keeps the current behavior without touching anything."""
    edge_path = REPO_ROOT / "docker-compose-edge.yaml"
    with open(edge_path, encoding="utf-8") as f:
        edge = yaml.safe_load(f)
    limits = edge["services"]["traefik"]["deploy"]["resources"]["limits"]
    assert limits["memory"] == "${TRAEFIK_MEM_LIMIT:-3G}", \
        "the compose limit must interpolate TRAEFIK_MEM_LIMIT with default 3G"
    reservation = edge["services"]["traefik"]["deploy"]["resources"]["reservations"]
    assert reservation["memory"] == "1G", "the reservation must stay at 1G"

    with open(REPO_ROOT / ".env.dist", encoding="utf-8") as f:
        dist = f.read()
    assert "TRAEFIK_MEM_LIMIT=3G" in dist, \
        ".env.dist must document the knob with the same default as compose"


def test_dashboard_templates_syntax_blocks_and_csrf():
    html_files = sorted(TEMPLATES_DIR.glob("*.html"))
    assert html_files

    jinja_env = None
    try:
        import jinja2

        jinja_env = jinja2.Environment()
    except ImportError:
        pass

    tag_re = re.compile(r"\{%-?\s*(block|endblock|if|endif|for|endfor)\b")
    post_form_re = re.compile(r"<form\b[^>]*method\s*=\s*['\"]POST['\"][^>]*>", re.IGNORECASE)

    for tpl in html_files:
        text = tpl.read_text(encoding="utf-8")

        # 1. Full AST validation when Jinja2 is installed (e.g. CI & container)
        if jinja_env is not None:
            jinja_env.parse(text)

        # 2. Basic structural tag balance check (always runs, even without jinja2 package)
        assert text.count("{{") == text.count("}}"), f"Unbalanced {{ }} in {tpl.name}"
        assert text.count("{%") == text.count("%}"), f"Unbalanced {{% %}} in {tpl.name}"

        opens = {"block": 0, "if": 0, "for": 0}
        closes = {"endblock": "block", "endif": "if", "endfor": "for"}
        for m in tag_re.finditer(text):
            kw = m.group(1)
            if kw in opens:
                opens[kw] += 1
            else:
                opens[closes[kw]] -= 1
                assert opens[closes[kw]] >= 0, f"Unexpected {kw} in {tpl.name}"
        assert all(v == 0 for v in opens.values()), f"Unclosed template tag(s) in {tpl.name}: {opens}"

        # 3. Every POST form outside login.html must include csrf_token()
        if tpl.name != "login.html" and post_form_re.search(text):
            assert "csrf_token()" in text, f"POST form in {tpl.name} is missing csrf_token()"


def test_docker_compose_config_valid_across_profiles():
    if not shutil.which("docker"):
        pytest.skip("docker CLI not available")

    check = subprocess.run(["docker", "compose", "version"], capture_output=True, text=True)
    if check.returncode != 0:
        pytest.skip("docker compose CLI not available")

    base_env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "DOMAIN": "example.com",
        "PROJECT_NAME": "stack",
        "TZ": "Europe/Madrid",
        "TRAEFIK_ACME_ENV_TYPE": "production",
        "TRAEFIK_CERT_RESOLVER": "le",
        "DASHBOARD_APP_PATH_HOST": str(REPO_ROOT),
        "HOST_UID": "1000",
        "HOST_GID": "1000",
        "DASHBOARD_ADMIN_USER": "admin",
        "DASHBOARD_ADMIN_PASSWORD": "strong-test-password",
        "DASHBOARD_SECRET_KEY": "a" * 32,
        "REDIS_PASSWORD": "redis-pass",
        "CROWDSEC_LAPI_KEY": "lapi-key",
        "CROWDSEC_DB_PASSWORD": "db-pass",
        "CROWDSEC_WEB_UI_PASSWORD": "ui-pass",
        "CROWDSEC_COLLECTIONS": "crowdsecurity/traefik",
    }

    profiles = [
        (
            "full_production",
            {
                **base_env,
                "CROWDSEC_ENABLED": "true",
                "GRAFANA_ENABLED": "true",
                "WATCHDOG_ENABLEDD": "true",
                "BACKREST_ENABLED": "true",
                "PHPMYADMIN_ENABLED": "true",
                "FILEBROWSER_ENABLED": "true",
            },
            ["--profile", "crowdsec"],
            [
                "docker-compose-edge.yaml",
                "docker-compose-security.yaml",
                "docker-compose-observability.yaml",
                "docker-compose-dashboard.yaml",
                "docker-compose-watchdog.yaml",
                "docker-compose-backrest.yaml",
                "docker-compose-phpmyadmin.yaml",
                "docker-compose-filebrowser.yaml",
            ],
        ),
        (
            "minimal_local",
            {
                **base_env,
                "TRAEFIK_ACME_ENV_TYPE": "local",
                "TRAEFIK_CERT_RESOLVER": "",
                "CROWDSEC_ENABLED": "false",
                "GRAFANA_ENABLED": "false",
                "WATCHDOG_ENABLEDD": "false",
                "BACKREST_ENABLED": "false",
                "PHPMYADMIN_ENABLED": "false",
                "FILEBROWSER_ENABLED": "false",
            },
            [],
            [
                "docker-compose-edge.yaml",
                "docker-compose-security.yaml",
                "docker-compose-dashboard.yaml",
            ],
        ),
        (
            "prod_no_grafana",
            {
                **base_env,
                "CROWDSEC_ENABLED": "true",
                "GRAFANA_ENABLED": "false",
                "WATCHDOG_ENABLEDD": "true",
            },
            ["--profile", "crowdsec"],
            [
                "docker-compose-edge.yaml",
                "docker-compose-security.yaml",
                "docker-compose-dashboard.yaml",
                "docker-compose-watchdog.yaml",
            ],
        ),
        (
            "maintenance_overlay",
            base_env,
            ["--profile", "crowdsec"],
            [
                "docker-compose-edge.yaml",
                "docker-compose-security.yaml",
                "docker-compose-maintenance.yaml",
            ],
        ),
    ]

    for name, env_vars, extra_flags, files in profiles:
        cmd = ["docker", "compose", "-p", "stack", *extra_flags]
        for f in files:
            cmd.extend(["-f", f])
        cmd.extend(["config", "--quiet"])

        res = subprocess.run(cmd, cwd=str(REPO_ROOT), env=env_vars, capture_output=True, text=True)
        assert res.returncode == 0, f"docker compose config failed for '{name}':\n{res.stderr}"
