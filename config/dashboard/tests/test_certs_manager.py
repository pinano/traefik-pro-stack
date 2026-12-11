"""Unit tests for utils/certs_manager.py — the pure-Python X.509 date
parser used by the Certs Manager.

The parser must never spawn subprocesses in the dashboard container (there is
no openssl CLI in the image), so these tests exercise only the pure-Python
paths against crafted DER fixtures.
"""

import base64
import datetime

from cert_fixtures import make_chain_b64, make_der, make_cert_b64

from utils import certs_manager


class TestExtractDerBytes:

    def test_none_and_empty(self):
        assert certs_manager.extract_der_bytes(None) is None
        assert certs_manager.extract_der_bytes('') is None

    def test_base64_of_pem(self):
        der = make_der()
        inner_b64 = base64.b64encode(der).decode('ascii')
        pem = (
            '-----BEGIN CERTIFICATE-----\n'
            f'{inner_b64}\n'
            '-----END CERTIFICATE-----\n'
        )
        assert certs_manager.extract_der_bytes(base64.b64encode(pem.encode()).decode()) == der

    def test_base64_of_raw_der(self):
        der = make_der()
        assert certs_manager.extract_der_bytes(base64.b64encode(der).decode()) == der

    def test_invalid_base64_returns_none(self):
        assert certs_manager.extract_der_bytes('!!! not base64 !!!') is None


class TestParseExpirationDate:

    def test_utc_time_future_date(self):
        dt = certs_manager.parse_expiration_date(make_der(not_after='340101000000Z'))
        assert dt is not None
        assert dt.year == 2034
        assert dt.tzinfo is datetime.timezone.utc

    def test_generalized_time_supported(self):
        # Post-2078 certificates use GeneralizedTime (tag 0x18).
        der = b'\x18\x0f' + b'20800101000000Z'
        dt = certs_manager.parse_expiration_date(der)
        assert dt is not None and dt.year == 2080

    def test_max_date_wins(self):
        # notBefore (2020) and notAfter (2034): the expiration is the later one.
        dt = certs_manager.parse_expiration_date(make_der())
        assert dt.year == 2034

    def test_no_dates_returns_none(self):
        assert certs_manager.parse_expiration_date(b'\x00\x01\x02') is None
        assert certs_manager.parse_expiration_date(None) is None


class TestParseCertificateData:

    def test_valid_future_cert(self):
        data = certs_manager.parse_certificate_data(
            make_cert_b64(not_after='340101000000Z'),
            {'main': 'foo.com', 'sans': ['foo.com', 'www.foo.com']},
        )
        assert data['cn'] == 'foo.com'
        assert data['valid_days'] > 30
        assert data['expiration_timestamp'] > 0
        assert 'days left' in data['expiration_text']

    def test_expired_cert_has_negative_days(self):
        data = certs_manager.parse_certificate_data(
            make_cert_b64(not_after='200101000000Z'),
            {'main': 'old.com', 'sans': ['old.com']},
        )
        assert data['valid_days'] < 0
        assert data['expiration_timestamp'] > 0  # date WAS parsed

    def test_unparseable_cert_signals_zero_timestamp(self):
        # This is the contract the Certs Manager view relies on to show the 'unknown'
        # status instead of a false "expired": no parseable date means
        # expiration_timestamp == 0.
        garbage = base64.b64encode(b'not-a-certificate').decode('ascii')
        data = certs_manager.parse_certificate_data(garbage)
        assert data['expiration_timestamp'] == 0
        assert data['valid_days'] == -1

    def test_missing_certificate_returns_defaults(self):
        data = certs_manager.parse_certificate_data(None)
        assert data['expiration_timestamp'] == 0
        assert data['cn'] == ''
        assert data['sans'] == []


class TestChainParsingLeafOnly:
    """acme.json stores the full chain (leaf + intermediate + root).

    Every reported field — expiration, CN, SANs — must come from the LEAF.
    The old max()-over-the-whole-blob date scanner reported the root's
    expiration (2032) or the intermediate's (2028) instead of the leaf's
    90-day one, which is exactly what production showed.
    """

    def test_expiration_comes_from_leaf_not_issuer(self):
        cert_b64 = make_chain_b64(
            not_after='340101000000Z',        # leaf: 2034
            intermediate_after='300101000000Z',  # issuer: 2030
            root_after='400101000000Z')       # root: 2040 (old bug picked this)
        parsed = certs_manager.parse_certificate_data(cert_b64)
        expected = datetime.datetime(2034, 1, 1, 0, 0, 0,
                                     tzinfo=datetime.timezone.utc).timestamp()
        assert abs(parsed['expiration_timestamp'] - expected) < 1

    def test_der_extraction_covers_first_block_only(self):
        der = certs_manager.extract_der_bytes(make_chain_b64())
        assert der is not None
        # The extracted DER must be exactly the leaf's, not the concatenation
        # of all three blocks (leaf DER = 34 bytes with our fixtures).
        assert len(der) == len(make_der())

    def test_days_left_from_chain_is_leaf_based(self):
        from utils.system import extract_days_left_fast
        cert_b64 = make_chain_b64(
            not_after='340101000000Z', root_after='400101000000Z')
        days = extract_days_left_fast(cert_b64)
        assert days is not None and days > 1000
