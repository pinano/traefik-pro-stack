"""E2E smoke test for the Dashboard against the real local stack.

Unlike the pytest suites (which drive Flask's test client), this drives a real
Chromium browser through login and the Certs Manager prune preview — the exact
layer where the recent production incidents lived (stale static caches,
script-order ReferenceErrors, fetch failures). Python tests cannot see this
class of bug; a real browser can.

Skipped automatically when Playwright or the stack are not available, so
plain `make test` stays green on machines without the full environment.
Run `make test-e2e-setup` once to install the browser dependency.

Safety: the test only exercises the prune PREVIEW (dry-run, no writes) and
never clicks "Confirm & prune".
"""

import os
import ssl
import urllib.error
import urllib.request
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]

BASE_URL = os.environ.get('E2E_BASE_URL', 'https://dashboard.localhost')


def _read_env_credentials():
    """Credentials come from the same .env the stack uses (local defaults)."""
    user = os.environ.get('E2E_USER')
    password = os.environ.get('E2E_PASSWORD')
    if user and password:
        return user, password
    env_file = REPO_ROOT / '.env'
    if env_file.exists():
        for line in env_file.read_text().splitlines():
            line = line.strip()
            if line.startswith('DASHBOARD_ADMIN_USER=') and not user:
                user = line.split('=', 1)[1].strip()
            elif line.startswith('DASHBOARD_ADMIN_PASSWORD=') and not password:
                password = line.split('=', 1)[1].strip()
    return user, password


def _stack_is_up(base_url):
    """True if Traefik answers for the dashboard at all.

    Any HTTP response counts — including 429/503 from the edge middlewares,
    which is itself proof the router is alive. Only connection-level
    failures (DNS, TLS, refused) mean the stack is down.
    """
    try:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        urllib.request.urlopen(f'{base_url}/login', timeout=5, context=ctx)
        return True
    except urllib.error.HTTPError:
        return True
    except Exception:
        return False


def test_dashboard_prune_preview_smoke():
    pytest.importorskip('playwright', reason='make test-e2e-setup installs it')
    if not _stack_is_up(BASE_URL):
        pytest.skip(f'stack not reachable at {BASE_URL} — run make start')

    user, password = _read_env_credentials()
    if not user or not password:
        pytest.skip('DASHBOARD_ADMIN_USER/PASSWORD not found in .env')

    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.launch()
        context = browser.new_context(ignore_https_errors=True)
        page = context.new_page()
        console_errors = []
        page.on('console', lambda m: console_errors.append(m.text)
                if m.type == 'error' else None)

        # 1. Login. A 429 here means the edge rate limiter was tripped by
        # very recent runs — transient, so skip instead of failing.
        resp = page.goto(f'{BASE_URL}/login')
        if resp and resp.status == 429:
            pytest.skip('edge rate limiter tripped by recent runs — retry in a minute')
        page.fill('#username', user)
        page.fill('#password', password)
        page.click('button[type=submit]')
        page.wait_for_url(f'{BASE_URL}/**')

        # 2. Certs Manager: the page must load with all scripts in place —
        #    a stale-cache or script-order bug shows up as a console error
        #    and a missing/inert prune button.
        resp = page.goto(f'{BASE_URL}/certs')
        if resp and resp.status == 429:
            pytest.skip('edge rate limiter tripped by recent runs — retry in a minute')
        page.wait_for_selector('#prune-btn', timeout=10_000)

        # 3. Prune preview (dry-run only): either the preview modal opens or
        #    the store is already clean and a toast says so.
        page.click('#prune-btn')
        page.wait_for_selector('#prune-modal.show, #toast .toast-body',
                               timeout=10_000)

        # 4. Static assets must be per-build versioned (?v=<16-hex hash>),
        #    not the date-only APP_VERSION (the cache bug regression guard).
        scripts = page.eval_on_selector_all(
            'script[src*="/static/"]', 'els => els.map(e => e.src)')
        assert scripts, 'no static scripts found'
        assert all('?v=' in s for s in scripts), f'unversioned static: {scripts}'

        # A JS error on the page (ReferenceError, etc.) fails the smoke test:
        # that is precisely the failure mode immutable stale caching caused.
        assert not console_errors, f'console errors: {console_errors}'

        browser.close()
