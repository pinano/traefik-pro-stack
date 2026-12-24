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
        assert 'X-Api-Key' in script, f'{rel} does not authenticate its AppSec probe'
        # Liveness degrades safely: a 401 still proves the listener is up.
        assert '401' in script, f'{rel} lost its keyless fallback (401 = listener alive)'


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


def test_noise_fixes_in_compose_files():
    fb = _read('docker-compose-filebrowser.yaml')
    assert 'FB_BASE_URL=' in fb
    assert 'FB_BASEURL=' not in fb
    grafana = _read('docker-compose-observability.yaml')
    assert 'GF_SECURITY_X_XSS_PROTECTION=false' in grafana
