import importlib.util
import os
import subprocess
import sys
import types
from unittest.mock import patch

import pytest

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
DASHBOARD_PATH = os.path.join(REPO_ROOT, "config", "dashboard")


def _load_whitelist_modules(tmp_path, dotenv_data=None):
    """Load dashboard utils.csv_manager and blueprints.api isolated against tmp_path."""
    whitelist_csv = tmp_path / "config" / "crowdsec" / "whitelist.csv"
    whitelist_script = tmp_path / "scripts" / "crowdsec-whitelist.py"

    saved = {
        name: sys.modules.get(name)
        for name in (
            "flask",
            "extensions",
            "blueprints",
            "blueprints.auth",
            "config",
            "utils",
            "utils.csv_manager",
            "utils.system",
            "dashboard_api_wl_test",
        )
    }

    class _MockResponse:
        def __init__(self, body, status=200):
            self.json_data = body
            self.status_code = status

    def _jsonify(obj):
        return obj

    def _unpack(res):
        if isinstance(res, tuple):
            return res[0], res[1]
        return res, 200

    try:
        flask = types.ModuleType("flask")

        class _Blueprint:
            def __init__(self, *args, **kwargs):
                pass

            def route(self, *args, **kwargs):
                return lambda f: f

        flask.Blueprint = _Blueprint
        flask.request = types.SimpleNamespace(method="GET", remote_addr="203.0.113.5", _json=None)
        flask.request.get_json = lambda silent=True: flask.request._json
        flask.jsonify = _jsonify
        flask.Response = object
        sys.modules["flask"] = flask

        extensions_mod = types.ModuleType("extensions")
        extensions_mod.limiter = types.SimpleNamespace(exempt=lambda f: f)
        sys.modules["extensions"] = extensions_mod

        blueprints_pkg = types.ModuleType("blueprints")
        auth_mod = types.ModuleType("blueprints.auth")
        auth_mod.login_required = lambda f: f
        sys.modules["blueprints"] = blueprints_pkg
        sys.modules["blueprints.auth"] = auth_mod

        config_mod = types.ModuleType("config")
        config_mod.BASE_DIR = str(tmp_path)
        config_mod.DOMAINS_CSV_PATH = str(tmp_path / "domains.csv")
        config_mod.CAPTCHA_CSV_PATH = str(tmp_path / "config" / "crowdsec" / "captcha_keys.csv")
        config_mod.WHITELIST_CSV_PATH = str(whitelist_csv)
        config_mod.START_SCRIPT = ""
        config_mod.RESTART_INTERNAL_SCRIPT = ""
        config_mod.GENERATE_CONFIG_SCRIPT = ""
        config_mod.WHITELIST_SCRIPT = str(whitelist_script)
        config_mod.DASHBOARD_SUBDOMAIN = "dashboard"
        config_mod.DOMAIN = "example.com"
        config_mod.TRAEFIK_ACME_ENV_TYPE = "production"
        config_mod.ENV = {}
        config_mod.ACME_FILE = ""
        config_mod.read_dotenv = lambda: dict(dotenv_data or {})
        sys.modules["config"] = config_mod

        # Import utils.system and utils.csv_manager cleanly
        utils_pkg = types.ModuleType("utils")
        sys.modules["utils"] = utils_pkg

        sys_spec = importlib.util.spec_from_file_location(
            "utils.system", os.path.join(DASHBOARD_PATH, "utils", "system.py")
        )
        sys_mod = importlib.util.module_from_spec(sys_spec)
        sys_spec.loader.exec_module(sys_mod)
        sys.modules["utils.system"] = sys_mod

        csv_spec = importlib.util.spec_from_file_location(
            "utils.csv_manager", os.path.join(DASHBOARD_PATH, "utils", "csv_manager.py")
        )
        csv_mod = importlib.util.module_from_spec(csv_spec)
        csv_spec.loader.exec_module(csv_mod)
        sys.modules["utils.csv_manager"] = csv_mod

        api_spec = importlib.util.spec_from_file_location(
            "dashboard_api_wl_test", os.path.join(DASHBOARD_PATH, "blueprints", "api.py")
        )
        api_mod = importlib.util.module_from_spec(api_spec)
        api_spec.loader.exec_module(api_mod)
        return csv_mod, api_mod, flask, _unpack
    finally:
        for name, old in saved.items():
            if old is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = old


def test_csv_manager_whitelist_helpers(tmp_path):
    csv_mod, _, _, _ = _load_whitelist_modules(
        tmp_path, dotenv_data={"CROWDSEC_WHITELIST_IPS": "192.0.2.10, 198.51.100.5/24"}
    )

    # Validation & guardrails
    assert csv_mod.validate_whitelist_entry("203.0.113.10") == ("203.0.113.10", None)
    assert csv_mod.validate_whitelist_entry("198.51.100.9/24") == ("198.51.100.0/24", None)
    assert csv_mod.validate_whitelist_entry("2001:db8:0:0::1") == ("2001:db8::1", None)
    assert csv_mod.validate_whitelist_entry("198.51.0.0/16") == ("198.51.0.0/16", None)
    assert csv_mod.validate_whitelist_entry("2001:db8:1234::/48") == ("2001:db8:1234::/48", None)

    for bad in ("", "bad-ip", "0.0.0.0/0", "::/0", "198.51.0.0/15", "2001:db8::/47"):
        val, err = csv_mod.validate_whitelist_entry(bad, enforce_min_prefix=True)
        assert val is None and err

    # Round-trip write & read (active + disabled)
    rows = [
        {"ip": "203.0.113.10", "comment": "Office  VPN\nline2", "enabled": True},
        {"ip": "203.0.113.11", "comment": "Paused", "enabled": False},
    ]
    csv_mod.write_whitelist_csv(rows)
    wl_path = tmp_path / "config" / "crowdsec" / "whitelist.csv"
    assert (wl_path.stat().st_mode & 0o777) == 0o644

    loaded = csv_mod.read_whitelist_csv()
    assert loaded == [
        {"ip": "203.0.113.10", "comment": "Office VPN line2", "enabled": True},
        {"ip": "203.0.113.11", "comment": "Paused", "enabled": False},
    ]

    # Env whitelist & CIDR coverage
    env_entries = csv_mod.read_env_whitelist()
    assert [e["ip"] for e in env_entries] == ["192.0.2.10", "198.51.100.0/24"]
    assert csv_mod.is_ip_covered_by_entries("198.51.100.42", ["198.51.100.0/24"]) is True
    assert csv_mod.is_ip_covered_by_entries("192.0.2.10", ["192.0.2.10"]) is True
    assert csv_mod.is_ip_covered_by_entries("203.0.113.99", ["198.51.100.0/24"]) is False


def test_api_whitelist_get_and_post_validation_and_apply(tmp_path):
    csv_mod, api_mod, flask, unpack = _load_whitelist_modules(
        tmp_path, dotenv_data={"CROWDSEC_WHITELIST_IPS": "192.0.2.10"}
    )
    csv_mod.write_whitelist_csv([{"ip": "203.0.113.1", "comment": "Existing", "enabled": True}])

    # 1. GET returns CSV, .env, built-ins, and client IP coverage
    flask.request.method = "GET"
    flask.request.remote_addr = "203.0.113.1"
    body, status = unpack(api_mod.api_whitelist())
    assert status == 200
    assert body["client_ip"] == "203.0.113.1"
    assert body["client_ip_covered"] is True
    assert [e["ip"] for e in body["entries"]] == ["203.0.113.1"]
    assert [e["ip"] for e in body["env_entries"]] == ["192.0.2.10"]
    assert any(b["ip"] == "10.0.0.0/8" for b in body["builtin_entries"])

    # 2. POST rejects invalid, /0, /8, /32 IPv6, duplicate (/32 equiv), built-in, and .env collisions
    flask.request.method = "POST"
    flask.request._json = [
        {"ip": "not-an-ip", "comment": "", "enabled": True},
        {"ip": "0.0.0.0/0", "comment": "", "enabled": True},
        {"ip": "45.0.0.0/8", "comment": "", "enabled": True},
        {"ip": "2001:db8::/32", "comment": "", "enabled": True},
        {"ip": "127.0.0.1", "comment": "", "enabled": True},
        {"ip": "192.0.2.10", "comment": "", "enabled": True},
        {"ip": "203.0.113.2", "comment": "one", "enabled": True},
        {"ip": "203.0.113.2/32", "comment": "dup", "enabled": True},
    ]
    err_body, err_status = unpack(api_mod.api_whitelist())
    assert err_status == 400
    assert len(err_body["errors"]) == 7

    # 3. POST valid change writes CSV and calls sync --apply --added with ONLY newly enabled IPs
    flask.request._json = [
        {"ip": "203.0.113.1", "comment": "Existing", "enabled": True},
        {"ip": "203.0.113.99", "comment": "New Client", "enabled": True},
        {"ip": "203.0.113.100", "comment": "Paused IP", "enabled": False},
    ]
    flask.request.remote_addr = "203.0.113.99"

    with patch.object(
        api_mod.subprocess,
        "run",
        return_value=subprocess.CompletedProcess(args=[], returncode=0, stdout="✅ CrowdSec reloaded\n", stderr=""),
    ) as mock_run:
        ok_body, ok_status = unpack(api_mod.api_whitelist())

    assert ok_status == 200
    assert ok_body["status"] == "success"
    assert ok_body["client_ip_covered"] is True
    assert len(ok_body["entries"]) == 3
    called_cmd = mock_run.call_args[0][0]
    assert "sync" in called_cmd and "--apply" in called_cmd
    added_idx = called_cmd.index("--added")
    # 203.0.113.1 was already enabled; 203.0.113.100 is disabled -> only 203.0.113.99 passed
    assert called_cmd[added_idx + 1] == "203.0.113.99"

    # 4. Lock contention returns 409 Conflict without overwriting CSV
    with patch.object(api_mod, "_acquire_restart_lock", return_value=None):
        busy_body, busy_status = unpack(api_mod.api_whitelist())
    assert busy_status == 409
    assert "in progress" in busy_body["message"].lower()


def test_api_whitelist_builtin_containment_and_existing_wide_cidr_preserved(tmp_path):
    csv_mod, api_mod, flask, unpack = _load_whitelist_modules(
        tmp_path, dotenv_data={"CROWDSEC_WHITELIST_IPS": "192.0.2.10"}
    )
    # Pre-existing wide CIDR added via CLI must remain saveable if unchanged
    csv_mod.write_whitelist_csv([{"ip": "100.64.0.0/10", "comment": "CGNAT CLI", "enabled": True}])

    flask.request.method = "GET"
    flask.request.remote_addr = "100.64.5.10"
    get_body, get_status = unpack(api_mod.api_whitelist())
    assert get_status == 200
    assert get_body["client_ip_covered"] is True
    assert get_body["client_ip_covered_readonly"] is False

    # 1. Built-in subnet containment & non-canonical .env collision keep raw_ip bracket tag
    flask.request.method = "POST"
    flask.request._json = [
        {"ip": "100.64.0.0/10", "comment": "CGNAT CLI", "enabled": True},
        {"ip": "192.168.1.50", "comment": "", "enabled": True},
        {"ip": "192.0.2.10/32", "comment": "", "enabled": True},
        {"ip": "45.0.0.0/8", "comment": "Too wide new", "enabled": True},
    ]
    err_body, err_status = unpack(api_mod.api_whitelist())
    assert err_status == 400
    assert any(e.startswith("[192.168.1.50]") and "built-in" in e.lower() for e in err_body["errors"])
    assert any(e.startswith("[192.0.2.10/32]") and ".env" in e for e in err_body["errors"])
    assert any(e.startswith("[45.0.0.0/8]") and "/16" in e for e in err_body["errors"])

    # 2. Saving a new valid IP alongside the pre-existing 100.64.0.0/10 succeeds
    flask.request._json = [
        {"ip": "100.64.0.0/10", "comment": "Updated comment", "enabled": True},
        {"ip": "203.0.113.55", "comment": "New valid", "enabled": True},
    ]
    with patch.object(
        api_mod.subprocess,
        "run",
        return_value=subprocess.CompletedProcess(args=[], returncode=0, stdout="ok", stderr=""),
    ):
        ok_body, ok_status = unpack(api_mod.api_whitelist())
    assert ok_status == 200
    assert [e["ip"] for e in ok_body["entries"]] == ["100.64.0.0/10", "203.0.113.55"]
