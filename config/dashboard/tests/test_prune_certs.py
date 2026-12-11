"""Tests for scripts/prune-certs.py — certificate expiry must be evaluated
in UTC regardless of the host timezone (X.509 dates are UTC; a naive
strptime + .timestamp() pair interprets them in local time).

The script is loaded by path because it is a standalone CLI tool, not part of
the dashboard package. Its import-time side effects (tldextract check,
.env load) are harmless here.
"""

import base64
import importlib.util
import os
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

from cert_fixtures import make_der

PRUNE_SCRIPT = (
    Path(__file__).resolve().parents[3] / 'scripts' / 'prune-certs.py'
)


def _load_prune_module():
    spec = importlib.util.spec_from_file_location('prune_certs_under_test', PRUNE_SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope='module')
def prune_mod():
    # Importing the script runs its load_dotenv(), which may add keys to
    # os.environ. Snapshot and restore so the rest of the suite is unaffected.
    snapshot = os.environ.copy()
    try:
        yield _load_prune_module()
    finally:
        os.environ.clear()
        os.environ.update(snapshot)


def _make_der_cert_b64(not_after):
    """base64(DER) — the shape prune's fast path expects."""
    return base64.b64encode(make_der(not_after=not_after)).decode('ascii')


def _with_tz(name):
    """Context-free helper: set TZ and re-init the C library's timezone."""
    os.environ['TZ'] = name
    time.tzset()


def _restore_tz():
    os.environ.pop('TZ', None)
    time.tzset()


@pytest.mark.skipif(not hasattr(time, 'tzset'), reason='POSIX only')
def test_fast_path_parses_notafter_as_utc(prune_mod):
    _with_tz('America/New_York')
    try:
        expected = datetime(2020, 1, 1, tzinfo=timezone.utc).timestamp()
        # Pre-fix, the naive datetime was interpreted in the host TZ (UTC-5
        # here) and the timestamp came back 5 hours late.
        assert prune_mod.extract_cert_expiration(
            _make_der_cert_b64('200101000000Z')) == expected
    finally:
        _restore_tz()


@pytest.mark.skipif(not hasattr(time, 'tzset'), reason='POSIX only')
def test_fast_path_takes_notafter_not_notbefore(prune_mod):
    # The fast path reads the SECOND UTCTime (notAfter), not the first.
    expected = datetime(2034, 1, 1, tzinfo=timezone.utc).timestamp()
    assert prune_mod.extract_cert_expiration(
        _make_der_cert_b64('340101000000Z')) == expected


@pytest.mark.skipif(not hasattr(time, 'tzset'), reason='POSIX only')
def test_openssl_fallback_parses_enddate_as_utc(prune_mod, tmp_path):
    # The fallback (openssl CLI) is the branch that actually runs on hosts,
    # since acme.json stores base64(PEM) and the fast path only matches raw
    # DER. Generate a real self-signed certificate to exercise it.
    import shutil
    import subprocess

    openssl = shutil.which('openssl')
    if openssl is None:
        pytest.skip('openssl CLI not available')

    pem_path = tmp_path / 'test-cert.pem'
    subprocess.run(
        [openssl, 'req', '-x509', '-newkey', 'rsa:2048', '-nodes',
         '-keyout', str(tmp_path / 'key.pem'), '-out', str(pem_path),
         '-days', '30', '-subj', '/CN=prune-test.example.com'],
        check=True, capture_output=True, timeout=60,
    )
    pem_text = pem_path.read_text()

    _with_tz('America/New_York')
    try:
        out = subprocess.run(
            [openssl, 'x509', '-noout', '-enddate'],
            input=pem_text, capture_output=True, text=True, check=True, timeout=60,
        )
        # 'notAfter=Feb 16 08:41:11 2034 GMT'
        date_str = out.stdout.strip().split('=', 1)[1]
        expected = datetime.strptime(
            date_str, '%b %d %H:%M:%S %Y GMT').replace(tzinfo=timezone.utc).timestamp()

        cert_b64 = base64.b64encode(pem_text.encode()).decode('ascii')
        assert prune_mod.extract_cert_expiration(cert_b64) == expected
    finally:
        _restore_tz()
