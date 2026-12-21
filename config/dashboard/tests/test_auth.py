"""API-level tests for the authentication layer (blueprints/auth.py):

- login with good/bad credentials (constant-time comparison path)
- session rotation on login (fixation protection: session.clear())
- open-redirect protection on the `next` parameter
- CSRF enforcement on logout
- /auth-check for the external SSO provider
- brute-force rate limiting on /login (5 per minute)
"""

import os

import pytest

from conftest import TEST_CSRF_TOKEN
from extensions import limiter

CREDS = {
    'username': os.environ['DASHBOARD_ADMIN_USER'],
    'password': os.environ['DASHBOARD_ADMIN_PASSWORD'],
}


@pytest.fixture(autouse=True)
def _reset_limiter():
    """Isolate every test from the shared in-memory rate-limit state."""
    limiter.storage.reset()
    yield
    limiter.storage.reset()


def _login(client, **overrides):
    # The login POST is CSRF-protected: seed the token the same way the
    # login form does (GET /login renders it) and submit it with the form.
    with client.session_transaction() as sess:
        sess['csrf_token'] = TEST_CSRF_TOKEN
    data = dict(CREDS)
    data['csrf_token'] = TEST_CSRF_TOKEN
    data.update(overrides)
    return client.post('/login', data=data)


class TestLogin:

    def test_success_redirects_to_dashboard(self):
        from app import app
        client = app.test_client()
        resp = _login(client)
        assert resp.status_code == 302
        with client.session_transaction() as sess:
            assert sess['logged_in'] is True

    def test_wrong_password(self):
        from app import app
        client = app.test_client()
        resp = _login(client, password='wrong-password-123')
        assert resp.status_code == 200
        assert b'Invalid credentials' in resp.data
        with client.session_transaction() as sess:
            assert not sess.get('logged_in')

    def test_wrong_user(self):
        from app import app
        client = app.test_client()
        resp = _login(client, username='attacker')
        assert resp.status_code == 200
        assert b'Invalid credentials' in resp.data

    def test_session_rotated_on_login(self):
        # Fixation protection: session.clear() must wipe any pre-auth state
        # (including the anonymous CSRF token) before setting logged_in.
        from app import app
        client = app.test_client()
        with client.session_transaction() as sess:
            sess['csrf_token'] = 'old-token'
            sess['attacker_controlled'] = 'evil'
        resp = _login(client)
        assert resp.status_code == 302
        with client.session_transaction() as sess:
            assert 'attacker_controlled' not in sess
            # session.clear() must have wiped the pre-auth CSRF token too
            # (it is only re-seeded on the next page render).
            assert sess.get('csrf_token') is None

    def test_open_redirect_blocked(self):
        from app import app
        client = app.test_client()
        resp = _login(client, next='https://evil.com/grab')
        assert resp.status_code == 302
        assert 'evil.com' not in resp.headers['Location']

    def test_local_next_allowed(self):
        from app import app
        client = app.test_client()
        resp = _login(client, next='/certs')
        assert resp.status_code == 302
        assert resp.headers['Location'] == '/certs'


class TestLogout:

    def test_logout_pops_session(self, dashboard_client):
        resp = dashboard_client.post('/logout', headers={'X-CSRFToken': TEST_CSRF_TOKEN})
        assert resp.status_code == 302
        with dashboard_client.session_transaction() as sess:
            assert not sess.get('logged_in')

    def test_logout_requires_csrf(self, dashboard_client):
        resp = dashboard_client.post('/logout')
        assert resp.status_code == 403


class TestAuthCheck:

    def test_unauthorized_without_session(self):
        from app import app
        client = app.test_client()
        resp = client.get('/auth-check')
        assert resp.status_code == 401

    def test_ok_with_session_and_headers(self, dashboard_client):
        resp = dashboard_client.get('/auth-check')
        assert resp.status_code == 200
        assert resp.headers['X-Webauth-User'] == os.environ['DASHBOARD_ADMIN_USER']
        assert resp.headers['X-Webauth-Role'] == 'Admin'


class TestLoginRateLimit:

    def test_sixth_attempt_is_limited(self):
        limiter.storage.reset()
        try:
            from app import app
            client = app.test_client()
            for _ in range(5):
                resp = _login(client, password='wrong-password-123')
                assert resp.status_code == 200  # rendered with error, not limited
            resp = _login(client, password='wrong-password-123')
            assert resp.status_code == 429
        finally:
            limiter.storage.reset()
