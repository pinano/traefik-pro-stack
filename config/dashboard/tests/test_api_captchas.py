"""API-level tests for POST /dm-api/captchas: conditional online verification
of secret keys, disabled-entry semantics and structural validation."""

import pytest

from blueprints import api as api_mod
from conftest import TEST_CSRF_TOKEN


@pytest.fixture(autouse=True)
def setup_csv_stubs(monkeypatch):
    """Isolate the endpoints from the real CSV files and the network."""
    state = {
        'stored': [],          # captured by the write_captcha_csv stub
        'verified': [],        # (provider, secret_key) pairs sent online
        'prev_keys': [],       # returned by read_captcha_csv
        'domains': [{'domain': 'app.example.com', 'enabled': True}],
        'verify_result': (True, None),
    }

    monkeypatch.setattr(api_mod, 'read_csv', lambda: state['domains'])
    monkeypatch.setattr(api_mod, 'read_captcha_csv', lambda: state['prev_keys'])
    monkeypatch.setattr(api_mod, 'write_captcha_csv', lambda data: state.update(stored=data))

    def fake_verify(provider, secret_key):
        state['verified'].append((provider, secret_key))
        return state['verify_result']

    monkeypatch.setattr(api_mod, 'verify_secret_key_online', fake_verify)
    return state


def _post(client, payload):
    return client.post('/dm-api/captchas', json=payload, headers={'X-CSRFToken': TEST_CSRF_TOKEN})


def _entry(root_domain='example.com', provider='turnstile', **overrides):
    # Keys follow the real provider formats enforced by the API:
    # Turnstile site = 0x4 + 15..30 chars, secret = 0x4 + 30..50 chars.
    entry = {
        'root_domain': root_domain,
        'provider': provider,
        'site_key': '0x4' + 'A' * 15,
        'secret_key': '0x4' + 'A' * 30,
        'enabled': True,
    }
    entry.update(overrides)
    return entry


class TestCaptchaPost:

    def test_unchanged_keys_skip_online_verification(self, dashboard_client, setup_csv_stubs):
        stored = _entry()
        setup_csv_stubs['prev_keys'] = [
            {'root_domain': 'example.com', 'provider': 'turnstile', 'secret_key': stored['secret_key']}
        ]

        resp = _post(dashboard_client, [stored])
        assert resp.status_code == 200
        assert setup_csv_stubs['verified'] == []

    def test_changed_key_triggers_verification(self, dashboard_client, setup_csv_stubs):
        setup_csv_stubs['prev_keys'] = [
            {'root_domain': 'example.com', 'provider': 'turnstile', 'secret_key': '0x4OLD' + 'B' * 26}
        ]

        new_entry = _entry()
        resp = _post(dashboard_client, [new_entry])

        assert resp.status_code == 200
        assert setup_csv_stubs['verified'] == [('turnstile', new_entry['secret_key'])]
        assert [e['root_domain'] for e in setup_csv_stubs['stored']] == ['example.com']

    def test_new_provider_skips_verification_for_unchanged_key_pair(self, dashboard_client, setup_csv_stubs):
        # Same secret key but provider switched: the (provider, key) pair is
        # new, so the new combination must be verified against its provider.
        uuid_key = '12345678-1234-1234-1234-123456789abc'
        setup_csv_stubs['prev_keys'] = [
            {'root_domain': 'example.com', 'provider': 'turnstile', 'secret_key': uuid_key}
        ]

        switched = _entry(provider='hcaptcha', site_key=uuid_key, secret_key=uuid_key)
        resp = _post(dashboard_client, [switched])

        assert resp.status_code == 200
        assert setup_csv_stubs['verified'] == [('hcaptcha', uuid_key)]

    def test_disabled_entries_never_verified(self, dashboard_client, setup_csv_stubs):
        disabled = _entry(enabled=False)
        resp = _post(dashboard_client, [disabled])

        assert resp.status_code == 200
        assert setup_csv_stubs['verified'] == []
        # Disabled entries are written back (kept in the CSV, commented out).
        assert setup_csv_stubs['stored'][0]['enabled'] is False

    def test_disabled_entry_accepted_without_keys(self, dashboard_client, setup_csv_stubs):
        # validate_captcha_data allows disabled rows without keys; the API must
        # keep them instead of demanding keys for dormant entries.
        dormant = _entry(site_key='', secret_key='', enabled=False)
        resp = _post(dashboard_client, [dormant])

        assert resp.status_code == 200
        assert setup_csv_stubs['stored'][0]['root_domain'] == 'example.com'

    def test_domain_not_active_rejected(self, dashboard_client, setup_csv_stubs):
        resp = _post(dashboard_client, [_entry('inactive.com')])
        assert resp.status_code == 400
        assert any('not configured as active' in e for e in resp.get_json()['errors'])

    def test_invalid_provider_rejected(self, dashboard_client, setup_csv_stubs):
        resp = _post(dashboard_client, [_entry(provider='geetest')])
        assert resp.status_code == 400
        assert setup_csv_stubs['stored'] == []

    def test_turnstile_bad_key_format_rejected(self, dashboard_client, setup_csv_stubs):
        resp = _post(dashboard_client, [_entry(site_key='too-short')])
        assert resp.status_code == 400
        assert any('Site Key' in e for e in resp.get_json()['errors'])

    def test_verification_failure_rejected(self, dashboard_client, setup_csv_stubs):
        setup_csv_stubs['verify_result'] = (False, 'invalid-input-response')
        setup_csv_stubs['prev_keys'] = []  # force online verification

        resp = _post(dashboard_client, [_entry()])
        assert resp.status_code == 400
        assert any('invalid-input-response' in e for e in resp.get_json()['errors'])
        assert setup_csv_stubs['stored'] == []

    def test_verification_warning_still_saves(self, dashboard_client, setup_csv_stubs):
        setup_csv_stubs['verify_result'] = (None, 'provider unreachable')
        setup_csv_stubs['prev_keys'] = []

        resp = _post(dashboard_client, [_entry()])
        assert resp.status_code == 200
        assert any('provider unreachable' in w for w in resp.get_json()['warnings'])
        assert len(setup_csv_stubs['stored']) == 1

    def test_duplicates_rejected(self, dashboard_client, setup_csv_stubs):
        resp = _post(dashboard_client, [_entry(), _entry()])
        assert resp.status_code == 400
        assert resp.get_json()['duplicates'] == ['example.com']

    def test_non_array_payload_rejected(self, dashboard_client):
        resp = _post(dashboard_client, {'root_domain': 'example.com'})
        assert resp.status_code == 400
