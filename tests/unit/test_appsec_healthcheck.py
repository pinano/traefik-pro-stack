import os

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))


def _read(*parts):
    with open(os.path.join(PROJECT_ROOT, *parts)) as f:
        return f.read()


def test_appsec_probes_use_dedicated_key():
    """All three AppSec probes authenticate with the dedicated healthcheck key.

    Keyless probes make CrowdSec log 'Unauthorized request ... missing API
    key' on every 5-minute cycle (~288 lines/day/host).
    """
    for rel in (
        'config/watchdog/check-crowdsec.sh',
        'scripts/appsec-self-heal.sh',
        'scripts/health.sh',
    ):
        script = _read(rel)
        # The AppSec endpoint authenticates via X-Crowdsec-Appsec-Api-Key
        # (the LAPI X-Api-Key header is IGNORED there — 'missing API key').
        assert 'X-Crowdsec-Appsec-Api-Key' in script, f'{rel} does not authenticate its AppSec probe'
        # AppSec also requires the protocol headers: without
        # X-Crowdsec-Appsec-Ip it answers 500 and logs an error per probe.
        assert 'X-Crowdsec-Appsec-Ip' in script, f'{rel} does not send the full AppSec protocol header set'
        # Liveness degrades safely: ANY HTTP response proves the listener is up.
        assert 'HTTP/1' in script, f'{rel} lost its any-response liveness check'


def test_watchdog_receives_the_healthcheck_key():
    compose = _read('docker-compose-watchdog.yaml')
    assert 'WATCHDOG_APPSEC_API_KEY' in compose


def test_probes_never_pass_secrets_in_argv():
    """Keys are piped via stdin, never expanded into a process argv.

    An inline -H "X-Api-Key: $KEY" or 'docker exec -e KEY=...' exposes the
    secret to any process listing (ps) inside the watchdog container for the
    duration of the probe.
    """
    script = _read('config', 'watchdog', 'check-crowdsec.sh')
    assert 'X-Api-Key: $CROWDSEC_LAPI_KEY' not in script, 'LAPI key passed in argv'
    assert '-e AK=' not in script, 'AppSec key passed in argv'
    assert 'read -r KEY' in script, 'LAPI key check does not read the key from stdin'
    for rel in (
        'config/watchdog/check-crowdsec.sh',
        'scripts/appsec-self-heal.sh',
        'scripts/health.sh',
    ):
        assert 'read -r AK' in _read(rel), f'{rel} does not read the AppSec key from stdin'


def test_bouncer_registration_is_idempotent():
    """Boot registers keys via pre-check, never a doomed add.

    An unconditional 'cscli bouncers add' makes the LAPI log a raw
    'duplicate key ... bouncers_name_key' ERROR on every start.
    """
    boot = _read('scripts', 'init.d', '06-boot.sh')
    assert 'bouncers list -o json' in boot
    assert 'watchdog-appsec-healthcheck' in boot


def test_stale_bouncer_prune_handles_auto_created_clones():
    """The prune must re-register the parent for auto-created 'name@ip' clones.

    'cscli bouncers delete name@ip' on an auto-created clone only prints a
    warning and returns 0 — the entry is never removed. The parent must be
    deleted and re-added with the same key, which needs CROWDSEC_LAPI_KEY in
    the watchdog container.
    """
    script = _read('config', 'watchdog', 'check-crowdsec.sh')
    assert 'cscli bouncers delete "$PARENT"' in script
    assert 'bouncers add \'"$PARENT"\' --key "$KEY"' in script
    # Re-registering a foreign parent with the traefik LAPI key would
    # overwrite that bouncer's own identity — the prune must be restricted.
    assert '[ "$PARENT" != "traefik-bouncer" ]' in script
    # The healthcheck identity never does a decisions pull (its last_pull is
    # frozen by AppSec's auth cache) — it must not enter the staleness loop.
    assert 'watchdog-appsec-healthcheck' in script
    compose = _read('docker-compose-watchdog.yaml')
    assert 'CROWDSEC_LAPI_KEY' in compose
    # Exactly one declaration: a duplicated env key makes compose warn.
    assert compose.count('CROWDSEC_LAPI_KEY=') == 1, 'CROWDSEC_LAPI_KEY is duplicated in the watchdog compose'


def test_noise_fixes_in_compose_files():
    fb = _read('docker-compose-filebrowser.yaml')
    assert 'FB_BASE_URL=' in fb
    assert 'FB_BASEURL=' not in fb
    grafana = _read('docker-compose-observability.yaml')
    assert 'GF_SECURITY_X_XSS_PROTECTION=false' in grafana


def test_probes_send_a_named_user_agent():
    """CrowdSec warns 'bad user agent Wget' on busybox wget's default UA.

    Every probe (LAPI + AppSec in all three scripts) must identify itself
    with a named 'name/version' User-Agent.
    """
    assert _read('config', 'watchdog', 'check-crowdsec.sh').count('-U "watchdog-probe/1.0"') == 2, \
        'both the LAPI and the AppSec probe in the watchdog check must set the UA'
    for rel in ('scripts/appsec-self-heal.sh', 'scripts/health.sh'):
        script = _read(*rel.split('/'))
        assert '-U "watchdog-probe/1.0"' in script, f'{rel} AppSec probe must set the UA'


def test_acquis_database_regexps_are_anchored():
    """A loose '.*-db' also matches the stack's own PostgreSQL container
    (stack-crowdsec-db-1) and feeds it to the mysql parser."""
    acquis = _read('config', 'crowdsec', 'acquis-base.yaml')
    assert '".*-db$"' in acquis
    assert '".*-mariadb$"' in acquis
    assert '".*-db"' not in acquis, 'unanchored regexp must not survive'
