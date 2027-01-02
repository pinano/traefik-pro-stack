"""End-to-end smoke test for scripts/setup-grafana-alerting.sh.

The template-render refactor of da71a72 left a residual $TRIM_CHAIN
reference behind after the chain moved into the python3 payload builder:
the script died with 'TRIM_CHAIN: unbound variable' under set -u on the
next 'make start'. Neither 'bash -n' nor the string-level contract tests
could catch it, because the failure only appears when the script is
EXECUTED. This test runs the whole script under bash -u against a
stubbed docker, so every bash and python3 line (heredoc, payload builder,
provisioning flow) executes without a Docker daemon or a running Grafana.
"""

import json
import os
import subprocess

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))

DOCKER_STUB = r'''#!/bin/bash
# docker stub: answers every call setup-grafana-alerting.sh makes.
LOG="${DOCKER_STUB_LOG:?}"
printf '%s\n' "$*" >> "$LOG"

# capture --data-raw payloads (the provisioning JSON)
prev=""
for a in "$@"; do
    if [ "$prev" = "--data-raw" ] && [ -n "${DOCKER_STUB_PAYLOAD:-}" ]; then
        printf '%s' "$a" > "$DOCKER_STUB_PAYLOAD"
    fi
    prev="$a"
done

case "$*" in
    *"label=com.docker.compose.service=grafana"*) echo "stub-grafana"; exit 0 ;;
    *"{{.State.Running}}"*) echo "true"; exit 0 ;;
esac

url="${*: -1}"
case "$url" in
    *api/health*)           echo '{"database": "ok"}' ;;
    *api/org*)              echo '{"id": 1}' ;;
    *contact-points*)       echo '[{"uid":"stubuid","name":"Telegram"}]' ;;
    *provisioning/policies) echo '{"receiver": "Telegram"}' ;;
    *)                      echo '{}' ;;
esac
'''


def test_setup_grafana_alerting_runs_clean_under_set_u(tmp_path):
    stub_bin = tmp_path / 'bin'
    stub_bin.mkdir()
    (stub_bin / 'docker').write_text(DOCKER_STUB)
    (stub_bin / 'docker').chmod(0o755)
    payload_file = tmp_path / 'payload.json'
    stub_log = tmp_path / 'docker.log'

    env = dict(os.environ)
    env['PATH'] = f"{stub_bin}{os.pathsep}{env.get('PATH', '')}"
    env.update({
        'PROJECT_NAME': 'smoketest',
        'GRAFANA_ENABLED': 'true',
        'GRAFANA_PAUSE_HOST_RESOURCES': 'false',
        'DASHBOARD_ADMIN_USER': 'admin',
        'DASHBOARD_ADMIN_PASSWORD': 'stubpass',
        'WATCHDOG_TELEGRAM_BOT_TOKEN': 'stub-token',
        'WATCHDOG_TELEGRAM_RECIPIENT_ID': 'stub-chat',
        'DOMAIN': 'stub-example.com',
        'DOCKER_STUB_LOG': str(stub_log),
        'DOCKER_STUB_PAYLOAD': str(payload_file),
    })

    proc = subprocess.run(
        ['bash', '-u', os.path.join(PROJECT_ROOT, 'scripts', 'setup-grafana-alerting.sh')],
        cwd=PROJECT_ROOT, env=env, capture_output=True, text=True, timeout=120,
    )

    assert 'unbound variable' not in proc.stderr, \
        'no variable may be referenced before assignment under set -u'
    assert proc.returncode == 0, f'script failed: stdout={proc.stdout!r} stderr={proc.stderr!r}'
    assert 'Grafana Alerting ready' in proc.stdout, 'the happy path must run to completion'

    payload = json.loads(payload_file.read_text())
    assert payload['name'] == 'Telegram'
    assert payload['type'] == 'telegram'
    assert payload['settings']['chatid'] == 'stub-chat'
    message = payload['settings']['message']

    # The template must reach the API fully rendered: no placeholder left,
    # the native reReplaceAll chain with the RE2-escaped domain, and the
    # host guard.
    assert '__TRIM_CHAIN__' not in message, 'placeholder must be rendered away'
    assert 'trimSuffix' not in message, \
        'Sprig helpers do not exist in Grafana Alerting templates'
    assert '(or $first.Labels.host "unknown")' in message, \
        'the host label must be guarded against missing values'
    assert r'reReplaceAll "\\.stub' in message, \
        f'domain trim chain must be RE2-escaped with doubled backslashes, got: {message!r}'

    # The provisioning flow must have updated the contact point.
    assert 'contact-points/stubuid' in stub_log.read_text(), \
        'the existing contact point must be PATCHed with the rendered template'
