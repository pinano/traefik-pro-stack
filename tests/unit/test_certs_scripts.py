import base64
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
INSPECT_SCRIPT = REPO_ROOT / "scripts" / "inspect-certs.py"
PRUNE_SCRIPT = REPO_ROOT / "scripts" / "prune-certs.py"


def _make_cert_b64(tmp_path: Path, name: str, domains: list[str], days: int) -> str:
    key_path = tmp_path / f"{name}.key"
    cert_path = tmp_path / f"{name}.crt"
    san = ",".join(f"DNS:{d}" for d in domains)
    res = subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "ec",
            "-pkeyopt",
            "ec_paramgen_curve:prime256v1",
            "-nodes",
            "-keyout",
            str(key_path),
            "-out",
            str(cert_path),
            "-subj",
            f"/CN={domains[0]}",
            "-addext",
            f"subjectAltName={san}",
            "-days",
            str(days),
        ],
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0, f"openssl failed: {res.stderr}"
    return base64.b64encode(cert_path.read_bytes()).decode("ascii")


def test_inspect_and_prune_certs_dry_run_and_force(tmp_path):
    if not shutil.which("openssl"):
        pytest.skip("openssl not available")

    certs_tmp = tmp_path / "gen_certs"
    certs_tmp.mkdir()
    acme_dir = tmp_path / "config" / "traefik"
    acme_dir.mkdir(parents=True)

    (tmp_path / ".env").write_text(
        "DOMAIN=example.com\nDASHBOARD_SUBDOMAIN=dashboard\n",
        encoding="utf-8",
    )
    (tmp_path / "domains.csv").write_text(
        "# domain, redirection, service_name\n"
        "app.example.com,,web-app,,,,\n",
        encoding="utf-8",
    )

    cert_active = _make_cert_b64(certs_tmp, "active", ["app.example.com", "dashboard.example.com"], days=60)
    cert_superseded = _make_cert_b64(certs_tmp, "older", ["app.example.com"], days=10)
    cert_obsolete = _make_cert_b64(certs_tmp, "obsolete", ["removed.example.com"], days=60)

    acme_data = {
        "le": {
            "Account": {},
            "Certificates": [
                {"domain": {"main": "app.example.com", "sans": ["dashboard.example.com"]}, "certificate": cert_active, "key": ""},
                {"domain": {"main": "app.example.com"}, "certificate": cert_superseded, "key": ""},
                {"domain": {"main": "removed.example.com"}, "certificate": cert_obsolete, "key": ""},
            ],
        }
    }
    acme_file = acme_dir / "acme.json"
    acme_file.write_text(json.dumps(acme_data), encoding="utf-8")
    os.chmod(acme_file, 0o644)

    env = dict(os.environ)
    env.update({"DOMAIN": "example.com", "DASHBOARD_SUBDOMAIN": "dashboard"})

    # 1. inspect-certs.py lists active certificate cleanly
    res_inspect = subprocess.run(
        [sys.executable, str(INSPECT_SCRIPT)],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
    )
    assert res_inspect.returncode == 0, res_inspect.stderr
    assert "app.example.com" in res_inspect.stdout

    # 2. prune-certs.py dry-run leaves acme.json untouched
    res_dry = subprocess.run(
        [sys.executable, str(PRUNE_SCRIPT)],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
    )
    assert res_dry.returncode == 0, res_dry.stderr
    assert "DRY RUN" in res_dry.stdout
    assert len(json.loads(acme_file.read_text(encoding="utf-8"))["le"]["Certificates"]) == 3

    # 3. prune-certs.py --force removes superseded + obsolete certs, creates backup, enforces 0600
    res_force = subprocess.run(
        [sys.executable, str(PRUNE_SCRIPT), "--force"],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
    )
    assert res_force.returncode == 0, res_force.stderr
    assert (acme_file.stat().st_mode & 0o777) == 0o600
    assert len(list(acme_dir.glob("acme.json.*.bak"))) == 1

    kept = json.loads(acme_file.read_text(encoding="utf-8"))["le"]["Certificates"]
    assert len(kept) == 1
    assert kept[0]["domain"]["main"] == "app.example.com"
    assert kept[0]["certificate"] == cert_active
