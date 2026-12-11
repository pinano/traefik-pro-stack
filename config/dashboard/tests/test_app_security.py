"""HTTP security header tests: CSP nonce protocol, static asset caching and
baseline hardening headers."""

import re


def _csp_nonce(csp):
    m = re.search(r"nonce-([A-Za-z0-9_-]+)", csp)
    return m.group(1) if m else None


class TestContentSecurityPolicy:

    def test_script_src_has_nonce_no_unsafe_inline(self, dashboard_client):
        resp = dashboard_client.get('/login')
        csp = resp.headers['Content-Security-Policy']
        script_src = csp.split('style-src')[0]

        assert "'unsafe-inline'" not in script_src
        assert _csp_nonce(csp) is not None

    def test_style_src_keeps_unsafe_inline(self, dashboard_client):
        # Inline styles are still permitted by policy (documented trade-off).
        csp = dashboard_client.get('/login').headers['Content-Security-Policy']
        style_src = csp.split('style-src')[1].split(';')[0]
        assert "'unsafe-inline'" in style_src

    def test_nonce_stamped_on_inline_scripts(self, dashboard_client):
        resp = dashboard_client.get('/')
        body = resp.get_data(as_text=True)
        nonce = _csp_nonce(resp.headers['Content-Security-Policy'])

        # Every inline script carries the header nonce; none is left bare.
        stamped = re.findall(r'<script nonce="([^"]+)"', body)
        assert stamped and all(n == nonce for n in stamped)
        assert '<script>' not in body

    def test_nonce_rotates_per_request(self, dashboard_client):
        r1 = dashboard_client.get('/login')
        r2 = dashboard_client.get('/login')
        assert _csp_nonce(r1.headers['Content-Security-Policy']) != \
            _csp_nonce(r2.headers['Content-Security-Policy'])

    def test_baseline_headers_present(self, dashboard_client):
        resp = dashboard_client.get('/login')
        assert resp.headers['X-Frame-Options'] == 'DENY'
        assert resp.headers['X-Content-Type-Options'] == 'nosniff'
        assert resp.headers['Referrer-Policy'] == 'strict-origin-when-cross-origin'
        assert "frame-ancestors 'none'" in resp.headers['Content-Security-Policy']


class TestStaticCaching:

    def test_static_assets_are_cached_immutably(self, dashboard_client):
        resp = dashboard_client.get('/static/icons.js')
        assert resp.status_code == 200
        assert resp.headers['Cache-Control'] == 'public, max-age=31536000, immutable'

    def test_html_pages_are_not_cached_immutably(self, dashboard_client):
        # Only the versioned static assets may be immutable: HTML must always
        # revalidate (the CSP nonce rotates per response).
        resp = dashboard_client.get('/login')
        assert resp.headers.get('Cache-Control') != 'public, max-age=31536000, immutable'

    def test_static_version_key_changes_with_content(self, dashboard_client):
        # The ?v= cache key must NOT be the date-only APP_VERSION: consecutive
        # image builds can share it, and immutable caching would then serve
        # stale JavaScript against the new HTML. It must be a per-build hash.
        import re
        resp = dashboard_client.get('/certs')
        match = re.search(r'\?v=([0-9a-f]{16})', resp.get_data(as_text=True))
        assert match, 'static assets must be versioned with the 16-hex per-build hash'
        from app import STATIC_VERSION
        assert match.group(1) == STATIC_VERSION
