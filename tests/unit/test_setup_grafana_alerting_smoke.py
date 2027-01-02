"""End-to-end smoke tests for the Grafana alerting scripts.

The template-render refactor of da71a72 left a residual $TRIM_CHAIN
reference behind after the chain moved into the python3 payload builder:
the script died with 'TRIM_CHAIN: unbound variable' under set -u on the
next 'make start'. Neither 'bash -n' nor the string-level contract tests
could catch it, because the failure only appears when the script is
EXECUTED. These tests run the whole scripts under bash -u against a
stubbed docker, so every bash and python3 line (heredoc, payload builder,
provisioning and receiver-test flow) executes without a Docker daemon or
a running Grafana — and the exact payload that would reach Grafana is
captured and asserted.
"""

import json
import os
import re
import subprocess

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))

DOCKER_STUB = r'''#!/bin/bash
# docker stub: answers every call the alerting scripts make. URL dispatch is
# driven by the DOCKER_STUB_RESPONSES json file ({url-substring: body}); call
# arguments are logged; the stdin curl config (with any data = "..." body) is
# appended to the config log for the test to assert on.
LOG="${DOCKER_STUB_LOG:?}"
printf '%s\n' "$*" >> "$LOG"

case "$*" in
    *"label=com.docker.compose.service=grafana"*) echo "stub-grafana"; exit 0 ;;
    *"{{.State.Running}}"*) echo "true"; exit 0 ;;
esac

url="no-url"
for a in "$@"; do
    case "$a" in http://*|https://*) url="$a" ;; esac
done

if [ -n "${DOCKER_STUB_CONFIG_LOG:-}" ]; then
    printf '──── %s\n' "$url" >> "$DOCKER_STUB_CONFIG_LOG"
    cat >> "$DOCKER_STUB_CONFIG_LOG"
fi

python3 -c '
import json, os, sys
url = sys.argv[1]
with open(os.environ["DOCKER_STUB_RESPONSES"]) as f:
    rules = json.load(f)
for match, body in rules.items():
    if match in url:
        print(body)
        break
else:
    print("{}")
' "$url"
'''


def _unescape_cconfig(s):
    """Reverse curl's config escaping inside quoted values: \\X -> X."""
    out, i = [], 0
    while i < len(s):
        if s[i] == '\\' and i + 1 < len(s):
            out.append(s[i + 1])
            i += 2
        else:
            out.append(s[i])
            i += 1
    return ''.join(out)


def _extract_data_chunks(config_log_text):
    """Return the unescaped 'data = ...' bodies from a captured config log."""
    chunks = []
    for line in config_log_text.splitlines():
        m = re.match(r'^data = "(.*)"$', line)
        if m:
            chunks.append(_unescape_cconfig(m.group(1)))
    return chunks


def _write_stub(tmp_path, responses):
    stub_bin = tmp_path / 'bin'
    stub_bin.mkdir(exist_ok=True)
    (stub_bin / 'docker').write_text(DOCKER_STUB)
    (stub_bin / 'docker').chmod(0o755)
    responses_file = tmp_path / 'responses.json'
    responses_file.write_text(json.dumps(responses))
    return stub_bin, responses_file


def _base_env(tmp_path, stub_bin, responses_file, extra):
    env = dict(os.environ)
    env['PATH'] = f"{stub_bin}{os.pathsep}{env.get('PATH', '')}"
    env.update({
        'PROJECT_NAME': 'smoketest',
        'GRAFANA_ENABLED': 'true',
        'GRAFANA_PAUSE_HOST_RESOURCES': 'false',
        'DASHBOARD_ADMIN_USER': 'admin',
        'DASHBOARD_ADMIN_PASSWORD': 'stub-pass"with\\quote',
        'WATCHDOG_TELEGRAM_BOT_TOKEN': 'stub-token',
        'WATCHDOG_TELEGRAM_RECIPIENT_ID': 'stub-chat',
        'DOMAIN': 'stub-example.com',
        'DOCKER_STUB_LOG': str(tmp_path / 'docker.log'),
        'DOCKER_STUB_CONFIG_LOG': str(tmp_path / 'config.log'),
        'DOCKER_STUB_RESPONSES': str(responses_file),
    })
    env.update(extra)
    return env


def _run_script(env, script):
    return subprocess.run(
        ['bash', '-u', os.path.join(PROJECT_ROOT, 'scripts', script)],
        cwd=PROJECT_ROOT, env=env, capture_output=True, text=True, timeout=120,
    )


def test_setup_grafana_alerting_runs_clean_under_set_u(tmp_path):
    legacy_cp = {
        "uid": "stubuid",
        "name": "Telegram",
        "type": "telegram",
        "disableResolveMessage": False,
        "settings": {"chatid": "stub-chat", "bottoken": "stub-token"},
    }
    stub_bin, responses_file = _write_stub(tmp_path, {
        "api/health": '{"database": "ok"}',
        "api/org": '{"id": 1}',
        "provisioning/contact-points": json.dumps([legacy_cp]),
        "provisioning/policies": '{"policies updated": true}',
    })
    env = _base_env(tmp_path, stub_bin, responses_file, {})

    proc = _run_script(env, 'setup-grafana-alerting.sh')

    assert 'unbound variable' not in proc.stderr, \
        'no variable may be referenced before assignment under set -u'
    assert proc.returncode == 0, f'script failed: stdout={proc.stdout!r} stderr={proc.stderr!r}'
    assert 'Grafana Alerting ready' in proc.stdout, 'the happy path must run to completion'

    # The provisioning payloads ride the stdin curl config: the contact-point
    # PUT and the notification-policy PUT (the stub returns no receiver, so
    # the policy PUT runs too).
    config_log = (tmp_path / 'config.log').read_text()
    bodies = _extract_data_chunks(config_log)
    assert len(bodies) == 2, f'expected exactly two provisioning bodies, got {len(bodies)}'
    payload = json.loads(bodies[0])
    assert payload['name'] == 'Telegram'
    assert payload['type'] == 'telegram'
    assert payload['settings']['chatid'] == 'stub-chat'
    message = payload['settings']['message']

    assert '__TRIM_CHAIN__' not in message, 'placeholder must be rendered away'
    assert 'trimSuffix' not in message, \
        'Sprig helpers do not exist in Grafana Alerting templates'
    assert '(or $first.Labels.host "unknown")' in message, \
        'the host label must be guarded against missing values'
    assert r'reReplaceAll "\\.stub' in message, \
        f'domain trim chain must be RE2-escaped with doubled backslashes, got: {message!r}'

    # The policy payload is authored multi-line: curl's -d semantics require
    # a single-line body in the config.
    policy = json.loads(bodies[1])
    assert policy['receiver'] == 'Telegram'
    assert '\n' not in bodies[1], 'the policy body must be single-line'


def test_grafana_template_helper_runs_clean_under_set_u(tmp_path):
    # The legacy contact-point uid (cpuid123) is the INTEGRATION uid; the
    # receiver is addressed by its own metadata.name (rcvname456).
    legacy_cp = {
        "uid": "cpuid123",
        "name": "Telegram",
        "type": "telegram",
        "disableResolveMessage": False,
        "settings": {
            "chatid": "stub-chat",
            "bottoken": "[REDACTED]",
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
            "message": "{{- $host := (or $first.Labels.host \"unknown\") -}}",
        },
    }
    receiver = {
        "kind": "ReceiverList",
        "items": [{
            "metadata": {"name": "rcvname456", "uid": "rcvname456"},
            "spec": {
                "title": "Telegram",
                "integrations": [{
                    "uid": "cpuid123",
                    "type": "telegram",
                    "version": "1",
                    "disableResolveMessage": False,
                    "settings": {"chatid": "stub-chat"},
                    "secureFields": {"bottoken": True},
                }],
            },
        }],
    }
    stub_bin, responses_file = _write_stub(tmp_path, {
        "api/health": '{"database": "ok"}',
        "api/org": '{"id": 1}',
        "provisioning/contact-points": json.dumps([legacy_cp]),
        "receivers/rcvname456/test": '{"status": "success", "duration": "7ms"}',
        "namespaces/default/receivers": json.dumps(receiver),
    })
    env = _base_env(tmp_path, stub_bin, responses_file, {})

    proc = _run_script(env, 'test-grafana-template.sh')

    assert 'unbound variable' not in proc.stderr, \
        'no variable may be referenced before assignment under set -u'
    assert proc.returncode == 0, f'script failed: stdout={proc.stdout!r} stderr={proc.stderr!r}'
    assert 'Contact point template evaluated and delivered' in proc.stdout

    docker_log = (tmp_path / 'docker.log').read_text()
    # The test endpoint must be addressed by the receiver metadata.name
    # resolved from the notifications API — never by the contact-point uid.
    assert 'receivers/rcvname456/test' in docker_log
    assert 'receivers/cpuid123' not in docker_log

    config_log = (tmp_path / 'config.log').read_text()
    bodies = _extract_data_chunks(config_log)
    assert len(bodies) == 1, f'expected exactly one test body, got {len(bodies)}'
    body = json.loads(bodies[0])

    # Basic-auth credentials must round-trip the curl-config escaping: the
    # stub password contains both a quote and a backslash.
    for m in re.finditer(r'^user = "(.*)"$', config_log, re.M):
        assert _unescape_cconfig(m.group(1)) == 'admin:stub-pass"with\\quote'

    integration = body['integration']
    assert integration['uid'] == 'cpuid123'
    assert integration['type'] == 'telegram', 'type is mandatory on Grafana 13'
    assert integration['version'] == '1'
    # The provisioning GET redacts stored secrets ("[REDACTED]"): the payload
    # must carry the LIVE token from WATCHDOG_TELEGRAM_BOT_TOKEN, or Grafana
    # calls api.telegram.org/bot[REDACTED]/sendMessage (404, verified live).
    assert integration['settings']['bottoken'] == 'stub-token', \
        'the live bot token must be injected: the GET only returns [REDACTED]'
    assert '[REDACTED]' not in json.dumps(body), \
        'the redacted placeholder must never leak into the test payload'
    assert 'secureFields' not in integration, 'secureFields is a GET-time marker only'

    assert body['alert']['labels']['alertname'] == 'TelegramTemplateTest'


def test_grafana_template_helper_skips_when_grafana_disabled(tmp_path):
    stub_bin, responses_file = _write_stub(tmp_path, {})
    env = _base_env(tmp_path, stub_bin, responses_file, {'GRAFANA_ENABLED': 'false'})

    proc = _run_script(env, 'test-grafana-template.sh')

    assert proc.returncode == 0, proc.stderr
    assert 'skipping template test' in proc.stdout
    assert not (tmp_path / 'docker.log').exists(), \
        'no docker call may happen when Grafana is disabled'
