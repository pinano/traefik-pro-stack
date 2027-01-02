"""Fase 4 — Telegram unification (host-b visual contract) invariants.

Every alert this stack sends to Telegram must follow the shared contract:
3-block structure with a severity emoji, an origin label ([Watchdog-Stack] /
[Grafana]), HTML parse mode, disabled web preview, safe truncation and a
single plain-text fallback when Telegram rejects the HTML.
"""

import os
import re

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
WATCHDOG_DIR = os.path.join(PROJECT_ROOT, 'config', 'watchdog')
CHECK_SCRIPTS = ['check-certs.sh', 'check-crowdsec.sh', 'check-dns.sh', 'check-system.sh', 'check-traefik.sh']


def _read(*parts):
    path = os.path.join(PROJECT_ROOT, *parts)
    with open(path, encoding='utf-8') as f:
        return f.read()


def test_lib_telegram_is_sourced_by_every_check():
    lib = _read('config', 'watchdog', 'lib-telegram.sh')
    assert 'escape_html()' in lib
    assert 'tg_truncate()' in lib
    assert 'tg_send()' in lib
    assert 'tg_event()' in lib
    assert 'tg_resolved()' in lib

    for script in CHECK_SCRIPTS:
        content = _read('config', 'watchdog', script)
        # Either the bare bind-mount path or the testability knob whose
        # DEFAULT is that same path (WATCHDOG_LIB_TELEGRAM only exists so the
        # unit tests can source the repo copy instead of /lib-telegram.sh).
        sourced = '. /lib-telegram.sh' in content or \
            '. "${WATCHDOG_LIB_TELEGRAM:-/lib-telegram.sh}"' in content
        assert sourced, f'{script} must source the shared Telegram helper'
        assert 'WATCHDOG_LIB_TELEGRAM' not in content or \
            '${WATCHDOG_LIB_TELEGRAM:-/lib-telegram.sh}' in content, \
            f'{script}: the lib path override must default to /lib-telegram.sh'


def test_no_check_script_sends_telegram_directly():
    """All sends go through the lib: one place owns flags, truncation, fallback."""
    for script in CHECK_SCRIPTS:
        content = _read('config', 'watchdog', script)
        assert 'sendMessage' not in content, f'{script} must not call sendMessage directly'
        assert 'api.telegram.org' not in content, f'{script} must not talk to Telegram directly'
        assert 'send_telegram' not in content, f'{script} must not define or use the old send_telegram'


def test_unescaped_dynamic_vars_fixed():
    """Bug fixes from the spec: $ROUTER_ERR and $ADD_OUTPUT must be escaped."""
    certs = _read('config', 'watchdog', 'check-certs.sh')
    assert 'escape_html "$ROUTER_ERR"' in certs, '$ROUTER_ERR must be HTML-escaped'
    crowdsec = _read('config', 'watchdog', 'check-crowdsec.sh')
    assert 'escape_html "$ADD_OUTPUT"' in crowdsec, '$ADD_OUTPUT must be HTML-escaped'


def test_clear_key_uses_green_resolved_header():
    """Recoveries carry their own green header, never the alert header."""
    for script in CHECK_SCRIPTS:
        content = _read('config', 'watchdog', script)
        assert 'tg_resolved' in content, f'{script}: clear_key must emit the 🟢 resolved event'
        assert 'is back to normal' not in content or 'tg_resolved' in content


def test_alert_state_seals_only_on_successful_delivery():
    """alert_key must not seal the state when tg_event fails: a dropped alert
    has to retry on the next cycle instead of staying suppressed for a full
    repeat cycle."""
    for script in CHECK_SCRIPTS:
        content = _read('config', 'watchdog', script)
        assert 'if tg_event "$EMOJI" "$TITLE" "$BODY" "$ACTION"; then' in content, \
            f'{script}: alert_key must seal the state only on successful delivery'


def test_bot_token_never_in_argv():
    """The bot token reaches curl via a stdin config file (-K -), never as
    part of the URL argument (readable from ps by anything on the host)."""
    lib = _read('config', 'watchdog', 'lib-telegram.sh')
    assert '-K -' in lib, 'curl must read the URL from a stdin config file'
    assert 'bot%s/sendMessage' in lib
    assert 'api.telegram.org/bot${WATCHDOG_TELEGRAM_BOT_TOKEN}' not in lib, \
        'the token must not be interpolated into the curl argv'


def test_truncate_strips_unclosed_trailing_element():
    lib = _read('config', 'watchdog', 'lib-telegram.sh')
    assert 'for TAG in code i b; do' in lib, \
        'tg_truncate must close-check each known element after the cut'
    assert 's/<${TAG}>[^<]*\\$//' in lib, \
        'tg_truncate must strip the trailing unmatched tag with its content'


def test_lapi_probe_auth_has_recovery_notice():
    crowdsec = _read('config', 'watchdog', 'check-crowdsec.sh')
    assert 'clear_key "lapi_probe_auth"' in crowdsec


def test_traefik_crash_loop_detector_bypasses_cooldown():
    """A flapping container (OOM crash-loop) must page immediately: it is
    'healthy' or 'restarting' between deaths, so the health path and the 24h
    repeat cooldown both stay silent while the stack dies every ~75s (production,
    2026-12-30: 35+ OOM kills in 50 minutes, one single Telegram alert)."""
    traefik = _read('config', 'watchdog', 'check-traefik.sh')
    assert 'RestartCount' in traefik, 'the detector must track docker RestartCount'
    assert 'WATCHDOG_CRASH_LOOP_THRESHOLD:-3' in traefik, \
        'the delta threshold must be configurable with default 3'
    assert 'WATCHDOG_CRASH_ALERT_COOLDOWN_MIN:-60' in traefik, \
        'the crash-loop alert must have its own short cooldown (default 1h)'
    assert 'OOMKilled' in traefik, 'an OOM kill must trigger the crash-loop alert directly'
    # The crash-loop alert must NOT go through alert_key (24h dedup): it uses
    # tg_event directly, gated only by its own short-cooldown state file.
    crash_block = traefik[traefik.index('Crash-loop detector'):traefik.index('HEALTH=')]
    assert 'tg_event' in crash_block
    assert 'alert_key' not in crash_block
    assert 'traefik_crash_alert_state' in crash_block


def test_lib_sends_html_with_preview_disabled_and_fallback():
    lib = _read('config', 'watchdog', 'lib-telegram.sh')
    assert 'parse_mode: "HTML"' in lib
    assert 'disable_web_page_preview: true' in lib
    # Safe truncation + marker
    assert '3900' in lib
    assert '… (truncated)' in lib
    # Single plain-text fallback on Telegram 400 parse-entity errors
    assert "can't parse entities" in lib
    assert "can't find end of" in lib
    assert "sed 's/<[^>]*>//g'" in lib
    # The fallback request must be the plain payload: chat_id + text only
    assert "'{chat_id: $chat_id, text: $text}'" in lib, \
        'the plain-text fallback must omit parse_mode'


def test_lib_host_header_uses_server_domain_verbatim():
    lib = _read('config', 'watchdog', 'lib-telegram.sh')
    # The watchdog container has no view of the host's FQDN, so the header
    # shows the deployment domain verbatim (one domain per host in this fleet).
    assert 'TG_HOST_SHORT="$(escape_html "${SERVER_DOMAIN:-}")"' in lib, \
        'TG_HOST_SHORT must be the escaped SERVER_DOMAIN, no suffix-stripping helper'
    assert 'short_host' not in lib, \
        'short_host was dead in-container (never a valid input) — do not resurrect it'
    for hardcoded in ('.host-b.com', '.host-c.es', '.host-a.com'):
        assert hardcoded not in lib, f'no deployment-specific suffix allowed: {hardcoded}'


def test_grafana_contact_point_template_is_unified():
    setup = _read('scripts', 'setup-grafana-alerting.sh')
    assert '[Grafana]</b>' in setup
    assert '__TRIM_CHAIN__' in setup, 'trim chain must be rendered from DOMAIN'
    # Grafana Alerting's text/template engine defines no Sprig helpers: a
    # template calling an unknown function provisions cleanly but fails at
    # SEND time, dropping every notification with "400 Bad Request: message
    # text is empty" (2026-12-31: non-native suffix trim, all 8 hosts).
    assert 'trimSuffix' not in setup, \
        'Sprig helpers do not exist in Grafana Alerting templates'
    assert 'reReplaceAll' in setup, 'the suffix trim must use the native reReplaceAll'
    assert '(or $first.Labels.host "unknown")' in setup, \
        'the host label must be guarded against missing values'
    for hardcoded in ('.host-b.com', '.host-c.es', '.host-a.com'):
        assert hardcoded not in setup, f'no deployment-specific suffix allowed: {hardcoded}'
    assert '| html' in setup, 'dynamic fields must go through the html filter'
    assert '"disable_web_page_preview": True' in setup
    assert '"parse_mode":               "HTML"' in setup
    assert '"disableResolveMessage": False' in setup


def test_grafana_test_alert_evaluates_the_provisioned_template():
    """The direct api.telegram.org call never executes the contact point's
    text/template: a broken template provisioned cleanly and then dropped
    EVERY notification with '400 Bad Request: message text is empty'
    (2026-12-31, all 8 hosts). make grafana-test-alert must also run the
    real template through Grafana's own notification pipeline."""
    mk = _read('scripts', 'make', 'grafana.mk')
    assert 'test-grafana-template.sh' in mk, \
        'make grafana-test-alert must run the template test'
    assert mk.count('GRAFANA_ENABLED=$(GRAFANA_ENABLED)') == 2, \
        'both grafana targets must honor hosts with Grafana disabled ' \
        '(setup script and template test both skip on GRAFANA_ENABLED=false)'

    script = _read('scripts', 'test-grafana-template.sh')
    assert 'notifications.alerting.grafana.app' in script, \
        'the template test must go through the Grafana notifications API'
    assert '/receivers/' in script and '/test' in script, \
        'the template test must hit the receiver test endpoint'
    hosts = set(re.findall(r'https?://([^/\s\'")]+)', script))
    assert hosts == {'localhost:3000'}, \
        (f'the template test must only talk to the Grafana API inside the '
         f'container (delivery happens inside Grafana), got: {sorted(hosts)}')
    assert '-K -' in script and '--data-raw' not in script and '--data-binary' not in script, \
        'credentials and body (bot token) must travel in the stdin curl config, never argv'


def test_watchdog_entrypoint_scripts_are_all_bind_mounted():
    """crond runs /check-*.sh inside the watchdog container, and the scripts
    reach it ONLY through single-file bind mounts (the Dockerfile bakes in
    just the entrypoint). A scheduled check without a matching volume line
    fails silently at runtime — crond logs 'not found' and that check never
    runs again, which is how a whole monitoring layer disappears unnoticed."""
    entrypoint = _read('config', 'watchdog', 'entrypoint.sh')
    compose = _read('docker-compose-watchdog.yaml')
    scheduled = sorted(set(re.findall(r'/check-[\w-]+\.sh', entrypoint)))
    assert scheduled, 'the entrypoint must schedule its checks explicitly'
    for script in scheduled:
        filename = script.lstrip('/')
        assert f'config/watchdog/{filename}:{script}:ro' in compose, \
            (f'{script} is scheduled in entrypoint.sh but not bind-mounted in '
             f'docker-compose-watchdog.yaml — crond would fail to find it')
    # Every check sources the shared Telegram helper through its own mount.
    assert 'config/watchdog/lib-telegram.sh:/lib-telegram.sh:ro' in compose


def test_grafana_test_alert_payload_matches_contract():
    mk = _read('scripts', 'make', 'grafana.mk')
    assert 'disable_web_page_preview' in mk
    assert '🔵 <b>[Grafana]<\\/b>' in mk, 'the test payload must follow the [Grafana] contract'


def test_host_resources_group_is_pausable():
    """GRAFANA_PAUSE_HOST_RESOURCES renders the .dist into a paused group."""
    setup = _read('scripts', 'setup-grafana-alerting.sh')
    assert 'GRAFANA_PAUSE_HOST_RESOURCES' in setup
    assert 'rules-host-resources.yaml.dist' in setup
    assert "grep -q 'isPaused: true'" in setup, \
        'the pause render must fail loud when the sed pattern is a no-op'
    dist = _read('config', 'grafana', 'provisioning', 'alerting', 'rules-host-resources.yaml.dist')
    assert dist.count('isPaused: false') == 5, 'the 5 Host Resources rules default to active'
    # The render flips every isPaused value
    rendered = re.sub(r'^        isPaused: false$', '        isPaused: true', dist, flags=re.M)
    assert rendered.count('isPaused: true') == 5
    gitignore = _read('.gitignore')
    assert 'rules-host-resources.yaml' in gitignore, 'the rendered file must never be versioned'
