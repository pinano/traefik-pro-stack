import re
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
TEMPLATE_PATH = REPO_ROOT / "config" / "traefik" / "traefik.yaml.template"


def _render_traefik_template(trusted_ips: str) -> dict:
    content = TEMPLATE_PATH.read_text(encoding="utf-8")

    forwarded_block = ""
    if trusted_ips.strip():
        quote_chars = "\"'"
        ips = [ip.strip().strip(quote_chars) for ip in trusted_ips.split(",") if ip.strip().strip(quote_chars)]
        if ips:
            lines = ["    forwardedHeaders:", "      trustedIPs:"]
            for ip in ips:
                lines.append(f'        - "{ip}"')
            forwarded_block = "\n".join(lines)

    replacements = {
        "TRAEFIK_ACME_EMAIL_PLACEHOLDER": "admin@example.com",
        "TRAEFIK_ACME_CASERVER_PLACEHOLDER": "https://acme-v02.api.letsencrypt.org/directory",
        "TRAEFIK_TIMEOUT_ACTIVE_PLACEHOLDER": "60s",
        "TRAEFIK_TIMEOUT_WRITE_PLACEHOLDER": "600s",
        "TRAEFIK_TIMEOUT_IDLE_PLACEHOLDER": "90s",
        "TRAEFIK_ACCESS_LOG_BUFFER_PLACEHOLDER": "1000",
        "TRAEFIK_LOG_LEVEL_PLACEHOLDER": "INFO",
        "TRAEFIK_FORWARDED_HEADERS_WEB_PLACEHOLDER": forwarded_block,
        "TRAEFIK_FORWARDED_HEADERS_WEBSECURE_PLACEHOLDER": forwarded_block,
    }
    for placeholder, value in replacements.items():
        content = content.replace(placeholder, value)

    return yaml.safe_load(content)


@pytest.mark.parametrize("trusted_ips", ["", "10.0.0.1,10.0.0.2"])
def test_traefik_static_config_isolates_default_docker_routers(trusted_ips):
    cfg = _render_traefik_template(trusted_ips)

    # Ping must stay explicitly bound to the internal `traefik` entrypoint
    assert cfg["ping"]["entryPoint"] == "traefik"

    entry_points = cfg["entryPoints"]
    default_eps = [name for name, ep in entry_points.items() if ep.get("asDefault") is True]
    assert len(default_eps) == 1, f"Expected exactly 1 asDefault entrypoint, got: {default_eps}"

    sink_name = default_eps[0]
    assert sink_name not in {"web", "websecure", "traefik"}
    assert entry_points[sink_name]["address"].startswith("127.0.0.1:")

    for public_ep in ("web", "websecure", "traefik"):
        assert entry_points[public_ep].get("asDefault") is not True

    # websecure must enforce TLS by default so no router can downgrade :443 to plain HTTP
    assert isinstance(entry_points["websecure"]["http"]["tls"], dict)
    assert entry_points["websecure"]["http"]["tls"] == {}

    # Docker provider must remain opt-in and use an unmatchable contradictory defaultRule
    docker_provider = cfg["providers"]["docker"]
    assert docker_provider["exposedByDefault"] is False
    default_rule = docker_provider["defaultRule"]
    assert "&& !" in default_rule


def test_compose_routers_declare_explicit_entrypoints():
    router_re = re.compile(r"^traefik\.http\.routers\.([^.=]+)\.([^=]+)=(.*)$")

    for compose_name in ("docker-compose-edge.yaml", "docker-compose-maintenance.yaml"):
        compose = yaml.safe_load((REPO_ROOT / compose_name).read_text(encoding="utf-8"))
        routers: dict[str, set[str]] = {}
        for svc in compose.get("services", {}).values():
            for label in svc.get("labels", []):
                m = router_re.match(str(label))
                if m:
                    router_name, field, _ = m.groups()
                    routers.setdefault(router_name, set()).add(field.lower())

        for router_name, fields in routers.items():
            assert "entrypoints" in fields, (
                f"Router '{router_name}' in {compose_name} must declare explicit entrypoints="
            )
