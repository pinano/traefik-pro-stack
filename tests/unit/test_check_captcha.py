"""End-to-end smoke tests for config/watchdog/check-captcha.sh.

A revoked captcha secret is invisible in production: the bouncer plugin
reads only the boolean 'success' of the provider's siteverify response and
logs failures at Debug level, so every captcha remediation degrades into an
unresolvable loop for real users with zero INFO-log footprint. The check
probes siteverify with a dummy token per key set — the error-codes
distinguish a dead secret ('invalid-input-secret') from a live one
('invalid-input-response').

These tests run the whole script under bash -u against a stubbed curl, so
every line executes without network access: the dead secret must page via
Telegram naming the affected domains, the live one must stay silent, the
secret must travel to curl via stdin (never argv), repeats must be
suppressed and a recovered key must send the single green notice.
"""

import json
import os
import subprocess

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
SCRIPT = os.path.join(PROJECT_ROOT, 'config', 'watchdog', 'check-captcha.sh')

CURL_STUB = r'''#!/bin/bash
# curl stub: dispatches on the call shape. Provider probes carry the
# siteverify URL in argv and the secret in the stdin body (BY DESIGN);
# Telegram sends carry the bot URL in the stdin -K config and the payload
# in argv. A secret or a bot URL in argv is a transport bug: hard fail.
LOG="${CAPTCHA_TEST_LOG:?}"
printf '%s\n' "$*" >> "$LOG"
case "$*" in
    *secret=*|*api.telegram.org*)
        printf 'SECRET-IN-ARGV: %s\n' "$*" >> "$LOG"
        exit 1
        ;;
esac

INPUT=$(cat)
printf 'stdin: %s\n' "$INPUT" >> "$LOG"

case "$*" in
    *challenges.cloudflare.com/turnstile/v0/siteverify*|*api.hcaptcha.com/siteverify*|*google.com/recaptcha/api/siteverify*)
        secret="${INPUT#secret=}"
        secret="${secret%%&*}"
        python3 -c '
import json, sys
with open(sys.argv[1]) as f:
    rules = json.load(f)
print(rules.get(sys.argv[2], rules.get("default", "")))
' "${CAPTCHA_STUB_RESPONSES:?}" "$secret"
        ;;
    *)
        case "$INPUT" in
            *api.telegram.org/bot*)
                payload="${*#*-d }"
                # One line per send: jq's payload is pretty-printed, collapse it
                # so the test can count messages.
                printf '%s\n' "$(printf '%s' "$payload" | tr '\n' ' ')" >> "${CAPTCHA_TEST_TELEGRAM_LOG:?}"
                echo '{"ok":true}'
                ;;
            *)
                echo '{}'
                ;;
        esac
        ;;
esac
'''

DEAD_SECRET = 'dead-secret-000'
ALIVE_SECRET = 'alive-secret-111'
ALIVE_HCAPTCHA_SECRET = 'alive-hcaptcha-secret-222'
CSV_CONTENT = (
    'root_domain,provider,site_key,secret_key\n'
    'dead-a.com,turnstile,siteA,dead-secret-000\n'
    'dead-b.com,turnstile,siteA,dead-secret-000\n'
    # Padded and uppercased on purpose: field handling must mirror
    # scripts/generate-config.py (strip every column, lowercase provider), so
    # this row groups into the SAME key set as dead-a/dead-b.
    '  dead-c.com , TURNSTILE , siteA , dead-secret-000  \n'
    # CRLF line ending: the \r must be stripped from the RECORD, or it poisons
    # the secret sent to siteverify (secret=dead-secret-000\r -> false dead).
    'dead-crlf.com,turnstile,siteA,dead-secret-000\r\n'
    'alive.com,turnstile,siteC,alive-secret-111\n'
    # hCaptcha answers replays with invalid-or-already-seen-response (no
    # -input-): a live hcaptcha key must read as alive, never unverifiable.
    'hcaptcha-alive.com,hcaptcha,siteH,alive-hcaptcha-secret-222\n'
)

RESPONSES = {
    DEAD_SECRET: '{"success": false, "error-codes": ["invalid-input-secret"]}',
    ALIVE_SECRET: '{"success": false, "error-codes": ["invalid-input-response"]}',
    ALIVE_HCAPTCHA_SECRET: '{"success": false, "error-codes": ["invalid-or-already-seen-response"]}',
}


def _setup(tmp_path, responses):
    stub_bin = tmp_path / 'bin'
    stub_bin.mkdir(exist_ok=True)
    (stub_bin / 'curl').write_text(CURL_STUB)
    (stub_bin / 'curl').chmod(0o755)
    responses_file = tmp_path / 'responses.json'
    responses_file.write_text(json.dumps(responses))
    csv_file = tmp_path / 'captcha_keys.csv'
    csv_file.write_text(CSV_CONTENT)
    return responses_file, csv_file


def _run(tmp_path, responses_file, csv_file):
    env = dict(os.environ)
    env.update({
        'PATH': f"{tmp_path / 'bin'}{os.pathsep}{env.get('PATH', '')}",
        'WATCHDOG_CAPTCHA_KEYS_FILE': str(csv_file),
        'WATCHDOG_LIB_TELEGRAM': os.path.join(PROJECT_ROOT, 'config', 'watchdog', 'lib-telegram.sh'),
        'WATCHDOG_ALERT_STATE_DIR': str(tmp_path / 'state'),
        'WATCHDOG_TELEGRAM_BOT_TOKEN': 'stub-token',
        'WATCHDOG_TELEGRAM_RECIPIENT_ID': 'stub-chat',
        'SERVER_DOMAIN': 'stub-example.com',
        'CAPTCHA_TEST_LOG': str(tmp_path / 'curl.log'),
        'CAPTCHA_STUB_RESPONSES': str(responses_file),
        'CAPTCHA_TEST_TELEGRAM_LOG': str(tmp_path / 'telegram.log'),
    })
    return subprocess.run(
        ['bash', '-u', SCRIPT],
        cwd=PROJECT_ROOT, env=env, capture_output=True, text=True, timeout=60,
    )


def _telegram_messages(tmp_path):
    tlog = tmp_path / 'telegram.log'
    if not tlog.exists():
        return []
    return [line for line in tlog.read_text().splitlines() if line.strip()]


def test_dead_key_alerts_with_domains_and_live_stays_silent(tmp_path):
    responses_file, csv_file = _setup(tmp_path, RESPONSES)

    proc = _run(tmp_path, responses_file, csv_file)

    assert 'unbound variable' not in proc.stderr, \
        'no variable may be referenced before assignment under set -u'
    assert proc.returncode == 0, f'script failed: stdout={proc.stdout!r} stderr={proc.stderr!r}'

    messages = _telegram_messages(tmp_path)
    assert len(messages) == 1, f'expected exactly one alert, got {len(messages)}'
    assert 'dead-a.com, dead-b.com, dead-c.com, dead-crlf.com' in messages[0], \
        'the alert must name every domain sharing the dead key set (trim + provider lowercase)'
    assert 'invalid-input-secret' in messages[0]
    assert 'alive.com' not in messages[0], 'the live key set must not be part of the alert'
    assert 'hcaptcha-alive.com' not in messages[0]

    # One probe per distinct key set (not per domain row): the dummy-token body
    # appears exactly once per set.
    call_log = (tmp_path / 'curl.log').read_text()
    assert call_log.count('response=watchdog-dummy-probe') == 3
    # The secret must travel via stdin, never argv...
    assert 'SECRET-IN-ARGV' not in call_log
    assert f'stdin: secret={DEAD_SECRET}&response=watchdog-dummy-probe' in call_log
    # ...and a CRLF CSV row must not leak its \r into the probe body (a
    # poisoned secret would get a false invalid-input-secret verdict).
    assert '\r' not in call_log
    # The hCaptcha replay code (invalid-or-already-seen-response) reads as alive.
    assert 'alive (provider: hcaptcha; domains: hcaptcha-alive.com)' in proc.stdout

    # The dead key's dedup state is sealed; nothing is sealed for the live one.
    assert len(os.listdir(tmp_path / 'state')) == 1


def test_repeat_suppressed_then_recovery_notice(tmp_path):
    responses_file, csv_file = _setup(tmp_path, RESPONSES)

    assert _run(tmp_path, responses_file, csv_file).returncode == 0
    assert len(_telegram_messages(tmp_path)) == 1, 'first sighting must page'

    # Second cycle with the condition persisting: suppressed, no new page.
    assert _run(tmp_path, responses_file, csv_file).returncode == 0
    assert len(_telegram_messages(tmp_path)) == 1, \
        'the repeat must be suppressed within WATCHDOG_ALERT_REPEAT_HOURS'

    # The key comes back: a single green recovery notice clears the state.
    responses_file.write_text(json.dumps({
        DEAD_SECRET: RESPONSES[ALIVE_SECRET],
        ALIVE_SECRET: RESPONSES[ALIVE_SECRET],
    }))
    assert _run(tmp_path, responses_file, csv_file).returncode == 0
    messages = _telegram_messages(tmp_path)
    assert len(messages) == 2, 'recovery must send exactly one green notice'
    assert 'Resolved' in messages[1]


def test_missing_csv_exits_silently(tmp_path):
    responses_file, _ = _setup(tmp_path, RESPONSES)

    proc = _run(tmp_path, responses_file, tmp_path / 'does-not-exist.csv')

    assert proc.returncode == 0, proc.stderr
    assert not (tmp_path / 'curl.log').exists(), \
        'no provider probe may happen without captcha keys'
    assert _telegram_messages(tmp_path) == []


def test_unreachable_provider_pages_nobody(tmp_path):
    responses_file, csv_file = _setup(tmp_path, {'default': ''})

    proc = _run(tmp_path, responses_file, csv_file)

    assert proc.returncode == 0, proc.stderr
    assert 'siteverify unreachable' in proc.stdout, \
        'the network failure must be visible in the local log output'
    assert _telegram_messages(tmp_path) == [], \
        'a watchdog egress problem must not page a captcha incident'
    assert not (tmp_path / 'state').exists() or not os.listdir(tmp_path / 'state'), \
        'an unverifiable key set must not seal any dedup state'


def test_unexpected_response_never_fakes_alive_or_resolves(tmp_path):
    responses_file, csv_file = _setup(tmp_path, RESPONSES)

    # Cycle 1: the dead key pages and seals its dedup state.
    assert _run(tmp_path, responses_file, csv_file).returncode == 0
    assert len(_telegram_messages(tmp_path)) == 1

    # Cycle 2: the provider answers with an HTML error page instead of JSON.
    # The key is still dead, but the check can no longer verify it: no false
    # "alive" verdict and above all NO green recovery notice.
    responses_file.write_text(json.dumps({
        'default': '<html>502 Bad Gateway</html>',
    }))
    proc = _run(tmp_path, responses_file, csv_file)

    assert proc.returncode == 0, proc.stderr
    messages = _telegram_messages(tmp_path)
    assert len(messages) == 1, 'an unverifiable response must not change state'
    assert 'Resolved' not in messages[0], \
        'a 5xx/HTML answer must never produce a false green recovery notice'
    assert 'unverifiable' in proc.stdout
    assert os.listdir(tmp_path / 'state'), \
        'the dead key dedup state must survive an unverifiable cycle'
