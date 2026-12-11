"""API-level tests for the Certs Manager (GET /certs).

Covers the three reporting bugs fixed in certs_view:
  1. The dashboard's own FQDN must be part of the expected domains, so a
     failed issuance for it shows up in the missing list.
  2. A dead certificate (expired) must NOT suppress its domains from the
     missing report — only live certs count as coverage.
  3. An unparseable certificate must render as 'unknown', not 'expired'.
"""

import json

from cert_fixtures import make_cert_b64, make_acme_json

from blueprints import views as views_mod
from utils import system as system_mod

FAKE_REASON = 'Certificate missing from the acme.json store'
FAKE_REMEDIATION = 'Redeploy changes to request a new certificate.'


def _setup(monkeypatch, tmp_path, certificates, csv_rows, domain='example.com', dash_sub='dash'):
    acme_path = tmp_path / 'acme.json'
    acme_path.write_text(json.dumps(make_acme_json(certificates)))
    monkeypatch.setattr(views_mod, 'ACME_FILE', str(acme_path))
    monkeypatch.setattr(views_mod, 'read_csv', lambda: csv_rows)
    monkeypatch.setattr(views_mod, 'DOMAIN', domain)
    monkeypatch.setattr(views_mod, 'DASHBOARD_SUBDOMAIN', dash_sub)

    # Deterministic SSL map: every missing domain gets the same fixed reason,
    # which is distinctive enough to assert on and avoids DNS lookups inside
    # check_missing (its message is neither empty nor the special
    # 'No SSL Certificate in acme.json' sentinel).
    monkeypatch.setattr(system_mod, 'get_ssl_status_map', lambda force_refresh=False: {})
    monkeypatch.setattr(system_mod, 'get_domain_ssl_info',
                        lambda d, m: {'message': FAKE_REASON, 'remediation': FAKE_REMEDIATION})


def _csv_row(domain, enabled=True):
    return {
        'domain': domain, 'redirection': '', 'service_name': '',
        'anubis_subdomain': '', 'rate': '', 'burst': '', 'concurrency': '',
        'enabled': enabled,
    }


def test_dashboard_fqdn_reported_when_missing(dashboard_client, monkeypatch, tmp_path):
    _setup(monkeypatch, tmp_path, certificates=[], csv_rows=[_csv_row('app.example.com')])

    resp = dashboard_client.get('/certs')
    assert resp.status_code == 200

    body = resp.get_data(as_text=True)
    # Bug 1: dash.example.com comes from DOMAIN + DASHBOARD_SUBDOMAIN and must
    # be reported even though it is not in domains.csv.
    assert 'dash.example.com' in body
    assert FAKE_REASON in body


def test_no_dashboard_fqdn_when_domain_empty(dashboard_client, monkeypatch, tmp_path):
    _setup(monkeypatch, tmp_path, certificates=[], csv_rows=[_csv_row('app.example.com')],
           domain='', dash_sub='')

    resp = dashboard_client.get('/certs')
    body = resp.get_data(as_text=True)
    assert FAKE_REASON in body                      # app.example.com is missing
    assert 'dash.example.com' not in body           # no DOMAIN -> no FQDN


def test_expired_cert_does_not_hide_missing_domain(dashboard_client, monkeypatch, tmp_path):
    # Bug 2: foo.com only has an EXPIRED certificate. Before the fix the
    # expired cert's domains counted as coverage, so foo.com never showed up
    # in the missing report.
    _setup(
        monkeypatch, tmp_path,
        certificates=[('foo.com', ['foo.com', 'www.foo.com'],
                       make_cert_b64(not_after='200101000000Z'))],
        csv_rows=[_csv_row('foo.com')],
        domain='', dash_sub='',
    )

    resp = dashboard_client.get('/certs')
    body = resp.get_data(as_text=True)

    assert 'NOT IN USE' in body       # the expired cert is flagged in the table
    assert FAKE_REASON in body        # AND foo.com is still reported as missing


def test_valid_cert_covers_its_domains(dashboard_client, monkeypatch, tmp_path):
    _setup(
        monkeypatch, tmp_path,
        certificates=[('foo.com', ['foo.com', 'www.foo.com'],
                       make_cert_b64(not_after='340101000000Z'))],
        csv_rows=[_csv_row('foo.com')],
        domain='', dash_sub='',
    )

    resp = dashboard_client.get('/certs')
    body = resp.get_data(as_text=True)

    assert 'icon-success' in body
    assert FAKE_REASON not in body


def test_expired_wildcard_does_not_hide_missing_domain(dashboard_client, monkeypatch, tmp_path):
    _setup(
        monkeypatch, tmp_path,
        certificates=[('*.foo.com', ['*.foo.com'],
                       make_cert_b64(not_after='200101000000Z'))],
        csv_rows=[_csv_row('sub.foo.com')],
        domain='', dash_sub='',
    )

    resp = dashboard_client.get('/certs')
    body = resp.get_data(as_text=True)

    assert FAKE_REASON in body  # sub.foo.com not covered by a dead wildcard


def test_active_wildcard_covers_subdomains(dashboard_client, monkeypatch, tmp_path):
    _setup(
        monkeypatch, tmp_path,
        certificates=[('*.foo.com', ['*.foo.com'],
                       make_cert_b64(not_after='340101000000Z'))],
        csv_rows=[_csv_row('sub.foo.com')],
        domain='', dash_sub='',
    )

    resp = dashboard_client.get('/certs')
    body = resp.get_data(as_text=True)

    assert 'icon-success' in body
    assert FAKE_REASON not in body


def test_unparseable_cert_shown_as_unknown(dashboard_client, monkeypatch, tmp_path):
    # Bug 3: a certificate whose notAfter cannot be parsed used to render with
    # the expired icon; it must get its own neutral 'unknown' state.
    import base64
    garbage = base64.b64encode(b'not-a-certificate').decode('ascii')
    _setup(
        monkeypatch, tmp_path,
        certificates=[('weird.com', ['weird.com'], garbage)],
        csv_rows=[_csv_row('weird.com')],
        domain='', dash_sub='',
    )

    resp = dashboard_client.get('/certs')
    body = resp.get_data(as_text=True)

    assert 'icon-neutral' in body
    assert 'icon-danger' not in body
    assert FAKE_REASON not in body  # the cert exists, so nothing is missing


def test_prune_button_disabled_when_nothing_to_prune(dashboard_client, monkeypatch, tmp_path):
    # Usability: with a clean store the button is inert — clicking it could
    # never do anything, so it must render disabled.
    _setup(monkeypatch, tmp_path, certificates=[], csv_rows=[_csv_row('app.example.com')])

    resp = dashboard_client.get('/certs')
    body = resp.get_data(as_text=True)

    assert 'id="prune-btn"' in body
    assert 'disabled' in body.split('id="prune-btn"')[1].split('>')[0]


def test_prune_button_enabled_with_count_when_prunable(dashboard_client, monkeypatch, tmp_path):
    # One dead certificate (expired) among the live ones: the button must be
    # enabled and surface how many certificates the prune would remove. The
    # count comes from the same shared core the prune endpoint uses.
    certificates = [
        ('app.example.com', ['app.example.com'], make_cert_b64(not_after='340101000000Z')),
        ('old.example.com', ['old.example.com'], make_cert_b64(not_after='200101000000Z')),
    ]
    _setup(monkeypatch, tmp_path, certificates=certificates,
           csv_rows=[_csv_row('app.example.com'), _csv_row('old.example.com')])

    resp = dashboard_client.get('/certs')
    body = resp.get_data(as_text=True)

    button = body.split('id="prune-btn"')[1].split('>')[0]
    assert 'disabled' not in button
    assert 'Prune unused (1)' in body
