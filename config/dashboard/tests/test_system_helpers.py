"""Tests for utils/system.py helpers that are security-critical but pure:

- redact_secrets: what keeps credentials out of the browser in the SSE log
  viewers (restart / apply-config streams). A bug here is a silent secret leak.
- get_subprocess_env: the environment handed to restart-internal.sh and
  generate-config.py (configuration drift lives here).
"""

import os

import pytest

from utils import system as system_mod


SECRET_ENV = {
    'DASHBOARD_ADMIN_PASSWORD': 'Sup3rS3cret!',
    'CROWDSEC_LAPI_KEY': '0123456789abcdef',
    'ANUBIS_REDIS_PRIVATE_KEY': '.private.key.value.',
    'DOMAIN': 'example12.com',          # no marker in key -> must NOT be redacted
    'SHORT_TOKEN': 'abc',               # marker, but value < 8 chars -> kept
}


class TestRedactSecrets:

    def test_redacts_secret_values(self):
        text = 'failed: password=Sup3rS3cret! while starting'
        assert system_mod.redact_secrets(text, SECRET_ENV) == \
            'failed: password=▪▪▪REDACTED▪▪▪ while starting'

    def test_key_marker_matching_is_case_insensitive(self):
        env = {'my-token': 'tokendisplayed', 'api_KEY': 'anotherkey1'}
        text = 'tokendisplayed anotherkey1'
        assert system_mod.redact_secrets(text, env) == \
            '▪▪▪REDACTED▪▪▪ ▪▪▪REDACTED▪▪▪'

    def test_short_values_are_not_redacted(self):
        # Values shorter than 8 chars are skipped to avoid mangling unrelated
        # text (e.g. 'true', ports, short ids).
        text = 'token is abc'
        assert system_mod.redact_secrets(text, SECRET_ENV) == text

    def test_non_secret_keys_are_not_redacted(self):
        text = 'DOMAIN value example12.com is public'
        assert system_mod.redact_secrets(text, SECRET_ENV) == text

    def test_longest_values_replaced_first(self):
        env = {'SECRET': 'abcdefgh', 'LONGER_SECRET': 'abcdefghij'}
        # If the shorter value were replaced first, the tail 'ij' would leak.
        assert system_mod.redact_secrets('abcdefghij', env) == '▪▪▪REDACTED▪▪▪'

    def test_all_occurrences_replaced(self):
        text = 'Sup3rS3cret! ... retry with Sup3rS3cret!'
        assert system_mod.redact_secrets(text, SECRET_ENV) == \
            '▪▪▪REDACTED▪▪▪ ... retry with ▪▪▪REDACTED▪▪▪'

    def test_none_env_falls_back_to_os_environ(self, monkeypatch):
        monkeypatch.setenv('UNITTEST_SECRET_VALUE', 'longsecret99')
        text = 'leak: longsecret99'
        assert system_mod.redact_secrets(text) == 'leak: ▪▪▪REDACTED▪▪▪'

    def test_empty_values_ignored(self):
        env = {'SECRET': '', 'TOKEN': None}
        assert system_mod.redact_secrets('nothing to hide', env) == 'nothing to hide'


@pytest.fixture
def clean_env(monkeypatch):
    """Deterministic environment for get_subprocess_env.

    get_subprocess_env reads ENV (an import-time snapshot of os.environ)
    merged with read_dotenv(), not the live os.environ — both get replaced.
    """
    base = {}
    monkeypatch.setattr(system_mod, 'read_dotenv', lambda: {})
    monkeypatch.setattr(system_mod, 'ENV', base)
    return base


class TestGetSubprocessEnv:

    def test_cert_resolver_default_in_production(self, clean_env):
        clean_env['TRAEFIK_ACME_ENV_TYPE'] = 'production'
        env = system_mod.get_subprocess_env()
        assert env['TRAEFIK_CERT_RESOLVER'] == 'le'

    def test_cert_resolver_empty_in_local(self, clean_env):
        clean_env['TRAEFIK_ACME_ENV_TYPE'] = 'local'
        env = system_mod.get_subprocess_env()
        assert env['TRAEFIK_CERT_RESOLVER'] == ''

    def test_cert_resolver_env_value_wins(self, clean_env):
        clean_env['TRAEFIK_ACME_ENV_TYPE'] = 'production'
        clean_env['TRAEFIK_CERT_RESOLVER'] = 'custom'
        env = system_mod.get_subprocess_env()
        assert env['TRAEFIK_CERT_RESOLVER'] == 'custom'

    def test_project_name_injected(self, clean_env):
        env = system_mod.get_subprocess_env()
        assert env['PROJECT_NAME'] == 'stack'

    def test_dashboard_path_host_trailing_slash_stripped(self, clean_env):
        clean_env['DASHBOARD_APP_PATH_HOST'] = '/dashboard/'
        env = system_mod.get_subprocess_env()
        assert env['DASHBOARD_APP_PATH_HOST'] == '/dashboard'

    def test_stream_friendly_term_and_unbuffered(self, clean_env):
        env = system_mod.get_subprocess_env()
        assert env['TERM'] == 'xterm-256color'
        assert env['PYTHONUNBUFFERED'] == '1'
