"""API-level tests for POST /dm-api/certs-prune — the Certificates
Certs Manager prune feature (preview + apply) with the shared classification
core.
"""

import fcntl
import json
import os
import stat
import threading
import time

import pytest

from cert_fixtures import make_cert_b64, make_acme_json
from conftest import TEST_CSRF_TOKEN

from blueprints import api as api_mod


@pytest.fixture
def isolated_lock(tmp_path, monkeypatch):
    lock_file = tmp_path / 'stack-restart.lock'
    monkeypatch.setattr(api_mod, '_LOCK_FILE_CANDIDATES', [str(lock_file)])
    return lock_file


@pytest.fixture
def acme_file(tmp_path, monkeypatch):
    """Real acme.json on disk: one dead cert (expired) + one live cert."""
    path = tmp_path / 'acme.json'
    path.write_text(json.dumps(make_acme_json([
        ('foo.com', ['foo.com'], make_cert_b64(not_after='340101000000Z')),
        ('old.org', ['old.org'], make_cert_b64(not_after='200101000000Z')),
    ])))
    monkeypatch.setattr(api_mod, 'ACME_FILE', str(path))
    return path


@pytest.fixture
def no_traefik(monkeypatch):
    monkeypatch.setattr(api_mod, 'is_traefik_running', lambda: False)


@pytest.fixture
def csv_scope(monkeypatch):
    """Deterministic csv scope: foo.com in use, dashboard on dash.example.com."""
    monkeypatch.setattr(api_mod, 'read_csv', lambda: [
        {'domain': 'foo.com', 'enabled': True, 'anubis_subdomain': ''}])
    monkeypatch.setattr(api_mod, 'DOMAIN', 'example.com')
    monkeypatch.setattr(api_mod, 'DASHBOARD_SUBDOMAIN', 'dash')


def _post(client, payload=None):
    return client.post('/dm-api/certs-prune', json=payload or {},
                       headers={'X-CSRFToken': TEST_CSRF_TOKEN})


class TestCertsPrune:

    def test_preview_lists_removals_without_writing(self, dashboard_client, acme_file,
                                                    isolated_lock, no_traefik, csv_scope):
        resp = _post(dashboard_client, {'dry_run': True})
        assert resp.status_code == 200
        body = resp.get_json()
        assert body['status'] == 'preview'
        assert len(body['removals']) == 1
        assert body['removals'][0]['main'] == 'old.org'
        assert body['traefik_running'] is False
        # Preview must not touch the file.
        assert not [p.name for p in acme_file.parent.glob('acme.json.*')]

    def test_apply_prunes_and_backs_up(self, dashboard_client, acme_file,
                                       isolated_lock, no_traefik, csv_scope):
        resp = _post(dashboard_client, {'dry_run': False})
        assert resp.status_code == 200
        body = resp.get_json()
        assert body['status'] == 'success'
        assert body['removals'][0]['main'] == 'old.org'
        assert os.path.exists(body['backup_path'])

        with open(acme_file) as f:
            data = json.load(f)
        remaining = data['le']['Certificates']
        assert len(remaining) == 1
        assert remaining[0]['domain']['main'] == 'foo.com'
        assert stat_600(acme_file)

        # Lock released.
        lock_fd = api_mod._acquire_restart_lock(timeout_sec=0)
        assert lock_fd is not None
        fcntl.flock(lock_fd.fileno(), fcntl.LOCK_UN)
        lock_fd.close()

    def test_apply_warns_when_traefik_running(self, dashboard_client, acme_file,
                                              isolated_lock, csv_scope, monkeypatch):
        monkeypatch.setattr(api_mod, 'is_traefik_running', lambda: True)
        resp = _post(dashboard_client, {'dry_run': False})
        assert resp.status_code == 200
        assert 'Traefik is running' in resp.get_json()['message']

    def test_apply_with_clean_store_makes_no_backup(self, dashboard_client, tmp_path,
                                                    isolated_lock, no_traefik, csv_scope,
                                                    monkeypatch):
        # Only the live cert is present: nothing to prune, no backup either.
        path = tmp_path / 'acme-clean.json'
        path.write_text(json.dumps(make_acme_json([
            ('foo.com', ['foo.com'], make_cert_b64(not_after='340101000000Z')),
        ])))
        monkeypatch.setattr(api_mod, 'ACME_FILE', str(path))

        resp = _post(dashboard_client, {'dry_run': False})
        assert resp.status_code == 200
        body = resp.get_json()
        assert body['removals'] == []
        assert 'backup_path' not in body
        assert not [p.name for p in path.parent.glob('acme-clean.json.*')]

    def test_lock_busy_returns_409(self, dashboard_client, acme_file, isolated_lock, no_traefik, csv_scope):
        fd = os.open(str(isolated_lock), os.O_RDWR | os.O_CREAT)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            resp = _post(dashboard_client, {'dry_run': False})
            assert resp.status_code == 409
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def test_missing_acme_file_returns_400(self, dashboard_client, tmp_path,
                                           isolated_lock, no_traefik, monkeypatch):
        monkeypatch.setattr(api_mod, 'ACME_FILE', str(tmp_path / 'missing.json'))
        resp = _post(dashboard_client, {'dry_run': True})
        assert resp.status_code == 400
        assert 'missing or empty' in resp.get_json()['message']

    def test_unauthorized(self, acme_file, isolated_lock, no_traefik):
        # CSRF runs before the login guard: with a valid token but no session
        # the request passes CSRF and gets the 401 from login_required.
        from app import app
        fresh = app.test_client()
        with fresh.session_transaction() as sess:
            sess['csrf_token'] = TEST_CSRF_TOKEN
        resp = fresh.post('/dm-api/certs-prune', json={'dry_run': True},
                          headers={'X-CSRFToken': TEST_CSRF_TOKEN})
        assert resp.status_code == 401


class TestSafePrune:
    """Safe mode: prune + automatic Traefik restart so the pruned store is
    actually loaded instead of being resurrected by Traefik's in-memory one."""

    def test_safe_prune_restarts_traefik_and_releases_lock(
            self, dashboard_client, acme_file, isolated_lock, csv_scope, monkeypatch):
        monkeypatch.setattr(api_mod, 'is_traefik_running', lambda: True)
        restart_called = threading.Event()
        monkeypatch.setattr(api_mod, 'restart_traefik_container',
                            lambda: (restart_called.set(), True)[1])

        resp = _post(dashboard_client, {'dry_run': False, 'safe': True})
        assert resp.status_code == 200
        body = resp.get_json()
        assert body['traefik_restarting'] is True
        assert 'restart' in body['message'].lower()

        # The prune itself already happened (restart is a background thread).
        with open(acme_file) as f:
            remaining = json.load(f)['le']['Certificates']
        assert len(remaining) == 1

        # The background thread restarts Traefik and then releases the lock.
        assert restart_called.wait(timeout=5)
        deadline = time.time() + 5
        while time.time() < deadline:
            lock_fd = api_mod._acquire_restart_lock(timeout_sec=0)
            if lock_fd is not None:
                fcntl.flock(lock_fd.fileno(), fcntl.LOCK_UN)
                lock_fd.close()
                break
            time.sleep(0.1)
        else:
            pytest.fail('restart lock was never released after the safe prune')

    def test_safe_prune_without_traefik_running_skips_restart(
            self, dashboard_client, acme_file, isolated_lock, no_traefik, csv_scope):
        # Traefik is not running: nothing to restart, plain synchronous prune.
        import unittest.mock as mock
        with mock.patch.object(api_mod, 'restart_traefik_container',
                               side_effect=AssertionError('must not restart')):
            resp = _post(dashboard_client, {'dry_run': False, 'safe': True})
        assert resp.status_code == 200
        body = resp.get_json()
        assert body['traefik_restarting'] is False
        assert body['removals']

    def test_plain_apply_never_restarts(self, dashboard_client, acme_file,
                                        isolated_lock, csv_scope, monkeypatch):
        # safe flag not sent: keep the old behavior even with Traefik running.
        monkeypatch.setattr(api_mod, 'is_traefik_running', lambda: True)
        import unittest.mock as mock
        with mock.patch.object(api_mod, 'restart_traefik_container',
                               side_effect=AssertionError('must not restart')):
            resp = _post(dashboard_client, {'dry_run': False})
        assert resp.status_code == 200
        assert resp.get_json()['traefik_restarting'] is False


def stat_600(path):
    return stat.S_IMODE(os.stat(path).st_mode) == 0o600
