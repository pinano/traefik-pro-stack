"""Behavioral tests for config/watchdog/check-dns.sh.

The script hardcodes container-internal paths (/stack-config, /lib-telegram.sh,
/tmp/...), so each test runs a sandbox copy with those paths rewritten to
tmp_path and stub `dig`/`curl` binaries on PATH:

- Mismatch detection: a TRAEFIK_LISTEN_IP that no public DNS can resolve to
  (a private 10.x address, as on 1:1-NAT hosts like Oracle/AWS) still flags
  every domain — on such hosts the listen IP must stay 0.0.0.0 so the check
  auto-detects the real public IP (oracle host: 25 mismatches, 2027-01-01).
- Dedup: many rows share the same SSO subdomain (auth.<root>); each domain
  must be checked and reported once, not once per CSV row.
"""

import os
import subprocess

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
SCRIPT = os.path.join(PROJECT_ROOT, 'config', 'watchdog', 'check-dns.sh')

MAIN_IP = '79.72.61.143'
PRIVATE_IP = '10.0.0.100'

# domains.csv: two rows sharing the same SSO subdomain on the same root
CSV = (
    'app1.pinano.org,redirect,ping,auth\n'
    'app2.pinano.org,redirect,ping,auth\n'
)


def _sandbox(tmp_path, csv_text):
    """Copy the script into tmp_path with container paths rewritten and stub
    network tools on PATH. Returns (script_path, env)."""
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    # dig stub: every domain resolves to the main host's public IP
    (bin_dir / 'dig').write_text(f'#!/bin/sh\necho "{MAIN_IP}"\n')
    # curl stub: IP echo services answer with the public IP, Telegram API
    # (and anything else) succeeds silently
    (bin_dir / 'curl').write_text(
        '#!/bin/sh\ncase "$*" in *ifconfig.me*|*icanhazip.com*) '
        f'echo "{MAIN_IP}" ;; *) echo "ok";; esac\n'
    )
    for stub in (bin_dir / 'dig', bin_dir / 'curl'):
        stub.chmod(0o755)

    # Minimal lib-telegram: the real one would call the Telegram API
    lib = tmp_path / 'lib-telegram.sh'
    lib.write_text(
        'short_host() { echo "$1"; }\n'
        'escape_html() { printf "%s" "$1"; }\n'
        'tg_event() { return 0; }\n'
        'tg_resolved() { return 0; }\n'
        'tg_send() { return 0; }\n'
    )

    csv = tmp_path / 'domains.csv'
    csv.write_text(csv_text)
    settled = tmp_path / 'dns_check_settled'
    settled.touch()  # skips the 60s settle sleep
    state = tmp_path / 'alert_state'
    state.mkdir()

    script = tmp_path / 'check-dns.sh'
    body = open(SCRIPT, encoding='utf-8').read()
    for old, new in (
        ('/stack-config/domains.csv', str(csv)),
        ('. /lib-telegram.sh', f'. {lib}'),
        ('/tmp/watchdog_alert_state', str(state)),
        ('/tmp/dns_check_settled', str(settled)),
    ):
        assert old in body
        body = body.replace(old, new)
    script.write_text(body)
    script.chmod(0o755)

    env = {**os.environ, 'PATH': f"{bin_dir}:{os.environ['PATH']}"}
    return script, env


def _run(script, env, **extra):
    return subprocess.run(
        ['sh', str(script)],
        env={**env, 'DNS_RECHECK_DELAY': '0',
             'WATCHDOG_TELEGRAM_BOT_TOKEN': 'test-token',
             'WATCHDOG_TELEGRAM_RECIPIENT_ID': 'test-id',
             **extra},
        capture_output=True, text=True, timeout=60,
    )


def test_listen_ip_private_still_reports_mismatch(tmp_path):
    """Without the override, the old behavior is kept: TRAEFIK_LISTEN_IP is
    the expectation, so a private 10.x listen IP flags every domain."""
    script, env = _sandbox(tmp_path, CSV)
    proc = _run(script, env, TRAEFIK_LISTEN_IP=PRIVATE_IP)
    assert proc.returncode == 0
    out = proc.stdout + proc.stderr
    assert '3 with confirmed issues' in out
    assert f'(expected: {PRIVATE_IP}) (confirmed)' in out


def test_shared_sso_subdomain_reported_once(tmp_path):
    """Two rows sharing auth.<root> must yield ONE auth entry per pass, not
    one per row (the oracle alert repeated auth.pinano.org 7 times)."""
    script, env = _sandbox(tmp_path, CSV)
    proc = _run(script, env, TRAEFIK_LISTEN_IP=PRIVATE_IP)
    out = proc.stdout + proc.stderr
    assert out.count('[WARN] auth.pinano.org') == 1
    assert out.count('[FAIL] auth.pinano.org') == 1
    # TOTAL counts unique domains: 2 app rows + 1 shared SSO subdomain
    assert 'Summary: 3 domains checked, 3 with confirmed issues.' in out
