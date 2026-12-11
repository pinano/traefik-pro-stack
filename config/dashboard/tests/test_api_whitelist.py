"""API-level tests for POST/GET /dm-api/whitelist — the IP Whitelist
component's save-and-apply endpoint.

Covers payload validation (labeled per-row errors), guardrails (minimum
prefix for NEW entries only, built-in and .env overlap, duplicates), the
restart lock, CSV persistence even when the live apply fails, and warning
extraction from the sync script output.
"""

import fcntl
import os
from types import SimpleNamespace

import pytest

from blueprints import api as api_mod
from conftest import TEST_CSRF_TOKEN


@pytest.fixture
def isolated_lock(tmp_path, monkeypatch):
    lock_file = tmp_path / 'stack-restart.lock'
    monkeypatch.setattr(api_mod, '_LOCK_FILE_CANDIDATES', [str(lock_file)])
    return lock_file


@pytest.fixture
def whitelist_io(monkeypatch):
    """In-memory whitelist CSV + empty .env whitelist."""
    stored = []
    monkeypatch.setattr(api_mod, 'read_whitelist_csv', lambda: [dict(e) for e in stored])

    def fake_write(entries):
        stored.clear()
        stored.extend(entries)

    monkeypatch.setattr(api_mod, 'write_whitelist_csv', fake_write)
    monkeypatch.setattr(api_mod, 'read_env_whitelist', lambda: [])
    return stored


@pytest.fixture
def apply_spy(monkeypatch):
    """Replaces the sync --apply subprocess; records invocations."""
    calls = []

    def fake_run(cmd, *args, **kwargs):
        calls.append(cmd)
        return SimpleNamespace(returncode=0, stdout='sync ok', stderr='')

    monkeypatch.setattr(api_mod.subprocess, 'run', fake_run)
    return calls


def _post(client, payload):
    return client.post('/dm-api/whitelist', json=payload,
                       headers={'X-CSRFToken': TEST_CSRF_TOKEN})


class TestWhitelistPost:

    def test_success_bare_list(self, dashboard_client, isolated_lock, whitelist_io, apply_spy):
        resp = _post(dashboard_client, [{'ip': '203.0.113.7', 'comment': 'office', 'enabled': True}])
        assert resp.status_code == 200
        body = resp.get_json()
        assert body['status'] == 'success'
        assert whitelist_io == [{'ip': '203.0.113.7', 'comment': 'office', 'enabled': True}]
        # The live apply must have been requested with the newly added IP.
        assert any('--added' in part for part in apply_spy[0])

        # Lock released: an immediate re-acquire succeeds.
        lock_fd = api_mod._acquire_restart_lock(timeout_sec=0)
        assert lock_fd is not None
        fcntl.flock(lock_fd.fileno(), fcntl.LOCK_UN)
        lock_fd.close()

    def test_success_dict_payload(self, dashboard_client, isolated_lock, whitelist_io, apply_spy):
        resp = _post(dashboard_client, {'entries': [{'ip': '198.51.100.9'}]})
        assert resp.status_code == 200
        assert whitelist_io[0]['ip'] == '198.51.100.9'

    def test_no_added_flag_when_already_present(self, dashboard_client, isolated_lock,
                                                whitelist_io, apply_spy):
        # Pre-existing enabled entry -> re-saving it is not a "newly added" IP.
        whitelist_io.append({'ip': '198.51.100.9', 'comment': '', 'enabled': True})
        resp = _post(dashboard_client, {'entries': [{'ip': '198.51.100.9'}]})
        assert resp.status_code == 200
        cmd = apply_spy[0]
        assert '--added' not in cmd

    def test_invalid_payload_shape(self, dashboard_client, isolated_lock, whitelist_io, apply_spy):
        resp = _post(dashboard_client, 'not-a-list')
        assert resp.status_code == 400
        assert 'Invalid request payload' in resp.get_json()['message']

        resp = _post(dashboard_client, {'entries': 'not-a-list'})
        assert resp.status_code == 400
        assert 'Invalid entries list' in resp.get_json()['message']

    def test_row_not_object(self, dashboard_client, isolated_lock, whitelist_io, apply_spy):
        resp = _post(dashboard_client, ['203.0.113.7'])
        assert resp.status_code == 400
        assert any('[Invalid]' in e for e in resp.get_json()['errors'])

    def test_malformed_ip_labeled_error(self, dashboard_client, isolated_lock,
                                        whitelist_io, apply_spy):
        resp = _post(dashboard_client, [{'ip': 'not-an-ip'}])
        assert resp.status_code == 400
        assert any('[not-an-ip]' in e for e in resp.get_json()['errors'])

    def test_new_entry_min_prefix_enforced(self, dashboard_client, isolated_lock,
                                           whitelist_io, apply_spy):
        # New IPv4 entries must be /16 or narrower.
        resp = _post(dashboard_client, [{'ip': '10.0.0.0/8'}])
        assert resp.status_code == 400
        assert any('/16' in e for e in resp.get_json()['errors'])

    def test_new_ipv6_entry_min_prefix_enforced(self, dashboard_client, isolated_lock,
                                                whitelist_io, apply_spy):
        # New IPv6 entries must be /48 or narrower.
        resp = _post(dashboard_client, [{'ip': '2001:db8::/32'}])
        assert resp.status_code == 400
        assert any('/48' in e for e in resp.get_json()['errors'])

    def test_pre_existing_wide_cidr_preserved(self, dashboard_client, isolated_lock,
                                              whitelist_io, apply_spy):
        # A pre-existing CLI-era CIDR bypasses the minimum-prefix guardrail.
        whitelist_io.append({'ip': '2001:db8::/32', 'comment': 'legacy', 'enabled': True})
        resp = _post(dashboard_client, [{'ip': '2001:db8::/32'}])
        assert resp.status_code == 200
        assert whitelist_io[0]['ip'] == '2001:db8::/32'

    def test_duplicate_rejected(self, dashboard_client, isolated_lock, whitelist_io, apply_spy):
        resp = _post(dashboard_client, [
            {'ip': '203.0.113.7'},
            {'ip': '203.0.113.7'},
        ])
        assert resp.status_code == 400
        assert any('Duplicate IP or CIDR' in e for e in resp.get_json()['errors'])

    def test_builtin_overlap_rejected(self, dashboard_client, isolated_lock,
                                      whitelist_io, apply_spy):
        resp = _post(dashboard_client, [{'ip': '127.0.0.1'}])
        assert resp.status_code == 400
        assert any('built-in' in e for e in resp.get_json()['errors'])

    def test_env_duplicate_rejected(self, dashboard_client, isolated_lock,
                                    whitelist_io, apply_spy, monkeypatch):
        monkeypatch.setattr(api_mod, 'read_env_whitelist',
                            lambda: [{'ip': '203.0.113.99', 'comment': ''}])
        resp = _post(dashboard_client, [{'ip': '203.0.113.99'}])
        assert resp.status_code == 400
        assert any('.env' in e for e in resp.get_json()['errors'])

    def test_lock_busy_returns_409(self, dashboard_client, isolated_lock,
                                   whitelist_io, apply_spy):
        fd = os.open(str(isolated_lock), os.O_RDWR | os.O_CREAT)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            resp = _post(dashboard_client, [{'ip': '203.0.113.7'}])
            assert resp.status_code == 409
            assert whitelist_io == []  # nothing was written
            assert apply_spy == []     # and no apply was attempted
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def test_apply_failure_keeps_csv_and_reports(self, dashboard_client, isolated_lock,
                                                 whitelist_io, monkeypatch):
        def failing_run(cmd, *args, **kwargs):
            return SimpleNamespace(returncode=3, stdout='', stderr='boom')

        monkeypatch.setattr(api_mod.subprocess, 'run', failing_run)
        resp = _post(dashboard_client, [{'ip': '203.0.113.7'}])
        assert resp.status_code == 500
        body = resp.get_json()
        assert 'saved to disk' in body['message']
        assert 'boom' in body['errors'][0]
        # The CSV write is committed before the apply: entries survive.
        assert whitelist_io[0]['ip'] == '203.0.113.7'

    def test_warnings_extracted_from_output(self, dashboard_client, isolated_lock,
                                            whitelist_io, monkeypatch):
        def warn_run(cmd, *args, **kwargs):
            return SimpleNamespace(returncode=0,
                                   stdout='sync ok\n⚠️  CrowdSec not reachable', stderr='')

        monkeypatch.setattr(api_mod.subprocess, 'run', warn_run)
        resp = _post(dashboard_client, [{'ip': '203.0.113.7'}])
        assert resp.status_code == 200
        warnings = resp.get_json()['warnings']
        assert len(warnings) == 1
        assert 'CrowdSec not reachable' in warnings[0]


class TestWhitelistGet:

    def test_shape_and_client_ip(self, dashboard_client, isolated_lock, whitelist_io):
        whitelist_io.append({'ip': '203.0.113.7', 'comment': 'office', 'enabled': True})
        resp = dashboard_client.get('/dm-api/whitelist')
        assert resp.status_code == 200
        body = resp.get_json()
        assert body['entries'][0]['ip'] == '203.0.113.7'
        assert 'builtin_entries' in body
        assert 'client_ip_covered' in body
        assert 'client_ip_covered_readonly' in body

    def test_unauthorized(self, tmp_path):
        from app import app
        fresh = app.test_client()
        assert fresh.get('/dm-api/whitelist').status_code == 401
