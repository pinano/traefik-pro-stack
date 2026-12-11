"""Unit tests for utils/cert_prune.py — the shared prune core used by both
the CLI (scripts/prune-certs.py) and the Certs Manager API.

The core is pure: classification must be identical for both frontends, so
these tests pin the exact removal reasons and ordering.
"""

import base64
import json
import os
import stat
import datetime

from cert_fixtures import make_cert_b64, make_acme_json

from utils.cert_prune import plan_prune, apply_prune, cert_scope_domains

FUTURE = '340101000000Z'   # 2034-01-01
MID = '270101000000Z'      # 2027-01-01
PAST = '200101000000Z'     # 2020-01-01
VALID = {'foo.com', 'www.foo.com', 'app.foo.com', 'dash.example.com'}

NOW = 1700000000.0        # fixed 'now' (2023-11) for deterministic tests


def extract_ts(cert_b64):
    """The dashboard's real expiration extractor (pure-Python DER parse)."""
    from utils.certs_manager import parse_certificate_data
    return parse_certificate_data(cert_b64).get('expiration_timestamp', 0)


def plan(acme, now_ts=NOW):
    return plan_prune(acme, VALID, expiration_extractor=extract_ts, now_ts=now_ts)


def test_plan_removes_expired():
    acme = make_acme_json([('foo.com', ['foo.com'], make_cert_b64(not_after=PAST))])
    new_data, removals = plan(acme)
    assert len(removals) == 1
    assert removals[0]['main'] == 'foo.com'
    assert removals[0]['reason'] == 'Expired on 2020-01-01'
    assert new_data['le']['Certificates'] == []


def test_plan_removes_obsolete():
    acme = make_acme_json([('old.org', ['old.org'], make_cert_b64(not_after=FUTURE))])
    new_data, removals = plan(acme)
    assert len(removals) == 1
    assert 'Obsolete' in removals[0]['reason']
    assert 'old.org' in removals[0]['reason']
    assert new_data['le']['Certificates'] == []


def test_plan_removes_superseded_after_newer():
    # Both certificates cover app.foo.com; the longer-lived one (2034) wins
    # and the shorter-lived one (2027) is removed as superseded.
    acme = make_acme_json([
        ('app.foo.com', ['app.foo.com'], make_cert_b64(not_after=MID)),
        ('app.foo.com', ['app.foo.com'], make_cert_b64(not_after=FUTURE)),
    ])
    new_data, removals = plan(acme)
    assert len(removals) == 1
    assert removals[0]['reason'] == 'Superseded by newer certificate'
    assert new_data['le']['Certificates'][0]['domain']['main'] == 'app.foo.com'


def test_plan_keeps_live_cert():
    acme = make_acme_json([('foo.com', ['foo.com', 'www.foo.com'], make_cert_b64(not_after=FUTURE))])
    new_data, removals = plan(acme)
    assert removals == []
    assert len(new_data['le']['Certificates']) == 1


def test_plan_keeps_wildcard_covering_valid_subdomains():
    # A wildcard never literally intersects the exact domains in domains.csv,
    # but it actively serves every matching subdomain: it must NOT be
    # classified as obsolete while at least one valid subdomain matches.
    acme = make_acme_json([('*.foo.com', ['*.foo.com'], make_cert_b64(not_after=FUTURE))])
    valid = {'anon.foo.com', 'dash.example.com'}
    new_data, removals = plan_prune(
        acme, valid, expiration_extractor=extract_ts, now_ts=NOW)
    assert removals == []
    assert len(new_data['le']['Certificates']) == 1


def test_plan_preserves_non_certificate_resolvers():
    certs = make_acme_json([('foo.com', ['foo.com'], make_cert_b64())])['le']['Certificates']
    acme = {'le': {'Certificates': certs}, 'weird': 'not-a-dict'}
    new_data, removals = plan(acme)
    assert removals == []
    assert new_data['weird'] == 'not-a-dict'


class TestCertScopeDomains:

    ROWS = [
        {'domain': 'foo.com', 'enabled': True, 'anubis_subdomain': 'anon'},
        {'domain': 'bar.com', 'enabled': False, 'anubis_subdomain': 'anon'},
        {'domain': '', 'enabled': True},
    ]

    def _root(self, d):
        return d.split('.')[-2] + '.' + d.split('.')[-1]

    def test_enabled_rows_anubis_and_dashboard_fqdn(self):
        result = cert_scope_domains(self.ROWS, 'example.com', 'dash', self._root)
        assert 'foo.com' in result
        assert 'anon.foo.com' in result
        assert 'bar.com' not in result            # disabled row
        assert 'dash.example.com' in result       # dashboard FQDN

    def test_no_domain_no_dashboard_fqdn(self):
        result = cert_scope_domains([], '', '', self._root)
        assert result == set()


class TestApplyPrune:

    def test_backup_atomic_write_and_permissions(self, tmp_path):
        acme_path = tmp_path / 'acme.json'
        original = {'le': {'Certificates': [{'domain': {'main': 'x.com'}}]}}
        acme_path.write_text(json.dumps(original))
        os.chmod(acme_path, 0o600)

        new_data = {'le': {'Certificates': []}}
        backup_path = apply_prune(str(acme_path), new_data)

        # Backup holds the original content.
        assert os.path.exists(backup_path)
        with open(backup_path) as f:
            assert json.load(f) == original

        # Main file holds the pruned structure with 600 permissions.
        with open(acme_path) as f:
            assert json.load(f) == new_data
        assert stat.S_IMODE(acme_path.stat().st_mode) == 0o600

        # No leftover temp files.
        assert not [p.name for p in tmp_path.glob('*.tmp')]


def test_plan_does_not_mutate_input():
    # plan_prune is called with freshly loaded acme.json data in several
    # places; mutating the input would make dry-run previews and later
    # reads of the same structure silently diverge.
    acme = make_acme_json([
        ('foo.com', ['foo.com'], make_cert_b64(not_after=FUTURE)),
        ('old.org', ['old.org'], make_cert_b64(not_after=PAST)),
    ])
    snapshot = json.dumps(acme)
    plan_prune(acme, {'foo.com'}, expiration_extractor=extract_ts, now_ts=NOW)
    assert json.dumps(acme) == snapshot
