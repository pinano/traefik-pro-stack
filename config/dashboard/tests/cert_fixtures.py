"""Shared helpers to build fake certificate fixtures.

The dashboard's certificate parser (utils/certs_manager.py) scans DER bytes
for ASN.1 UTCTime (0x17) / GeneralizedTime (0x18) tags instead of using a full
X.509 library. That means a minimal byte structure is enough to exercise the
real parsing code end-to-end — no real X.509 machinery and no external
dependencies required.

acme.json stores each certificate as base64 of the PEM text, so the fixtures
here follow the same double encoding: DER bytes -> PEM text -> base64.
"""

import base64

# ASN.1 UTCTime tag + length byte (0x0d = 13 bytes: 12 digits + 'Z').
def make_der(not_before='200101000000Z', not_after='340101000000Z'):
    """Minimal DER-like payload with notBefore/notAfter UTCTime slots."""
    return (
        b'\x17\x0d' + not_before.encode('ascii') +
        b'\x17\x0d' + not_after.encode('ascii')
    )


def _pem(der):
    """Wraps DER bytes in PEM text with 64-char base64 lines."""
    inner_b64 = base64.b64encode(der).decode('ascii')
    lines = '\n'.join(inner_b64[i:i + 64] for i in range(0, len(inner_b64), 64))
    return f'-----BEGIN CERTIFICATE-----\n{lines}\n-----END CERTIFICATE-----\n'


def make_cert_b64(not_before='200101000000Z', not_after='340101000000Z'):
    """base64(PEM(base64(DER))) — the shape acme.json uses for 'certificate'."""
    return base64.b64encode(_pem(make_der(not_before, not_after)).encode('ascii')).decode('ascii')


def make_chain_b64(not_after='340101000000Z',
                   intermediate_after='300101000000Z',
                   root_after='400101000000Z'):
    """base64(PEM) of a 3-block chain: leaf + intermediate + root.

    Mirrors what acme.json really stores (a full chain, not a lone cert).
    Regression guard: the parser must report the LEAF's expiration — the old
    max()-over-the-whole-blob behavior reported the root's instead.
    """
    chain = (_pem(make_der('200101000000Z', not_after)) +
             _pem(make_der('200101000000Z', intermediate_after)) +
             _pem(make_der('200101000000Z', root_after)))
    return base64.b64encode(chain.encode('ascii')).decode('ascii')


def make_acme_json(certificates):
    """acme.json-compatible structure: {resolver: {Certificates: [...]}}.

    `certificates` is a list of (main, sans, cert_b64) tuples.
    """
    return {'le': {'Certificates': [
        {
            'domain': {'main': main, 'sans': list(sans)},
            'certificate': cert_b64,
        }
        for main, sans, cert_b64 in certificates
    ]}}
