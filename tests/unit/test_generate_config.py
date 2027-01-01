import os
import shutil
import subprocess
import tempfile
import yaml
from pathlib import Path

# The path to the script relative to the project root
SCRIPT_PATH = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..', 'scripts', 'generate-config.py'))

def test_generate_config_basic(tmp_path):
    """
    Tests that generate-config.py correctly generates routers for a standard domains.csv
    """
    # Create the necessary folder structure in the temp dir so the script doesn't fail
    (tmp_path / 'config' / 'traefik' / 'dynamic-config').mkdir(parents=True)
    (tmp_path / 'config' / 'crowdsec' / 'parsers').mkdir(parents=True)
    
    # Write a mock domains.csv
    domains_csv = tmp_path / 'config' / 'domains.csv'
    domains_csv.write_text(
        "domain, redirection, docker_service, anubis_subdomain, rate, burst, concurrency\n"
        "example.com, , web-app, , 100, 200, 50\n"
        "secure.example.com, , auth-app, auth, , ,\n"
    )

    # Set up environment variables to mimic start.sh
    env = os.environ.copy()
    env['CROWDSEC_LAPI_KEY'] = 'test-key-123'
    env['REDIS_PASSWORD'] = 'test-redis-pass'
    env['DASHBOARD_SUBDOMAIN'] = 'dashboard'
    env['DOMAIN'] = 'example.com'
    env['TRAEFIK_ACME_ENV_TYPE'] = 'staging'
    
    # Execute the script in the temp directory
    result = subprocess.run(
        ['python3', SCRIPT_PATH],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True
    )
    
    # Check that it executed successfully
    assert result.returncode == 0, f"Script failed with output:\n{result.stderr}"

    # Verify the generated Traefik routers file exists
    routers_yaml = tmp_path / 'config' / 'traefik' / 'dynamic-config' / 'routers-generated.yaml'
    assert routers_yaml.exists(), "routers-generated.yaml was not created"
    
    # Parse the YAML to verify logic
    with open(routers_yaml, 'r') as f:
        config = yaml.safe_load(f)
        
    routers = config.get('http', {}).get('routers', {})
    
    # 1. Check example.com router
    assert 'router-example-com' in routers
    assert routers['router-example-com']['rule'] == "Host(`example.com`)"
    assert routers['router-example-com']['service'] == "web-app@docker"
    
    # 2. Check secure.example.com router (Anubis protected)
    assert 'router-secure-example-com' in routers
    assert routers['router-secure-example-com']['rule'] == "Host(`secure.example.com`)"
    assert routers['router-secure-example-com']['service'] == "auth-app@docker"
    
    # Check that Anubis middleware was injected
    middlewares = routers['router-secure-example-com']['middlewares']
    assert any('anubis-mw' in mw for mw in middlewares), "Anubis middleware missing from secure route"
    
    # 3. Check Synthetic Dashboard route
    assert 'router-dashboard-example-com' in routers
    assert routers['router-dashboard-example-com']['service'] == "dashboard@docker"


def test_generate_config_waf_disabled(tmp_path):
    """
    Tests that setting CROWDSEC_APPSEC_ENABLED=false removes WAF middlewares.
    """
    (tmp_path / 'config' / 'traefik' / 'dynamic-config').mkdir(parents=True)
    (tmp_path / 'config' / 'crowdsec' / 'parsers').mkdir(parents=True)
    
    domains_csv = tmp_path / 'config' / 'domains.csv'
    domains_csv.write_text("domain, redirection, docker_service\nexample.com, , web-app\n")

    env = os.environ.copy()
    env['CROWDSEC_LAPI_KEY'] = 'test-key'
    env['REDIS_PASSWORD'] = 'test-pass'
    env['CROWDSEC_APPSEC_ENABLED'] = 'false'
    
    subprocess.run(['python3', SCRIPT_PATH], cwd=str(tmp_path), env=env, capture_output=True)
    
    routers_yaml = tmp_path / 'config' / 'traefik' / 'dynamic-config' / 'routers-generated.yaml'
    with open(routers_yaml, 'r') as f:
        config = yaml.safe_load(f)
        
    crowdsec_plugin = config['http']['middlewares']['crowdsec-check']['plugin']['crowdsec']
    assert crowdsec_plugin['crowdsecAppsecEnabled'] is False


def test_generate_config_bad_user_agents(tmp_path):
    """
    Tests that bad user agents create a dedicated blocking router.
    """
    (tmp_path / 'config' / 'traefik' / 'dynamic-config').mkdir(parents=True)
    (tmp_path / 'config' / 'crowdsec' / 'parsers').mkdir(parents=True)
    
    domains_csv = tmp_path / 'config' / 'domains.csv'
    domains_csv.write_text("domain, redirection, docker_service\nexample.com, , web-app\n")

    env = os.environ.copy()
    env['CROWDSEC_LAPI_KEY'] = 'test-key'
    env['REDIS_PASSWORD'] = 'test-pass'
    env['TRAEFIK_BAD_USER_AGENTS'] = 'MJ12bot, AhrefsBot'
    
    subprocess.run(['python3', SCRIPT_PATH], cwd=str(tmp_path), env=env, capture_output=True)
    
    routers_yaml = tmp_path / 'config' / 'traefik' / 'dynamic-config' / 'routers-generated.yaml'
    with open(routers_yaml, 'r') as f:
        config = yaml.safe_load(f)
        
    routers = config['http']['routers']
    assert 'bad-user-agents-example-com' in routers
    assert 'MJ12bot' in routers['bad-user-agents-example-com']['rule']
    assert routers['bad-user-agents-example-com']['priority'] == 12000
    assert routers['bad-user-agents-example-com']['service'] == "ping@internal"


def test_generate_config_blocked_paths(tmp_path):
    """
    Tests that blocked paths create a dedicated blocking router targeting ping@internal.
    """
    (tmp_path / 'config' / 'traefik' / 'dynamic-config').mkdir(parents=True)
    (tmp_path / 'config' / 'crowdsec' / 'parsers').mkdir(parents=True)
    
    domains_csv = tmp_path / 'config' / 'domains.csv'
    domains_csv.write_text("domain, redirection, docker_service\nexample.com, , web-app\n")

    env = os.environ.copy()
    env['CROWDSEC_LAPI_KEY'] = 'test-key'
    env['REDIS_PASSWORD'] = 'test-pass'
    env['TRAEFIK_BLOCKED_PATHS'] = '/wp-admin,/xmlrpc.php'
    
    subprocess.run(['python3', SCRIPT_PATH], cwd=str(tmp_path), env=env, capture_output=True)
    
    routers_yaml = tmp_path / 'config' / 'traefik' / 'dynamic-config' / 'routers-generated.yaml'
    with open(routers_yaml, 'r') as f:
        config = yaml.safe_load(f)
        
    routers = config['http']['routers']
    assert 'path-blocker-example-com' in routers
    rule = routers['path-blocker-example-com']['rule']
    assert 'wp' in rule and 'admin' in rule
    assert 'xmlrpc' in rule
    assert routers['path-blocker-example-com']['priority'] == 11000
    assert routers['path-blocker-example-com']['service'] == "ping@internal"


def test_generate_config_redirection_middleware_order(tmp_path):
    """
    Tests that redirect middleware is placed at index 0 and the canonical
    'redirect' pseudo-service maps to ping@internal.
    """
    (tmp_path / 'config' / 'traefik' / 'dynamic-config').mkdir(parents=True)
    (tmp_path / 'config' / 'crowdsec' / 'parsers').mkdir(parents=True)

    domains_csv = tmp_path / 'config' / 'domains.csv'
    domains_csv.write_text("domain, redirection, docker_service, anubis_subdomain\nredir.example.com, target.example.com, redirect, auth\n")

    env = os.environ.copy()
    env['CROWDSEC_LAPI_KEY'] = 'test-key'
    env['REDIS_PASSWORD'] = 'test-pass'

    res = subprocess.run(['python3', SCRIPT_PATH], cwd=str(tmp_path), env=env, capture_output=True, text=True)

    routers_yaml = tmp_path / 'config' / 'traefik' / 'dynamic-config' / 'routers-generated.yaml'
    with open(routers_yaml, 'r') as f:
        config = yaml.safe_load(f)

    routers = config['http']['routers']
    assert 'router-redir-example-com' in routers
    mw_list = routers['router-redir-example-com']['middlewares']

    # Redirection middleware must be first
    assert mw_list[0] == 'redirect-redir-example-com', f"Expected redirect middleware at index 0, got {mw_list}"
    # Target service must be ping@internal for the redirect-only marker
    assert routers['router-redir-example-com']['service'] == "ping@internal"
    # The canonical marker must NOT trigger the deprecation warning
    assert 'is deprecated' not in (res.stdout + res.stderr)


def test_generate_config_deprecated_pseudo_services(tmp_path):
    """
    'noop'/'none'/'ping' are deprecated aliases of 'redirect': they still
    bind to ping@internal (backward compatibility) but emit a deprecation
    warning telling the operator to migrate.
    """
    (tmp_path / 'config' / 'traefik' / 'dynamic-config').mkdir(parents=True)
    (tmp_path / 'config' / 'crowdsec' / 'parsers').mkdir(parents=True)

    domains_csv = tmp_path / 'config' / 'domains.csv'
    domains_csv.write_text(
        "domain, redirection, docker_service, anubis_subdomain\n"
        "a.example.com, target.example.com, noop, \n"
        "b.example.com, target.example.com, ping, \n"
    )

    env = os.environ.copy()
    env['CROWDSEC_LAPI_KEY'] = 'test-key'
    env['REDIS_PASSWORD'] = 'test-pass'

    res = subprocess.run(['python3', SCRIPT_PATH], cwd=str(tmp_path), env=env, capture_output=True, text=True)

    with open(tmp_path / 'config' / 'traefik' / 'dynamic-config' / 'routers-generated.yaml', 'r') as f:
        config = yaml.safe_load(f)

    routers = config['http']['routers']
    assert routers['router-a-example-com']['service'] == "ping@internal"
    assert routers['router-b-example-com']['service'] == "ping@internal"
    out = res.stdout + res.stderr
    assert out.count('is deprecated') == 2, f"expected 2 deprecation warnings, got: {out[-500:]}"


def test_generate_config_trusted_proxies(tmp_path):
    """
    Tests that TRAEFIK_TRUSTED_IPS entries are added to CrowdSec forwardedHeadersTrustedIPs.
    """
    (tmp_path / 'config' / 'traefik' / 'dynamic-config').mkdir(parents=True)
    (tmp_path / 'config' / 'crowdsec' / 'parsers').mkdir(parents=True)
    
    domains_csv = tmp_path / 'config' / 'domains.csv'
    domains_csv.write_text("domain, redirection, docker_service\nexample.com, , web-app\n")

    env = os.environ.copy()
    env['CROWDSEC_LAPI_KEY'] = 'test-key'
    env['REDIS_PASSWORD'] = 'test-pass'
    env['TRAEFIK_TRUSTED_IPS'] = '173.245.48.0/20, 1.2.3.4'
    
    subprocess.run(['python3', SCRIPT_PATH], cwd=str(tmp_path), env=env, capture_output=True)
    
    routers_yaml = tmp_path / 'config' / 'traefik' / 'dynamic-config' / 'routers-generated.yaml'
    with open(routers_yaml, 'r') as f:
        config = yaml.safe_load(f)
        
    crowdsec_plugin = config['http']['middlewares']['crowdsec-check']['plugin']['crowdsec']
    trusted_ips = crowdsec_plugin['forwardedHeadersTrustedIPs']
    assert '173.245.48.0/20' in trusted_ips
    assert '1.2.3.4/32' in trusted_ips


def test_generate_config_no_optional_routers(tmp_path):
    """
    Tests that when TRAEFIK_BAD_USER_AGENTS and TRAEFIK_BLOCKED_PATHS are empty,
    no blocking routers are generated.
    """
    (tmp_path / 'config' / 'traefik' / 'dynamic-config').mkdir(parents=True)
    (tmp_path / 'config' / 'crowdsec' / 'parsers').mkdir(parents=True)
    
    domains_csv = tmp_path / 'config' / 'domains.csv'
    domains_csv.write_text("domain, redirection, docker_service\nclean.example.com, , web-app\n")

    env = os.environ.copy()
    env['CROWDSEC_LAPI_KEY'] = 'test-key'
    env['REDIS_PASSWORD'] = 'test-pass'
    env['TRAEFIK_BAD_USER_AGENTS'] = ''
    env['TRAEFIK_BLOCKED_PATHS'] = ''
    
    subprocess.run(['python3', SCRIPT_PATH], cwd=str(tmp_path), env=env, capture_output=True)
    
    routers_yaml = tmp_path / 'config' / 'traefik' / 'dynamic-config' / 'routers-generated.yaml'
    with open(routers_yaml, 'r') as f:
        config = yaml.safe_load(f)
        
    routers = config['http']['routers']
    assert 'router-clean-example-com' in routers
    assert 'bad-user-agents-clean-example-com' not in routers
    assert 'path-blocker-clean-example-com' not in routers


def test_generate_config_custom_limits(tmp_path):
    """
    Tests that custom rate, burst, and concurrency parameters in domains.csv
    generate dedicated per-domain middlewares.
    """
    (tmp_path / 'config' / 'traefik' / 'dynamic-config').mkdir(parents=True)
    (tmp_path / 'config' / 'crowdsec' / 'parsers').mkdir(parents=True)
    
    domains_csv = tmp_path / 'config' / 'domains.csv'
    domains_csv.write_text("domain, redirection, docker_service, anubis_subdomain, rate, burst, concurrency\ncustom.example.com, , web-app, , 15, 30, 5\n")

    env = os.environ.copy()
    env['CROWDSEC_LAPI_KEY'] = 'test-key'
    env['REDIS_PASSWORD'] = 'test-pass'
    
    subprocess.run(['python3', SCRIPT_PATH], cwd=str(tmp_path), env=env, capture_output=True)
    
    routers_yaml = tmp_path / 'config' / 'traefik' / 'dynamic-config' / 'routers-generated.yaml'
    with open(routers_yaml, 'r') as f:
        config = yaml.safe_load(f)
        
    middlewares = config['http']['middlewares']
    assert 'rl-custom-example-com' in middlewares
    rate_cfg = middlewares['rl-custom-example-com']['rateLimit']
    assert rate_cfg['average'] == 15
    assert rate_cfg['burst'] == 30
    
    assert 'conc-custom-example-com' in middlewares
    conn_cfg = middlewares['conc-custom-example-com']['inFlightReq']
    assert conn_cfg['amount'] == 5
    
    # Check that the router uses these custom middlewares
    router_mw = config['http']['routers']['router-custom-example-com']['middlewares']
    assert 'rl-custom-example-com' in router_mw
    assert 'conc-custom-example-com' in router_mw


def test_generate_config_crowdsec_disabled(tmp_path):
    """
    Tests that when CROWDSEC_ENABLED=false, no CrowdSec middlewares or
    crowdsec-web-ui router are generated.
    """
    (tmp_path / 'config' / 'traefik' / 'dynamic-config').mkdir(parents=True)
    (tmp_path / 'config' / 'crowdsec' / 'parsers').mkdir(parents=True)

    domains_csv = tmp_path / 'config' / 'domains.csv'
    domains_csv.write_text("domain, redirection, docker_service\napp.example.com, , web-app\n")

    env = os.environ.copy()
    env['CROWDSEC_ENABLED'] = 'false'
    env['CROWDSEC_BOUNCER_ENABLED'] = 'false'
    env['DOMAIN'] = 'example.com'
    env['DASHBOARD_SUBDOMAIN'] = 'dashboard'
    env['REDIS_PASSWORD'] = 'test-pass'

    result = subprocess.run(['python3', SCRIPT_PATH], cwd=str(tmp_path), env=env, capture_output=True, text=True)
    assert result.returncode == 0, f"Script failed: {result.stderr}"

    routers_yaml = tmp_path / 'config' / 'traefik' / 'dynamic-config' / 'routers-generated.yaml'
    with open(routers_yaml, 'r') as f:
        config = yaml.safe_load(f)

    routers = config.get('http', {}).get('routers', {})
    middlewares = config.get('http', {}).get('middlewares', {})

    # crowdsec-web-ui router must NOT exist
    assert 'crowdsec-web-ui' not in routers

    # crowdsec middleware must NOT exist
    assert 'crowdsec-check' not in middlewares

    # App router middleware list should not include any crowdsec middleware
    app_router_mw = routers['router-app-example-com']['middlewares']
    assert not any('crowdsec' in mw for mw in app_router_mw)


def test_generate_config_bouncer_disabled_keeps_webui(tmp_path):
    """
    Regression test: CROWDSEC_BOUNCER_ENABLED=false must remove only the
    in-process bouncer middlewares (their instantiation can deadlock
    traefik's runtime-config switch), while CROWDSEC_ENABLED=true keeps the
    SSO-protected crowdsec-web-ui router.
    """
    (tmp_path / 'config' / 'traefik' / 'dynamic-config').mkdir(parents=True)
    (tmp_path / 'config' / 'crowdsec' / 'parsers').mkdir(parents=True)

    domains_csv = tmp_path / 'config' / 'domains.csv'
    domains_csv.write_text("domain, redirection, docker_service\napp.example.com, , web-app\n")

    env = os.environ.copy()
    env['CROWDSEC_ENABLED'] = 'true'
    env['CROWDSEC_BOUNCER_ENABLED'] = 'false'
    env['CROWDSEC_LAPI_KEY'] = 'test-key'
    env['DOMAIN'] = 'example.com'
    env['DASHBOARD_SUBDOMAIN'] = 'dashboard'
    env['REDIS_PASSWORD'] = 'test-pass'

    result = subprocess.run(['python3', SCRIPT_PATH], cwd=str(tmp_path), env=env, capture_output=True, text=True)
    assert result.returncode == 0, f"Script failed: {result.stderr}"

    routers_yaml = tmp_path / 'config' / 'traefik' / 'dynamic-config' / 'routers-generated.yaml'
    with open(routers_yaml, 'r') as f:
        config = yaml.safe_load(f)

    routers = config.get('http', {}).get('routers', {})
    middlewares = config.get('http', {}).get('middlewares', {})

    # The web-ui router is a plain SSO proxy: it survives the bouncer toggle
    assert 'crowdsec-web-ui' in routers

    # No bouncer middleware definitions and no references in any router
    assert not [m for m in middlewares if 'crowdsec' in m]
    for router in routers.values():
        assert not any('crowdsec' in mw for mw in (router.get('middlewares') or []))


def test_generate_config_assets_crowdsec_enforcement(tmp_path):
    """
    Tests that static-assets routers enforce CrowdSec bans via the lightweight
    'crowdsec-check-assets' middleware (AppSec disabled for performance), and
    that no crowdsec middleware is generated when CrowdSec is disabled.
    """
    (tmp_path / 'config' / 'traefik' / 'dynamic-config').mkdir(parents=True)
    (tmp_path / 'config' / 'crowdsec' / 'parsers').mkdir(parents=True)

    domains_csv = tmp_path / 'config' / 'domains.csv'
    domains_csv.write_text("domain, redirection, docker_service\nexample.com, , web-app\n")

    env = os.environ.copy()
    env['CROWDSEC_LAPI_KEY'] = 'test-key'
    env['REDIS_PASSWORD'] = 'test-pass'
    env['CROWDSEC_ENABLED'] = 'true'

    result = subprocess.run(['python3', SCRIPT_PATH], cwd=str(tmp_path), env=env, capture_output=True, text=True)
    assert result.returncode == 0, f"Script failed: {result.stderr}"

    routers_yaml = tmp_path / 'config' / 'traefik' / 'dynamic-config' / 'routers-generated.yaml'
    with open(routers_yaml, 'r') as f:
        config = yaml.safe_load(f)

    middlewares = config['http']['middlewares']

    # The lightweight assets middleware exists and skips AppSec inspection
    assets_plugin = middlewares['crowdsec-check-assets']['plugin']['crowdsec']
    assert assets_plugin['crowdsecAppsecEnabled'] is False

    # The static-assets router enforces CrowdSec bans
    assets_router = config['http']['routers']['static-assets-example-com']
    assert 'crowdsec-check-assets' in assets_router['middlewares']


def test_generate_config_assets_no_crowdsec_when_disabled(tmp_path):
    """
    Tests that with CROWDSEC_ENABLED=false the assets router has no crowdsec
    middleware references.
    """
    (tmp_path / 'config' / 'traefik' / 'dynamic-config').mkdir(parents=True)
    (tmp_path / 'config' / 'crowdsec' / 'parsers').mkdir(parents=True)

    domains_csv = tmp_path / 'config' / 'domains.csv'
    domains_csv.write_text("domain, redirection, docker_service\nexample.com, , web-app\n")

    env = os.environ.copy()
    env['CROWDSEC_LAPI_KEY'] = 'test-key'
    env['REDIS_PASSWORD'] = 'test-pass'
    env['CROWDSEC_ENABLED'] = 'false'
    env['CROWDSEC_BOUNCER_ENABLED'] = 'false'

    subprocess.run(['python3', SCRIPT_PATH], cwd=str(tmp_path), env=env, capture_output=True)

    routers_yaml = tmp_path / 'config' / 'traefik' / 'dynamic-config' / 'routers-generated.yaml'
    with open(routers_yaml, 'r') as f:
        config = yaml.safe_load(f)

    assets_router = config['http']['routers']['static-assets-example-com']
    assert 'crowdsec-check-assets' not in assets_router['middlewares']


def test_generate_config_assets_crowdsec_with_captcha(tmp_path):
    """
    Tests that domains with CAPTCHA keys resolve to the shared lightweight
    assets middleware (AppSec disabled, CAPTCHA enabled — one instance per
    captcha key set) so solved CAPTCHAs are honored for static assets
    instead of returning 403.
    """
    (tmp_path / 'config' / 'traefik' / 'dynamic-config').mkdir(parents=True)
    (tmp_path / 'config' / 'crowdsec' / 'parsers').mkdir(parents=True)

    (tmp_path / 'config' / 'domains.csv').write_text(
        "domain, redirection, docker_service\n"
        "sub.example.com, , web-app\n"
        "other.org, , web-app\n"
    )
    (tmp_path / 'config' / 'crowdsec' / 'captcha_keys.csv').write_text(
        "# root_domain, provider, site_key, secret_key\n"
        "example.com, turnstile, site-123, secret-456\n"
    )

    env = os.environ.copy()
    env['CROWDSEC_LAPI_KEY'] = 'test-key'
    env['REDIS_PASSWORD'] = 'test-pass'
    env['CROWDSEC_ENABLED'] = 'true'

    result = subprocess.run(['python3', SCRIPT_PATH], cwd=str(tmp_path), env=env, capture_output=True, text=True)
    assert result.returncode == 0, f"Script failed: {result.stderr}"

    routers_yaml = tmp_path / 'config' / 'traefik' / 'dynamic-config' / 'routers-generated.yaml'
    with open(routers_yaml, 'r') as f:
        config = yaml.safe_load(f)

    middlewares = config['http']['middlewares']

    # One shared middleware per captcha key set: with a single key set the
    # unsuffixed names carry the captcha config and every domain references
    # the same instance (per-domain instances can deadlock under yaegi).
    main_plugin = middlewares['crowdsec-check']['plugin']['crowdsec']
    assert main_plugin['crowdsecAppsecEnabled'] is True
    assert main_plugin['captchaProvider'] == 'turnstile'
    assert main_plugin['captchaSiteKey'] == 'site-123'

    assets_captcha_plugin = middlewares['crowdsec-check-assets']['plugin']['crowdsec']
    assert assets_captcha_plugin['crowdsecAppsecEnabled'] is False
    assert assets_captcha_plugin['captchaProvider'] == 'turnstile'
    assert assets_captcha_plugin['captchaSiteKey'] == 'site-123'

    sub_assets_router = config['http']['routers']['static-assets-sub-example-com']
    sub_mw = sub_assets_router['middlewares']
    assert 'crowdsec-check-assets' in sub_mw
    assert sub_mw.index('crowdsec-check-assets') < sub_mw.index('security-headers')

    other_assets_router = config['http']['routers']['static-assets-other-org']
    assert 'crowdsec-check-assets' in other_assets_router['middlewares']


def test_anubis_policy_no_spoofable_ua_allow():
    """
    Guards against reintroducing user_agent_regex ALLOW rules in the Anubis
    bot policy: they are trivially spoofable and bypass the PoW challenge
    (audit finding A1, 2026-11-21).
    """
    policy_path = Path(__file__).resolve().parents[2] / 'config' / 'anubis' / 'botPolicy.yaml'
    with open(policy_path, 'r', encoding='utf-8') as f:
        policy = yaml.safe_load(f)

    for bot in policy.get('bots', []):
        if bot.get('action') == 'ALLOW':
            assert 'user_agent_regex' not in bot, (
                f"Anubis bot rule '{bot.get('name')}' uses user_agent_regex with ALLOW: "
                "trivially spoofable PoW bypass. Use path_regex or source_cidrs instead."
            )


def test_generate_config_media_stream_router(tmp_path):
    """
    Tests that media-stream-* routers are generated with priority 500,
    omit global-buffering and global-compress, and retain security, rate/concurrency
    limits, redirects, and Apache forwarding headers.
    """
    (tmp_path / 'config' / 'traefik' / 'dynamic-config').mkdir(parents=True)
    (tmp_path / 'config' / 'crowdsec' / 'parsers').mkdir(parents=True)

    domains_csv = tmp_path / 'config' / 'domains.csv'
    domains_csv.write_text(
        "domain, redirection, docker_service, anubis_subdomain, rate, burst, concurrency\n"
        "podcast.example.com, , podcast-app, , 30, 60, 10\n"
        "legacy.example.com, , apache-host, , , ,\n"
        "old.example.com, podcast.example.com, noop, , , ,\n"
    )

    env = os.environ.copy()
    env['CROWDSEC_LAPI_KEY'] = 'test-key-123'
    env['REDIS_PASSWORD'] = 'test-redis-pass'
    env['CROWDSEC_ENABLED'] = 'true'

    result = subprocess.run(['python3', SCRIPT_PATH], cwd=str(tmp_path), env=env, capture_output=True, text=True)
    assert result.returncode == 0, f"Script failed: {result.stderr}"

    routers_yaml = tmp_path / 'config' / 'traefik' / 'dynamic-config' / 'routers-generated.yaml'
    with open(routers_yaml, 'r') as f:
        config = yaml.safe_load(f)

    routers = config['http']['routers']

    # 1. Standard media-stream router
    assert 'media-stream-podcast-example-com' in routers
    media_router = routers['media-stream-podcast-example-com']
    assert media_router['priority'] == 500
    assert media_router['service'] == 'podcast-app@docker'
    rule = media_router['rule']
    assert "Host(`podcast.example.com`)" in rule
    assert "(Method(`GET`) || Method(`HEAD`))" in rule
    assert "PathRegexp(`(?i)\\.(" in rule
    for ext in ('mp3', 'm4a', 'mp4', 'm3u8'):
        assert ext in rule

    media_mw = media_router['middlewares']
    assert 'global-buffering' not in media_mw
    assert 'global-compress' not in media_mw
    assert 'crowdsec-check' in media_mw
    assert 'security-headers' in media_mw
    assert 'rl-podcast-example-com' in media_mw
    assert 'conc-podcast-example-com' in media_mw

    # Main router must retain global-buffering and global-compress
    main_mw = routers['router-podcast-example-com']['middlewares']
    assert 'global-buffering' in main_mw
    assert 'global-compress' in main_mw

    # 2. Apache host media-stream router must retain apache-forward-headers
    assert 'media-stream-legacy-example-com' in routers
    assert 'apache-forward-headers' in routers['media-stream-legacy-example-com']['middlewares']

    # 3. Redirected domain media-stream router must keep redirect at index 0
    assert 'media-stream-old-example-com' in routers
    assert routers['media-stream-old-example-com']['middlewares'][0] == 'redirect-old-example-com'


def test_generate_config_fallback_and_error_pages(tmp_path):
    """
    Tests that real backends get the error-pages middleware (502-504) and a
    priority-1 fallback-* maintenance router, while streaming/Dozzle routers
    and pure noop redirect domains behave cleanly.
    """
    (tmp_path / 'config' / 'traefik' / 'dynamic-config').mkdir(parents=True)
    (tmp_path / 'config' / 'crowdsec' / 'parsers').mkdir(parents=True)

    domains_csv = tmp_path / 'config' / 'domains.csv'
    domains_csv.write_text(
        "domain, redirection, docker_service, anubis_subdomain, rate, burst, concurrency\n"
        "app.example.com, , web-app, auth, 20, 40, 10\n"
        "legacy.example.com, , apache-host, , , ,\n"
        "old.example.com, app.example.com, noop, , , ,\n"
    )

    env = os.environ.copy()
    env['CROWDSEC_LAPI_KEY'] = 'test-key-123'
    env['REDIS_PASSWORD'] = 'test-redis-pass'
    env['CROWDSEC_ENABLED'] = 'true'
    env['DOMAIN'] = 'example.com'
    env['DASHBOARD_SUBDOMAIN'] = 'dashboard'

    result = subprocess.run(['python3', SCRIPT_PATH], cwd=str(tmp_path), env=env, capture_output=True, text=True)
    assert result.returncode == 0, f"Script failed: {result.stderr}"

    routers_yaml = tmp_path / 'config' / 'traefik' / 'dynamic-config' / 'routers-generated.yaml'
    with open(routers_yaml, 'r') as f:
        config = yaml.safe_load(f)

    services = config['http']['services']
    middlewares = config['http']['middlewares']
    routers = config['http']['routers']

    assert services['error-pages']['loadBalancer']['servers'] == [{'url': 'http://error-pages:80'}]
    assert middlewares['error-pages']['errors'] == {
        'status': ['502-504'],
        'service': 'error-pages',
        'query': '/',
    }

    # Main routers for real backends include error-pages
    assert 'error-pages' in routers['router-app-example-com']['middlewares']
    assert 'error-pages' in routers['router-legacy-example-com']['middlewares']

    # Media-stream and Dozzle routers exclude error-pages
    assert 'error-pages' not in routers['media-stream-app-example-com']['middlewares']
    assert 'error-pages' not in routers['traefik-dozzle']['middlewares']

    # Priority-1 fallback router for standard Docker backend
    assert 'fallback-app-example-com' in routers
    fb_app = routers['fallback-app-example-com']
    assert fb_app['priority'] == 1
    assert fb_app['service'] == 'error-pages'
    assert fb_app['rule'] == 'Host(`app.example.com`)'
    assert fb_app['tls'] == routers['router-app-example-com']['tls']
    assert 'crowdsec-check' in fb_app['middlewares']
    assert 'security-headers' in fb_app['middlewares']
    assert 'rl-app-example-com' in fb_app['middlewares']
    assert 'global-buffering' not in fb_app['middlewares']
    assert 'error-pages' not in fb_app['middlewares']
    assert not any('anubis-mw' in mw for mw in fb_app['middlewares'])

    # Priority-1 fallback router for apache-host backend
    assert 'fallback-legacy-example-com' in routers
    assert routers['fallback-legacy-example-com']['priority'] == 1
    assert routers['fallback-legacy-example-com']['service'] == 'error-pages'

    # Pure redirect domain (noop) must not get error-pages or fallback router
    assert 'error-pages' not in routers['router-old-example-com']['middlewares']
    assert 'fallback-old-example-com' not in routers


def test_generate_config_dashboard_api_router_skips_appsec(tmp_path):
    """
    Tests that /dm-api gets a dedicated priority-1000 dashboard-api router
    using the AppSec-disabled CrowdSec middleware variant (crowdsec-check-assets*)
    so large domain batches never hit Coraza's SecArgumentsLimit, while retaining
    CrowdSec IP bans, CAPTCHA, and full AppSec on the main dashboard router.
    """
    def _run(crowdsec_enable, captcha_line=None):
        sub_dir = tmp_path / f"cs_{crowdsec_enable}_{bool(captcha_line)}"
        (sub_dir / 'config' / 'traefik' / 'dynamic-config').mkdir(parents=True)
        (sub_dir / 'config' / 'crowdsec' / 'parsers').mkdir(parents=True)
        (sub_dir / 'config' / 'domains.csv').write_text("domain, redirection, docker_service\napp.example.com, , web-app\n")
        if captcha_line:
            (sub_dir / 'config' / 'crowdsec' / 'captcha_keys.csv').write_text(
                "# root_domain, provider, site_key, secret_key\n" + captcha_line
            )

        env = os.environ.copy()
        env['CROWDSEC_LAPI_KEY'] = 'test-key-123'
        env['REDIS_PASSWORD'] = 'test-redis-pass'
        env['CROWDSEC_ENABLED'] = crowdsec_enable
        env['CROWDSEC_BOUNCER_ENABLED'] = crowdsec_enable
        # No docker containers exist in the test env: pin the bouncer hosts so
        # the generator doesn't fail on unresolvable crowdsec/redis IPs.
        env['CROWDSEC_PINNED_IP'] = '172.26.0.3'
        env['DOMAIN'] = 'example.com'
        env['DASHBOARD_SUBDOMAIN'] = 'dashboard'

        res = subprocess.run(['python3', SCRIPT_PATH], cwd=str(sub_dir), env=env, capture_output=True, text=True)
        assert res.returncode == 0, f"Script failed: {res.stderr}"
        with open(sub_dir / 'config' / 'traefik' / 'dynamic-config' / 'routers-generated.yaml', 'r') as f:
            return yaml.safe_load(f)

    # 1. CrowdSec enabled, no CAPTCHA keys
    cfg_no_cap = _run('true')
    r1 = cfg_no_cap['http']['routers']['dashboard-api']
    assert r1['rule'] == "Host(`dashboard.example.com`) && PathPrefix(`/dm-api`)"
    assert r1['service'] == "dashboard@docker"
    assert r1['priority'] == 1000
    assert 'crowdsec-check-assets' in r1['middlewares']
    assert 'crowdsec-check' not in r1['middlewares']
    assert 'crowdsec-check' in cfg_no_cap['http']['routers']['router-dashboard-example-com']['middlewares']

    # 2. CrowdSec enabled, with CAPTCHA key for example.com
    cfg_cap = _run('true', "example.com, turnstile, site-123, secret-456\n")
    r2 = cfg_cap['http']['routers']['dashboard-api']
    assert 'crowdsec-check-assets' in r2['middlewares']
    assert 'crowdsec-check' not in r2['middlewares']
    assert 'crowdsec-check' in cfg_cap['http']['routers']['router-dashboard-example-com']['middlewares']

    # 3. CrowdSec disabled
    cfg_off = _run('false')
    r3 = cfg_off['http']['routers']['dashboard-api']
    assert not any('crowdsec' in mw for mw in r3['middlewares'])


def test_generate_config_whitelist_csv_ipv6_and_forwarded_headers_isolation(tmp_path):
    """
    Tests that:
    1. Enabled entries from config/crowdsec/whitelist.csv are added to clientTrustedIPs
       and crowdsecAppsecTrustedIPs, while commented (#) rows are excluded.
    2. Single IPv6 addresses are normalized with /128 (never /32).
    3. Client whitelist entries (whitelist.csv and CROWDSEC_WHITELIST_IPS) are NOT
       injected into forwardedHeadersTrustedIPs (proxies-only hardening).
    """
    (tmp_path / 'config' / 'traefik' / 'dynamic-config').mkdir(parents=True)
    (tmp_path / 'config' / 'crowdsec' / 'parsers').mkdir(parents=True)
    (tmp_path / 'config' / 'domains.csv').write_text("domain, redirection, docker_service\napp.example.com, , web-app\n")
    (tmp_path / 'config' / 'crowdsec' / 'whitelist.csv').write_text(
        "# ip_or_cidr, comment\n"
        "203.0.113.10, Office\n"
        "2001:db8::1, IPv6 workstation\n"
        "# 198.51.100.77, Disabled entry\n"
        "198.51.100.0/24, Branch VPN\n",
        encoding="utf-8",
    )

    env = os.environ.copy()
    env['CROWDSEC_LAPI_KEY'] = 'test-key'
    env['REDIS_PASSWORD'] = 'test-pass'
    env['TRAEFIK_TRUSTED_IPS'] = '173.245.48.0/20'
    env['CROWDSEC_WHITELIST_IPS'] = '192.0.2.99'

    res = subprocess.run(['python3', SCRIPT_PATH], cwd=str(tmp_path), env=env, capture_output=True, text=True)
    assert res.returncode == 0, f"Script failed: {res.stderr}"

    with open(tmp_path / 'config' / 'traefik' / 'dynamic-config' / 'routers-generated.yaml', 'r') as f:
        cfg = yaml.safe_load(f)

    cs = cfg['http']['middlewares']['crowdsec-check']['plugin']['crowdsec']
    forwarded = cs['forwardedHeadersTrustedIPs']
    client = cs['clientTrustedIPs']
    appsec = cs['crowdsecAppsecTrustedIPs']

    # Proxy IPs + internal ranges stay in forwardedHeadersTrustedIPs
    assert '173.245.48.0/20' in forwarded
    assert '127.0.0.1/32' in forwarded
    # Client whitelist entries must NOT be able to spoof X-Forwarded-For
    assert '203.0.113.10/32' not in forwarded
    assert '2001:db8::1/128' not in forwarded
    assert '198.51.100.0/24' not in forwarded
    assert '192.0.2.99/32' not in forwarded

    # Client & AppSec whitelists include active CSV + .env + IPv6 /128, excluding disabled row
    assert '203.0.113.10/32' in client
    assert '2001:db8::1/128' in client
    assert '2001:db8::1/32' not in client
    assert '198.51.100.0/24' in client
    assert '192.0.2.99/32' in client
    assert '198.51.100.77/32' not in client
    assert appsec == client


def test_generate_config_empty_cert_resolver_falls_back_to_le(tmp_path):
    """
    Tests that an empty TRAEFIK_CERT_RESOLVER='' (as seeded in .env.dist)
    still defaults to 'le' in staging/production and stays unset in local mode.
    """
    for env_type, expected_resolver in (('production', 'le'), ('local', None)):
        sub_dir = tmp_path / env_type
        (sub_dir / 'config' / 'traefik' / 'dynamic-config').mkdir(parents=True)
        (sub_dir / 'config' / 'crowdsec' / 'parsers').mkdir(parents=True)
        (sub_dir / 'config' / 'domains.csv').write_text("domain, redirection, docker_service\napp.example.com, , web-app\n")

        env = os.environ.copy()
        env['CROWDSEC_LAPI_KEY'] = 'test-key'
        env['REDIS_PASSWORD'] = 'test-pass'
        env['TRAEFIK_ACME_ENV_TYPE'] = env_type
        env['TRAEFIK_CERT_RESOLVER'] = ''

        res = subprocess.run(['python3', SCRIPT_PATH], cwd=str(sub_dir), env=env, capture_output=True, text=True)
        assert res.returncode == 0, f"Script failed: {res.stderr}"

        with open(sub_dir / 'config' / 'traefik' / 'dynamic-config' / 'routers-generated.yaml', 'r') as f:
            cfg = yaml.safe_load(f)

        router = cfg['http']['routers']['router-app-example-com']
        assert router['tls'].get('certResolver') == expected_resolver


def test_generate_config_aborts_when_bouncer_ips_unresolvable(tmp_path):
    """
    Fail-loud regression: with the bouncer enabled and neither docker
    resolution nor CROWDSEC_PINNED_IP available, the generator must abort
    (exit != 0) instead of emitting a hostname-pinned config that silently
    fail-opens the bouncer. Uses a PROJECT_NAME whose containers cannot
    exist, so the test is hermetic on docker hosts and CI alike.
    """
    (tmp_path / 'config' / 'traefik' / 'dynamic-config').mkdir(parents=True)
    (tmp_path / 'config' / 'crowdsec' / 'parsers').mkdir(parents=True)
    (tmp_path / 'config' / 'domains.csv').write_text(
        "domain, redirection, docker_service\napp.example.com, , web-app\n"
    )

    env = os.environ.copy()
    # The conftest fixture pins a static IP for the rest of the suite; the
    # abort path under test is exactly the "no pin + no docker resolution" one.
    env.pop('CROWDSEC_PINNED_IP', None)
    env['PROJECT_NAME'] = 'ci-unresolvable'
    env['CROWDSEC_LAPI_KEY'] = 'test-key-123'
    env['REDIS_PASSWORD'] = 'test-redis-pass'
    env['DOMAIN'] = 'example.com'
    env['DASHBOARD_SUBDOMAIN'] = 'dashboard'

    res = subprocess.run(['python3', SCRIPT_PATH], cwd=str(tmp_path), env=env, capture_output=True, text=True)

    assert res.returncode != 0, (
        "Generator pinned a config despite unresolvable crowdsec/redis IPs:\n"
        f"{res.stdout}"
    )
    assert "Could not resolve live crowdsec/redis container IPs" in res.stdout, (
        "Abort must be loud and actionable:\n" + res.stdout
    )
