import importlib.util
import os
import re
import sys
import types

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
DASHBOARD_PATH = os.path.join(REPO_ROOT, "config", "dashboard")


def _load_stream_modules(tmp_path, dotenv_data=None):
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
            "dashboard_api_stream_test",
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

        class _Response:
            def __init__(self, body, status=200, mimetype=None):
                self.status = status
                self.mimetype = mimetype
                self.headers = {}
                self.body = body if isinstance(body, str) else "".join(body)

        flask.Blueprint = _Blueprint
        flask.session = session_store
        flask.request = types.SimpleNamespace(
            method="POST",
            path="/dm-api/restart-stream",
            endpoint="api.restart_stream",
            headers={},
            form={},
            args={},
            referrer="",
            remote_addr="127.0.0.1",
            json=None,
        )
        flask.request.get_json = lambda silent=True: flask.request.json
        flask.jsonify = lambda obj: obj
        flask.redirect = lambda loc: {"_redirect": loc}
        flask.url_for = lambda endpoint, **kw: f"/{endpoint.split('.')[-1]}"
        flask.render_template = lambda tpl, **kw: {"_template": tpl, **kw}
        flask.current_app = types.SimpleNamespace()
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
        config_mod.GENERATE_CONFIG_SCRIPT = str(tmp_path / "scripts" / "generate-config.py")
        config_mod.RESTART_INTERNAL_SCRIPT = str(tmp_path / "scripts" / "restart-internal.sh")
        config_mod.WHITELIST_SCRIPT = str(tmp_path / "scripts" / "crowdsec-whitelist.py")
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
            "dashboard_api_stream_test", os.path.join(DASHBOARD_PATH, "blueprints", "api.py")
        )
        api_mod = importlib.util.module_from_spec(api_spec)
        api_spec.loader.exec_module(api_mod)

        return sys_mod, auth_mod, api_mod, flask, session_store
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


def test_build_compose_env_and_subprocess_env(tmp_path):
    sys_mod, _, _, _, _ = _load_stream_modules(
        tmp_path,
        dotenv_data={
            "TRAEFIK_ACME_ENV_TYPE": "production",
            "TRAEFIK_CERT_RESOLVER": "",
            "DASHBOARD_APP_PATH_HOST": "/opt/stack/",
        },
    )

    compose_env = sys_mod.build_compose_env()
    assert compose_env["DOCKER_HOST"] == "tcp://docker-socket-proxy-dashboard:2375"
    assert compose_env["DASHBOARD_APP_PATH_HOST"] == "/opt/stack"
    assert compose_env["TRAEFIK_CERT_RESOLVER"] == "le"

    sub_env = sys_mod.get_subprocess_env()
    assert sub_env["TRAEFIK_CERT_RESOLVER"] == "le"
    assert sub_env["DASHBOARD_APP_PATH_HOST"] == "/opt/stack"

    # In local mode, resolver stays empty string
    sys_mod.read_dotenv = lambda: {"TRAEFIK_ACME_ENV_TYPE": "local", "TRAEFIK_CERT_RESOLVER": ""}
    assert sys_mod.build_compose_env()["TRAEFIK_CERT_RESOLVER"] == ""
    assert sys_mod.get_subprocess_env()["TRAEFIK_CERT_RESOLVER"] == ""


def test_hot_reload_apply_config_stream_sse_and_secret_redaction(tmp_path):
    scripts_dir = tmp_path / "scripts"
    scripts_dir.mkdir()
    gen_script = scripts_dir / "generate-config.py"
    gen_script.write_text(
        "import os, sys\n"
        "print('Generating routers...')\n"
        "print('Leaked secret=' + os.environ.get('REDIS_PASSWORD', '') + ' key=' + os.environ.get('CROWDSEC_LAPI_KEY', ''))\n"
        "sys.exit(0)\n",
        encoding="utf-8",
    )

    _, _, api_mod, flask, session_store = _load_stream_modules(
        tmp_path,
        dotenv_data={
            "REDIS_PASSWORD": "super-secret-redis-password",
            "CROWDSEC_LAPI_KEY": "super-secret-lapi-key-999",
        },
    )
    session_store["logged_in"] = True

    res = api_mod.apply_config_stream()
    assert res.mimetype == "text/event-stream"
    assert "data: Generating routers...\n\n" in res.body
    assert "super-secret-redis-password" not in res.body
    assert "super-secret-lapi-key-999" not in res.body
    assert "▪▪▪REDACTED▪▪▪" in res.body
    assert "data: [Process finished with code 0]\n\n" in res.body

    # Non-zero exit code propagation
    gen_script.write_text(
        "import sys\n"
        "print('Error generating routers')\n"
        "sys.exit(2)\n",
        encoding="utf-8",
    )
    res_err = api_mod.apply_config_stream()
    assert "data: [Process finished with code 2]\n\n" in res_err.body


def test_soft_restart_stream_sse_auth_csrf_and_secret_redaction(tmp_path):
    scripts_dir = tmp_path / "scripts"
    scripts_dir.mkdir()
    restart_script = scripts_dir / "restart-internal.sh"
    restart_script.write_text(
        "#!/usr/bin/env bash\n"
        "echo 'Applying stack changes...'\n"
        "echo \"Leak check: $DASHBOARD_SECRET_KEY\"\n"
        "exit 0\n",
        encoding="utf-8",
    )
    restart_script.chmod(0o755)

    _, auth_mod, api_mod, flask, session_store = _load_stream_modules(
        tmp_path,
        dotenv_data={"DASHBOARD_SECRET_KEY": "very-secret-dashboard-key-12345"},
    )

    # 1. Auth & CSRF enforcement on stream endpoints
    session_store.clear()
    flask.request.path = "/dm-api/restart-stream"
    unauth = api_mod.restart_stream()
    assert isinstance(unauth, tuple) and unauth[1] == 401

    # Authenticated so the CSRF branch is reached — an unauthenticated POST
    # now short-circuits with 401 before the CSRF check.
    session_store["logged_in"] = True
    session_store["csrf_token"] = "tok-abc"
    flask.request.endpoint = "api.restart_stream"
    flask.request.headers = {}
    csrf_res = auth_mod.check_csrf()
    assert isinstance(csrf_res, tuple) and csrf_res[1] == 403

    # 2. Authenticated SSE stream redacts secrets & emits exit code
    session_store["logged_in"] = True
    res = api_mod.restart_stream()
    assert res.mimetype == "text/event-stream"
    assert "data: 🚀 Connecting to server and initiating regeneration..." in res.body
    assert "very-secret-dashboard-key-12345" not in res.body
    assert "▪▪▪REDACTED▪▪▪" in res.body
    assert "data: [Process finished with code 0]\n\n" in res.body

    # 3. Lock contention exit code 75 is forwarded to client modal
    restart_script.write_text(
        "#!/usr/bin/env bash\n"
        "echo 'Another restart is already running.'\n"
        "exit 75\n",
        encoding="utf-8",
    )
    res_75 = api_mod.restart_stream()
    assert "data: [Process finished with code 75]\n\n" in res_75.body


def test_gunicorn_thread_pool_covers_sse_streams():
    """SSE streams hold worker threads for minutes: with too few threads the
    pool starves and /healthz stops answering, so Traefik drops every SSO
    route behind the dashboard."""
    dockerfile_path = os.path.join(REPO_ROOT, "config", "dashboard", "Dockerfile")
    with open(dockerfile_path, encoding="utf-8") as f:
        content = f.read()
    match = re.search(r'"--threads",\s*"(\d+)"', content)
    assert match, "gunicorn --threads not found in the dashboard Dockerfile"
    assert int(match.group(1)) >= 8, "SSE streams starve /healthz below 8 threads"
