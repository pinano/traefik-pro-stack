"""Pytest bootstrap for the dashboard unit tests.

- Puts config/dashboard on sys.path so `utils.csv_manager` and its `config`
  module resolve without installing the dashboard as a package.
- Provides a minimal tldextract stub when the real package is not installed
  (it is only needed inside the dashboard container; tests run anywhere).
- Sets a deterministic environment so `app` (the Flask application) can be
  imported by API-level tests: app.py fails closed without a secret key and
  admin credentials.
"""

import collections
import os
import sys
import types
from pathlib import Path

import pytest

DASHBOARD_DIR = Path(__file__).resolve().parents[1]
if str(DASHBOARD_DIR) not in sys.path:
    sys.path.insert(0, str(DASHBOARD_DIR))


def _install_tldextract_stub():
    stub = types.ModuleType('tldextract')
    Extracted = collections.namedtuple('Extracted', ['subdomain', 'domain', 'suffix'])

    def extract(url):
        host = str(url).strip().lower()
        host = host.split('//')[-1].split('@')[-1].split('/')[0].split(':')[0]
        parts = [p for p in host.split('.') if p]
        if len(parts) >= 3:
            return Extracted(parts[0], parts[-2], parts[-1])
        if len(parts) == 2:
            return Extracted('', parts[0], parts[1])
        return Extracted('', host, '')

    stub.extract = extract
    sys.modules['tldextract'] = stub


try:
    import tldextract  # noqa: F401
except ImportError:
    _install_tldextract_stub()

# --- Deterministic environment (must be set before `app` is imported) ------
# app.py refuses to start without a strong secret key and admin credentials,
# and flask-limiter must fall back to in-memory storage (no Redis here).
os.environ.setdefault('FLASK_SECRET_KEY', 'test-secret-key-0123456789abcdefghijklmnopqrstuvwxyz')
os.environ.setdefault('DASHBOARD_ADMIN_USER', 'tester')
os.environ.setdefault('DASHBOARD_ADMIN_PASSWORD', 'test-password-0123456789')
os.environ.setdefault('DASHBOARD_APP_PATH_HOST', '/tmp')
os.environ.pop('REDIS_PASSWORD', None)

TEST_CSRF_TOKEN = 'test-csrf-token'


@pytest.fixture
def dashboard_client():
    """Flask test client authenticated as an admin user (CSRF token set)."""
    from app import app

    app.config['TESTING'] = True
    client = app.test_client()
    with client.session_transaction() as sess:
        sess['logged_in'] = True
        sess['csrf_token'] = TEST_CSRF_TOKEN
    return client


@pytest.fixture
def unauthenticated_client():
    """Flask test client with NO session (expired or absent login)."""
    from app import app

    app.config['TESTING'] = True
    return app.test_client()


@pytest.fixture
def csrf_header():
    return {'X-CSRFToken': TEST_CSRF_TOKEN}
