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
        # Liveness degrades safely: ANY HTTP response proves the listener is up.
        assert 'HTTP/1' in script, f'{rel} lost its any-response liveness check'


def test_watchdog_receives_the_healthcheck_key():
    compose = _read('docker-compose-watchdog.yaml')
    assert 'WATCHDOG_APPSEC_API_KEY' in compose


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
    compose = _read('docker-compose-watchdog.yaml')
    assert 'CROWDSEC_LAPI_KEY' in compose


def test_noise_fixes_in_compose_files():
    fb = _read('docker-compose-filebrowser.yaml')
    assert 'FB_BASE_URL=' in fb
    assert 'FB_BASEURL=' not in fb
    grafana = _read('docker-compose-observability.yaml')
    assert 'GF_SECURITY_X_XSS_PROTECTION=false' in grafana
