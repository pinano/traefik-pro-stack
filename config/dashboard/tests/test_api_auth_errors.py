"""Regression tests for the auth/CSRF error contract on POST /dm-api/*.

check_csrf() runs before login_required (it is a before_app_request hook), so
a session that expired while the page stayed open used to surface as a 403
"CSRF token missing or invalid" — indistinguishable from a recoverable
validation error and without a `message` field — instead of a 401 that tells
the user to sign in again.
"""

from conftest import TEST_CSRF_TOKEN
from extensions import limiter


def test_post_dm_api_without_session_returns_401(unauthenticated_client):
    """An unauthenticated POST must answer 401, not a misleading 403 CSRF.

    The page still sends the token it rendered with — but the session is
    gone, so authentication (not CSRF) is the first failure.
    """
    resp = unauthenticated_client.post(
        '/dm-api/domains',
        json={'domains': []},
        headers={'X-CSRFToken': TEST_CSRF_TOKEN},
    )
    assert resp.status_code == 401
    body = resp.get_json()
    assert body['error'] == 'Unauthorized'
    assert body['message'] == 'Authentication required'


def test_post_dm_api_with_stale_csrf_returns_403_with_message(dashboard_client):
    """A logged-in POST with a stale token keeps 403, and the body must carry
    a `message` so the frontend can explain the reload to the user."""
    resp = dashboard_client.post(
        '/dm-api/domains',
        json={'domains': []},
        headers={'X-CSRFToken': 'stale-token'},
    )
    assert resp.status_code == 403
    body = resp.get_json()
    assert body['error'] == 'CSRF token missing or invalid'
    assert body['message']


def test_login_post_not_affected_by_dm_api_401(unauthenticated_client):
    """The 401 short-circuit is scoped to /dm-api/*: the login POST (no
    session, no token) keeps its CSRF behavior and is never answered 401."""
    limiter.storage.reset()
    resp = unauthenticated_client.post('/login', data={'username': 'x', 'password': 'y'})
    limiter.storage.reset()
    assert resp.status_code == 403
    body = resp.get_json()
    assert body['error'] == 'CSRF token missing or invalid'
