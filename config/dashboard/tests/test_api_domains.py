"""API-level tests for POST /dm-api/domains: row validation, full-replace
merge semantics and the restart-lock protocol."""

import fcntl
import os

import pytest

from blueprints import api as api_mod
from conftest import TEST_CSRF_TOKEN


@pytest.fixture(autouse=True)
def isolated_lock(tmp_path, monkeypatch):
    """Point the restart lock at tmp_path so tests never touch /run/lock."""
    lock_file = tmp_path / 'test-restart.lock'
    monkeypatch.setattr(api_mod, '_LOCK_FILE_CANDIDATES', [str(lock_file)])
    return lock_file


@pytest.fixture
def csv_io(tmp_path, monkeypatch):
    """Stub read_csv/write_csv so the real domains.csv is never touched."""
    calls = {'written': None}

    def fake_write(data):
        calls['written'] = data

    monkeypatch.setattr(api_mod, 'read_csv', lambda: [
        {'domain': 'existing-one.com', 'enabled': True},
        {'domain': 'existing-two.com', 'enabled': True},
    ])
    monkeypatch.setattr(api_mod, 'write_csv', fake_write)
    return calls


def _post(client, payload):
    return client.post('/dm-api/domains', json=payload, headers={'X-CSRFToken': TEST_CSRF_TOKEN})


def _entry(domain, **overrides):
    entry = {
        'domain': domain,
        'redirection': '',
        'service_name': 'nginx',
        'anubis_subdomain': '',
        'rate': '',
        'burst': '',
        'concurrency': '',
        'enabled': True,
    }
    entry.update(overrides)
    return entry


class TestDomainsPost:

    def test_valid_payload_saves_and_merges(self, dashboard_client, csv_io):
        payload = [_entry('existing-two.com', rate='60'), _entry('new-domain.com')]
        resp = _post(dashboard_client, payload)

        assert resp.status_code == 200
        assert resp.get_json() == {'status': 'success'}

        # Full-replace merge: existing order is preserved for kept domains,
        # new domains are appended, and rows absent from the payload are gone.
        assert [e['domain'] for e in csv_io['written']] == [
            'existing-two.com',
            'new-domain.com',
        ]
        assert csv_io['written'][0]['rate'] == '60'

    def test_invalid_row_rejected_with_per_row_errors(self, dashboard_client, csv_io):
        payload = [
            _entry('good.com'),
            _entry('bad domain.com'),
            _entry('worse.com', rate='60/m'),
        ]
        resp = _post(dashboard_client, payload)

        assert resp.status_code == 400
        body = resp.get_json()
        assert body['status'] == 'error'
        # One error per offending row, each labelled with its domain.
        labels = [e for e in body['errors']]
        assert any('[bad domain.com]' in e for e in labels)
        assert any('[worse.com]' in e and 'rate' in e for e in labels)
        assert not any('[good.com]' in e for e in labels)
        # Rejected payloads never touch the disk.
        assert csv_io['written'] is None

    def test_empty_domain_rejected(self, dashboard_client, csv_io):
        resp = _post(dashboard_client, [_entry('')])
        assert resp.status_code == 400
        assert csv_io['written'] is None

    def test_duplicates_rejected(self, dashboard_client, csv_io):
        payload = [_entry('dup.com'), _entry('dup.com')]
        resp = _post(dashboard_client, payload)

        assert resp.status_code == 400
        assert resp.get_json()['duplicates'] == ['dup.com']
        assert csv_io['written'] is None

    def test_non_array_payload_rejected(self, dashboard_client):
        resp = _post(dashboard_client, {'domain': 'not-a-list.com'})
        assert resp.status_code == 400
        assert 'Expected a JSON array' in resp.get_json()['message']

    def test_non_dict_entries_ignored_by_duplicate_scan(self, dashboard_client, csv_io):
        # A malformed entry must not blow up the duplicate scan (500) but is
        # still caught by row validation.
        payload = ['not-a-dict', _entry('fine.com')]
        resp = _post(dashboard_client, payload)

        assert resp.status_code == 400
        assert csv_io['written'] is None

    def test_write_failure_returns_500(self, dashboard_client, monkeypatch):
        def boom(_data):
            raise OSError('disk full')

        monkeypatch.setattr(api_mod, 'read_csv', lambda: [])
        monkeypatch.setattr(api_mod, 'write_csv', boom)

        resp = _post(dashboard_client, [_entry('app.example.com')])
        assert resp.status_code == 500
        assert 'Failed to save' in resp.get_json()['message']

    def test_busy_lock_returns_409(self, dashboard_client, isolated_lock):
        fd = os.open(str(isolated_lock), os.O_RDWR | os.O_CREAT)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)  # simulate a restart in progress
            resp = _post(dashboard_client, [_entry('app.example.com')])
            assert resp.status_code == 409
            assert 'in progress' in resp.get_json()['message']
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def test_lock_released_after_successful_save(self, dashboard_client, isolated_lock, csv_io):
        resp = _post(dashboard_client, [_entry('app.example.com')])
        assert resp.status_code == 200

        # The lock file must be unlocked: a non-blocking exclusive lock succeeds.
        fd = os.open(str(isolated_lock), os.O_RDWR | os.O_CREAT)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    def test_requires_authentication(self):
        # A request with a valid CSRF token but no session gets 401 on the API
        # surface (the CSRF hook runs before the login guard, so the token
        # must be present to reach it).
        from app import app
        fresh = app.test_client()
        with fresh.session_transaction() as sess:
            sess['csrf_token'] = TEST_CSRF_TOKEN
        resp = fresh.post('/dm-api/domains', json=[],
                          headers={'X-CSRFToken': TEST_CSRF_TOKEN})
        assert resp.status_code == 401

    def test_requires_csrf_token(self, dashboard_client):
        resp = dashboard_client.post('/dm-api/domains', json=[_entry('app.example.com')])
        assert resp.status_code == 403
