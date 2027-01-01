import os
import shutil
import subprocess
import tarfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_03_config_generator_acquis_profiles_and_scenario_cleanup(tmp_path):
    cs_dir = tmp_path / "config" / "crowdsec"
    (cs_dir / "scenarios").mkdir(parents=True)

    shutil.copy2(REPO_ROOT / "config" / "crowdsec" / "acquis-base.yaml", cs_dir / "acquis-base.yaml")
    shutil.copy2(REPO_ROOT / "config" / "crowdsec" / "profiles-base.yaml", cs_dir / "profiles-base.yaml")
    shutil.copy2(REPO_ROOT / "config" / "crowdsec" / "captcha_keys.csv.dist", cs_dir / "captcha_keys.csv.dist")

    # Orphan from a host that deployed the removed custom/traefik-flood-429
    # scenario: the generator must delete it so a CrowdSec restart unloads it.
    (cs_dir / "scenarios" / "traefik-flood-429.yaml").write_text(
        "type: leaky\nname: custom/traefik-flood-429\n", encoding="utf-8"
    )

    # Case A: AppSec + active CAPTCHA entry
    (cs_dir / "captcha_keys.csv").write_text(
        "# root_domain, provider, site_key, secret_key\n"
        "example.com, turnstile, 0x4AAAAA, 0x4BBBBB\n",
        encoding="utf-8",
    )
    env_a = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "CROWDSEC_ENABLED": "true",
        "CROWDSEC_APPSEC_ENABLED": "true",
        "CROWDSEC_COLLECTIONS": "crowdsecurity/traefik",
        "PROJECT_NAME": "stack",
    }
    res_a = subprocess.run(
        ["/bin/bash", "-c", f"source '{REPO_ROOT / 'scripts' / 'init.d' / '03-config-generator.sh'}'"],
        cwd=str(tmp_path),
        env=env_a,
        capture_output=True,
        text=True,
    )
    assert res_a.returncode == 0, res_a.stderr
    assert "traefikAppSec" in (cs_dir / "acquis.yaml").read_text(encoding="utf-8")
    assert "name: captcha_remediation" in (cs_dir / "profiles.yaml").read_text(encoding="utf-8")
    assert "traefik-flood-429" not in (cs_dir / "profiles.yaml").read_text(encoding="utf-8")
    assert not (cs_dir / "scenarios" / "traefik-flood-429.yaml").exists()

    # Case B: AppSec off + commented-only CAPTCHA CSV
    (cs_dir / "captcha_keys.csv").write_text(
        "# root_domain, provider, site_key, secret_key\n"
        "# example.com, turnstile, 0x4AAAAA, 0x4BBBBB\n",
        encoding="utf-8",
    )
    env_b = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "CROWDSEC_ENABLED": "true",
        "CROWDSEC_APPSEC_ENABLED": "false",
        "CROWDSEC_COLLECTIONS": "crowdsecurity/traefik",
        "PROJECT_NAME": "stack",
    }
    res_b = subprocess.run(
        ["/bin/bash", "-c", f"source '{REPO_ROOT / 'scripts' / 'init.d' / '03-config-generator.sh'}'"],
        cwd=str(tmp_path),
        env=env_b,
        capture_output=True,
        text=True,
    )
    assert res_b.returncode == 0, res_b.stderr
    assert "traefikAppSec" not in (cs_dir / "acquis.yaml").read_text(encoding="utf-8")
    assert "name: captcha_remediation" not in (cs_dir / "profiles.yaml").read_text(encoding="utf-8")
    assert not (cs_dir / "scenarios" / "traefik-flood-429.yaml").exists()


def test_backup_and_restore_roundtrip_and_permissions(tmp_path):
    (tmp_path / "config" / "crowdsec").mkdir(parents=True)
    (tmp_path / "config" / "traefik" / "dynamic-config").mkdir(parents=True)

    (tmp_path / ".env").write_text("DOMAIN=example.com\nSECRET=123\n", encoding="utf-8")
    (tmp_path / "config" / "domains.csv").write_text("app.example.com,,web,,,,\n", encoding="utf-8")
    (tmp_path / "config" / "crowdsec" / "whitelist.csv").write_text("203.0.113.10,Office\n", encoding="utf-8")
    (tmp_path / "config" / "crowdsec" / "captcha_keys.csv").write_text("example.com,turnstile,k,s\n", encoding="utf-8")
    (tmp_path / "config" / "traefik" / "acme.json").write_text("{}\n", encoding="utf-8")
    (tmp_path / "config" / "traefik" / "acme.json.20260101.bak").write_text("{}\n", encoding="utf-8")
    (tmp_path / "config" / "traefik" / "dynamic-config" / "routers-generated.yaml").write_text("http: {}\n", encoding="utf-8")

    # Broaden perms before backup so restore.sh must tighten them back to 0600
    for sensitive in (
        tmp_path / ".env",
        tmp_path / "config" / "traefik" / "acme.json",
        tmp_path / "config" / "crowdsec" / "captcha_keys.csv",
    ):
        os.chmod(sensitive, 0o644)

    res_bak = subprocess.run(
        ["/bin/bash", str(REPO_ROOT / "scripts" / "backup-traefik-stack.sh")],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
    )
    assert res_bak.returncode == 0, res_bak.stderr

    archives = list((tmp_path / "backups").glob("traefik-stack_*.tar.gz"))
    assert len(archives) == 1
    archive = archives[0]

    with tarfile.open(archive, "r:gz") as tf:
        names = [m.name.removeprefix("./") for m in tf.getmembers()]
    assert ".env" in names
    assert "config/domains.csv" in names
    assert "config/crowdsec/whitelist.csv" in names
    assert "config/crowdsec/captcha_keys.csv" in names
    assert "config/traefik/acme.json" in names
    assert "config/traefik/acme.json.20260101.bak" not in names
    assert "config/traefik/dynamic-config/routers-generated.yaml" not in names

    # Remove whitelist.csv, then restore and confirm file + 0600 modes
    (tmp_path / "config" / "crowdsec" / "whitelist.csv").unlink()
    res_res = subprocess.run(
        ["/bin/bash", str(REPO_ROOT / "scripts" / "restore.sh"), str(archive)],
        cwd=str(tmp_path),
        input="y\n",
        capture_output=True,
        text=True,
    )
    assert res_res.returncode == 0, res_res.stderr
    assert (tmp_path / "config" / "crowdsec" / "whitelist.csv").read_text(encoding="utf-8") == "203.0.113.10,Office\n"
    assert ((tmp_path / ".env").stat().st_mode & 0o777) == 0o600
    assert ((tmp_path / "config" / "traefik" / "acme.json").stat().st_mode & 0o777) == 0o600
    assert ((tmp_path / "config" / "crowdsec" / "captcha_keys.csv").stat().st_mode & 0o777) == 0o600
