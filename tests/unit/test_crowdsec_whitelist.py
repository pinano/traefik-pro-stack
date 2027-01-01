import importlib.util
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT_PATH = REPO_ROOT / "scripts" / "crowdsec-whitelist.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("crowdsec_whitelist", SCRIPT_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_validate_entry_ipv4_ipv6_cidr_and_rejections():
    mod = _load_module()

    assert mod.validate_entry("203.0.113.10") == ("203.0.113.10", False)
    assert mod.validate_entry(" '203.0.113.10' ") == ("203.0.113.10", False)
    assert mod.validate_entry("2001:db8:0:0::1") == ("2001:db8::1", True)
    assert mod.validate_entry("198.51.100.5/24") == ("198.51.100.0/24", True)
    assert mod.validate_entry("198.51.100.0/24") == ("198.51.100.0/24", False)

    # Prefix guardrails when enforce_min_prefix=True
    assert mod.validate_entry("198.51.0.0/16", enforce_min_prefix=True) == ("198.51.0.0/16", False)
    assert mod.validate_entry("2001:db8:abcd::/48", enforce_min_prefix=True) == ("2001:db8:abcd::/48", False)
    with pytest.raises(ValueError, match="/16"):
        mod.validate_entry("198.51.0.0/15", enforce_min_prefix=True)
    with pytest.raises(ValueError, match="/48"):
        mod.validate_entry("2001:db8::/47", enforce_min_prefix=True)

    for bad in ("", "999.1.1.1", "not-an-ip", "0.0.0.0/0", "::/0"):
        with pytest.raises(ValueError):
            mod.validate_entry(bad)


def test_cli_add_list_remove_uses_csv_keeps_env_readonly_and_writes_yaml(tmp_path):
    env_file = tmp_path / ".env"
    original_env = (
        "DOMAIN=example.com\n"
        "CROWDSEC_ENABLED=true\n"
        "CROWDSEC_WHITELIST_IPS=192.0.2.50\n"
        "SECRET_TOKEN=keep-me\n"
    )
    env_file.write_text(original_env, encoding="utf-8")
    os.chmod(env_file, 0o600)
    inode_before = env_file.stat().st_ino

    # 1. Add IP + comment + CIDR + duplicate + built-in + .env entry
    res_add = subprocess.run(
        [
            sys.executable,
            str(SCRIPT_PATH),
            "--no-apply",
            "add",
            "203.0.113.10",
            "198.51.100.7/24",
            "203.0.113.10",
            "127.0.0.1",
            "192.0.2.50",
            "--comment",
            "Office VPN",
        ],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
    )
    assert res_add.returncode == 0, res_add.stderr

    # .env must never be touched
    assert env_file.stat().st_ino == inode_before
    assert (env_file.stat().st_mode & 0o777) == 0o600
    assert env_file.read_text(encoding="utf-8") == original_env

    # whitelist.csv should contain the newly added entries
    wl_csv = tmp_path / "config" / "crowdsec" / "whitelist.csv"
    assert wl_csv.exists()
    assert (wl_csv.stat().st_mode & 0o777) == 0o644
    csv_text = wl_csv.read_text(encoding="utf-8")
    assert "203.0.113.10,Office VPN" in csv_text
    assert "198.51.100.0/24,Office VPN" in csv_text

    # ip-whitelist.yaml merges built-in + whitelist.csv + .env
    wl_yaml = tmp_path / "config" / "crowdsec" / "s02-enrich" / "ip-whitelist.yaml"
    assert wl_yaml.exists()
    assert (wl_yaml.stat().st_mode & 0o777) == 0o644
    parsed = yaml.safe_load(wl_yaml.read_text(encoding="utf-8"))
    assert parsed["whitelist"]["ip"] == ["127.0.0.1", "203.0.113.10", "192.0.2.50"]
    assert "198.51.100.0/24" in parsed["whitelist"]["cidr"]
    assert "10.0.0.0/8" in parsed["whitelist"]["cidr"]

    # 2. List shows both .env (read-only) and whitelist.csv entries
    res_list = subprocess.run(
        [sys.executable, str(SCRIPT_PATH), "list"],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
    )
    assert res_list.returncode == 0
    assert "192.0.2.50" in res_list.stdout
    assert "[1] 203.0.113.10" in res_list.stdout
    assert "# Office VPN" in res_list.stdout
    assert "[2] 198.51.100.0/24" in res_list.stdout

    # 3. Attempting to remove built-in or .env-only entry fails cleanly without modifying files
    res_builtin = subprocess.run(
        [sys.executable, str(SCRIPT_PATH), "--no-apply", "remove", "10.0.0.0/8"],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
    )
    assert res_builtin.returncode == 1

    res_env_only = subprocess.run(
        [sys.executable, str(SCRIPT_PATH), "--no-apply", "remove", "192.0.2.50"],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
    )
    assert res_env_only.returncode == 1
    assert "CROWDSEC_WHITELIST_IPS" in res_env_only.stdout

    # 4. Remove CSV IP
    res_rm = subprocess.run(
        [sys.executable, str(SCRIPT_PATH), "--no-apply", "remove", "203.0.113.10"],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
    )
    assert res_rm.returncode == 0, res_rm.stderr
    assert "203.0.113.10" not in wl_csv.read_text(encoding="utf-8")
    parsed_after = yaml.safe_load(wl_yaml.read_text(encoding="utf-8"))
    assert parsed_after["whitelist"]["ip"] == ["127.0.0.1", "192.0.2.50"]
    assert "198.51.100.0/24" in parsed_after["whitelist"]["cidr"]


def test_disabled_csv_rows_excluded_from_yaml_and_sync_works(tmp_path):
    (tmp_path / ".env").write_text("CROWDSEC_ENABLED=true\n", encoding="utf-8")
    wl_csv = tmp_path / "config" / "crowdsec" / "whitelist.csv"
    wl_csv.parent.mkdir(parents=True)
    wl_csv.write_text(
        "# ip_or_cidr, comment\n"
        "203.0.113.20,Active Office\n"
        "# 203.0.113.21,Paused Temp IP\n",
        encoding="utf-8",
    )

    res_sync = subprocess.run(
        [sys.executable, str(SCRIPT_PATH), "sync"],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
    )
    assert res_sync.returncode == 0, res_sync.stderr
    wl_yaml = tmp_path / "config" / "crowdsec" / "s02-enrich" / "ip-whitelist.yaml"
    parsed = yaml.safe_load(wl_yaml.read_text(encoding="utf-8"))
    assert "203.0.113.20" in parsed["whitelist"]["ip"]
    assert "203.0.113.21" not in parsed["whitelist"]["ip"]


def test_interactive_add_and_remove_via_stdin(tmp_path):
    mod = _load_module()
    env_file = tmp_path / ".env"
    env_file.write_text("CROWDSEC_ENABLED=true\nCROWDSEC_WHITELIST_IPS=\n", encoding="utf-8")

    old_cwd = os.getcwd()
    try:
        os.chdir(tmp_path)
        inputs = iter(["a", "203.0.113.55", "r", "1", "q"])
        mod.input = lambda prompt="": next(inputs)
        rc = mod.cmd_interactive(tmp_path, no_apply=True)
    finally:
        if hasattr(mod, "input"):
            delattr(mod, "input")
        os.chdir(old_cwd)

    assert rc == 0
    rows = mod.read_whitelist_csv(tmp_path / "config" / "crowdsec" / "whitelist.csv")
    assert rows == []


def test_makefile_crowdsec_whitelist_supports_comment_var():
    res = subprocess.run(
        [
            "make",
            "-n",
            "CROWDSEC_ENABLED=true",
            "crowdsec-whitelist",
            "add",
            "203.0.113.10",
            "COMMENT=Office VPN",
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0, res.stderr
    assert "scripts/crowdsec-whitelist.py add 203.0.113.10 --comment 'Office VPN'" in res.stdout


def test_builtin_subnet_containment_and_resilient_unban(tmp_path):
    from unittest.mock import patch

    mod = _load_module()
    (tmp_path / ".env").write_text("CROWDSEC_ENABLED=true\nPROJECT_NAME=stack\n", encoding="utf-8")

    # 1. Built-in subnet containment prevents redundant entries in whitelist.csv
    assert mod.is_covered_by_builtin("192.168.1.50") is True
    assert mod.is_covered_by_builtin("10.10.0.0/24") is True
    assert mod.is_covered_by_builtin("203.0.113.50") is False

    rc = mod.cmd_add(tmp_path, ["192.168.1.50", "10.10.0.0/24"], no_apply=True)
    assert rc == 0
    assert not (tmp_path / "config" / "crowdsec" / "whitelist.csv").exists()

    # 2. Timeout in cscli decisions delete logs a warning instead of aborting,
    #    and all non-CIDR Valkey DEL keys are batched into one docker exec call.
    calls = []

    def _fake_run(cmd, **kwargs):
        calls.append(cmd)
        if "cscli" in cmd:
            raise subprocess.TimeoutExpired(cmd, timeout=10)
        return subprocess.CompletedProcess(cmd, returncode=0, stdout="", stderr="")

    with patch.object(mod, "_find_container", side_effect=["cs-id", "redis-id"]), \
         patch.object(mod, "_reload_crowdsec", return_value=True), \
         patch.object(mod.subprocess, "run", side_effect=_fake_run):
        rc_sync = mod.sync_and_apply(
            tmp_path,
            apply_live=True,
            added_entries=["203.0.113.10", "203.0.113.11", "198.51.100.0/24"],
        )

    assert rc_sync == 0
    valkey_calls = [c for c in calls if "valkey-cli" in c]
    assert len(valkey_calls) == 1
    assert valkey_calls[0][-5:] == [
        "DEL",
        "203.0.113.10",
        "203.0.113.10_captcha",
        "203.0.113.11",
        "203.0.113.11_captcha",
    ]
