"""Tests for utils/system.py — Docker orchestration and SSL status helpers.

These are the highest-risk untested paths in the dashboard: the code that
talks to the Docker API (TCP socket proxy / unix socket) to find and restart
Traefik — the safe prune depends on it — plus the SSL status map that keeps
the dashboard pages fast. The Docker HTTP API is faked with an in-memory
connection object, so no Docker daemon is needed.
"""

import http.client
import json
import socket

import pytest

from cert_fixtures import make_cert_b64
from utils import system as system_mod


class FakeDockerResponse:
    def __init__(self, status, body):
        self.status = status
        self._body = body

    def read(self):
        return self._body


class FakeDockerAPI:
    """In-memory stand-in for http.client connections to the Docker API.

    Scripts responses in request order; also records every (method, path)
    pair so tests can assert exact API calls.
    """

    def __init__(self, script):
        self.script = list(script)  # [(status, body_bytes)] or [Exception]
        self.requests = []

    def request(self, method, path, **kwargs):
        self.requests.append((method, path))

    def getresponse(self):
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        return FakeDockerResponse(*item)


DOCKER_CONTAINERS = [
    {'Names': ['/stack-traefik-1'], 'Image': 'traefik:v3.5',
     'Id': 'cid-traefik', 'State': 'running'},
    {'Names': ['/stack-dashboard-1'], 'Image': 'stack-dashboard',
     'Id': 'cid-dash', 'State': 'running'},
]


@pytest.fixture
def docker_api(monkeypatch):
    """Routes every _docker_api_connection through a scripted FakeDockerAPI."""
    holder = {}

    def _install(script):
        api = FakeDockerAPI(script)
        holder['api'] = api
        monkeypatch.setattr(system_mod, '_docker_api_connection',
                            lambda timeout=None: api)
        return api

    holder['install'] = _install
    return holder


class TestExtractHostname:
    def test_empty(self):
        assert system_mod._extract_hostname('') == ''
        assert system_mod._extract_hostname(None) == ''

    def test_full_url(self):
        assert system_mod._extract_hostname('https://app.foo.com/path') == 'app.foo.com'

    def test_url_with_port(self):
        assert system_mod._extract_hostname('https://foo.com:8080/x') == 'foo.com'

    def test_plain_hostname_untouched(self):
        assert system_mod._extract_hostname('  foo.com  ') == 'foo.com'


class TestIsLocalhostDomain:
    def test_localhost_variants(self):
        assert system_mod.is_localhost_domain('localhost')
        assert system_mod.is_localhost_domain('dashboard.localhost')
        assert system_mod.is_localhost_domain('https://a.localhost/x')

    def test_non_local(self):
        assert not system_mod.is_localhost_domain('foo.com')
        assert not system_mod.is_localhost_domain('')
        # RFC 6761: only localhost and *.localhost, not lookalikes.
        assert not system_mod.is_localhost_domain('localhost.com')


class TestResolveDomain:
    def test_resolves(self, monkeypatch):
        monkeypatch.setattr(socket, 'gethostbyname', lambda d: '1.2.3.4')
        assert system_mod.resolve_domain('foo.com') == '1.2.3.4'

    def test_failure_returns_none(self, monkeypatch):
        def boom(d):
            raise socket.gaierror('nope')
        monkeypatch.setattr(socket, 'gethostbyname', boom)
        assert system_mod.resolve_domain('foo.com') is None

    def test_empty_returns_none(self):
        assert system_mod.resolve_domain('') is None


class TestCheckHostFile:
    def test_finds_domain(self, monkeypatch, tmp_path):
        hosts = tmp_path / 'hosts'
        hosts.write_text('# comment\n127.0.0.1 foo.com bar.com\n')
        monkeypatch.setattr(system_mod.os.path, 'exists', lambda p: True)
        real_open = open

        def fake_open(path, *a, **kw):
            return real_open(hosts)
        monkeypatch.setattr('builtins.open', fake_open)
        assert system_mod.check_host_file('bar.com')

    def test_missing_file(self, monkeypatch):
        monkeypatch.setattr(system_mod.os.path, 'exists', lambda p: False)
        assert not system_mod.check_host_file('foo.com')

    def test_empty_domain(self):
        assert not system_mod.check_host_file('')


class TestIsApacheOnHost:
    def _patch_socket(self, monkeypatch, connect_result):
        class FakeSock:
            def settimeout(self, t):
                pass

            def connect_ex(self, addr):
                return connect_result

            def close(self):
                pass
        monkeypatch.setattr(socket, 'socket',
                            lambda *a, **kw: FakeSock())

    def test_open_port(self, monkeypatch):
        self._patch_socket(monkeypatch, 0)
        assert system_mod.is_apache_on_host()

    def test_closed_port(self, monkeypatch):
        self._patch_socket(monkeypatch, 111)
        assert not system_mod.is_apache_on_host()

    def test_socket_error(self, monkeypatch):
        def boom(*a, **kw):
            raise OSError('no sockets today')
        monkeypatch.setattr(socket, 'socket', boom)
        assert not system_mod.is_apache_on_host()


class TestGetExternalServices:
    def test_lists_foreign_containers(self, monkeypatch):
        monkeypatch.setattr(system_mod, 'is_apache_on_host', lambda: True)
        proc = type('P', (), {})()
        proc.returncode = 0
        proc.stdout = 'stack-traefik-1\tstack\nlegacy-nginx\tother-project\n\n'
        proc.stderr = ''
        monkeypatch.setattr(system_mod.subprocess, 'run', lambda *a, **kw: proc)
        services = system_mod.get_external_services()
        # Own project containers are excluded, foreign ones kept, sorted,
        # apache-host first because the host probe matched. 'redirect' is
        # always offered (canonical pseudo-service for redirect-only rows).
        assert services == ['apache-host', 'dashboard', 'legacy-nginx', 'redirect']

    def test_docker_cli_failure_still_lists_dashboard(self, monkeypatch):
        monkeypatch.setattr(system_mod, 'is_apache_on_host', lambda: False)
        proc = type('P', (), {})()
        proc.returncode = 1
        proc.stdout = ''
        proc.stderr = 'cannot connect'
        monkeypatch.setattr(system_mod.subprocess, 'run', lambda *a, **kw: proc)
        assert system_mod.get_external_services() == ['dashboard', 'redirect']

    def test_docker_cli_missing(self, monkeypatch):
        monkeypatch.setattr(system_mod, 'is_apache_on_host', lambda: False)

        def boom(*a, **kw):
            raise FileNotFoundError('docker')
        monkeypatch.setattr(system_mod.subprocess, 'run', boom)
        assert system_mod.get_external_services() == ['dashboard', 'redirect']


class TestDockerApiConnection:
    def test_tcp_host(self, monkeypatch):
        made = {}

        class FakeConn:
            def __init__(self, host, port, timeout=None):
                made['host'], made['port'] = host, port

        monkeypatch.setenv('DOCKER_HOST', 'tcp://docker-proxy:2375')
        monkeypatch.setattr(system_mod.http.client, 'HTTPConnection', FakeConn)
        conn = system_mod._docker_api_connection(timeout=3)
        assert (made['host'], made['port']) == ('docker-proxy', 2375)
        assert isinstance(conn, FakeConn)

    def test_unix_socket_fallback(self, monkeypatch):
        monkeypatch.delenv('DOCKER_HOST', raising=False)
        monkeypatch.setattr(system_mod.os.path, 'exists', lambda p: True)

        class FakeUnix(http.client.HTTPConnection):
            def __init__(self, path, timeout=None):
                self.path = path

        monkeypatch.setattr(system_mod, 'UnixHTTPConnection', FakeUnix)
        assert isinstance(system_mod._docker_api_connection(), FakeUnix)

    def test_no_docker_available(self, monkeypatch):
        monkeypatch.delenv('DOCKER_HOST', raising=False)
        monkeypatch.setattr(system_mod.os.path, 'exists', lambda p: False)
        assert system_mod._docker_api_connection() is None


class TestTraefikContainerInfo:
    def test_finds_running_traefik(self, docker_api):
        api = docker_api['install']([(200, json.dumps(DOCKER_CONTAINERS).encode())])
        cid, running = system_mod._traefik_container_info()
        assert cid == 'cid-traefik'
        assert running is True
        assert api.requests == [('GET', '/containers/json')]

    def test_found_but_stopped(self, docker_api):
        containers = [{'Names': ['/traefik'], 'Image': 'traefik:v3',
                       'Id': 'c1', 'State': 'exited'}]
        docker_api['install']([(200, json.dumps(containers).encode())])
        assert system_mod._traefik_container_info() == ('c1', False)

    def test_no_traefik_container(self, docker_api):
        docker_api['install']([(200, json.dumps(
            [{'Names': ['/web'], 'Image': 'nginx', 'Id': 'x',
              'State': 'running'}]).encode())])
        assert system_mod._traefik_container_info() == (None, False)

    def test_http_error(self, docker_api):
        docker_api['install']([(500, b'internal error')])
        assert system_mod._traefik_container_info() == (None, False)

    def test_garbage_json(self, docker_api):
        docker_api['install']([(200, b'not json')])
        assert system_mod._traefik_container_info() == (None, False)

    def test_unreachable_docker(self, monkeypatch):
        monkeypatch.setattr(system_mod, '_docker_api_connection',
                            lambda timeout=None: None)
        assert system_mod._traefik_container_info() == (None, False)

    def test_label_filter_targets_compose_project(self, docker_api, monkeypatch):
        """With PROJECT_NAME set, discovery uses the compose label filter and
        returns the production edge without falling back to the name scan."""
        monkeypatch.setenv('PROJECT_NAME', 'stack')
        api = docker_api['install']([(200, json.dumps(
            [{'Names': ['/stack-traefik-1'], 'Image': 'traefik:v3.5',
              'Id': 'cid-prod', 'State': 'running'}]).encode())])
        assert system_mod._traefik_container_info() == ('cid-prod', True)
        assert len(api.requests) == 1
        method, path = api.requests[0]
        assert (method, '/containers/json?filters=' in path) == ('GET', True)
        assert 'com.docker.compose.project%3Dstack' in path
        assert 'com.docker.compose.service%3Dtraefik' in path

    def test_fallback_skips_canary_edge(self, docker_api, monkeypatch):
        """The name/image fallback must not pick the canary edge — the API
        lists newest-first, so a canary up would otherwise receive the
        app-network connects and cert-prune restarts."""
        monkeypatch.delenv('PROJECT_NAME', raising=False)
        containers = [
            {'Names': ['/canary-traefik'], 'Image': 'traefik:v3.6',
             'Id': 'cid-canary', 'State': 'running'},
            {'Names': ['/stack-traefik-1'], 'Image': 'traefik:v3.5',
             'Id': 'cid-prod', 'State': 'running'},
        ]
        docker_api['install']([(200, json.dumps(containers).encode())])
        assert system_mod._traefik_container_info() == ('cid-prod', True)

    def test_fallback_skips_compose_default_orphans(self, docker_api, monkeypatch):
        monkeypatch.delenv('PROJECT_NAME', raising=False)
        containers = [
            {'Names': ['/traefik-traefik-1'], 'Image': 'traefik:v3.6',
             'Id': 'cid-orphan', 'State': 'running'},
            {'Names': ['/stack-traefik-1'], 'Image': 'traefik:v3.5',
             'Id': 'cid-prod', 'State': 'running'},
        ]
        docker_api['install']([(200, json.dumps(containers).encode())])
        assert system_mod._traefik_container_info() == ('cid-prod', True)

    def test_is_traefik_running_delegates(self, docker_api):
        docker_api['install']([(200, json.dumps(DOCKER_CONTAINERS).encode())])
        assert system_mod.is_traefik_running() is True

    def test_docker_exception_is_swallowed(self, docker_api):
        docker_api['install']([http.client.HTTPException('conn died')])
        assert system_mod._traefik_container_info() == (None, False)


class TestRestartTraefikContainer:
    def test_restart_success_uses_graceful_timeout(self, docker_api):
        api = docker_api['install']([(200, json.dumps(DOCKER_CONTAINERS).encode()),
                                     (204, b'')])
        assert system_mod.restart_traefik_container() is True
        assert api.requests[-1] == ('POST', '/containers/cid-traefik/restart?t=5')

    def test_custom_stop_timeout(self, docker_api):
        api = docker_api['install']([(200, json.dumps(DOCKER_CONTAINERS).encode()),
                                     (204, b'')])
        assert system_mod.restart_traefik_container(stop_timeout=15) is True
        assert api.requests[-1] == ('POST', '/containers/cid-traefik/restart?t=15')

    def test_no_container_found(self, docker_api, caplog):
        docker_api['install']([(200, json.dumps(
            [{'Names': ['/web'], 'Image': 'nginx', 'Id': 'x',
              'State': 'running'}]).encode())])
        assert system_mod.restart_traefik_container() is False

    def test_docker_rejects_restart(self, docker_api):
        docker_api['install']([(200, json.dumps(DOCKER_CONTAINERS).encode()),
                               (409, b'conflict')])
        assert system_mod.restart_traefik_container() is False

    def test_connection_dies_mid_restart(self, docker_api):
        docker_api['install']([(200, json.dumps(DOCKER_CONTAINERS).encode()),
                               ConnectionResetError('socket gone')])
        assert system_mod.restart_traefik_container() is False


class TestExtractDaysLeftFast:
    def test_future_cert_positive_days(self):
        # notAfter in 2034 → well over 1000 days left, parsed from DER bytes
        # without any subprocess.
        days = system_mod.extract_days_left_fast(make_cert_b64())
        assert days is not None and days > 1000

    def test_expired_cert_negative_days(self):
        days = system_mod.extract_days_left_fast(
            make_cert_b64(not_after='200101000000Z'))
        assert days is not None and days < 0

    def test_empty_and_garbage_return_none(self):
        assert system_mod.extract_days_left_fast('') is None
        assert system_mod.extract_days_left_fast(None) is None
        assert system_mod.extract_days_left_fast('bm90LWEtY2VydA==') is None


@pytest.fixture
def ssl_map_env(monkeypatch, tmp_path):
    """Production-mode env with a fresh acme.json per test."""
    monkeypatch.setattr(system_mod, 'TRAEFIK_ACME_ENV_TYPE', 'production')
    monkeypatch.setattr(system_mod, '_SSL_MAP_CACHE', None)
    monkeypatch.setattr(system_mod, '_SSL_MAP_LAST_FETCH', 0)
    monkeypatch.setattr(system_mod, '_SSL_MAP_ACME_MTIME', 0)
    acme = tmp_path / 'acme.json'
    monkeypatch.setattr(system_mod, 'ACME_FILE', str(acme))
    return acme


class TestGetSslStatusMap:
    def _write_acme(self, path, certificates):
        path.write_text(json.dumps(
            {'le': {'Certificates': [
                {'domain': {'main': m, 'sans': list(s)}, 'certificate': c}
                for m, s, c in certificates
            ]}}))

    def test_parses_store_and_maps_domains(self, ssl_map_env, monkeypatch):
        self._write_acme(ssl_map_env, [
            ('app.foo.com', ['app.foo.com', 'www.foo.com'],
             make_cert_b64(not_after='340101000000Z')),
        ])
        monkeypatch.setattr(system_mod.requests, 'get',
                            lambda *a, **kw: (_ for _ in ()).throw(
                                AssertionError('traefik api down')))
        monkeypatch.setattr(system_mod, 'get_traefik_acme_log_errors',
                            lambda: {})
        ssl_map = system_mod.get_ssl_status_map()
        assert ssl_map['app.foo.com']['status'] == 'ok'
        assert ssl_map['app.foo.com']['days_left'] > 1000
        assert ssl_map['www.foo.com']['status'] == 'ok'

    def test_cache_hit_within_window(self, ssl_map_env, monkeypatch):
        self._write_acme(ssl_map_env, [
            ('app.foo.com', ['app.foo.com'], make_cert_b64())])
        monkeypatch.setattr(system_mod, 'get_traefik_acme_log_errors', lambda: {})
        first = system_mod.get_ssl_status_map()
        # Same file (same mtime) within the 60s window: the cached map is
        # returned without re-reading anything.
        second = system_mod.get_ssl_status_map()
        assert second is first

    def test_force_refresh_bypasses_cache(self, ssl_map_env, monkeypatch):
        self._write_acme(ssl_map_env, [])
        monkeypatch.setattr(system_mod, 'get_traefik_acme_log_errors', lambda: {})
        first = system_mod.get_ssl_status_map()
        self._write_acme(ssl_map_env, [
            ('new.foo.com', ['new.foo.com'],
             make_cert_b64(not_after='340101000000Z'))])
        refreshed = system_mod.get_ssl_status_map(force_refresh=True)
        assert first != refreshed
        assert refreshed['new.foo.com']['status'] == 'ok'

    def test_local_env_short_circuits(self, monkeypatch):
        monkeypatch.setattr(system_mod, 'TRAEFIK_ACME_ENV_TYPE', 'local')
        assert system_mod.get_ssl_status_map() == {'_is_local': True}

    def test_traefik_rawdata_errors_classified(self, ssl_map_env, monkeypatch):
        # Empty store, but Traefik reports a router that failed issuance with
        # a CAA error: the domain must be surfaced with the CAA remediation.
        ssl_map_env.write_text('{}')
        rawdata = {'routers': {'foo-router': {
            'error': 'CAA access denied', 'rule': 'Host(`foo.com`)'}}}

        class FakeRes:
            status_code = 200

            def json(self):
                return rawdata
        monkeypatch.setattr(system_mod.requests, 'get',
                            lambda *a, **kw: FakeRes())
        monkeypatch.setattr(system_mod, 'get_traefik_acme_log_errors', lambda: {})
        ssl_map = system_mod.get_ssl_status_map()
        assert ssl_map['foo.com']['status'] == 'error'
        assert 'CAA' in ssl_map['foo.com']['message']


class TestGetDomainSslInfo:
    def test_exact_then_wildcard_then_pending(self):
        wildcard_map = {'*.foo.com': {'status': 'ok', 'days_left': 30}}
        assert system_mod.get_domain_ssl_info(
            'app.foo.com', wildcard_map) == {'status': 'ok', 'days_left': 30}
        assert system_mod.get_domain_ssl_info(
            'nothing.com', {})['status'] == 'pending'
