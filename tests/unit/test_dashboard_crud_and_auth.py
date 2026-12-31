import importlib.util
import os
import sys
import types
from unittest.mock import patch

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
DASHBOARD_PATH = os.path.join(REPO_ROOT, "config", "dashboard")


def _load_dashboard_modules(tmp_path, dotenv_data=None):
    saved_modules = {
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
            "dashboard_api_crud_test",
            "dashboard_auth_crud_test",
        )
    }
    saved_env = {
        k: os.environ.get(k)
        for k in ("DASHBOARD_ADMIN_USER", "DASHBOARD_ADMIN_PASSWORD", "TRAEFIK_ACME_ENV_TYPE")
    }

    class _Session(dict):
        permanent = False

    session_store = _Session()
    os.environ["DASHBOARD_ADMIN_USER"] = "admin"
    os.environ["DASHBOARD_ADMIN_PASSWORD"] = "super-strong-test-password"
    os.environ["TRAEFIK_ACME_ENV_TYPE"] = "production"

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

            def before_app_request(self, f):
                return f

            def app_context_processor(self, f):
                return f

        flask.Blueprint = _Blueprint
        flask.session = session_store
        flask.request = types.SimpleNamespace(
            method="GET",
            path="/dm-api/domains",
            endpoint="api.api_domains",
            headers={},
            form={},
            args={},
            referrer="",
            remote_addr="127.0.0.1",
            json=None,
        )
        flask.request.get_json = lambda silent=True: flask.request.json
        flask.jsonify = _jsonify
        flask.redirect = lambda loc: {"_redirect": loc}
        flask.url_for = lambda endpoint, **kw: f"/{endpoint.split('.')[-1]}" + (
            f"?next={kw['next']}" if "next" in kw else ""
        )
        flask.render_template = lambda tpl, **kw: {"_template": tpl, **kw}
        flask.current_app = types.SimpleNamespace()

        class _Response:
            def __init__(self, body, status=200):
                self.body = body
                self.status = status
                self.headers = {}

        flask.Response = _Response
        sys.modules["flask"] = flask

        extensions_mod = types.ModuleType("extensions")
        extensions_mod.limiter = types.SimpleNamespace(
            exempt=lambda f: f,
            limit=lambda *a, **kw: (lambda f: f),
        )
        sys.modules["extensions"] = extensions_mod

        config_mod = types.ModuleType("config")
        config_mod.BASE_DIR = str(tmp_path)
        config_mod.DOMAINS_CSV_PATH = str(tmp_path / "domains.csv")
        config_mod.CAPTCHA_CSV_PATH = str(tmp_path / "config" / "crowdsec" / "captcha_keys.csv")
        config_mod.WHITELIST_CSV_PATH = str(tmp_path / "config" / "crowdsec" / "whitelist.csv")
        config_mod.START_SCRIPT = ""
        config_mod.RESTART_INTERNAL_SCRIPT = ""
        config_mod.GENERATE_CONFIG_SCRIPT = ""
        config_mod.WHITELIST_SCRIPT = ""
        config_mod.DASHBOARD_SUBDOMAIN = "dashboard"
        config_mod.DOMAIN = "example.com"
        config_mod.TRAEFIK_ACME_ENV_TYPE = "production"
        config_mod.ENV = {}
        config_mod.ACME_FILE = ""
        config_mod.read_dotenv = lambda: dict(dotenv_data or {})
        sys.modules["config"] = config_mod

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

        blueprints_pkg = types.ModuleType("blueprints")
        sys.modules["blueprints"] = blueprints_pkg

        auth_spec = importlib.util.spec_from_file_location(
            "blueprints.auth", os.path.join(DASHBOARD_PATH, "blueprints", "auth.py")
        )
        auth_mod = importlib.util.module_from_spec(auth_spec)
        auth_spec.loader.exec_module(auth_mod)
        sys.modules["blueprints.auth"] = auth_mod

        api_spec = importlib.util.spec_from_file_location(
            "dashboard_api_crud_test", os.path.join(DASHBOARD_PATH, "blueprints", "api.py")
        )
        api_mod = importlib.util.module_from_spec(api_spec)
        api_spec.loader.exec_module(api_mod)

        return csv_mod, auth_mod, api_mod, flask, session_store, _unpack
    finally:
        for name, old in saved_modules.items():
            if old is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = old
        for k, old in saved_env.items():
            if old is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = old


def test_csv_manager_domains_and_captchas_roundtrip(tmp_path):
    csv_mod, _, _, _, _, _ = _load_dashboard_modules(tmp_path)
    (tmp_path / "config" / "crowdsec").mkdir(parents=True)

    assert csv_mod.validate_domain_data({"domain": "app.example.com", "service_name": "web", "rate": "60"}) is True
    assert csv_mod.validate_domain_data({"domain": "", "service_name": "web"}) is False
    assert csv_mod.validate_domain_data({"domain": "app.example.com", "service_name": "bad service!"}) is False
    assert csv_mod.validate_domain_data({"domain": "app.example.com", "service_name": "web", "rate": "abc"}) is False

    csv_mod.write_csv([
        {
            "domain": "app.example.com",
            "redirection": "",
            "service_name": "web-app",
            "anubis_subdomain": "pow",
            "rate": "50",
            "burst": "100",
            "concurrency": "20",
            "enabled": True,
        },
        {
            "domain": "paused.example.com",
            "redirection": "https://app.example.com",
            "service_name": "redirect",
            "anubis_subdomain": "",
            "rate": "",
            "burst": "",
            "concurrency": "",
            "enabled": False,
        },
        {"domain": "invalid", "service_name": "bad name", "enabled": True},
    ])

    loaded_domains = csv_mod.read_csv()
    assert len(loaded_domains) == 2
    assert loaded_domains[0]["domain"] == "app.example.com"
    assert loaded_domains[0]["enabled"] is True
    assert loaded_domains[1]["domain"] == "paused.example.com"
    assert loaded_domains[1]["enabled"] is False

    csv_mod.write_captcha_csv([
        {
            "root_domain": "example.com",
            "provider": "turnstile",
            "site_key": "0x4AAAAAAA_site_key_12345",
            "secret_key": "0x4AAAAAAA_secret_key_123456789012345",
            "enabled": True,
        },
    ])
    captcha_path = tmp_path / "config" / "crowdsec" / "captcha_keys.csv"
    assert (captcha_path.stat().st_mode & 0o777) == 0o600
    assert len(csv_mod.read_captcha_csv()) == 1


def test_api_domains_and_captchas_validation(tmp_path):
    csv_mod, _, api_mod, flask, session_store, unpack = _load_dashboard_modules(tmp_path)
    session_store["logged_in"] = True
    (tmp_path / "config" / "crowdsec").mkdir(parents=True)

    # 1. POST /dm-api/domains rejects active duplicates
    flask.request.method = "POST"
    flask.request.json = [
        {"domain": "dup.example.com", "redirection": "", "service_name": "svc", "anubis_subdomain": "", "rate": "", "burst": "", "concurrency": "", "enabled": True},
        {"domain": "dup.example.com", "redirection": "", "service_name": "svc", "anubis_subdomain": "", "rate": "", "burst": "", "concurrency": "", "enabled": True},
    ]
    body, status = unpack(api_mod.api_domains())
    assert status == 400
    assert "dup.example.com" in body["duplicates"]

    # Valid save works
    flask.request.json = [
        {"domain": "app.example.com", "redirection": "", "service_name": "web", "anubis_subdomain": "", "rate": "", "burst": "", "concurrency": "", "enabled": True},
    ]
    body_ok, status_ok = unpack(api_mod.api_domains())
    assert status_ok == 200 and body_ok["status"] == "success"

    # 2. POST /dm-api/captchas rejects unknown domain & malformed Turnstile keys
    flask.request.json = [
        {
            "root_domain": "other.org",
            "provider": "turnstile",
            "site_key": "bad",
            "secret_key": "bad",
            "enabled": True,
        }
    ]
    cap_err, cap_status = unpack(api_mod.api_captchas())
    assert cap_status == 400
    assert len(cap_err["errors"]) >= 2

    # Valid Turnstile key for configured active domain saves cleanly
    flask.request.json = [
        {
            "root_domain": "example.com",
            "provider": "turnstile",
            "site_key": "0x4AAAAAAABkMYinukE8n_Ab",
            "secret_key": "0x4AAAAAAABkMYinukE8n_SecretKey1234567890",
            "enabled": True,
        }
    ]
    with patch.object(api_mod, "verify_secret_key_online", return_value=(True, None)):
        cap_ok, cap_ok_status = unpack(api_mod.api_captchas())
    assert cap_ok_status == 200
    assert len(csv_mod.read_captcha_csv()) == 1


def test_auth_csrf_login_required_and_open_redirect_protection(tmp_path):
    _, auth_mod, _, flask, session_store, unpack = _load_dashboard_modules(tmp_path)

    # 1. CSRF blocks POST without valid token, allows matching token
    # (authenticated session — an unauthenticated POST short-circuits with
    # 401 before the CSRF check)
    session_store["logged_in"] = True
    session_store["csrf_token"] = "valid-csrf-token"
    flask.request.endpoint = "api.api_whitelist"
    flask.request.method = "POST"
    flask.request.headers = {}
    flask.request.form = {}
    csrf_err, csrf_status = unpack(auth_mod.check_csrf())
    assert csrf_status == 403

    flask.request.headers = {"X-CSRFToken": "valid-csrf-token"}
    assert auth_mod.check_csrf() is None

    # 2. login_required returns 401 JSON on /dm-api/* and redirects HTML routes
    @auth_mod.login_required
    def _dummy_view():
        return "secret-ok"

    session_store.clear()
    flask.request.path = "/dm-api/whitelist"
    unauth_api, unauth_status = unpack(_dummy_view())
    assert unauth_status == 401

    flask.request.path = "/whitelist"
    assert _dummy_view() == {"_redirect": "/login?next=/whitelist"}

    # 3. login() blocks external open redirect and honors safe local path
    flask.request.method = "POST"
    flask.request.form = {
        "username": "admin",
        "password": "super-strong-test-password",
        "next": "https://evil.example/phish",
    }
    res_evil = auth_mod.login()
    assert res_evil == {"_redirect": "/dashboard"}

    flask.request.form["next"] = "/whitelist"
    res_safe = auth_mod.login()
    assert res_safe == {"_redirect": "/whitelist"}

    # Backslash trick: browsers normalize '\' to '/', so '/\evil.com' becomes
    # a protocol-relative (off-site) redirect despite startswith('/').
    flask.request.form["next"] = "/\\evil.com"
    res_backslash = auth_mod.login()
    assert res_backslash == {"_redirect": "/dashboard"}
