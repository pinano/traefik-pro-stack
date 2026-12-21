import os
import subprocess
import socket
import http.client
import logging
import json
import base64
import datetime
import requests
import ssl
import time
from urllib.parse import urlparse, quote
from config import BASE_DIR, ENV, TRAEFIK_ACME_ENV_TYPE, ACME_FILE, read_dotenv

log = logging.getLogger(__name__)

_SSL_MAP_CACHE = None
_SSL_MAP_LAST_FETCH = 0
_SSL_MAP_ACME_MTIME = 0

def get_domain_ssl_info(domain, ssl_map):
    """
    Returns the SSL info for a given domain, resolving exact matches and wildcard certificates (*.domain.com).
    """
    if not domain:
        return {'status': 'pending', 'message': 'No domain specified'}

    if ssl_map.get('_is_local'):
        return {'status': 'local', 'message': 'Local Certificate (mkcert)'}

    d = domain.strip().lower()
    if d in ssl_map:
        return ssl_map[d]

    # Wildcard lookup (*.domain.com)
    parts = d.split('.')
    for i in range(1, len(parts) - 1):
        wildcard = '*.' + '.'.join(parts[i:])
        if wildcard in ssl_map:
            return ssl_map[wildcard]

    return {'status': 'pending', 'message': 'No SSL Certificate in acme.json'}

def extract_days_left_fast(cert_b64):
    """
    Days left until the certificate's OWN (leaf) expiration, in pure Python
    (0.002ms, zero subprocesses). Delegates to the shared chain-aware DER
    parser: scanning the raw acme.json payload directly would either find no
    dates at all (it is base64 of PEM, not DER) or, worse, the issuer's
    expiration once the full chain is decoded.
    """
    if not cert_b64:
        return None
    try:
        from utils.certs_manager import extract_der_bytes, parse_expiration_date
        dt = parse_expiration_date(extract_der_bytes(cert_b64))
        if dt:
            now = datetime.datetime.now(datetime.timezone.utc)
            return (dt - now).days
    except Exception:
        pass
    return None

def get_ssl_status_map(force_refresh=False):
    """
    Parses acme.json and returns SSL certificate status per domain in < 1ms.
    Uses in-memory caching with mtime checking to ensure sub-millisecond page loads.
    """
    global _SSL_MAP_CACHE, _SSL_MAP_LAST_FETCH, _SSL_MAP_ACME_MTIME

    if TRAEFIK_ACME_ENV_TYPE == 'local':
        return {"_is_local": True}

    now = time.time()
    current_mtime = 0
    if os.path.exists(ACME_FILE):
        try:
            current_mtime = os.path.getmtime(ACME_FILE)
        except Exception:
            pass

    # Return cached map if less than 60 seconds old AND acme.json hasn't been modified
    if not force_refresh and _SSL_MAP_CACHE is not None:
        if (now - _SSL_MAP_LAST_FETCH < 60) and (current_mtime == _SSL_MAP_ACME_MTIME):
            return _SSL_MAP_CACHE

    ssl_map = {}
    if os.path.exists(ACME_FILE):
        try:
            with open(ACME_FILE, 'r') as f:
                data = json.load(f)

            for resolver_name, resolver_data in data.items():
                if isinstance(resolver_data, dict) and 'Certificates' in resolver_data:
                    certs = resolver_data.get('Certificates') or []
                    for cert in certs:
                        main = cert.get('domain', {}).get('main', '').lower()
                        sans = [s.lower() for s in cert.get('domain', {}).get('sans', [])]
                        all_doms = ([main] if main else []) + sans

                        cert_b64 = cert.get('certificate', '')
                        days_left = extract_days_left_fast(cert_b64)

                        for d in all_doms:
                            if d:
                                ssl_map[d] = {
                                    'status': 'ok',
                                    'days_left': days_left
                                }
        except Exception as e:
            log.error(f"Error parsing acme.json: {e}")

    try:
        res = requests.get("http://traefik:8080/api/rawdata", timeout=1)
        if res.status_code == 200:
            rawdata = res.json()
            routers = rawdata.get('routers', {})
            for r_name, r_val in routers.items():
                err = r_val.get('error', '')
                rule = r_val.get('rule', '')
                if err and 'Host(' in rule:
                    import re
                    hosts = re.findall(r'`([^`]+)`', rule)
                    for h in hosts:
                        h_lower = h.lower()
                        if h_lower not in ssl_map or ssl_map[h_lower].get('status') != 'ok':
                            err_msg = "SSL Certificate Issuance Failed"
                            remediation = "Check domain DNS resolution and Traefik logs."
                            if 'CAA' in err:
                                err_msg = "Blocked by CAA DNS Record"
                                remediation = "Add 'CAA 0 issue \"letsencrypt.org\"' to your domain DNS records."
                            elif 'rateLimited' in err:
                                err_msg = "ACME Rate Limit Exceeded (429)"
                                remediation = "Let's Encrypt rate limit reached. Wait for the 7-day rate limit window reset."
                            elif 'unauthorized' in err:
                                err_msg = "DNS Validation Failed (403 Unauthorized)"
                                remediation = "Verify DNS A/AAAA record points to this server IP and ports 80/443 are open."
                            elif err:
                                err_msg = err

                            ssl_map[h_lower] = {
                                'status': 'error',
                                'message': err_msg,
                                'remediation': remediation
                            }
    except Exception:
        pass

    try:
        log_errors = get_traefik_acme_log_errors()
        for d, err_info in log_errors.items():
            if d not in ssl_map or ssl_map[d].get('status') != 'ok':
                ssl_map[d] = err_info
    except Exception:
        pass

    _SSL_MAP_CACHE = ssl_map
    _SSL_MAP_LAST_FETCH = now
    _SSL_MAP_ACME_MTIME = current_mtime
    return ssl_map


class UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, path, timeout=None):
        super().__init__('localhost', timeout=timeout)
        self.path = path
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        # HTTPConnection only applies self.timeout during its own connect();
        # a raw-socket subclass must apply it explicitly or a stalled docker
        # socket hangs the worker forever.
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.path)

def get_traefik_acme_log_errors():
    """
    Parses recent Traefik container logs via Docker Unix socket or Docker CLI to extract real-time ACME certificate failure reasons.
    Returns dict: { 'domain.com': {'status': 'error', 'message': '...', 'remediation': '...'} }
    """
    errors = {}
    log_text = ""

    # Attempt 1: Connect via DOCKER_HOST (TCP proxy) or fallback to Unix Socket
    docker_host = os.environ.get('DOCKER_HOST', '')
    try:
        if docker_host.startswith('tcp://'):
            host_port = docker_host[6:]
            host, port_str = host_port.rsplit(':', 1)
            conn = http.client.HTTPConnection(host, int(port_str), timeout=2)
        elif os.path.exists('/var/run/docker.sock'):
            conn = UnixHTTPConnection('/var/run/docker.sock', timeout=2)
        else:
            raise RuntimeError("No Docker host available")

        container_id = None
        try:
            conn.request('GET', '/containers/json')
            res = conn.getresponse()
            if res.status == 200:
                containers = json.loads(res.read().decode('utf-8'))
                for c in containers:
                    names = [n.lstrip('/') for n in c.get('Names', [])]
                    image = c.get('Image', '').lower()
                    if 'traefik' in image or any('traefik' in n for n in names):
                        container_id = c.get('Id') or names[0]
                        break
        except Exception:
            pass

        target = container_id or 'traefik'
        conn.request('GET', f'/containers/{target}/logs?stdout=1&stderr=1&tail=2000')
        res = conn.getresponse()
        if res.status == 200:
            log_text = res.read().decode('utf-8', errors='ignore')
    except Exception:
        pass

    # Attempt 2: Fallback to docker CLI (tries traefik, traefik-1)
    if not log_text:
        for cname in ['traefik', 'traefik-1', 'root-traefik-1']:
            try:
                proc = subprocess.run(['docker', 'logs', '--tail', '2000', cname], capture_output=True, text=True, timeout=2)
                if proc.returncode == 0 and proc.stdout:
                    log_text = proc.stdout + '\n' + proc.stderr
                    break
            except Exception:
                pass

    if not log_text:
        return errors

    import re
    lines = log_text.splitlines()
    for line in lines:
        if 'acme' in line.lower() or 'certificate' in line.lower():
            found_domains = re.findall(r'([a-zA-Z0-9][a-zA-Z0-9\.\-]+\.[a-zA-Z]{2,})', line)
            for d in found_domains:
                d_clean = d.strip('"`\'[]() ').lower()
                if not d_clean or '.' not in d_clean or 'letsencrypt' in d_clean or 'traefik' in d_clean or 'github' in d_clean or d_clean.startswith('acme') or d_clean.endswith('.acme') or d_clean.endswith('.json'):
                    continue

                remediation = "Verify domain DNS A/AAAA record points to this server IP and ports 80/443 are open."
                msg = "DNS Validation / Auth Failed (403)"

                line_lower = line.lower()
                if 'caa' in line_lower:
                    msg = "Blocked by CAA DNS Record"
                    remediation = "Add 'CAA 0 issue \"letsencrypt.org\"' to your domain DNS records."
                elif 'ratelimit' in line_lower or '429' in line_lower or 'failed authorizations' in line_lower:
                    msg = "ACME Rate Limit Exceeded (429)"
                    remediation = "Too many failed ACME authorizations (5/hr limit reached). Wait 1 hour for Let's Encrypt rate limit window to reset."
                elif 'unauthorized' in line_lower or '403' in line_lower:
                    msg = "DNS Validation / Auth Failed (403)"
                    remediation = "Verify domain DNS A/AAAA record points to this server IP and ports 80/443 are open."
                elif 'connection refused' in line_lower or 'timeout' in line_lower:
                    msg = "Network Timeout / Port 80 Blocked"
                    remediation = "Ensure server port 80/443 is accessible publicly."

                errors[d_clean] = {
                    'status': 'error',
                    'message': msg,
                    'remediation': remediation
                }
    return errors

def redact_secrets(text: str, env: dict = None):
    """
    Replace secret values (passwords, keys, tokens) found in `text` with a
    redaction marker (audit M9). Used to sanitize subprocess output before it
    is streamed to the browser: a crash traceback or `docker compose` warning
    must never leak credentials into the SSE log viewer.
    """
    source = env if env is not None else os.environ
    markers = ('PASSWORD', 'SECRET', 'TOKEN', 'API_KEY', 'LAPI_KEY', 'PRIVATE_KEY')
    values = {
        v for k, v in source.items()
        if any(m in k.upper() for m in markers) and v and len(v) >= 8
    }
    for value in sorted(values, key=len, reverse=True):
        text = text.replace(value, '▪▪▪REDACTED▪▪▪')
    return text


def get_subprocess_env():
    """
    Constructs a complete environment mapping by combining current process env
    with variables parsed from the .env file.
    """
    local_env = ENV.copy()
    local_env.update(read_dotenv())
    
    acme_type = local_env.get('TRAEFIK_ACME_ENV_TYPE', 'staging').lower()
    if acme_type == 'local':
        local_env['TRAEFIK_CERT_RESOLVER'] = ''
    elif not local_env.get('TRAEFIK_CERT_RESOLVER'):
        local_env['TRAEFIK_CERT_RESOLVER'] = 'le'
            
    if 'PROJECT_NAME' not in local_env:
        local_env['PROJECT_NAME'] = 'stack'
        
    if 'DASHBOARD_APP_PATH_HOST' in local_env:
        local_env['DASHBOARD_APP_PATH_HOST'] = local_env['DASHBOARD_APP_PATH_HOST'].rstrip('/')
            
    local_env['TERM'] = 'xterm-256color'
    local_env['PYTHONUNBUFFERED'] = '1'
    
    log.info(f"Subprocess env prepared. Critical keys: {[k for k in local_env.keys() if 'TRAEFIK' in k or 'DOMAIN' in k]}")
    return local_env

def build_compose_env():
    """Build a CLEAN environment for `docker compose` that matches host execution."""
    env = {}

    for key in ('PATH', 'HOME', 'USER', 'DOCKER_HOST', 'DOCKER_CONFIG',
                'DOCKER_CERT_PATH', 'DOCKER_TLS_VERIFY', 'TMPDIR',
                'XDG_RUNTIME_DIR', 'DOCKER_BUILDKIT', 'DASHBOARD_APP_PATH_HOST'):
        if key in os.environ:
            env[key] = os.environ[key]

    env.update(read_dotenv())

    # Force Docker to use the dedicated dashboard socket proxy instead of the host socket
    env['DOCKER_HOST'] = 'tcp://docker-socket-proxy-dashboard:2375'

    acme_type = env.get('TRAEFIK_ACME_ENV_TYPE', 'staging').lower()
    if acme_type == 'local':
        env['TRAEFIK_CERT_RESOLVER'] = ''
    elif not env.get('TRAEFIK_CERT_RESOLVER'):
        env['TRAEFIK_CERT_RESOLVER'] = 'le'

    if 'PROJECT_NAME' not in env:
        env['PROJECT_NAME'] = 'stack'

    if 'DASHBOARD_APP_PATH_HOST' in env:
        env['DASHBOARD_APP_PATH_HOST'] = env['DASHBOARD_APP_PATH_HOST'].rstrip('/')

    env['TERM'] = 'xterm-256color'
    env['PYTHONUNBUFFERED'] = '1'

    log.info(f"Clean compose env: {len(env)} vars. "
             f"TRAEFIK_CERT_RESOLVER={env.get('TRAEFIK_CERT_RESOLVER', '?')}, "
             f"PROJECT_NAME={env.get('PROJECT_NAME', '?')}")
    return env

def _extract_hostname(val):
    if not val:
        return ""
    val = val.strip()
    if '://' in val:
        return urlparse(val).hostname or val
    if '/' in val:
        to_parse = val if val.startswith('//') else f'//{val}'
        return urlparse(to_parse).hostname or val
    return val

def is_localhost_domain(domain):
    """Returns True for 'localhost' or any '*.localhost' subdomain (RFC 6761)."""
    hostname = _extract_hostname(domain).rstrip('.').lower()
    return hostname == 'localhost' or hostname.endswith('.localhost')

def resolve_domain(domain):
    domain = _extract_hostname(domain)
    if not domain:
        return None
    try:
        return socket.gethostbyname(domain)
    except (socket.gaierror, ValueError):
        return None

def check_host_file(domain):
    domain = _extract_hostname(domain)
    if not domain:
        return False
    hosts_paths = ['/etc/hosts-host', '/etc/hosts']
    for path in hosts_paths:
        if not os.path.exists(path):
            continue
        try:
            with open(path, 'r') as f:
                for line in f:
                    if not line.strip().startswith('#'):
                        parts = line.split()
                        if len(parts) >= 2 and domain in parts[1:]:
                            return True
        except Exception:
            pass
    return False

def is_apache_on_host() -> bool:
    host_ip = os.environ.get('APACHE_HOST_IP', '172.17.0.1')
    port    = int(os.environ.get('APACHE_HOST_PORT', '8080'))
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(1)
        result = s.connect_ex((host_ip, port))
        s.close()
        return result == 0
    except Exception:
        return False

def get_external_services():
    project_name = os.environ.get('PROJECT_NAME', 'stack').lower()
    services = []

    if is_apache_on_host():
        services.append('apache-host')

    services.append('dashboard')

    # Canonical pseudo-service for redirect-only domains (no backend
    # container). It must be offered here: the Domain Manager's
    # validateServiceInput() clears any value not present in this list.
    services.append('redirect')
    
    try:
        cmd = [
            "docker", "ps", "--format",
            "{{.Names}}\t{{.Label \"com.docker.compose.project\"}}"
        ]
        result = subprocess.run(cmd, capture_output=True, text=True)
        
        if result.returncode == 0:
            for line in result.stdout.strip().split('\n'):
                if not line.strip():
                    continue
                parts = line.split('\t', 1)
                name = parts[0].strip()
                compose_project = parts[1].strip().lower() if len(parts) > 1 else ''
                
                if compose_project == project_name:
                    continue
                
                if name:
                    services.append(name)
        else:
            log.debug(f"Error running docker ps: {result.stderr}")
    except Exception as e:
        log.error(f"Error getting services: {e}")
    
    return sorted(set(services))

def _docker_api_connection(timeout=None):
    """Returns an HTTP connection to the Docker API, or None if no Docker
    host is reachable: TCP socket proxy via DOCKER_HOST, unix socket as
    fallback (the same path the ACME log reader uses).
    """
    docker_host = os.environ.get('DOCKER_HOST', '')
    if docker_host.startswith('tcp://'):
        host_port = docker_host[6:]
        host, port_str = host_port.rsplit(':', 1)
        if timeout is not None:
            return http.client.HTTPConnection(host, int(port_str), timeout=timeout)
        return http.client.HTTPConnection(host, int(port_str))
    if os.path.exists('/var/run/docker.sock'):
        return UnixHTTPConnection('/var/run/docker.sock', timeout=timeout)
    return None


def _traefik_container_info():
    """Returns (container_id, is_running) for the production Traefik edge,
    or (None, False) when Docker is unreachable or Traefik is not found.

    Prefers the compose-labeled container (exact project + service). A bare
    substring match on image/name also hits the canary edge (canary-traefik)
    and stray compose-default recreations (traefik-traefik-N) — and the API
    lists newest-first, so the wrong pick would silently receive the
    app-network connects and cert-prune restarts.
    """
    conn = _docker_api_connection(timeout=3)
    if conn is None:
        return None, False
    try:
        project = os.environ.get('PROJECT_NAME', '')
        if project:
            filters = json.dumps({"label": [
                f"com.docker.compose.project={project}",
                "com.docker.compose.service=traefik",
            ]})
            conn.request('GET', f'/containers/json?filters={quote(filters, safe="")}')
            res = conn.getresponse()
            body = res.read()
            if res.status == 200:
                containers = json.loads(body.decode('utf-8'))
                if containers:
                    c = containers[0]
                    return (c.get('Id') or ''), c.get('State', '') == 'running'
            res = None  # fall through to the name-based fallback

        conn.request('GET', '/containers/json')
        res = conn.getresponse()
        if res.status != 200:
            return None, False
        containers = json.loads(res.read().decode('utf-8'))
        for c in containers:
            names = [n.lstrip('/') for n in c.get('Names', [])]
            if any(n.startswith('canary-') or n.startswith('traefik-traefik-') for n in names):
                continue
            image = c.get('Image', '').lower()
            if 'traefik' in image or any('traefik' in n for n in names):
                return (c.get('Id') or names[0]), c.get('State', '') == 'running'
    except Exception:
        pass
    return None, False


def is_traefik_running():
    """Best-effort check for a running Traefik container.

    Used by the certificate prune feature to warn about Traefik possibly
    re-persisting its in-memory store over the pruned acme.json.
    """
    return _traefik_container_info()[1]


def restart_traefik_container(stop_timeout=5):
    """Restart the Traefik container so it reloads acme.json from disk.

    Called by the safe prune right after the pruned store is written: the
    Docker daemon owns the stop+start cycle, so even if the caller dies
    mid-request Traefik comes back up. Returns True on success.
    """
    container_id, _running = _traefik_container_info()
    if not container_id:
        log.warning("restart_traefik_container: no running Traefik container found")
        return False
    conn = _docker_api_connection(timeout=60)
    if conn is None:
        return False
    try:
        conn.request('POST', f'/containers/{container_id}/restart?t={stop_timeout}')
        res = conn.getresponse()
        res.read()
        if res.status != 204:
            log.error(f"restart_traefik_container: Docker API returned {res.status}")
            return False
        return True
    except Exception as e:
        log.error(f"restart_traefik_container failed: {e}")
        return False


def sync_app_networks():
    """Attach the Traefik container to every *_app network on this host.

    Each project compose declares its own private `app` network
    (<project>_app). Traefik must join it to route to that app. Called by the
    domain-manager apply flow, so registering a domain wires the network
    automatically. Fully idempotent: already-attached networks are skipped.

    Returns (connected, skipped): lists of network names, or (None, None) if
    Docker is unreachable or Traefik is not found.
    """
    conn = _docker_api_connection(timeout=10)
    if conn is None:
        log.warning("sync_app_networks: Docker API unreachable")
        return None, None
    try:
        traefik_id = _traefik_container_info()[0]
        if not traefik_id:
            log.warning("sync_app_networks: no Traefik container found")
            return None, None

        conn.request('GET', f'/containers/{traefik_id}/json')
        res = conn.getresponse()
        info = json.loads(res.read().decode('utf-8'))
        current = set(info.get('NetworkSettings', {}).get('Networks', {}).keys())

        conn.request('GET', '/networks')
        networks = json.loads(conn.getresponse().read().decode('utf-8'))
        app_nets = sorted(n['Name'] for n in networks
                          if n.get('Name', '').endswith('_app'))

        connected, skipped = [], []
        for net in app_nets:
            if net in current:
                skipped.append(net)
                continue
            conn.request('POST', f'/networks/{net}/connect?container={traefik_id}')
            res = conn.getresponse()
            res.read()
            if res.status in (200, 204):
                connected.append(net)
                log.info(f"sync_app_networks: Traefik connected to {net}")
            else:
                log.error(f"sync_app_networks: connect {net} -> HTTP {res.status}")
        return connected, skipped
    except Exception as e:
        log.error(f"sync_app_networks failed: {e}")
        return None, None
