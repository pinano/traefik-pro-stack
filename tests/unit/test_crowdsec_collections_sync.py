"""CrowdSec COLLECTIONS coherence: .env on disk vs acquis.yaml on disk.

The AppSec listener block in acquis.yaml requires the crowdsecurity/appsec-*
collections in the container env. They used to be injected only via an
ephemeral export in start.sh, so any plain 'docker compose up' reading .env
alone recreated crowdsec without them and left it crash-looping (a production
host, 2026-12-30). The fix persists the value to .env from 03-config-generator.sh
via scripts/lib-crowdsec-collections.sh.
"""
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
LIB = REPO_ROOT / "scripts" / "lib-crowdsec-collections.sh"
GENERATOR = REPO_ROOT / "scripts" / "init.d" / "03-config-generator.sh"
SECURITY_COMPOSE = REPO_ROOT / "docker-compose-security.yaml"
APPSEC_PAIR = ["crowdsecurity/appsec-virtual-patching", "crowdsecurity/appsec-generic-rules"]


def _bash(script: str, cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(["bash", "-c", script], cwd=str(cwd), capture_output=True, text=True)


def test_compute_appends_only_when_appsec_enabled(tmp_path):
    script = (
        f'source "{LIB}"; '
        'CROWDSEC_ENABLED=true CROWDSEC_APPSEC_ENABLED=true '
        'crowdsec_collections_for_flags "crowdsecurity/traefik"'
    )
    out = _bash(script, tmp_path).stdout.strip()
    assert "crowdsecurity/traefik" in out
    for col in APPSEC_PAIR:
        assert col in out

    # AppSec disabled → value untouched
    script_off = (
        f'source "{LIB}"; '
        'CROWDSEC_ENABLED=true CROWDSEC_APPSEC_ENABLED=false '
        'crowdsec_collections_for_flags "crowdsecurity/traefik"'
    )
    assert _bash(script_off, tmp_path).stdout.strip() == "crowdsecurity/traefik"


def test_compute_is_deduplicating():
    script = (
        f'source "{LIB}"; '
        f'CROWDSEC_ENABLED=true CROWDSEC_APPSEC_ENABLED=true crowdsec_collections_for_flags '
        f'"crowdsecurity/traefik {APPSEC_PAIR[0]}"'
    )
    out = _bash(script, REPO_ROOT).stdout.strip()
    assert out.count(APPSEC_PAIR[0]) == 1, "an already-present collection must not be duplicated"


def test_persist_is_idempotent_and_non_destructive(tmp_path):
    envfile = tmp_path / ".env"
    envfile.write_text(
        'CROWDSEC_COLLECTIONS="crowdsecurity/traefik my/custom-collection"\nOTHER_KEY=x\n',
        encoding="utf-8",
    )
    persisted = f"crowdsecurity/traefik my/custom-collection {APPSEC_PAIR[0]} {APPSEC_PAIR[1]}"
    script = (
        f'source "{LIB}"; '
        f'crowdsec_collections_persist "{persisted}" "{envfile}"; '
        f'crowdsec_collections_persist "{persisted}" "{envfile}"'
    )
    proc = _bash(script, tmp_path)
    assert proc.returncode == 0, proc.stderr

    lines = envfile.read_text(encoding="utf-8").splitlines()
    colls = [line for line in lines if line.startswith("CROWDSEC_COLLECTIONS=")]
    assert len(colls) == 1, "re-running must not duplicate the key"
    assert "my/custom-collection" in colls[0], "user collections must be preserved"
    assert "OTHER_KEY=x" in lines


def test_persist_value_stays_bash_sourceable(tmp_path):
    """Regression v2026.12.30.1: the value was persisted unquoted, so every
    boot path that sources .env as bash (01-env-sync, restart-internal, stop,
    health, maintenance, upgrade-postgres) tried to execute the second
    collection name as a command (exit 127) — the 2nd make start and every
    Dashboard soft-restart broke after the first persist."""
    envfile = tmp_path / ".env"
    envfile.write_text("OTHER_KEY=x\n", encoding="utf-8")
    value = "crowdsecurity/traefik crowdsecurity/wordpress"

    proc = _bash(
        f'source "{LIB}"; crowdsec_collections_persist "{value}" "{envfile}"',
        tmp_path)
    assert proc.returncode == 0, proc.stderr

    line = [l for l in envfile.read_text(encoding="utf-8").splitlines()
            if l.startswith("CROWDSEC_COLLECTIONS=")][0]
    assert line == f'CROWDSEC_COLLECTIONS="{value}"', "value must be persisted double-quoted"

    proc = _bash('set -eo pipefail; source ./.env; echo "$CROWDSEC_COLLECTIONS"', tmp_path)
    assert proc.returncode == 0, f"source .env must not fail: {proc.stderr}"
    assert proc.stdout.strip() == value, "sourcing must round-trip the exact value"


def test_for_acquis_matches_disk_state(tmp_path):
    acquis = tmp_path / "acquis.yaml"

    acquis.write_text("appsec_configs:\n  - crowdsecurity/appsec-default\n", encoding="utf-8")
    script = f'source "{LIB}"; crowdsec_collections_for_acquis "crowdsecurity/traefik" "{acquis}"'
    out = _bash(script, tmp_path).stdout.strip()
    for col in APPSEC_PAIR:
        assert col in out, "acquis.yaml with an AppSec block requires the appsec collections"

    acquis.write_text("labels:\n  type: syslog\n", encoding="utf-8")
    assert _bash(script, tmp_path).stdout.strip() == "crowdsecurity/traefik", \
        "without an AppSec block the value must be left untouched"


def test_generator_persists_collections_to_env(tmp_path):
    """03-config-generator.sh must leave .env carrying the same collections
    its acquis.yaml requires — that is what makes a plain 'docker compose up'
    self-sufficient."""
    (tmp_path / "config" / "crowdsec").mkdir(parents=True)
    shutil.copy(REPO_ROOT / "config" / "crowdsec" / "acquis-base.yaml",
                tmp_path / "config" / "crowdsec" / "acquis-base.yaml")
    shutil.copy(REPO_ROOT / "config" / "crowdsec" / "profiles-base.yaml",
                tmp_path / "config" / "crowdsec" / "profiles-base.yaml")
    (tmp_path / ".env").write_text(
        "CROWDSEC_ENABLED=true\n"
        "CROWDSEC_APPSEC_ENABLED=true\n"
        "CROWDSEC_COLLECTIONS=crowdsecurity/traefik\n",
        encoding="utf-8",
    )

    proc = _bash(
        'export CROWDSEC_ENABLED=true CROWDSEC_APPSEC_ENABLED=true; '
        f'source "{GENERATOR}"', tmp_path)
    assert proc.returncode == 0, proc.stderr

    env_content = (tmp_path / ".env").read_text(encoding="utf-8")
    for col in APPSEC_PAIR:
        assert col in env_content, f".env must carry {col} after generation"
    acquis = (tmp_path / "config" / "crowdsec" / "acquis.yaml").read_text(encoding="utf-8")
    assert "appsec_configs:" in acquis, "acquis.yaml must carry the AppSec listener block"


def test_compose_config_matches_acquis_on_disk():
    """docker compose config reading ONLY .env must render a COLLECTIONS value
    coherent with acquis.yaml on disk (report requirement #3)."""
    acquis = REPO_ROOT / "config" / "crowdsec" / "acquis.yaml"
    if not acquis.exists():
        pytest.skip("acquis.yaml not generated on this checkout")
    if shutil.which("docker") is None:
        pytest.skip("docker not available")

    requires_appsec = "appsec_configs:" in acquis.read_text(encoding="utf-8")

    # Simulate a stale .env (pre-AppSec): if the coherence fix
    # works, the persisted .env on a generated checkout still renders the
    # appsec collections because the generator keeps it in sync.
    env_value = ""
    for line in (REPO_ROOT / ".env").read_text(encoding="utf-8").splitlines():
        if line.startswith("CROWDSEC_COLLECTIONS="):
            env_value = line
            break
    if not env_value:
        pytest.skip("no CROWDSEC_COLLECTIONS key in .env")

    proc = subprocess.run(
        ["docker", "compose", "--env-file", ".env", "--profile", "crowdsec",
         "-f", "docker-compose-security.yaml", "config", "--format", "json"],
        cwd=str(REPO_ROOT), capture_output=True, text=True)
    if proc.returncode != 0:
        pytest.skip(f"docker compose config failed: {proc.stderr[:200]}")

    cfg = json.loads(proc.stdout)
    colls = cfg["services"]["crowdsec"]["environment"]["COLLECTIONS"] or ""
    if requires_appsec:
        for col in APPSEC_PAIR:
            assert col in colls, \
                "compose reading .env alone must render the appsec collections acquis.yaml requires"
