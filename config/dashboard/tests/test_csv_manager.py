"""Unit tests for utils/csv_manager.py — the validation and CSV I/O layer
shared by the four dashboard components (Domain Manager, Certs Manager,
Captcha Keys, IP Whitelist).

The functions under test are pure (except the file I/O ones, which are
exercised against tmp_path). No Docker environment is required.
"""

import logging

import pytest

from utils import csv_manager as cm


# ---------------------------------------------------------------------------
# Domain entries
# ---------------------------------------------------------------------------

def make_domain_entry(**overrides):
    entry = {
        'domain': 'app.example.com',
        'redirection': '',
        'service_name': 'nginx',
        'anubis_subdomain': '',
        'rate': '',
        'burst': '',
        'concurrency': '',
        'enabled': True,
    }
    entry.update(overrides)
    return entry


class TestDomainValidation:

    def test_valid_entry_has_no_error(self):
        assert cm.get_domain_data_error(make_domain_entry()) is None

    def test_valid_entry_with_limits(self):
        entry = make_domain_entry(rate='60', burst='120', concurrency='25',
                                  redirection='www.example.com',
                                  anubis_subdomain='anubis')
        assert cm.get_domain_data_error(entry) is None

    @pytest.mark.parametrize('overrides,fragment', [
        ({'domain': ''}, 'Domain is required'),
        ({'domain': '   '}, 'Domain is required'),
        ({'service_name': ''}, 'Service is required'),
        ({'service_name': 'noop'}, 'Deprecated service'),
        ({'service_name': 'ping'}, "Deprecated service 'ping'"),
        ({'domain': 'bad domain.com'}, 'Invalid domain format'),
        ({'domain': 'a.b'}, 'Invalid domain format'),
        ({'service_name': 'my service'}, 'Invalid service name'),
        ({'redirection': 'not;allowed'}, 'Invalid redirection'),
        ({'anubis_subdomain': 'anubis!'}, 'Invalid Anubis subdomain'),
        ({'rate': '60/m'}, 'Invalid rate value'),
        ({'burst': '1.5'}, 'Invalid burst value'),
        ({'concurrency': 'ten'}, 'Invalid concurrency value'),
    ])
    def test_invalid_entries_report_field(self, overrides, fragment):
        error = cm.get_domain_data_error(make_domain_entry(**overrides))
        assert error is not None
        assert fragment in error

    def test_redirect_pseudo_service_is_valid(self):
        assert cm.get_domain_data_error(make_domain_entry(service_name='redirect',
                                                          redirection='www.example.com')) is None

    def test_validate_domain_data_matches_error_function(self):
        assert cm.validate_domain_data(make_domain_entry()) is True
        assert cm.validate_domain_data(make_domain_entry(domain='')) is False

    def test_fields_are_stripped(self):
        entry = make_domain_entry(domain='  app.example.com  ',
                                  service_name=' nginx ')
        assert cm.get_domain_data_error(entry) is None


class TestRootDomain:

    @pytest.mark.parametrize('domain,expected', [
        ('app.example.com', 'example.com'),
        ('example.com', 'example.com'),
        ('deep.sub.example.org', 'example.org'),
    ])
    def test_extracts_root(self, domain, expected):
        assert cm.get_root_domain(domain) == expected

    def test_fallback_without_suffix(self):
        # tldextract returns no suffix for bare hostnames; the helper must
        # return the input unchanged instead of raising.
        assert cm.get_root_domain('localhost') == 'localhost'


class TestDomainCsvRoundTrip:

    def test_write_then_read_preserves_enabled_and_disabled(self, tmp_path, monkeypatch):
        path = tmp_path / 'domains.csv'
        monkeypatch.setattr(cm, 'DOMAINS_CSV_PATH', str(path))

        data = [
            make_domain_entry(domain='one.example.com'),
            make_domain_entry(domain='two.example.com', enabled=False),
        ]
        cm.write_csv(data)

        loaded = cm.read_csv()
        assert [e['domain'] for e in loaded] == ['one.example.com', 'two.example.com']
        assert [e['enabled'] for e in loaded] == [True, False]

    def test_disabled_row_is_commented_in_file(self, tmp_path, monkeypatch):
        path = tmp_path / 'domains.csv'
        monkeypatch.setattr(cm, 'DOMAINS_CSV_PATH', str(path))
        cm.write_csv([make_domain_entry(domain='off.example.com', enabled=False)])

        raw = path.read_text()
        assert '# off.example.com' in raw

    def test_invalid_entries_are_skipped_on_write(self, tmp_path, monkeypatch):
        path = tmp_path / 'domains.csv'
        monkeypatch.setattr(cm, 'DOMAINS_CSV_PATH', str(path))

        cm.write_csv([
            make_domain_entry(domain='good.example.com'),
            make_domain_entry(domain='bad domain.com'),
        ])

        loaded = cm.read_csv()
        assert [e['domain'] for e in loaded] == ['good.example.com']

    def test_read_skips_comments_and_blank_lines(self, tmp_path, monkeypatch):
        path = tmp_path / 'domains.csv'
        path.write_text(
            "# domain, redirection, service_name, anubis_subdomain, rate, burst, concurrency\n"
            "\n"
            "kept.example.com, , nginx, , , , \n"
            "# this is a free-form comment\n"
        )
        monkeypatch.setattr(cm, 'DOMAINS_CSV_PATH', str(path))

        loaded = cm.read_csv()
        assert [e['domain'] for e in loaded] == ['kept.example.com']


# ---------------------------------------------------------------------------
# Captcha entries
# ---------------------------------------------------------------------------

def make_captcha_entry(**overrides):
    entry = {
        'root_domain': 'example.com',
        'provider': 'turnstile',
        'site_key': '0x4AAAAAAA',
        'secret_key': '0x4' + 'A' * 30,
        'enabled': True,
    }
    entry.update(overrides)
    return entry


class TestCaptchaValidation:

    def test_valid_entry(self):
        assert cm.validate_captcha_data(make_captcha_entry()) is True

    def test_enabled_entry_requires_keys(self):
        assert cm.validate_captcha_data(make_captcha_entry(site_key='')) is False
        assert cm.validate_captcha_data(make_captcha_entry(secret_key='')) is False

    def test_disabled_entry_may_omit_keys(self):
        entry = make_captcha_entry(site_key='', secret_key='', enabled=False)
        assert cm.validate_captcha_data(entry) is True

    def test_rejects_unknown_provider(self):
        assert cm.validate_captcha_data(make_captcha_entry(provider='geetest')) is False

    def test_rejects_bad_domain(self):
        assert cm.validate_captcha_data(make_captcha_entry(root_domain='nope')) is False


class TestCaptchaCsvRoundTrip:

    def test_write_then_read_preserves_enabled_and_disabled(self, tmp_path, monkeypatch):
        path = tmp_path / 'captcha_keys.csv'
        monkeypatch.setattr(cm, 'CAPTCHA_CSV_PATH', str(path))

        data = [
            make_captcha_entry(root_domain='on.example.com'),
            make_captcha_entry(root_domain='off.example.com', enabled=False),
        ]
        cm.write_captcha_csv(data)

        loaded = cm.read_captcha_csv()
        assert [(e['root_domain'], e['enabled']) for e in loaded] == [
            ('on.example.com', True),
            ('off.example.com', False),
        ]
        # Disabled rows keep their stored keys.
        assert loaded[1]['site_key'] == '0x4AAAAAAA'

    def test_disabled_row_is_commented_in_file(self, tmp_path, monkeypatch):
        path = tmp_path / 'captcha_keys.csv'
        monkeypatch.setattr(cm, 'CAPTCHA_CSV_PATH', str(path))
        cm.write_captcha_csv([make_captcha_entry(enabled=False)])

        assert '# example.com' in path.read_text()

    def test_fields_are_normalized(self, tmp_path, monkeypatch):
        path = tmp_path / 'captcha_keys.csv'
        monkeypatch.setattr(cm, 'CAPTCHA_CSV_PATH', str(path))
        cm.write_captcha_csv([make_captcha_entry(provider='Turnstile')])

        loaded = cm.read_captcha_csv()
        assert loaded[0]['provider'] == 'turnstile'


# ---------------------------------------------------------------------------
# Whitelist entries
# ---------------------------------------------------------------------------

class TestWhitelistValidation:

    def test_plain_ip(self):
        assert cm.validate_whitelist_entry('192.168.1.10') == ('192.168.1.10', None)

    def test_cidr_is_canonicalized(self):
        assert cm.validate_whitelist_entry('10.0.0.1/16') == ('10.0.0.0/16', None)

    def test_zero_prefix_rejected(self):
        _, err = cm.validate_whitelist_entry('0.0.0.0/0')
        assert err is not None

    @pytest.mark.parametrize('cidr', ['10.0.0.0/15', '10.0.0.0/8', '2001:db8::/48'])
    def test_prefix_limits(self, cidr):
        # /15 IPv4 is rejected; /8 is fine to normalize but only with the
        # minimum-prefix check disabled (as the CSV reader does).
        _, err = cm.validate_whitelist_entry(cidr, enforce_min_prefix=False)
        assert err is None

    def test_ipv4_prefix_below_minimum_rejected(self):
        _, err = cm.validate_whitelist_entry('10.0.0.0/15', enforce_min_prefix=True)
        assert err is not None and '/16' in err

    def test_ipv6_prefix_below_minimum_rejected(self):
        _, err = cm.validate_whitelist_entry('2001:db8::/47', enforce_min_prefix=True)
        assert err is not None and '/48' in err

    def test_garbage_rejected(self):
        assert cm.validate_whitelist_entry('not-an-ip')[1] is not None
        assert cm.validate_whitelist_entry('')[1] is not None

    def test_wrapping_quotes_are_stripped(self):
        assert cm.validate_whitelist_entry('"192.168.1.10"') == ('192.168.1.10', None)


class TestWhitelistComment:

    def test_newlines_and_tabs_are_collapsed(self):
        assert cm.sanitize_whitelist_comment('line1\nline2\tline3') == 'line1 line2 line3'

    def test_length_is_capped(self):
        long_comment = 'x' * 500
        assert len(cm.sanitize_whitelist_comment(long_comment)) == cm.WHITELIST_MAX_COMMENT_LEN


class TestWhitelistCsvRoundTrip:

    def test_write_then_read_preserves_enabled_and_disabled(self, tmp_path, monkeypatch):
        path = tmp_path / 'whitelist.csv'
        monkeypatch.setattr(cm, 'WHITELIST_CSV_PATH', str(path))

        data = [
            {'ip': '203.0.113.7', 'comment': 'Office', 'enabled': True},
            {'ip': '198.51.100.0/24', 'comment': 'Retired range', 'enabled': False},
        ]
        cm.write_whitelist_csv(data)

        loaded = cm.read_whitelist_csv()
        assert [(e['ip'], e['enabled']) for e in loaded] == [
            ('203.0.113.7', True),
            ('198.51.100.0/24', False),
        ]

    def test_invalid_entries_are_skipped_on_write(self, tmp_path, monkeypatch):
        path = tmp_path / 'whitelist.csv'
        monkeypatch.setattr(cm, 'WHITELIST_CSV_PATH', str(path))

        cm.write_whitelist_csv([
            {'ip': '203.0.113.7', 'comment': '', 'enabled': True},
            {'ip': 'definitely-not-an-ip', 'comment': '', 'enabled': True},
        ])

        assert [e['ip'] for e in cm.read_whitelist_csv()] == ['203.0.113.7']


# ---------------------------------------------------------------------------
# Coverage helpers
# ---------------------------------------------------------------------------

class TestCoverageHelpers:

    def test_exact_ip_match(self):
        assert cm.is_ip_covered_by_entries('203.0.113.7', ['203.0.113.7']) is True

    def test_cidr_match(self):
        assert cm.is_ip_covered_by_entries('203.0.113.7', ['203.0.113.0/24']) is True

    def test_family_mismatch_is_not_covered(self):
        assert cm.is_ip_covered_by_entries('2001:db8::1', ['203.0.113.0/24']) is False

    def test_invalid_inputs(self):
        assert cm.is_ip_covered_by_entries('', ['203.0.113.0/24']) is False
        assert cm.is_ip_covered_by_entries('nonsense', ['203.0.113.0/24']) is False
        assert cm.is_ip_covered_by_entries('203.0.113.7', ['nonsense']) is False

    def test_builtin_coverage(self):
        assert cm.is_covered_by_builtin('10.5.6.7') is True
        assert cm.is_covered_by_builtin('10.0.0.0/8') is True
        assert cm.is_covered_by_builtin('8.8.8.8') is False
        assert cm.is_covered_by_builtin('not-an-ip') is False


# ---------------------------------------------------------------------------
# Adversarial / edge cases
# ---------------------------------------------------------------------------

class TestDomainValidationAdversarial:

    @pytest.mark.parametrize('domain', [
        'exämple.com',            # unicode
        'example.com.',           # trailing dot
        '-leading.example.com',   # leading hyphen
        'example.c',              # 1-char TLD label
        'exa mple.com',           # embedded space
        'example.com/path',       # URL-ish
        'user@example.com',       # email-ish
        'example..com',           # consecutive dots
        'app..example.com',       # consecutive dots, inner label
        'example...com',          # triple dots
    ])
    def test_hostile_domains_rejected(self, domain):
        assert cm.get_domain_data_error(make_domain_entry(domain=domain)) is not None

    def test_numeric_fields_are_not_stripped(self):
        # ' 60' must be rejected: the generator pipeline does not trim these
        # fields, so silent stripping here would mask malformed rows.
        assert cm.get_domain_data_error(make_domain_entry(rate=' 60')) is not None

    def test_zero_is_a_valid_limit(self):
        assert cm.get_domain_data_error(make_domain_entry(rate='0', burst='0')) is None

    def test_redirection_accepts_url_characters(self):
        entry = make_domain_entry(redirection='https://ok.com/path?a=1&b=2#frag')
        assert cm.get_domain_data_error(entry) is None


class TestDomainReadAdversarial:

    def test_double_hash_row_is_a_disabled_entry(self, tmp_path, monkeypatch):
        path = tmp_path / 'domains.csv'
        path.write_text('## off.example.com, , nginx, , , , \n')
        monkeypatch.setattr(cm, 'DOMAINS_CSV_PATH', str(path))

        loaded = cm.read_csv()
        assert [e['domain'] for e in loaded] == ['off.example.com']
        assert loaded[0]['enabled'] is False

    def test_freeform_comment_with_spaces_is_skipped(self, tmp_path, monkeypatch):
        path = tmp_path / 'domains.csv'
        path.write_text('# edited by hand on 2026-12-11\n')
        monkeypatch.setattr(cm, 'DOMAINS_CSV_PATH', str(path))

        assert cm.read_csv() == []

    def test_commented_domain_without_space_is_still_disabled(self, tmp_path, monkeypatch):
        path = tmp_path / 'domains.csv'
        path.write_text('#off.example.com, , nginx, , , , \n')
        monkeypatch.setattr(cm, 'DOMAINS_CSV_PATH', str(path))

        loaded = cm.read_csv()
        assert [e['domain'] for e in loaded] == ['off.example.com']
        assert loaded[0]['enabled'] is False

    def test_missing_file_is_not_an_error(self, tmp_path, monkeypatch):
        monkeypatch.setattr(cm, 'DOMAINS_CSV_PATH', str(tmp_path / 'nope.csv'))
        assert cm.read_csv() == []

    def test_short_rows_are_padded(self, tmp_path, monkeypatch):
        path = tmp_path / 'domains.csv'
        path.write_text('short.example.com, , nginx\n')
        monkeypatch.setattr(cm, 'DOMAINS_CSV_PATH', str(path))

        loaded = cm.read_csv()
        assert loaded[0]['rate'] == ''
        assert loaded[0]['concurrency'] == ''


class TestCaptchaValidationAdversarial:

    def test_domain_is_case_normalized(self, tmp_path, monkeypatch):
        path = tmp_path / 'captcha_keys.csv'
        monkeypatch.setattr(cm, 'CAPTCHA_CSV_PATH', str(path))
        cm.write_captcha_csv([make_captcha_entry(root_domain='EXAMPLE.COM')])

        loaded = cm.read_captcha_csv()
        assert loaded[0]['root_domain'] == 'example.com'

    def test_header_line_is_skipped(self, tmp_path, monkeypatch):
        path = tmp_path / 'captcha_keys.csv'
        path.write_text('# root_domain, provider, site_key, secret_key\n\n')
        monkeypatch.setattr(cm, 'CAPTCHA_CSV_PATH', str(path))

        assert cm.read_captcha_csv() == []

    def test_only_site_key_missing_is_invalid_when_enabled(self):
        assert cm.validate_captcha_data(make_captcha_entry(site_key='')) is False
        assert cm.validate_captcha_data(make_captcha_entry(secret_key='')) is False

    def test_provider_case_insensitive(self):
        assert cm.validate_captcha_data(make_captcha_entry(provider='Turnstile')) is True


class TestWhitelistValidationAdversarial:

    def test_invalid_prefix_lengths_rejected(self):
        assert cm.validate_whitelist_entry('10.0.0.0/33')[1] is not None
        assert cm.validate_whitelist_entry('10.0.0.256')[1] is not None

    def test_ipv6_addresses_accepted(self):
        assert cm.validate_whitelist_entry('2001:db8::1') == ('2001:db8::1', None)
        assert cm.validate_whitelist_entry('::1') == ('::1', None)

    def test_surrounding_whitespace_is_stripped(self):
        assert cm.validate_whitelist_entry('  10.0.0.1  ') == ('10.0.0.1', None)

    def test_ipv6_prefix_not_confused_with_ipv4_minimum(self):
        # /48 is the IPv6 minimum; /47 must be rejected even though it would
        # be fine to compare against the IPv4 floor.
        assert cm.validate_whitelist_entry('2001:db8::/47', enforce_min_prefix=True)[1] is not None

    def test_sanitize_none_and_empty(self):
        assert cm.sanitize_whitelist_comment(None) == ''
        assert cm.sanitize_whitelist_comment('') == ''

    def test_mixed_family_coverage(self):
        assert cm.is_ip_covered_by_entries('10.0.0.1', ['2001:db8::/48']) is False
        assert cm.is_ip_covered_by_entries('2001:db8::1', ['2001:db8::/48']) is True


# ---------------------------------------------------------------------------
# Skipped-row reporting (no silent drops)
# ---------------------------------------------------------------------------

class TestSkippedRowReporting:

    CSV_WITH_BAD_ROW = (
        'good.example.com, , nginx, , , , \n'
        'bad..example.com, , nginx, , , , \n'
    )

    def test_report_returns_valid_rows_and_skipped(self, tmp_path, monkeypatch):
        path = tmp_path / 'domains.csv'
        path.write_text(self.CSV_WITH_BAD_ROW)
        monkeypatch.setattr(cm, 'DOMAINS_CSV_PATH', str(path))

        rows, skipped = cm.read_csv_report()
        assert [r['domain'] for r in rows] == ['good.example.com']
        assert len(skipped) == 1
        assert skipped[0]['domain'] == 'bad..example.com'
        assert 'Invalid domain format' in skipped[0]['error']

    def test_read_csv_keeps_its_shape(self, tmp_path, monkeypatch):
        path = tmp_path / 'domains.csv'
        path.write_text(self.CSV_WITH_BAD_ROW)
        monkeypatch.setattr(cm, 'DOMAINS_CSV_PATH', str(path))

        assert [r['domain'] for r in cm.read_csv()] == ['good.example.com']

    def test_skip_is_logged(self, tmp_path, monkeypatch, caplog):
        path = tmp_path / 'domains.csv'
        path.write_text(self.CSV_WITH_BAD_ROW)
        monkeypatch.setattr(cm, 'DOMAINS_CSV_PATH', str(path))

        with caplog.at_level(logging.WARNING, logger='utils.csv_manager'):
            cm.read_csv_report()

        assert 'bad..example.com' in caplog.text
        assert 'domains.csv' in caplog.text

    def test_captcha_skip_is_logged(self, tmp_path, monkeypatch, caplog):
        path = tmp_path / 'captcha_keys.csv'
        path.write_text('example.com, geetest, key, secret\n')
        monkeypatch.setattr(cm, 'CAPTCHA_CSV_PATH', str(path))

        with caplog.at_level(logging.WARNING, logger='utils.csv_manager'):
            loaded = cm.read_captcha_csv()

        assert loaded == []
        assert 'geetest' in caplog.text
        assert 'captcha_keys.csv' in caplog.text


class TestCaptchaErrorMessages:

    def test_valid_entry_has_no_error(self):
        assert cm.get_captcha_data_error(make_captcha_entry()) is None

    def test_disabled_entry_has_no_error(self):
        entry = make_captcha_entry(enabled=False, site_key='', secret_key='')
        assert cm.get_captcha_data_error(entry) is None

    def test_bad_domain_reported(self):
        error = cm.get_captcha_data_error(make_captcha_entry(root_domain='bad..com'))
        assert error is not None and 'Invalid root domain' in error

    def test_unknown_provider_reported(self):
        error = cm.get_captcha_data_error(make_captcha_entry(provider='geetest'))
        assert error is not None and 'Unknown provider' in error

    def test_missing_keys_reported(self):
        error = cm.get_captcha_data_error(make_captcha_entry(site_key=''))
        assert error is not None and 'required' in error

    def test_validate_captcha_data_stays_boolean(self):
        assert cm.validate_captcha_data(make_captcha_entry()) is True
        assert cm.validate_captcha_data(make_captcha_entry(provider='geetest')) is False
