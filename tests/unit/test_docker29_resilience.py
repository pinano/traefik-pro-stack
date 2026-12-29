"""Regression tests for the Docker 29.x / clean-clone audit findings.

Covers:
- resolve_docker_ip() rejecting Docker 29.x's literal 'invalid IP' output
- watchdog drift check treating non-IP inspect output as 'not resolvable'
- the watchdog LAPI probe using a dedicated identity (no traefik-bouncer
  pollution with auto-created 'traefik-bouncer@<watchdog_ip>' clones)
- bootstrap ordering: security assets rendered BEFORE the security tier boots
- crowdsec-web-ui configured via the non-deprecated CONFIG_* env overrides
  (the legacy env-based settings are deprecated and ignored upstream)
- docker-socket-proxy healthchecks proving daemon connectivity (/_ping)
"""
import ast
import os
import re
import textwrap
import types

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))


def _read(*parts):
    with open(os.path.join(PROJECT_ROOT, *parts)) as f:
        return f.read()


# ---------------------------------------------------------------------------
# Fix 1: resolve_docker_ip vs Docker 29.x 'invalid IP'
# ---------------------------------------------------------------------------

def _extract_function(source_file, name):
    """Extract a top-level function by name without importing the module
    (generate-config.py runs generation at import time)."""
    source = _read(source_file)
    tree = ast.parse(source)
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return textwrap.dedent(ast.get_source_segment(source, node))
    raise AssertionError(f'function {name}() not found in {source_file}')


def _make_resolve_docker_ip(fake_run):
    import ipaddress
    import subprocess
    import time
    namespace = {
        'ipaddress': ipaddress,
        'subprocess': types.SimpleNamespace(run=fake_run),
        'time': time,
    }
    exec(_extract_function('scripts/generate-config.py', 'resolve_docker_ip'), namespace)
    return namespace['resolve_docker_ip']


def test_resolve_docker_ip_rejects_docker29_invalid_ip():
    """'invalid IP' (Docker 29.x netip.Addr rendering) must be retried, never returned."""
    calls = []

    def fake_run(cmd, capture_output, text, timeout):
        calls.append(cmd)
        return types.SimpleNamespace(returncode=0, stdout='invalid IP\n', stderr='')

    resolve = _make_resolve_docker_ip(fake_run)
    assert resolve('stack-crowdsec-1', 'crowdsec', attempts=3, delay=0) is None
    assert len(calls) == 3, 'the bogus value must force the full retry loop'


def test_resolve_docker_ip_accepts_valid_ip():
    def fake_run(cmd, capture_output, text, timeout):
        return types.SimpleNamespace(returncode=0, stdout='172.18.0.5\n', stderr='')

    resolve = _make_resolve_docker_ip(fake_run)
    assert resolve('stack-crowdsec-1', 'crowdsec', attempts=2, delay=0) == '172.18.0.5'


def test_resolve_docker_ip_eventually_resolves_after_invalid_attempts():
    outputs = iter(['', 'invalid IP', '10.0.0.9'])

    def fake_run(cmd, capture_output, text, timeout):
        return types.SimpleNamespace(returncode=0, stdout=next(outputs), stderr='')

    resolve = _make_resolve_docker_ip(fake_run)
    assert resolve('stack-crowdsec-1', 'crowdsec', attempts=5, delay=0) == '10.0.0.9'


def test_watchdog_drift_check_sanitizes_non_ip_inspect_output():
    """The pinned-IP drift check must treat 'invalid IP' as 'not resolvable'."""
    script = _read('config', 'watchdog', 'check-crowdsec.sh')
    assert 'is_valid_ip()' in script, 'missing the IP validation helper'
    assert script.count('is_valid_ip "$LIVE_LAPI" || LIVE_LAPI=""') == 2, \
        'both the initial and the grace-period re-check must sanitize LIVE_LAPI'
    assert script.count('is_valid_ip "$LIVE_REDIS" || LIVE_REDIS=""') == 2, \
        'both the initial and the grace-period re-check must sanitize LIVE_REDIS'
    # A re-check with still-unresolvable IPs must skip, not page a false drift.
    assert 'live crowdsec/redis IPs still unresolvable' in script


def test_audit_skips_invalid_ip_tokens():
    audit = _read('scripts', 'audit.sh')
    assert "sed 's/invalid IP,\\?//g'" in audit, 'audit must drop invalid-IP tokens before comparing'
    assert 'has no IP yet (starting?) — skipped' in audit


# ---------------------------------------------------------------------------
# Fix 2: the watchdog LAPI probe must not impersonate traefik-bouncer
# ---------------------------------------------------------------------------

def test_watchdog_lapi_probe_uses_dedicated_identity():
    script = _read('config', 'watchdog', 'check-crowdsec.sh')
    # The probe authenticates with the dedicated healthcheck key...
    assert "'$WATCHDOG_APPSEC_API_KEY'" in script or '"$WATCHDOG_APPSEC_API_KEY"' in script, \
        'the LAPI probe must use the dedicated healthcheck identity'
    # ...piped as the BARE key (piping the whole 'X-Api-Key: ...' header line
    # makes the in-container header read 'X-Api-Key: X-Api-Key: ...' -> 403).
    assert "printf '%s\\n' \"$WATCHDOG_APPSEC_API_KEY\"" in script, \
        'the probe must pipe the bare key, not a pre-built header line'
    # ...from inside the crowdsec container (stable 127.0.0.1 source)...
    assert 'localhost:8080/v1/decisions/stream' in script
    assert 'http://crowdsec:8080' not in script, \
        'no LAPI HTTP call may originate from the watchdog container'
    # ...and a healthcheck-key failure must NOT re-register traefik-bouncer.
    assert 'LAPI auth probe failed with the dedicated healthcheck key' in script
    assert '[ "$HTTP_CODE" = "403" ] || [ -z "$HAS_TRAEFIK_BOUNCER" ]' not in script, \
        'a probe failure on the healthcheck key must not trigger the traefik self-heal'
    assert '[ -z "$HAS_TRAEFIK_BOUNCER" ]' in script


def test_staleness_loop_still_excludes_the_healthcheck_identity():
    script = _read('config', 'watchdog', 'check-crowdsec.sh')
    assert '[ "$base_name" = "watchdog-appsec-healthcheck" ]' in script, \
        'the healthcheck identity (and its 127.0.0.1 clone) must stay out of the staleness loop'


# ---------------------------------------------------------------------------
# Fix 3: clean-clone bootstrap ordering
# ---------------------------------------------------------------------------

def test_start_script_no_longer_boots_the_tier_before_assets():
    start = _read('scripts', 'start.sh')
    assert 'ensure-security-tier.sh' not in start, \
        'the tier must not boot before 02-credentials/03-config-generator ran'


def test_security_tier_phase_renders_assets_then_boots_the_tier():
    phase = _read('scripts', 'init.d', '03-security-tier.sh')
    assert 'valkey-generated.conf' in phase, 'must render the valkey config'
    assert 'config.yaml.local' in phase, 'must render the crowdsec config'
    # The tier-up is the LAST step: source it after the renders.
    render_pos = phase.find('valkey-generated.conf')
    tier_pos = phase.find('source ./scripts/ensure-security-tier.sh')
    assert tier_pos > render_pos > 0, 'ensure-security-tier must run after the renders'


def test_assets_phase_no_longer_renders_the_moved_files():
    assets = _read('scripts', 'init.d', '04-assets.sh')
    assert 'mktemp ./config/valkey/.valkey-generated.conf' not in assets, \
        'rendering moved to 03-security-tier.sh'
    assert 'generate-config.py' in assets, 'generate-config stays here (tier already up)'


def test_init_d_glob_ordering_renders_before_generate():
    """03-config-generator < 03-security-tier < 04-assets (glob order)."""
    order = sorted(os.listdir(os.path.join(PROJECT_ROOT, 'scripts', 'init.d')))
    assert order.index('03-config-generator.sh') < order.index('03-security-tier.sh')
    assert order.index('03-security-tier.sh') < order.index('04-assets.sh')


# ---------------------------------------------------------------------------
# Fix 4: crowdsec-web-ui config.yaml rendered from template (deprecated envs)
# ---------------------------------------------------------------------------

def _webui_service_block(compose):
    """Return the crowdsec-web-ui service block of a compose file."""
    start = compose.index('  crowdsec-web-ui:')
    m = re.search(r'^  [a-zA-Z0-9_-]+:', compose[start + 5:], flags=re.M)
    return compose[start:] if m is None else compose[start: start + 5 + m.start()]


def test_webui_uses_non_deprecated_config_env():
    compose = _read('docker-compose-security.yaml')
    block = _webui_service_block(compose)
    # The upstream image ignores these as soon as /app/data/config.yaml exists.
    for deprecated in ('- BASE_PATH=', '- TZ=${TZ}', '- AUTH_ENABLED=',
                       '- CROWDSEC_URL=', '- CROWDSEC_USER=',
                       '- CROWDSEC_PROMETHEUS_URL=', '- CROWDSEC_LOOKBACK_PERIOD=',
                       '- CROWDSEC_PASSWORD='):
        assert deprecated not in block, f'deprecated env {deprecated!r} must be gone'
    # Non-deprecated CONFIG_* overrides, applied over the app-managed YAML on
    # every boot (verified against the image's config loader).
    for needed in ('CONFIG_SERVER_BASE_PATH=/crowdsec',
                   'CONFIG_UI_TIME_ZONE=${TZ:-UTC}',
                   'CONFIG_AUTH_ENABLED=${CROWDSEC_WEB_UI_AUTH_ENABLED:-false}',
                   'CONFIG_CROWDSEC_SYNC_LOOKBACK=${CROWDSEC_LOOKBACK_PERIOD:-7d}',
                   'CONFIG_STATISTICS_ENABLED=${CROWDSEC_WEB_UI_STATISTICS_ENABLED:-true}',
                   'CONFIG_INSTANCE_LAPI_URL=http://crowdsec:8080',
                   'CONFIG_INSTANCE_LAPI_AUTH_TYPE=password',
                   'CONFIG_INSTANCE_LAPI_AUTH_USERNAME=${CROWDSEC_WEB_UI_USER:-crowdsec-web-ui}',
                   'CONFIG_INSTANCE_LAPI_AUTH_PASSWORD=${CROWDSEC_WEB_UI_PASSWORD:-}',
                   'CONFIG_INSTANCE_METRICS_URL=http://crowdsec:6060/metrics',
                   'CONFIG_INSTANCE_METRICS_AUTH_TYPE=none'):
        assert needed in block, f'missing {needed}'
    # The app chowns its data dir to the container user on every boot — do not
    # render config files into it (permission fight with the entrypoint).
    assert 'config.yaml.template' not in _read('scripts', 'init.d', '04-assets.sh')


def test_env_dist_documents_the_webui_auth_knob():
    dist = _read('.env.dist')
    assert 'CROWDSEC_WEB_UI_AUTH_ENABLED=false' in dist
    assert 'wizard' in dist, 'the migrated-DB wizard behavior must be documented'


def test_audit_m6_check_understands_the_parametrized_form():
    audit = _read('scripts', 'audit.sh')
    assert 'CROWDSEC_WEB_UI_AUTH_ENABLED' in audit  # the .env knob (compose default false)
    assert "grep -E '^CROWDSEC_WEB_UI_AUTH_ENABLED=' .env" in audit, \
        'M6 must read the effective .env value (CONFIG_AUTH_ENABLED defaults to false)'


# ---------------------------------------------------------------------------
# Fix 5a: socket-proxy healthchecks must prove daemon connectivity
# ---------------------------------------------------------------------------

def test_global_socket_proxy_ping_beats_nc():
    compose = _read('docker-compose-security.yaml')
    assert 'wget -qO- -T 3 http://127.0.0.1:2375/_ping' in compose
    assert 'nc -z 127.0.0.1 2375' not in compose, "'nc -z' cannot detect a stale socket inode"


def test_dashboard_socket_proxy_ping_beats_nc():
    compose = _read('docker-compose-dashboard.yaml')
    assert 'wget -qO- -T 3 http://127.0.0.1:2375/_ping' in compose
    assert 'nc -z 127.0.0.1 2375' not in compose, "'nc -z' cannot detect a stale socket inode"


# ---------------------------------------------------------------------------
# Fix 5b: fresh-deploy defaults
# ---------------------------------------------------------------------------

def test_generator_fails_loudly_without_domains_csv():
    gen = _read('scripts', 'generate-config.py')
    assert 'FATAL ERROR' in gen and 'not found' in gen, \
        'a missing domains.csv must abort loudly (no example domains dragged in)'
    # and nothing in the repo auto-seeds the dist examples
    assert 'domains.csv.dist' not in _read('scripts', 'start.sh')
