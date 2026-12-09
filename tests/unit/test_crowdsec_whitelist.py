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

    for bad in ("", "999.1.1.1", "not-an-ip", "0.0.0.0/0", "::/0"):
        with pytest.raises(ValueError):
            mod.validate_entry(bad)


def test_cli_add_list_remove_preserves_env_inode_and_writes_yaml(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text(
        "DOMAIN=example.com\n"
        "CROWDSEC_ENABLE=true\n"
        "CROWDSEC_WHITELIST_IPS=\n"
        "SECRET_TOKEN=keep-me\n",
        encoding="utf-8",
    )
    os.chmod(env_file, 0o600)
    inode_before = env_file.stat().st_ino

    # 1. Add IP + CIDR + duplicate + built-in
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
        ],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
    )
    assert res_add.returncode == 0, res_add.stderr
    assert env_file.stat().st_ino == inode_before
    assert (env_file.stat().st_mode & 0o777) == 0o600

    env_text = env_file.read_text(encoding="utf-8")
    assert "CROWDSEC_WHITELIST_IPS=203.0.113.10,198.51.100.0/24" in env_text
    assert "SECRET_TOKEN=keep-me" in env_text

    wl_yaml = tmp_path / "config" / "crowdsec" / "parsers" / "ip-whitelist.yaml"
    assert wl_yaml.exists()
    assert (wl_yaml.stat().st_mode & 0o777) == 0o644
    parsed = yaml.safe_load(wl_yaml.read_text(encoding="utf-8"))
    assert parsed["whitelist"]["ip"] == ["127.0.0.1", "203.0.113.10"]
    assert "198.51.100.0/24" in parsed["whitelist"]["cidr"]
    assert "10.0.0.0/8" in parsed["whitelist"]["cidr"]

    # 2. List
    res_list = subprocess.run(
        [sys.executable, str(SCRIPT_PATH), "list"],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
    )
    assert res_list.returncode == 0
    assert "[1] 203.0.113.10" in res_list.stdout
    assert "[2] 198.51.100.0/24" in res_list.stdout

    # 3. Attempting to remove built-in range fails gracefully without modifying files
    res_builtin = subprocess.run(
        [sys.executable, str(SCRIPT_PATH), "--no-apply", "remove", "10.0.0.0/8"],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
    )
    assert res_builtin.returncode == 1
    assert "CROWDSEC_WHITELIST_IPS=203.0.113.10,198.51.100.0/24" in env_file.read_text(encoding="utf-8")

    # 4. Remove custom IP
    res_rm = subprocess.run(
        [sys.executable, str(SCRIPT_PATH), "--no-apply", "remove", "203.0.113.10"],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
    )
    assert res_rm.returncode == 0, res_rm.stderr
    assert env_file.stat().st_ino == inode_before
    assert "CROWDSEC_WHITELIST_IPS=198.51.100.0/24" in env_file.read_text(encoding="utf-8")
    parsed_after = yaml.safe_load(wl_yaml.read_text(encoding="utf-8"))
    assert parsed_after["whitelist"]["ip"] == ["127.0.0.1"]
    assert "198.51.100.0/24" in parsed_after["whitelist"]["cidr"]


def test_interactive_add_and_remove_via_stdin(tmp_path):
    mod = _load_module()
    env_file = tmp_path / ".env"
    env_file.write_text("CROWDSEC_ENABLE=true\nCROWDSEC_WHITELIST_IPS=\n", encoding="utf-8")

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
    assert "CROWDSEC_WHITELIST_IPS=\n" in env_file.read_text(encoding="utf-8")
