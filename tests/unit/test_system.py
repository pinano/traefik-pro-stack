import pytest
from unittest.mock import patch, mock_open
import sys
import os

# Add dashboard path to sys.path so we can import utils.system
DASHBOARD_PATH = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..', 'config', 'dashboard'))
if DASHBOARD_PATH not in sys.path:
    sys.path.insert(0, DASHBOARD_PATH)

from utils.system import _extract_hostname, is_localhost_domain, resolve_domain, check_host_file


def test_extract_hostname():
    assert _extract_hostname("https://example.com") == "example.com"
    assert _extract_hostname("http://example.com/path/to/resource") == "example.com"
    assert _extract_hostname("https://sub.domain.com:8443/test") == "sub.domain.com"
    assert _extract_hostname("//example.com/foo") == "example.com"
    assert _extract_hostname("bare-domain.org") == "bare-domain.org"
    assert _extract_hostname("https://shop.example.com/checkout?id=123&token=abc") == "shop.example.com"
    assert _extract_hostname("https://example.com/docs#installation") == "example.com"
    assert _extract_hostname("http://user:pass@example.com/secret") == "example.com"
    assert _extract_hostname("http://192.168.1.50:8080/api") == "192.168.1.50"
    assert _extract_hostname("   https://example.com/spaces   ") == "example.com"
    assert _extract_hostname("") == ""
    assert _extract_hostname(None) == ""


def test_resolve_domain_url_handling():
    with patch("socket.gethostbyname") as mock_gethost:
        mock_gethost.return_value = "93.184.216.34"
        
        # Test full URL with protocol and path
        ip = resolve_domain("https://example.com/my-page")
        assert ip == "93.184.216.34"
        mock_gethost.assert_called_with("example.com")
        
        # Test bare domain
        ip2 = resolve_domain("example.com")
        assert ip2 == "93.184.216.34"
        mock_gethost.assert_called_with("example.com")
        
        # Test empty domain
        assert resolve_domain("") is None
        assert resolve_domain(None) is None


def test_check_host_file_url_handling():
    mock_hosts_content = "127.0.0.1 localhost example.com\n"
    with patch("os.path.exists", return_value=True), \
         patch("builtins.open", mock_open(read_data=mock_hosts_content)):
        
        assert check_host_file("https://example.com/some/path") is True
        assert check_host_file("example.com") is True
        assert check_host_file("https://notfound.com") is False


def test_is_localhost_domain():
    assert is_localhost_domain("localhost") is True
    assert is_localhost_domain("app.localhost") is True
    assert is_localhost_domain("evadoc.ule.localhost") is True
    assert is_localhost_domain("https://app.localhost/foo") is True
    assert is_localhost_domain("APP.LOCALHOST.") is True
    assert is_localhost_domain("notlocalhost.com") is False
    assert is_localhost_domain("mylocalhost") is False
    assert is_localhost_domain("") is False
    assert is_localhost_domain(None) is False


def _load_api_module():
    import importlib.util
    import types

    api_path = os.path.join(DASHBOARD_PATH, "blueprints", "api.py")
    saved = {
        name: sys.modules.get(name)
        for name in ("flask", "extensions", "blueprints", "blueprints.auth", "config", "dashboard_api_under_test")
    }
    try:
        flask = types.ModuleType("flask")

        class _Blueprint:
            def __init__(self, *args, **kwargs):
                pass

            def route(self, *args, **kwargs):
                return lambda f: f

        flask.Blueprint = _Blueprint
        flask.request = types.SimpleNamespace()
        flask.jsonify = lambda obj: obj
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
        config_mod.BASE_DIR = ""
        config_mod.GENERATE_CONFIG_SCRIPT = ""
        config_mod.RESTART_INTERNAL_SCRIPT = ""
        config_mod.WHITELIST_SCRIPT = ""
        config_mod.DASHBOARD_SUBDOMAIN = "dashboard"
        config_mod.DOMAIN = "localhost"
        config_mod.TRAEFIK_ACME_ENV_TYPE = "local"
        config_mod.DOMAINS_CSV_PATH = ""
        config_mod.CAPTCHA_CSV_PATH = ""
        config_mod.WHITELIST_CSV_PATH = ""
        config_mod.ENV = {}
        config_mod.ACME_FILE = ""
        config_mod.read_dotenv = lambda: {}
        sys.modules["config"] = config_mod

        spec = importlib.util.spec_from_file_location("dashboard_api_under_test", api_path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    finally:
        for name, old in saved.items():
            if old is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = old


def test_local_mode_auto_validates_localhost_domains():
    api = _load_api_module()

    with patch.object(api, "TRAEFIK_ACME_ENV_TYPE", "local"), \
         patch.object(api, "DASHBOARD_SUBDOMAIN", "dashboard"), \
         patch.object(api, "DOMAIN", "localhost"), \
         patch.object(api, "resolve_domain", return_value=None), \
         patch.object(api, "check_host_file", return_value=False):

        expected_ip, err = api._resolve_expected_ip()
        assert expected_ip == "127.0.0.1"
        assert err is None

        res = api._check_single_domain(
            {
                "domain": "app.localhost",
                "redirection": "www.app.localhost",
                "service_name": "web-app",
                "anubis_subdomain": "auth",
            },
            expected_ip,
            ["web-app"],
        )
        assert res["status"] == "match"
        assert res["domain"]["status"] == "match"
        assert res["redirection"]["status"] == "match"
        assert res["anubis"]["status"] == "match"
        assert res["service"]["status"] == "found"


def test_local_mode_non_localhost_uses_hosts_fallback_and_prod_stays_strict():
    api = _load_api_module()

    # In local mode, non-.localhost domain uses /etc/hosts fallback
    with patch.object(api, "TRAEFIK_ACME_ENV_TYPE", "local"), \
         patch.object(api, "resolve_domain", return_value=None), \
         patch.object(api, "check_host_file", return_value=True):
        res_hosts = api._check_single_domain(
            {
                "domain": "app.test",
                "redirection": "www.app.test",
                "service_name": "web-app",
                "anubis_subdomain": "auth",
            },
            "127.0.0.1",
            ["web-app"],
        )
        assert res_hosts["status"] == "match"
        assert res_hosts["domain"]["status"] == "match"
        assert res_hosts["redirection"]["status"] == "match"
        assert res_hosts["anubis"]["status"] == "match"

    # In local mode, missing from both DNS and /etc/hosts still fails
    with patch.object(api, "TRAEFIK_ACME_ENV_TYPE", "local"), \
         patch.object(api, "resolve_domain", return_value=None), \
         patch.object(api, "check_host_file", return_value=False):
        res_missing = api._check_single_domain(
            {"domain": "app.test", "redirection": "", "service_name": "web-app", "anubis_subdomain": ""},
            "127.0.0.1",
            ["web-app"],
        )
        assert res_missing["status"] == "mismatch"
        assert res_missing["domain"] == {"status": "error", "message": "Resolution failed"}

    # In production mode, *.localhost is NOT auto-validated when DNS fails
    with patch.object(api, "TRAEFIK_ACME_ENV_TYPE", "production"), \
         patch.object(api, "resolve_domain", return_value=None), \
         patch.object(api, "check_host_file", return_value=True):
        res_prod = api._check_single_domain(
            {"domain": "app.localhost", "redirection": "", "service_name": "web-app", "anubis_subdomain": ""},
            "1.2.3.4",
            ["web-app"],
        )
        assert res_prod["status"] == "mismatch"
        assert res_prod["domain"] == {"status": "error", "message": "Resolution failed"}
