"""Regression tests for the LAPI self-heal classification in
config/watchdog/check-crowdsec.sh.

Incident (2027-01-02, production): under a traffic peak, `cscli lapi status`
failed at the transport layer and CrowdSec v1.8.3 prefixed that with the
same "failed to authenticate to Local API (LAPI): ..." wording used for real
credential errors. The watchdog matched the prefix, ran
`cscli machines add --auto --force` and restarted the CrowdSec container in
the middle of the peak, then paged a false "LAPI is not healthy" after a
fixed 5s wait.

The fix: retry the status check, classify STRICTLY (transport patterns win,
only unambiguous credential errors self-heal) and poll after a repair
restart instead of sleeping a fixed 5s.

These tests run the whole script under bash -u against a stubbed docker:
the lapi-status answers are driven by a call counter, so the tests can make
the LAPI fail the first N calls and recover afterwards, asserting exactly
when `cscli machines add`/`docker restart` may run.
"""

import os
import subprocess
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = PROJECT_ROOT / 'config' / 'watchdog' / 'check-crowdsec.sh'

# v1.8.3 prefixes transport errors with the auth-looking wording: this exact
# shape (auth prefix + connection refused) is what caused the incident.
TRANSPORT_REFUSED = (
    'Error: cscli lapi status: failed to authenticate to Local API (LAPI): '
    'Post "http://0.0.0.0:8080/v1/watchers/login": '
    'dial tcp 0.0.0.0:8080: connect: connection refused'
)
TRANSPORT_TIMEOUT = (
    'Error: cscli lapi status: failed to authenticate to Local API (LAPI): '
    'Post "http://0.0.0.0:8080/v1/watchers/login": '
    'context deadline exceeded (Client.Timeout exceeded)'
)
# The transport failure can surface with the local endpoints in the message:
# an ephemeral port (:40128) must not match a bare '401' credential pattern,
# and 'Client.Timeout' needs a case-insensitive grep to read as a timeout.
TRANSPORT_EPHEMERAL_PORT = (
    'Error: cscli lapi status: failed to authenticate to Local API (LAPI): '
    'Post "http://127.0.0.1:8080/v1/watchers/login": '
    'read tcp 127.0.0.1:40128->127.0.0.1:8080: broken pipe'
)
TRANSPORT_REQUEST_CANCELED = (
    'Error: cscli lapi status: failed to authenticate to Local API (LAPI): '
    'Post "http://127.0.0.0:8080/v1/watchers/login": '
    'net/http: request canceled (Client.Timeout exceeded while awaiting headers)'
)
AUTH_ERRORS = (
    'Error: cscli lapi status: failed to authenticate to Local API (LAPI): '
    'incorrect username or password (HTTP 401)',
    'Error: cscli lapi status: machine "watchdog" not found in the database',
)

CURL_STUB = r'''#!/bin/bash
# curl stub: the ONLY network call the check makes is the Telegram POST via
# lib-telegram.sh — the bot token travels in the stdin -K config, the payload
# in argv. A bot URL in argv is a secret-transport bug: hard fail.
# Logs go to their OWN file (CROWDSEC_TEST_CURL_LOG), never to the docker log:
# an alert body quoting 'cscli lapi status' would otherwise pollute the
# docker-call counting the tests rely on.
CURLLOG="${CROWDSEC_TEST_CURL_LOG:?}"
printf '%s\n' "$*" >> "$CURLLOG"
case "$*" in
    *api.telegram.org*)
        printf 'TOKEN-IN-ARGV: %s\n' "$*" >> "$CURLLOG"
        exit 1
        ;;
esac

INPUT=$(cat)
printf 'stdin: %s\n' "$INPUT" >> "$CURLLOG"

case "$INPUT" in
    *api.telegram.org/bot*)
        payload="${*#*-d }"
        # One line per send: jq's payload is pretty-printed, collapse it so
        # the tests can count and grep messages.
        printf '%s\n' "$(printf '%s' "$payload" | tr '\n' ' ')" >> "${CROWDSEC_TEST_TELEGRAM_LOG:?}"
        echo '{"ok":true}'
        ;;
    *)
        echo '{}'
        ;;
esac
'''

DOCKER_STUB = r'''#!/bin/bash
# docker stub: answers the container/inspect calls the check makes and drives
# `cscli lapi status` with a call counter (fail the first
# CROWDSEC_STUB_FAIL_FIRST calls with CROWDSEC_STUB_LAPI_ERROR, then recover).
# Every invocation is logged so the tests can assert which commands ran.
LOG="${CROWDSEC_TEST_LOG:?}"
printf '%s\n' "$*" >> "$LOG"

case "$*" in
    *"cscli lapi status"*)
        n=$(cat "${CROWDSEC_STUB_COUNTER:?}" 2>/dev/null || echo 0)
        n=$((n + 1))
        printf '%s' "$n" > "${CROWDSEC_STUB_COUNTER:?}"
        if [ "$n" -le "${CROWDSEC_STUB_FAIL_FIRST:-0}" ]; then
            printf '%s\n' "${CROWDSEC_STUB_LAPI_ERROR:?}" >&2
            exit 1
        fi
        echo "You can successfully interact with Local API"
        exit 0
        ;;
    *"cscli machines add"*)
        echo "Machine 'watchdog' successfully added"
        exit 0
        ;;
    *"cscli bouncers"*)
        echo "Error: cscli: unable to connect to the Local API" >&2
        exit 1
        ;;
    *"cscli decisions"*|*"cscli alerts"*)
        echo "[]"
        exit 0
        ;;
    *wget*)
        echo "HTTP/1.1 200 OK"
        exit 0
        ;;
    *valkey-cli*)
        exit 0
        ;;
esac

case "$*" in
    *restart*)
        printf 'docker-restart\n' >> "$LOG"
        exit 0
        ;;
esac

case "$*" in
    *.State.Status*)
        echo "running"
        ;;
    *NetworkSettings*)
        echo ""
        ;;
    *ps*)
        case "$*" in
            *service=crowdsec-db*|*service=redis*|*service=traefik*) echo "" ;;
            *service=crowdsec*) echo "crowdsec-ct" ;;
            *) echo "" ;;
        esac
        ;;
    *)
        echo ""
        ;;
esac
'''


def _run(tmp_path, *, fail_first, lapi_error, retry_attempts=0, poll_tries=2):
    stub_bin = tmp_path / 'bin'
    stub_bin.mkdir(exist_ok=True)
    (stub_bin / 'docker').write_text(DOCKER_STUB)
    (stub_bin / 'docker').chmod(0o755)
    (stub_bin / 'curl').write_text(CURL_STUB)
    (stub_bin / 'curl').chmod(0o755)
    (tmp_path / 'lapi_counter').write_text('0')

    env = dict(os.environ)
    env.update({
        'PATH': f"{stub_bin}{os.pathsep}{env.get('PATH', '')}",
        'PROJECT_NAME': 'smoketest',
        'CROWDSEC_CONTAINER': 'crowdsec',
        'WATCHDOG_LIB_TELEGRAM': str(PROJECT_ROOT / 'config' / 'watchdog' / 'lib-telegram.sh'),
        'WATCHDOG_ALERT_STATE_DIR': str(tmp_path / 'state'),
        'WATCHDOG_TELEGRAM_BOT_TOKEN': 'stub-token',
        'WATCHDOG_TELEGRAM_RECIPIENT_ID': 'stub-chat',
        'SERVER_DOMAIN': 'stub-example.com',
        # Keep the pinned-IP drift and network-attachment sections out of the
        # way: the stub env has no generated config to compare against.
        'WATCHDOG_DYN_CONFIG_FILE': str(tmp_path / 'no-dyn-config.yaml'),
        'CROWDSEC_TEST_LOG': str(tmp_path / 'docker.log'),
        'CROWDSEC_TEST_CURL_LOG': str(tmp_path / 'curl.log'),
        'CROWDSEC_TEST_TELEGRAM_LOG': str(tmp_path / 'telegram.log'),
        'CROWDSEC_STUB_COUNTER': str(tmp_path / 'lapi_counter'),
        'CROWDSEC_STUB_FAIL_FIRST': str(fail_first),
        'CROWDSEC_STUB_LAPI_ERROR': lapi_error,
        # Fast loops for the tests; production defaults live in the script.
        'LAPI_RETRY_ATTEMPTS': str(retry_attempts),
        'LAPI_RETRY_DELAY': '1',
        'LAPI_RESTART_SETTLE': '1',
        'LAPI_RESTART_POLL_TRIES': str(poll_tries),
        'LAPI_RESTART_POLL_DELAY': '1',
    })
    return subprocess.run(
        ['bash', '-u', str(SCRIPT)],
        cwd=PROJECT_ROOT, env=env, capture_output=True, text=True, timeout=120,
    )


@pytest.fixture(autouse=True)
def _settle_stamp():
    """The script sleeps 30s on its very first run (boot settle stamp); the
    stamp file is global, so create it to keep the tests fast."""
    stamp = Path('/tmp/crowdsec_check_settled')
    existed = stamp.exists()
    stamp.touch()
    yield
    if not existed:
        stamp.unlink(missing_ok=True)


def _log(tmp_path):
    return (tmp_path / 'docker.log').read_text()


def _telegram(tmp_path):
    tlog = tmp_path / 'telegram.log'
    if not tlog.exists():
        return []
    return [line for line in tlog.read_text().splitlines() if line.strip()]


# Every test here runs the whole script, and the script hard-requires the
# docker socket (its -S guard exits 1 without it): skip the whole module on
# runners without one instead of failing.
pytestmark = pytest.mark.skipif(not os.path.exists('/var/run/docker.sock'),
                                reason='the check requires /var/run/docker.sock to exist')


@pytest.mark.parametrize('lapi_error', [TRANSPORT_REFUSED, TRANSPORT_TIMEOUT,
                                        TRANSPORT_EPHEMERAL_PORT,
                                        TRANSPORT_REQUEST_CANCELED])
def test_transport_error_never_self_heals(tmp_path, lapi_error):
    proc = _run(tmp_path, fail_first=999, lapi_error=lapi_error)

    assert 'unbound variable' not in proc.stderr
    assert proc.returncode == 1, f'expected the LAPI-down exit, got: {proc.stdout!r}'
    log = _log(tmp_path)
    assert 'cscli machines add' not in log, \
        'a transport failure must never re-register machines'
    assert 'docker-restart' not in log, \
        'a transport failure must never restart the container mid-peak'
    assert 'skipping credential self-heal' in proc.stdout
    # Alerting is still correct: LAPI down is down, whatever the cause.
    assert any('LAPI unhealthy' in m for m in _telegram(tmp_path))


def test_lapi_status_is_retried_before_classification(tmp_path):
    proc = _run(tmp_path, fail_first=999, lapi_error=TRANSPORT_REFUSED,
                retry_attempts=1)

    assert proc.returncode == 1
    log = _log(tmp_path)
    assert log.count('cscli lapi status') == 2, \
        'one initial attempt plus one retry before classifying the failure'
    assert 'retrying (1/1)' in proc.stdout
    assert 'cscli machines add' not in log


@pytest.mark.parametrize('lapi_error', AUTH_ERRORS)
def test_auth_error_triggers_self_heal_and_polls(tmp_path, lapi_error):
    # Calls 1-3 fail (initial + 2 post-restart polls), call 4 succeeds: the
    # poll loop must keep waiting for the LAPI instead of giving up at 5s.
    proc = _run(tmp_path, fail_first=3, lapi_error=lapi_error)

    assert 'unbound variable' not in proc.stderr
    log = _log(tmp_path)
    assert 'cscli machines add' in log, 'a real credential error must self-heal'
    assert 'docker-restart' in log
    assert log.count('cscli lapi status') == 4, \
        'post-restart polling must re-check the LAPI until it answers'
    messages = _telegram(tmp_path)
    assert any('auto-repair completed' in m for m in messages)
    assert not any('LAPI unhealthy' in m for m in messages)


def test_failed_self_heal_still_alerts(tmp_path):
    proc = _run(tmp_path, fail_first=999, lapi_error=AUTH_ERRORS[0], poll_tries=1)

    assert proc.returncode == 1
    log = _log(tmp_path)
    # The repair ran exactly once...
    assert log.count('cscli machines add') == 1
    assert log.count('docker-restart') == 1
    # ...and the genuine LAPI outage is still paged afterwards.
    assert any('LAPI unhealthy' in m for m in _telegram(tmp_path))
    assert not any('auto-repair completed' in m for m in _telegram(tmp_path))
