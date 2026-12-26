import sys
import os
import copy
import subprocess
import time
import urllib.parse

# Set when a write or generation step fails. The script keeps going so it can
# report every problem at once, but __main__ exits 1 so start.sh aborts
# instead of booting the stack on a stale or partial config.
had_errors = False

# Check for virtual environment redirection if dependencies are missing
try:
    import tldextract
    import yaml
except ImportError:
    script_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    for venv in ['.venv', 'venv']:
        venv_python = os.path.join(script_dir, venv, 'bin', 'python3')
        if os.path.exists(venv_python):
            if venv_python != sys.executable:
                os.execv(venv_python, [venv_python] + sys.argv)
    print("❌ Error: Missing required dependencies 'tldextract' and/or 'pyyaml'.", file=sys.stderr)
    print("👉 Please run 'make init' to set up the virtual environment.", file=sys.stderr)
    sys.exit(1)

def load_dotenv():
    # Look for .env in current directory or parent directory
    for path in ['.env', '../.env']:
        if os.path.exists(path):
            try:
                with open(path, 'r', encoding='utf-8') as f:
                    for line in f:
                        line = line.strip()
                        if not line or line.startswith('#'):
                            continue
                        if line.startswith('export '):
                            line = line[7:]
                        if '=' in line:
                            key, val = line.split('=', 1)
                            key = key.strip()
                            val = val.strip()
                            # Strip inline comments (`KEY=value # note`), but only
                            # for unquoted values: a quoted value may contain ' #'.
                            if val and val[0] not in ('"', "'") and ' #' in val:
                                val = val.split(' #', 1)[0].strip()
                            # Strip quotes if present
                            if (val.startswith('"') and val.endswith('"')) or (val.startswith("'") and val.endswith("'")):
                                val = val[1:-1]
                            if key not in os.environ:
                                os.environ[key] = val
            except Exception:
                pass
            break

load_dotenv()

import csv
import ipaddress
import re
from collections import defaultdict


# =============================================================================
# CONSTANTS & FILE PATHS
# =============================================================================

INPUT_FILE = 'config/domains.csv'
BASE_FILENAME = 'docker-compose-anubis-base.yaml'
OUTPUT_COMPOSE = 'docker-compose-anubis-generated.yaml'
OUTPUT_TRAEFIK = 'config/traefik/dynamic-config/routers-generated.yaml'
CAPTCHA_KEYS_FILE = 'config/crowdsec/captcha_keys.csv'
WHITELIST_CSV_FILE = 'config/crowdsec/whitelist.csv'
MEDIA_EXTENSIONS = "mp3|m4a|mp4|m4v|mov|mkv|webm|ogg|opus|aac|flac|wav|m3u8|ts"

# =============================================================================
# =============================================================================
# ENVIRONMENT VARIABLES
# =============================================================================

def get_env_safe(key, default=None):
    val = os.getenv(key)
    if val is None:
        return default
    val = val.strip().strip('\'"')
    # A set-but-empty variable must not silently override the default
    # (`CROWDSEC_ENABLE=` would otherwise disable the whole firewall).
    if not val:
        return default
    return val

CROWDSEC_LAPI_KEY = get_env_safe('CROWDSEC_LAPI_KEY')
REDIS_PASSWORD = get_env_safe('REDIS_PASSWORD')
CROWDSEC_ENABLE = get_env_safe('CROWDSEC_ENABLE', 'true').lower() == 'true'
# Traefik bouncer plugin (in-process middleware). Kept separate from
# CROWDSEC_ENABLE: instantiating the plugin inside traefik can deadlock the
# runtime-config switch (edge ends up serving an empty config, all domains
# 404) depending on LAPI/redis timing. Opt-in only.
CROWDSEC_BOUNCER_ENABLE = get_env_safe('CROWDSEC_BOUNCER_ENABLE', 'true').lower() == 'true'
CROWDSEC_APPSEC_ENABLE = get_env_safe('CROWDSEC_APPSEC_ENABLE', 'true').lower() == 'true'
try:
    CROWDSEC_CAPTCHA_GRACE_PERIOD = int(get_env_safe('CROWDSEC_CAPTCHA_GRACE_PERIOD', 3600))
except (TypeError, ValueError):
    print("    ⚠️ Warning: CROWDSEC_CAPTCHA_GRACE_PERIOD is not a number — using 3600s")
    CROWDSEC_CAPTCHA_GRACE_PERIOD = 3600
GRAFANA_ENABLED = get_env_safe('GRAFANA_ENABLED', get_env_safe('GRAFANA_ENABLE', 'true')).lower() == 'true'
BACKREST_ENABLE = get_env_safe('BACKREST_ENABLE', 'true').lower() == 'true'
PHPMYADMIN_ENABLE = get_env_safe('PHPMYADMIN_ENABLE', 'true').lower() == 'true'
FILEBROWSER_ENABLE = get_env_safe('FILEBROWSER_ENABLE', 'true').lower() == 'true'
TRAEFIK_ENV_TYPE = get_env_safe('TRAEFIK_ACME_ENV_TYPE', 'staging')
IS_LOCAL_DEV = (TRAEFIK_ENV_TYPE == 'local')
TRAEFIK_CERT_RESOLVER = '' if IS_LOCAL_DEV else (get_env_safe('TRAEFIK_CERT_RESOLVER') or 'le')

# =============================================================================
# CAPTCHA REGISTRY LOAD
# =============================================================================
def resolve_docker_ip(container: str, network: str, attempts: int = 5, delay: float = 2.0):
    """Resolve a container's IP address on a docker network via the docker CLI.

    The bouncer plugin runs interpreted by yaegi, and DNS resolution from the
    interpreted redis client deadlocks at startup (blocked chan send — incident
    2026-12-20, confirmed with goroutine dumps). Hostnames are therefore pinned
    to the container's current IP at generation time; regenerate the config
    after recreating the redis or crowdsec containers to refresh them.

    Retries `attempts` times (containers may still be starting when the
    generation runs). Returns None if the IP never resolves — callers must
    fail loudly instead of pinning hostnames (see the bouncer block).
    """
    last_error = "no output from docker inspect"
    for attempt in range(1, attempts + 1):
        try:
            result = subprocess.run(
                ['docker', 'inspect', container,
                 '--format',
                 '{{range $k, $v := .NetworkSettings.Networks}}'
                 '{{if eq $k "' + network + '"}}{{$v.IPAddress}}{{end}}{{end}}'],
                capture_output=True, text=True, timeout=10,
            )
            ip = result.stdout.strip()
            # Docker 29.x renders .IPAddress (netip.Addr) as the literal string
            # 'invalid IP' when the container has no IP on that network yet
            # (starting/recreating). It is non-empty but NOT an IP: validate
            # strictly and retry, otherwise a bogus value gets pinned into the
            # bouncer config and every request fails with "'http://invalid
            # IP:8080/' must be a valid URL" until the next regeneration.
            try:
                ipaddress.ip_address(ip)
            except ValueError:
                if ip:
                    last_error = f"docker inspect returned a non-IP value: '{ip}' (Docker 29.x renders a missing IPAddress as 'invalid IP')"
                ip = ""
            if ip:
                return ip
            detail = (result.stderr or '').strip()
            last_error = (f"docker inspect exited {result.returncode}"
                          + (f": {detail}" if detail else " (empty output)"))
        except FileNotFoundError:
            last_error = "the docker CLI is not installed or not on PATH"
        except subprocess.TimeoutExpired:
            last_error = "docker inspect timed out after 10s (daemon unreachable?)"
        except Exception as e:
            last_error = f"docker inspect failed: {e}"
        if attempt < attempts:
            print(f"    ⏳ {container}: IP on network '{network}' not resolvable yet "
                  f"(attempt {attempt}/{attempts}) — retrying in {delay:.0f}s")
            time.sleep(delay)
    print(f"       ↳ Cause: {last_error}")
    return None


captcha_registry = {}
if os.path.exists(CAPTCHA_KEYS_FILE):
    try:
        with open(CAPTCHA_KEYS_FILE, 'r', encoding='utf-8-sig') as f:
            reader = csv.reader(f)
            for row in reader:
                if not row: continue
                row = [col.strip() for col in row]
                if not row[0] or row[0].startswith('#'): continue
                if len(row) >= 4:
                    root_dom = row[0].lower()
                    provider = row[1].lower()
                    site_key = row[2]
                    secret_key = row[3]
                    if provider in ['turnstile', 'recaptcha', 'hcaptcha'] and site_key and secret_key:
                        if root_dom in captcha_registry:
                            print(f"    ⚠️ Warning: {CAPTCHA_KEYS_FILE}: duplicate root domain '{root_dom}' — the last row wins.")
                        captcha_registry[root_dom] = {
                            'provider': provider,
                            'site_key': site_key,
                            'secret_key': secret_key
                        }
                    else:
                        print(f"    ⚠️ Warning: {CAPTCHA_KEYS_FILE}: row for '{row[0]}' skipped "
                              f"(provider must be turnstile/recaptcha/hcaptcha and both keys non-empty).")
                else:
                    print(f"    ⚠️ Warning: {CAPTCHA_KEYS_FILE}: row '{row[0]}' skipped "
                          f"(needs 4 columns: root_domain, provider, site_key, secret_key).")
    except Exception as e:
        print(f"    ⚠️ Warning: Error loading {CAPTCHA_KEYS_FILE}: {e}")

# Group captcha domains by key set: (provider, site_key, secret_key). The
# bouncer runs interpreted by yaegi, and concurrent instantiation of many
# middlewares can deadlock it (see the middleware generation block), so the
# generator emits ONE middleware instance per distinct key set — not per
# domain. Single key set → unsuffixed names ('crowdsec-check' /
# 'crowdsec-check-assets'). Multiple sets → 'crowdsec-check-set<N>' /
# 'crowdsec-check-assets-set<N>', and the plain 'crowdsec-check' becomes a
# ban-only middleware for domains without captcha.
_captcha_sets = {}          # (provider, site, secret) -> suffix ('setN')
captcha_set_suffix = {}     # domain -> suffix ('' when a single set exists)
for _dom, _info in captcha_registry.items():
    _key = (_info['provider'], _info['site_key'], _info['secret_key'])
    if _key not in _captcha_sets:
        _captcha_sets[_key] = f"set{len(_captcha_sets) + 1}"
    captcha_set_suffix[_dom] = _captcha_sets[_key]
if len(_captcha_sets) <= 1:
    for _k in _captcha_sets:
        _captcha_sets[_k] = ''
    for _dom in captcha_set_suffix:
        captcha_set_suffix[_dom] = ''


def captcha_mw_name(root_dom, assets=False):
    """Bouncer middleware name handling captcha for root_dom."""
    sfx = captcha_set_suffix.get(root_dom, '')
    base = 'crowdsec-check-assets' if assets else 'crowdsec-check'
    return f"{base}-{sfx}" if sfx else base


# Blocked Paths (Comma-separated list of regex patterns)
BLOCKED_PATHS_STR = get_env_safe('TRAEFIK_BLOCKED_PATHS', '')

# Bad User Agents (Comma-separated list of regex patterns)
BAD_USER_AGENTS_STR = get_env_safe('TRAEFIK_BAD_USER_AGENTS', '')

# Frame Ancestors (for iframes)
FRAME_ANCESTORS = get_env_safe('TRAEFIK_FRAME_ANCESTORS', '')

# Constructs that Python's re accepts but Go's RE2 engine (Traefik rule
# parser) rejects: if these reach the generated config, Traefik silently drops
# the router. Fail at generation time instead.
_RE2_UNSUPPORTED_RES = [
    re.compile(r'(?<!\\)\\[1-9]'),   # backreferences \1..\9
    re.compile(r'\(\?<[=!]'),        # lookbehind (?<= / (?<!
    re.compile(r'\(\?='),            # lookahead (?= (RE2 has neither)
    re.compile(r'\(\?>'),            # atomic groups (?>...)
    # Possessive quantifiers (*+ ++ ?+ )+). May false-positive inside char
    # classes ([a*+]), but rejecting a rare valid pattern is safer than
    # shipping a router Traefik would drop.
    re.compile(r'(?<!\\)[*+?}]\+'),
]

def sanitize_regex_pattern(pattern, label="pattern"):
    """
    Sanitizes a user-supplied regex pattern for safe interpolation into Traefik rules.
    - Strips backticks (they break Traefik's rule syntax).
    - Validates the pattern is a compilable regex.
    - Rejects constructs Python accepts but Go's RE2 engine does not
      (lookaround, backreferences, atomic/possessive quantifiers): Traefik
      would silently drop any router whose rule it cannot parse.
    Returns the cleaned pattern or None if invalid.
    """
    if not pattern:
        return None
    cleaned = pattern.replace('`', '')
    try:
        re.compile(cleaned)
    except re.error as e:
        print(f"    ⚠️ Warning: Invalid regex {label} '{pattern}' ignored: {e}")
        return None
    for rex in _RE2_UNSUPPORTED_RES:
        if rex.search(cleaned):
            print(f"    ⚠️ Warning: Regex {label} '{pattern}' ignored: it uses a construct Go's RE2 "
                  f"engine does not support (lookaround/backreference/possessive quantifier)")
            return None
    return cleaned

# Apache Host IP and Port (docker0 bridge on Linux = 172.17.0.1:8080)
APACHE_HOST_IP   = get_env_safe('APACHE_HOST_IP',   '172.17.0.1')
APACHE_HOST_PORT = get_env_safe('APACHE_HOST_PORT',  '8080')
APACHE_SVC_NAME  = f'apache-host-{APACHE_HOST_PORT}'  # Traefik service name, derived from port

# CrowdSec Whitelist & Trusted Proxies (CIDR lists)
def _normalize_trusted_cidr(entry):
    """Normalize an IPv4/IPv6 IP or CIDR to canonical CIDR notation; reject /0 or invalid values."""
    cleaned = (entry or '').strip().strip('"').strip("'")
    if not cleaned:
        return None
    try:
        if '/' in cleaned:
            net = ipaddress.ip_network(cleaned, strict=False)
            if net.prefixlen == 0:
                print(f"    ⚠️ Warning: Ignoring unsafe /0 whitelist entry '{cleaned}'.")
                return None
            return str(net)
        ip = ipaddress.ip_address(cleaned)
        return f"{ip}/128" if ip.version == 6 else f"{ip}/32"
    except ValueError as e:
        print(f"    ⚠️ Warning: Ignoring invalid IP/CIDR '{cleaned}': {e}")
        return None

def _load_whitelist_csv_entries(path):
    """Load enabled IP/CIDR entries from config/crowdsec/whitelist.csv."""
    entries = []
    if not os.path.exists(path) or os.path.isdir(path):
        return entries
    try:
        with open(path, 'r', encoding='utf-8-sig') as f:
            reader = csv.reader(f)
            for row in reader:
                if not row:
                    continue
                first = row[0].strip()
                if not first or first.startswith('#'):
                    continue
                entries.append(first)
    except Exception as e:
        print(f"    ⚠️ Warning: Error loading {path}: {e}")
    return entries

def _append_normalized_entries(target, raw_entries):
    for raw in raw_entries:
        norm = _normalize_trusted_cidr(raw)
        if norm and norm not in target:
            target.append(norm)

DEFAULT_TRUSTED_IPS = ['127.0.0.1/32', '172.16.0.0/12', '10.0.0.0/8', '192.168.0.0/16']
CROWDSEC_WHITELIST_IPS_STR = get_env_safe('CROWDSEC_WHITELIST_IPS', '')
TRAEFIK_TRUSTED_IPS_STR = get_env_safe('TRAEFIK_TRUSTED_IPS', '')

# Forwarded-header trust must ONLY include internal networks + explicit reverse proxies
FORWARDED_TRUSTED_IPS = list(DEFAULT_TRUSTED_IPS)
if TRAEFIK_TRUSTED_IPS_STR:
    _append_normalized_entries(FORWARDED_TRUSTED_IPS, TRAEFIK_TRUSTED_IPS_STR.split(','))

# Client/AppSec whitelist includes proxies plus whitelist.csv and CROWDSEC_WHITELIST_IPS
CLIENT_TRUSTED_IPS = list(FORWARDED_TRUSTED_IPS)
_append_normalized_entries(CLIENT_TRUSTED_IPS, _load_whitelist_csv_entries(WHITELIST_CSV_FILE))
if CROWDSEC_WHITELIST_IPS_STR:
    _append_normalized_entries(CLIENT_TRUSTED_IPS, CROWDSEC_WHITELIST_IPS_STR.split(','))


# Robust stripping of surrounding quotes (kept for extra safety)
if (BLOCKED_PATHS_STR.startswith('"') and BLOCKED_PATHS_STR.endswith('"')) or \
   (BLOCKED_PATHS_STR.startswith("'") and BLOCKED_PATHS_STR.endswith("'")):
    BLOCKED_PATHS_STR = BLOCKED_PATHS_STR[1:-1]

if (BAD_USER_AGENTS_STR.startswith('"') and BAD_USER_AGENTS_STR.endswith('"')) or \
   (BAD_USER_AGENTS_STR.startswith("'") and BAD_USER_AGENTS_STR.endswith("'")):
    BAD_USER_AGENTS_STR = BAD_USER_AGENTS_STR[1:-1]

BLOCKED_PATHS = [p for p in (sanitize_regex_pattern(pt.strip().strip('"').strip("'"), "BLOCKED_PATHS") for pt in BLOCKED_PATHS_STR.split(',') if pt.strip()) if p]

BAD_USER_AGENTS = [p for p in (sanitize_regex_pattern(pt.strip().strip('"').strip("'"), "BAD_USER_AGENTS") for pt in BAD_USER_AGENTS_STR.split(',') if pt.strip()) if p]

# TLS Chunking Limit (Let's Encrypt max is 100)
try:
    TRAEFIK_TLS_BATCH_SIZE = int(get_env_safe('TRAEFIK_TLS_BATCH_SIZE', 30))
except (TypeError, ValueError):
    print("    ⚠️ Warning: TRAEFIK_TLS_BATCH_SIZE is not a number — using 30")
    TRAEFIK_TLS_BATCH_SIZE = 30
if TRAEFIK_TLS_BATCH_SIZE < 1:
    print("    ⚠️ Warning: TRAEFIK_TLS_BATCH_SIZE must be >= 1 — using 30")
    TRAEFIK_TLS_BATCH_SIZE = 30

# CrowdSec & Traefik Settings (with defaults)
try:
    CS_UPDATE_INTERVAL = int(get_env_safe('CROWDSEC_UPDATE_INTERVAL', 60))
    T_ACTIVE = int(get_env_safe('TRAEFIK_TIMEOUT_ACTIVE', 60))
    T_IDLE = int(get_env_safe('TRAEFIK_TIMEOUT_IDLE', 90))
    G_RATE_AVG = int(get_env_safe('TRAEFIK_GLOBAL_RATE_AVG', 60))
    G_RATE_BURST = int(get_env_safe('TRAEFIK_GLOBAL_RATE_BURST', 120))
    G_CONCURRENCY = int(get_env_safe('TRAEFIK_GLOBAL_CONCURRENCY', 25))
    HSTS_SECONDS = int(get_env_safe('TRAEFIK_HSTS_MAX_AGE', 31536000))
    # HSTS preload defaults OFF: adding domains to hstspreload.org is effectively
    # irreversible (months to undo). Enable only after long-term HTTPS stability.
    HSTS_PRELOAD = str(get_env_safe('TRAEFIK_HSTS_PRELOAD', 'false')).strip().lower() in ('1', 'true', 'yes')
    # Request/response body size limits to prevent disk exhaustion from oversized payloads
    MAX_REQ_BODY = int(get_env_safe('TRAEFIK_MAX_REQUEST_BODY_BYTES', 52428800))   # 50 MB
    MAX_RES_BODY = int(get_env_safe('TRAEFIK_MAX_RESPONSE_BODY_BYTES', 52428800))  # 50 MB
except ValueError:
    # Fallback defaults if parsing fails
    CS_UPDATE_INTERVAL = 60
    T_ACTIVE = 60
    T_IDLE = 90
    G_RATE_AVG = 60
    G_RATE_BURST = 120
    G_CONCURRENCY = 25
    HSTS_SECONDS = 31536000
    HSTS_PRELOAD = False
    MAX_REQ_BODY = 52428800
    MAX_RES_BODY = 52428800

# Regex for validating Docker/Traefik service names
VALID_SERVICE_NAME_REGEX = re.compile(r'^[a-z0-9-]+$')


# ------------------------------------------------------------------------------
# Validation
# ------------------------------------------------------------------------------

if CROWDSEC_ENABLE and not CROWDSEC_LAPI_KEY:
    print("    ❌ FATAL ERROR: CROWDSEC_LAPI_KEY environment variable not found.")
    exit(1)

if not REDIS_PASSWORD:
    print("    ❌ FATAL ERROR: REDIS_PASSWORD environment variable not found.")
    exit(1)

# =============================================================================
# HELPER CLASSES & FUNCTIONS
# =============================================================================

# Custom Dumper to avoid excessive indentation
class IndentDumper(yaml.Dumper):
    def increase_indent(self, flow=False, indentless=False):
        return super(IndentDumper, self).increase_indent(flow, False)

# Extract root domains
def get_root_domain(domain):
    extracted = tldextract.extract(domain)
    if extracted.suffix:
        return f"{extracted.domain}.{extracted.suffix}"
    return domain

# RFC-1035-ish FQDN: labels of letters/digits/hyphens/underscores, TLD
# alphabetic >= 2. domains.csv feeds Traefik Host(`...`) rules and
# sanitize_name() output (router/middleware/Anubis instance names), so
# anything else (spaces, backticks, braces, @, colons, unicode...) must be
# rejected at parse time instead of being emitted into the config.
DOMAIN_FORMAT_RE = re.compile(r'^(?:[a-z0-9_](?:[a-z0-9_-]*[a-z0-9_-])?\.)+[a-z]{2,}$')

# Anubis instance label: becomes part of container names, middleware names and
# the forwardAuth URL host, so keep it to the same charset as service names.
ANUBIS_SUB_FORMAT_RE = re.compile(r'^[a-z0-9-]+$')

def sanitize_name(name):
    return name.replace('.', '-').replace('_', '-').lower()

def atomic_write_yaml(data, filepath, header=None):
    global had_errors
    # Prepare new content in memory
    import io
    import tempfile
    
    stream = io.StringIO()
    if header:
        stream.write(f"{header}\n")
    yaml.dump(data, stream, Dumper=IndentDumper, default_flow_style=False, sort_keys=False)
    new_content = stream.getvalue()

    # Check if file already exists and has identical content
    if os.path.exists(filepath):
        # We read the existing file to avoid unnecessary mtime updates
        try:
            with open(filepath, 'r', encoding='utf-8') as f:
                if f.read() == new_content:
                    # No changes, do not touch the file (preserves mtime and doesn't trigger inotify)
                    return
        except Exception:
            pass # If reading fails (e.g. corruption), proceed to overwrite

    # Perform a TRULY atomic write: 
    # 1. Write to a temporary file in the same directory
    # 2. Sync to disk (optional but safer)
    # 3. Use os.replace to swap it instantly (atomic operation on most filesystems)
    
    target_dir = os.path.dirname(filepath)
    if target_dir:
        os.makedirs(target_dir, exist_ok=True)
    
    # Create temp file in the same directory to ensure it's on the same partition
    fd, temp_path = tempfile.mkstemp(dir=target_dir or ".", text=True)
    try:
        # Explicit UTF-8: the locale may not be UTF-8 under cron/systemd, and
        # the content is not ASCII-safe (CSP headers, unicode domains).
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            f.write(new_content)
        
        # Enforce read permissions for all (0o644) so Traefik (non-root) can read it
        os.chmod(temp_path, 0o644)
        
        # Atomic replacement
        try:
            os.replace(temp_path, filepath)
        except OSError as e:
            import errno
            if e.errno == errno.EBUSY:
                # Fallback to non-atomic write if target is a bind mount
                with open(filepath, 'w', encoding='utf-8') as f_out:
                    f_out.write(new_content)
                    f_out.flush()
                    os.fsync(f_out.fileno())
                os.remove(temp_path)
            else:
                raise
    except Exception as e:
        # Cleanup temp file on failure
        if os.path.exists(temp_path):
            try:
                os.remove(temp_path)
            except OSError:
                pass
        print(f"    ❌ Error writing to {filepath}: {e}")
        # Don't raise so the remaining files still get written, but fail the
        # run at the end: a stale/missing generated file must not reach prod.
        had_errors = True

# Unifies SSL/TLS configuration for any router
def apply_tls_config(router_conf, domain, domain_to_cert_def):
    # Only use Let's Encrypt if NOT in local dev mode
    if not IS_LOCAL_DEV:
        router_conf['tls']['certResolver'] = TRAEFIK_CERT_RESOLVER
        
        # Inject TLS domains if specific batch exists
        if domain in domain_to_cert_def:
            router_conf['tls']['domains'] = [domain_to_cert_def[domain]]
    else:
        # Defaults for local dev (self-signed)
        router_conf['tls'] = {}

def process_router(entry, http_section, domain_to_cert_def):
    domain = entry['domain']
    service = entry['service']
    anubis_sub = entry['anubis_sub']
    extra = entry['extra']
    root = entry['root']

    safe_domain = sanitize_name(domain)
    router_name = f"router-{safe_domain}"

    mw_list = []

    # -------------------------------------------------------------------------
    # Redirection Middleware (Evaluated FIRST so 301s return immediately)
    # -------------------------------------------------------------------------
    redirection = entry.get('redirection')
    if redirection:
        redirect_mw_name = f"redirect-{safe_domain}"
        
        # Normalize target to have protocol, and strip any trailing slash:
        # the replacement template appends "/${1}" itself, so a target like
        # "https://example.com/" would turn every "/" request into "//".
        target = redirection
        if not target.startswith("http"):
            target = f"https://{target}"
        target = target.rstrip('/')
            
        escaped_domain = re.escape(domain)
        http_section['middlewares'][redirect_mw_name] = {
            'redirectRegex': {
                'regex': f"^https?://{escaped_domain}/(.*)",
                'replacement': f"{target}/${{1}}",
                'permanent': True
            }
        }
        mw_list.append(redirect_mw_name)

    if CROWDSEC_BOUNCER_ENABLE:
        mw_list.append(captcha_mw_name(root))
    
    # Protecting against Slowloris ASAP
    mw_list.append('global-buffering')
    
    mw_list.append('security-headers')

    # Redirect-only marker: 'redirect' is the canonical pseudo-service.
    # 'noop'/'none'/'ping' are deprecated aliases kept for backward
    # compatibility — they still bind to ping@internal, with a warning.
    _REDIRECT_ONLY = (
        service == 'redirect'
        or (not service and redirection)
        or service in ('noop', 'none', 'ping')
    )
    if service in ('noop', 'none', 'ping'):
        print(f"    ♻️ Domain '{domain}': service '{service}' is deprecated — use 'redirect' instead.")

    is_real_backend = not _REDIRECT_ONLY
    if is_real_backend:
        mw_list.append('error-pages')

    if 'rate' in extra or 'burst' in extra:
        custom_rl_name = f"rl-{safe_domain}"
        avg = extra.get('rate', G_RATE_AVG)
        burst = extra.get('burst', G_RATE_BURST)
        http_section['middlewares'][custom_rl_name] = {
            'rateLimit': {'average': avg, 'burst': burst}
        }
        mw_list.append(custom_rl_name)
    else:
        mw_list.append('global-ratelimit')

    if 'concurrency' in extra:
        custom_conc_name = f"conc-{safe_domain}"
        http_section['middlewares'][custom_conc_name] = {
            'inFlightReq': {'amount': extra['concurrency']}
        }
        mw_list.append(custom_conc_name)
    else:
        mw_list.append('global-concurrency')


    mw_list.append('global-retry')

    if anubis_sub:
        safe_root = sanitize_name(root)
        safe_auth = sanitize_name(anubis_sub)
        mw_auth_name = f"anubis-mw-{safe_root}-{safe_auth}"
        mw_list.append(mw_auth_name)

    # Compression and Protocol headers last
    mw_list.append('global-compress')

    if service == 'apache-host':
        mw_list.append('apache-forward-headers')
        target_service = APACHE_SVC_NAME
    elif service == 'redirect' or (not service and redirection) or service in ('noop', 'none', 'ping'):
        target_service = "ping@internal"
    else:
        target_service = f"{service}@docker"

    # Router config
    router_conf = {
        'rule': f"Host(`{domain}`)",
        'entryPoints': ["websecure"],
        'service': target_service,
        'tls': {}, 
        'middlewares': mw_list
    }
    
    # Apply SSL/TLS settings
    apply_tls_config(router_conf, domain, domain_to_cert_def)

    # -------------------------------------------------------------------------
    # 1. User-Agent Blocking Router (Per-Domain) - Priority 12000
    # -------------------------------------------------------------------------
    if BAD_USER_AGENTS:
        ua_block_router_name = f"bad-user-agents-{safe_domain}"
        # Match any of the regex patterns in the User-Agent header
        ua_rules = " || ".join([f"HeaderRegexp(`User-Agent`, `{p}`)" for p in BAD_USER_AGENTS])
        
        final_ua_rule = f"({ua_rules})"

        http_section['routers'][ua_block_router_name] = {
            'rule': f"Host(`{domain}`) && {final_ua_rule}",
            'entryPoints': ["websecure"],
            'service': "ping@internal",
            'priority': 12000, 
            'tls': router_conf['tls'],
            'middlewares': ["block-unwanted-user-agents"]
        }

    # -------------------------------------------------------------------------
    # 2. Path Blocking Router (Per-Domain) - Priority 11000
    # -------------------------------------------------------------------------
    # Creates a higher priority router to intercept blocked paths
    if BLOCKED_PATHS:
        path_block_router_name = f"path-blocker-{safe_domain}"
        # Patterns are already validated by sanitize_regex_pattern(); escaping
        # them here (re.escape) would neutralize them (`^/admin` would match a
        # literal caret) while .env.dist documents regex support — same
        # contract as BAD_USER_AGENTS above. Interpolate the validated pattern raw.
        paths_rule = " || ".join([f"PathRegexp(`.*{p}.*`)" for p in BLOCKED_PATHS])
        http_section['routers'][path_block_router_name] = {
            'rule': f"Host(`{domain}`) && ({paths_rule})",
            'entryPoints': ["websecure"],
            'service': "ping@internal",
            'priority': 11000,
            'tls': router_conf['tls'],
            'middlewares': ["block-unwanted-paths"]
        }
        
    # -------------------------------------------------------------------------
    # 3. Static Assets Router (Per-Domain) - Priority 500
    # -------------------------------------------------------------------------
    # Assets (CSS, JS, images, fonts) get a higher rate limit bucket
    # so that legitimate page loads with many assets don't exhaust the burst.
    # CrowdSec ban enforcement is still applied (lightweight, no AppSec) so
    # banned IPs cannot bypass the firewall by requesting static-looking URLs.
    assets_mw = []
    if CROWDSEC_BOUNCER_ENABLE:
        assets_mw.append(captcha_mw_name(root, assets=True))
    assets_mw += ["security-headers", "global-ratelimit-assets", "global-compress"]

    assets_router_name = f"static-assets-{safe_domain}"
    http_section['routers'][assets_router_name] = {
        'rule': f"Host(`{domain}`) && PathRegexp(`\\.(css|js|png|jpg|jpeg|webp|gif|ico|woff|woff2|ttf|eot|svg)$`)",
        'entryPoints': ["websecure"],
        'service': target_service,
        'priority': 500,
        'tls': router_conf['tls'],
        'middlewares': assets_mw
    }

    # -------------------------------------------------------------------------
    # 3b. Media Streaming Router (Per-Domain) - Priority 500
    # -------------------------------------------------------------------------
    # Audio/video files bypass global-buffering (avoids 50 MiB limit and disk
    # buffering) and global-compress (already compressed; avoids Range/206 issues),
    # while retaining redirects, CrowdSec, security headers, rate limits,
    # concurrency limits, and Apache forwarding headers.
    media_router_name = f"media-stream-{safe_domain}"
    media_mw_list = [mw for mw in mw_list if mw not in ('global-buffering', 'global-compress', 'error-pages')]
    http_section['routers'][media_router_name] = {
        'rule': f"Host(`{domain}`) && (Method(`GET`) || Method(`HEAD`)) && PathRegexp(`(?i)\\.({MEDIA_EXTENSIONS})$`)",
        'entryPoints': ["websecure"],
        'service': target_service,
        'priority': 500,
        'tls': router_conf['tls'],
        'middlewares': media_mw_list
    }
        
    # -------------------------------------------------------------------------
    # 4. Main Router (Standard Processing) - Default Priority
    # -------------------------------------------------------------------------
    http_section['routers'][router_name] = router_conf

    # -------------------------------------------------------------------------
    # 5. Fallback Maintenance Router (Per-Domain) - Priority 1
    # -------------------------------------------------------------------------
    # Activates automatically when a backend Docker container is stopped/removed
    # (causing Traefik to unload router-{safe_domain}). Serves the maintenance
    # page with HTTP 503 + valid TLS instead of Traefik's bare 404.
    if is_real_backend:
        fallback_mw = []
        if redirection:
            fallback_mw.append(f"redirect-{safe_domain}")
        if CROWDSEC_BOUNCER_ENABLE:
            fallback_mw.append(captcha_mw_name(root))
        fallback_mw.append('security-headers')
        if 'rate' in extra or 'burst' in extra:
            fallback_mw.append(f"rl-{safe_domain}")
        else:
            fallback_mw.append('global-ratelimit')

        fallback_router_name = f"fallback-{safe_domain}"
        http_section['routers'][fallback_router_name] = {
            'rule': f"Host(`{domain}`)",
            'entryPoints': ["websecure"],
            'service': 'error-pages',
            'priority': 1,
            'tls': router_conf['tls'],
            'middlewares': fallback_mw
        }

# =============================================================================
# MAIN LOGIC
# =============================================================================

def generate_configs():
    if not os.path.exists(INPUT_FILE):
        print(f"    ❌ FATAL ERROR: {INPUT_FILE} not found.")
        sys.exit(1)

    raw_entries = []
    error_count = 0
    seen_domains = set()
    seen_safe_names = {}  # sanitize_name(domain) -> domain (collision detection)
    stats = {'standard': 0, 'anubis': 0, 'apache': 0}

    # Robustly process INPUT_FILE using csv.reader directly on the file stream.
    # We do NOT pre-filter lines (which breaks multi-line CSV fields);
    # instead we skip comment/empty rows after parsing.
    try:
        with open(INPUT_FILE, 'r', newline='', encoding='utf-8-sig') as f:
            reader = csv.reader(f, skipinitialspace=True)
            for line_num, row in enumerate(reader, 1):
                if not row:
                    continue
                # Skip rows where the first column is a comment
                if row[0].strip().startswith('#'):
                    continue

                row = [col.strip() for col in row]

                if len(row) < 3:
                    print(f"    ⚠️ Line {line_num}: Ignored (Missing mandatory columns: domain, redirection/blank, service).")
                    error_count += 1
                    continue

                domain = row[0]
                redirection = row[1] if row[1] else ""
                service = row[2].lower() 
                anubis_sub = row[3].lower() if len(row) > 3 else ""

                if not domain:
                    print(f"    ⚠️ Line {line_num}: Ignored (Empty domain field).")
                    error_count += 1
                    continue

                # Skip header row: a first cell of exactly 'domain' is the CSV
                # header whether or not the service column is named 'service'
                # (hand-written headers use 'docker_service' and would
                # otherwise be swallowed as an error row).
                if domain.lower() == 'domain':
                    continue

                # --- Robustness Check: Docker Service Name Format ---
                if service != 'apache-host' and not VALID_SERVICE_NAME_REGEX.match(service):
                    print(f"    ❌ Line {line_num}: Error - Service name '{service}' invalid. Use only a-z, 0-9 and hyphens.")
                    error_count += 1
                    continue

                # --- Robustness Check: Domain Syntax ---
                # A malformed domain would produce a Host(`...`) rule Traefik
                # silently drops (domain down, no fallback, exit 0) and would
                # also leak into generated router/middleware names.
                if not DOMAIN_FORMAT_RE.match(domain.lower()):
                    print(f"    ❌ Line {line_num}: Error - Domain '{domain}' is not a valid FQDN "
                          f"(labels of a-z, 0-9, hyphens or underscores, e.g. app.example.com).")
                    error_count += 1
                    continue

                # --- Robustness Check: Anubis Subdomain Label ---
                # Becomes part of container names, middleware names and the
                # forwardAuth URL: same charset as service names.
                if anubis_sub and not ANUBIS_SUB_FORMAT_RE.match(anubis_sub):
                    print(f"    ❌ Line {line_num}: Error - Anubis subdomain '{anubis_sub}' invalid. Use only a-z, 0-9 and hyphens.")
                    error_count += 1
                    continue

                # --- Collision Check: distinct domains collapsing to the same
                # generated name would silently overwrite each other's
                # routers/middlewares (foo.bar.com vs foo_bar.com).
                _safe_name = sanitize_name(domain.lower())
                _prior = seen_safe_names.get(_safe_name)
                if _prior and _prior != domain.lower():
                    print(f"    ❌ Line {line_num}: Error - Domain '{domain}' collides with '{_prior}' "
                          f"(both sanitize to '{_safe_name}'). Rename one of them.")
                    error_count += 1
                    continue
                seen_safe_names[_safe_name] = domain.lower()

                # Duplicate detection: later rows with the same domain
                # (case-insensitive) silently replace the earlier entry's
                # generated routers — almost always an unintended copy/paste.
                domain_norm = domain.lower()
                if domain_norm in seen_domains:
                    print(f"    ⚠️ Line {line_num}: Duplicate domain '{domain}' — this row OVERWRITES the earlier one (last wins).")
                seen_domains.add(domain_norm)

                extra = {}
                def get_int(idx, label):
                    if len(row) > idx and row[idx]:
                        try:
                            return int(row[idx])
                        except ValueError:
                            print(f"    ⚠️ Line {line_num}: Warning - {label} '{row[idx]}' is not a number; "
                                  f"the global limits apply to this domain.")
                            return None
                    return None

                rate = get_int(4, 'rate')
                if rate: extra['rate'] = rate
                burst = get_int(5, 'burst')
                if burst: extra['burst'] = burst
                concurrency = get_int(6, 'concurrency')
                if concurrency: extra['concurrency'] = concurrency

                raw_entries.append({
                    'domain': domain,
                    'redirection': redirection,
                    'service': service,
                    'anubis_sub': anubis_sub,
                    'extra': extra,
                    'root': get_root_domain(domain)
                })

                # Stats tracking
                if service == 'apache-host': stats['apache'] += 1
                elif anubis_sub: stats['anubis'] += 1
                else: stats['standard'] += 1

    except csv.Error as e:
        print(f"    ❌ CSV parse error in {INPUT_FILE}: {e}")
        print("    👉 Check for malformed quotes or unclosed fields in your CSV.")
        sys.exit(1)
    except Exception as e:
        print(f"    ❌ Error reading CSV: {e}")
        sys.exit(1)

    # -------------------------------------------------------------------------
    # Synthetic Dashboard Entry
    # -------------------------------------------------------------------------
    DASHBOARD_SUBDOMAIN = get_env_safe('DASHBOARD_SUBDOMAIN', 'dashboard')
    DOMAIN = get_env_safe('DOMAIN', 'mydomain.com')
    dashboard_domain = f"{DASHBOARD_SUBDOMAIN}.{DOMAIN}"
    
    dashboard_anubis_sub = get_env_safe('DASHBOARD_ANUBIS_SUBDOMAIN', '').lower()
    
    # Look for any existing entry for the dashboard service to migrate it in-memory if needed
    dashboard_csv_entry = None
    for entry in raw_entries:
        if entry['service'] == 'dashboard':
            dashboard_csv_entry = entry
            break

    if dashboard_csv_entry:
        if dashboard_csv_entry['domain'].lower() != dashboard_domain.lower():
            print(f"   🔄 Auto-migrating dashboard domain in config from '{dashboard_csv_entry['domain']}' to '{dashboard_domain}'")
            dashboard_csv_entry['domain'] = dashboard_domain
            dashboard_csv_entry['root'] = get_root_domain(dashboard_domain)
    else:
        # Fallback synthetic entry if no dashboard service exists in CSV
        dashboard_entry = {
            'domain': dashboard_domain,
            'redirection': '',
            'service': 'dashboard',
            'anubis_sub': dashboard_anubis_sub,
            'extra': {},
            'root': get_root_domain(dashboard_domain)
        }
        raw_entries.append(dashboard_entry)
        
        if dashboard_anubis_sub:
            stats['anubis'] += 1
        else:
            stats['standard'] += 1

        # Automatically append the missing dashboard entry to domains.csv physically so it is persisted
        try:
            with open(INPUT_FILE, 'a', newline='', encoding='utf-8') as f:
                writer = csv.writer(f)
                writer.writerow([
                    dashboard_domain,
                    '',
                    'dashboard',
                    dashboard_anubis_sub,
                    '',
                    '',
                    ''
                ])
            print(f"   📝 Automatically added missing dashboard entry to {INPUT_FILE}: {dashboard_domain} (Anubis: {dashboard_anubis_sub or 'None'})")
        except Exception as e:
            print(f"   ⚠️ Warning: Could not automatically write dashboard entry to {INPUT_FILE}: {e}")



    if raw_entries:
        parts = []
        if stats['standard'] > 0: parts.append(f"{stats['standard']} standard")
        if stats['anubis'] > 0:   parts.append(f"{stats['anubis']} Anubis protected")
        if stats['apache'] > 0:   parts.append(f"{stats['apache']} Apache legacy")
        print(f"   ✔ Dynamic configuration generated for {len(raw_entries)} domains ({', '.join(parts)}).")
    
    if error_count > 0:
        print(f"    ⚠️ Total: {error_count} lines skipped due to errors.")
        # A skipped row means at least one domain would come up with NO routers
        # at all (not even the fallback page): a silent per-domain outage.
        # Fail the run so make start aborts and the operator notices.
        sys.exit(1)

    services = {}

    # -------------------------------------------------------------------------
    # Traefik Dynamic Configuration (HTTP & TLS)
    # -------------------------------------------------------------------------
    traefik_dynamic_conf = {
        'http': {
            # Timeouts for legacy backends
            'serversTransports': {
                'default': {
                    'maxIdleConnsPerHost': 200,
                    'forwardingTimeouts': {
                        'responseHeaderTimeout': f"{T_ACTIVE}s",
                        'idleConnTimeout': f"{T_IDLE}s"
                    }
                },
                'legacy-transport': {
                    'forwardingTimeouts': {
                        'responseHeaderTimeout': f"{T_ACTIVE}s", # Wait T_ACTIVE (default 60s) for the first byte
                        'idleConnTimeout': f"{T_IDLE}s"          # Keep idle connection a bit longer (default 90s)
                    }
                }
            },
            'middlewares': {
                # --- The Golden Chain (Execution Order) ---
                
                # 1. DDoS Protection: Buffering (Protects against Slowloris)
                'global-buffering': {
                    'buffering': {
                        'maxRequestBodyBytes': MAX_REQ_BODY,
                        'memRequestBodyBytes': 2097152, # 2MB in memory
                        'maxResponseBodyBytes': MAX_RES_BODY,
                        'memResponseBodyBytes': 2097152 # 2MB in memory
                    }
                },
                # 2. Browser Security (Headers)
                'security-headers': {
                    'headers': {
                        'frameDeny': not bool(FRAME_ANCESTORS),
                        'browserXssFilter': True,
                        'contentTypeNosniff': True,
                        'stsIncludeSubdomains': True,
                        'stsPreload': HSTS_PRELOAD,
                        'stsSeconds': HSTS_SECONDS,
                        'customFrameOptionsValue': 'SAMEORIGIN' if not FRAME_ANCESTORS else '',
                        **(({'contentSecurityPolicy': f"frame-ancestors 'self' {FRAME_ANCESTORS.replace(',', ' ')}"}) if FRAME_ANCESTORS else {})
                    }
                },
                # 3. Traefik Rate Limit
                'global-ratelimit': {
                    'rateLimit': {
                        'average': G_RATE_AVG,
                        'burst': G_RATE_BURST
                    }
                },
                # 4. Static Assets Rate Limit (halved from 200/400: still
                # comfortable for heavy page loads, but halves the worst-case
                # amplification a non-banned IP can sustain on asset URLs)
                'global-ratelimit-assets': {
                    'rateLimit': {
                        'average': 100,
                        'burst': 200
                    }
                },
                # 5. Traefik Concurrency
                'global-concurrency': {
                    'inFlightReq': {'amount': G_CONCURRENCY}
                },
                # 6. Retry (transparent recovery from transient failures)
                'global-retry': {
                    'retry': {
                        'attempts': 2
                    }
                },
                # 7. Global Compression (Applied late)
                'global-compress': {
                    'compress': {'minResponseBodyBytes': 1024}
                },
                # 8. Protocol Forwarder (For legacy Apache)
                'apache-forward-headers': {
                    'headers': {
                        'customRequestHeaders': {
                            'X-Forwarded-Proto': 'https'
                        }
                    }
                },

                # --- Specialized Helper Middlewares ---

                # 9. Anubis Assets Stripper
                'anubis-assets-stripper': {
                    'stripPrefix': {
                        'prefixes': ['/.within.website/x/cmd/anubis']
                    }
                },
                # 10. Anubis CSS Replacement
                'anubis-css-replace': {
                    'replacePath': {
                        'path': '/custom.min.css'
                    }
                },
                # 11. Anubis Assets Caching Headers
                'anubis-assets-headers': {
                    'headers': {
                        'customResponseHeaders': {
                            'Cache-Control': 'public, max-age=31536000, immutable'
                        }
                    }
                },
                # 12. Anubis Main Page Preload Link Headers
                'anubis-preload-headers': {
                    'headers': {
                        'customResponseHeaders': {
                            'Link': '</.within.website/x/xess/xess.min.css>; rel=preload; as=style, </.within.website/x/cmd/anubis/static/img/pensive.webp>; rel=preload; as=image'
                        }
                    }
                },
                # 13. Custom Error Pages (502-504 backend down / timeout -> maintenance page)
                'error-pages': {
                    'errors': {
                        'status': ['502-504'],
                        'service': 'error-pages',
                        'query': '/'
                    }
                },
            },
            'routers': {},
            'services': {
                # 1. External Backend Service (Host Apache — configurable via APACHE_HOST_IP / APACHE_HOST_PORT)
                APACHE_SVC_NAME: {
                    'loadBalancer': {
                        'serversTransport': 'legacy-transport',
                        'servers': [{'url': f'http://{APACHE_HOST_IP}:{APACHE_HOST_PORT}'}],
                        'passHostHeader': True
                    }
                },
                # 2. Internal Error / Maintenance Pages Service (defined in docker-compose-edge.yaml)
                'error-pages': {
                    'loadBalancer': {
                        'servers': [{'url': 'http://error-pages:80'}]
                    }
                }
            }
        }
    }



    # 1. CrowdSec API Check Plugin (The very first line of defense)
    if CROWDSEC_BOUNCER_ENABLE:
        # Resolve container IPs at generation time (see resolve_docker_ip).
        # Container names derive from PROJECT_NAME (compose project prefix).
        project = get_env_safe('PROJECT_NAME', 'stack')
        # CROWDSEC_PINNED_IP skips docker resolution (tests, exotic deployments):
        # the same container IP serves LAPI (:8080), AppSec (:7422) and Redis (:6379).
        pinned_ip = get_env_safe('CROWDSEC_PINNED_IP', '')
        if pinned_ip:
            try:
                ipaddress.ip_address(pinned_ip)
            except ValueError:
                print(f"    ❌ CROWDSEC_PINNED_IP '{pinned_ip}' is not a valid IP address — a typo here "
                      f"would pin the bouncer to a bogus host and silently fail-open.")
                sys.exit(1)
            redis_ip = lapi_ip = pinned_ip
        else:
            redis_ip = resolve_docker_ip(f'{project}-redis-1', 'anubis')
            lapi_ip = resolve_docker_ip(f'{project}-crowdsec-1', 'crowdsec')
        if not (redis_ip and lapi_ip):
            print("    ❌ Could not resolve live crowdsec/redis container IPs after retries.")
            print("       The bouncer cannot run on hostnames: the interpreted clients can")
            print("       deadlock on DNS, and a hostname-pinned config silently fail-opens")
            print("       (bans and captcha not enforced). Start the containers and re-run:")
            print("         . scripts/compose-files.sh && \\")
            print("         docker compose -p \"${PROJECT_NAME:-stack}\" $COMPOSE_FILES up -d crowdsec redis && make start")
            print("       (make start normally does this automatically via ensure-security-tier.sh;")
            print("       you are seeing this because generate-config.py was run standalone, or the")
            print("       containers could not be created).")
            sys.exit(1)
        redis_host = f"{redis_ip}:6379"
        lapi_host = f"{lapi_ip}:8080"
        appsec_host = f"{lapi_ip}:7422"

        # Base config for any CrowdSec middleware
        base_crowdsec_config = {
            'enabled': True,
            'crowdsecLapiScheme': 'http',
            'crowdsecLapiHost': lapi_host,
            'crowdsecLapiKey': CROWDSEC_LAPI_KEY,
            'crowdsecMode': 'stream',
            # AppSec (WAF) — controlled by CROWDSEC_APPSEC_ENABLE
            'crowdsecAppsecEnabled': CROWDSEC_APPSEC_ENABLE,
            'crowdsecAppsecHost': appsec_host,
            'crowdsecAppsecFailureBlock': False,
            'crowdsecAppsecUnreachableBlock': False,
            'updateIntervalSeconds': CS_UPDATE_INTERVAL,
            # Cap per-request wait on LAPI/AppSec queries. With the default (10s),
            # a CrowdSec outage makes every request stall up to 10s on the AppSec
            # query before fail-open kicks in — under traffic that is an effective
            # full-proxy freeze (incident 2026-12-19). 1s degrades gracefully.
            'httpTimeoutSeconds': 1,
            # Fail-open behavior: never block traffic if LAPI or Redis are unreachable/down
            'updateMaxFailure': -1,
            'redisCacheUnreachableBlock': False,
            # Redis Caching (highly recommended for high traffic)
            # We use the existing Redis service (Valkey) as backend
            'redisCacheEnabled': True,
            'redisCacheHost': redis_host,
            'redisCachePassword': REDIS_PASSWORD,
            'redisCacheDatabase': "0",
            'forwardedHeadersTrustedIPs': FORWARDED_TRUSTED_IPS,
            # Immediate Whitelist (Client IP)
            # These IPs bypass LAPI stream checks entirely (no blocklist lookup).
            'clientTrustedIPs': CLIENT_TRUSTED_IPS,
            # AppSec Whitelist (L7)
            # These IPs bypass AppSec inspection entirely.
            'crowdsecAppsecTrustedIPs': CLIENT_TRUSTED_IPS
        }

        # ONE middleware instance per distinct captcha key set (NOT per
        # domain): traefik instantiates the plugin once per middleware NAME,
        # and concurrent instantiation of many crowdsec middlewares can
        # deadlock inside yaegi (chan send during stream/redis init —
        # incident of 2026-12-19/20, confirmed with goroutine dumps). The
        # other trigger — DNS resolution inside the interpreted redis client
        # — is already removed by pinning IPs above. With IPs pinned, 2
        # concurrent instances are verified working in production.
        #
        # Multiple key sets are BY DESIGN on multi-client hosts: each client
        # supplies its own captcha keys for its own domains. Do not suggest
        # unifying them — the compiled edge (traefik-build/) exists precisely
        # to run many concurrent plugin instances safely.
        if len(_captcha_sets) > 1:
            if "traefik-compiled" in os.getenv("TRAEFIK_IMAGE", ""):
                print(
                    f"    ℹ️ {len(_captcha_sets)} distinct captcha key sets → "
                    f"{len(_captcha_sets) * 2 + 2} bouncer middlewares "
                    f"(per-client keys; fully supported on the compiled edge)."
                )
            else:
                print(
                    f"    ⚠️ {len(_captcha_sets)} distinct captcha key sets → "
                    f"{len(_captcha_sets) * 2 + 2} bouncer middlewares. "
                    f"Concurrent plugin instances risk deadlock under yaegi — "
                    f"the compiled edge (traefik-build/) removes this constraint."
                )

        if not _captcha_sets:
            # No captcha configured anywhere: emit the plain ban-only pair so
            # routers referencing 'crowdsec-check(-assets)' still resolve.
            # Without this, a host without captcha_keys.csv would get routers
            # pointing at a middleware that is never defined.
            traefik_dynamic_conf['http']['middlewares']['crowdsec-check'] = {
                'plugin': {
                    'crowdsec': copy.deepcopy(base_crowdsec_config)
                }
            }
            assets_only_config = copy.deepcopy(base_crowdsec_config)
            assets_only_config['crowdsecAppsecEnabled'] = False
            traefik_dynamic_conf['http']['middlewares']['crowdsec-check-assets'] = {
                'plugin': {
                    'crowdsec': assets_only_config
                }
            }
        else:
            for (_provider, _site, _secret), _sfx in _captcha_sets.items():
                suffix = f"-{_sfx}" if _sfx else ''
                captcha_config = {
                    'captchaProvider': _provider,
                    'captchaSiteKey': _site,
                    'captchaSecretKey': _secret,
                    'captchaGracePeriodSeconds': CROWDSEC_CAPTCHA_GRACE_PERIOD,
                    'captchaHTMLFilePath': '/captcha.html',
                }

                main_crowdsec_config = copy.deepcopy(base_crowdsec_config)
                main_crowdsec_config.update(captcha_config)
                traefik_dynamic_conf['http']['middlewares'][f"crowdsec-check{suffix}"] = {
                    'plugin': {
                        'crowdsec': main_crowdsec_config
                    }
                }

                # Lightweight variant for the static-assets routers: enforces CrowdSec
                # ban decisions (Redis/stream cached) but skips AppSec payload
                # inspection so asset serving stays cheap under high traffic.
                # Prevents banned IPs from bypassing the firewall via *.css/js/png URLs.
                # Keeps CAPTCHA config so static files honor the solved CAPTCHA grace
                # period in Redis instead of falling back to 403 Forbidden.
                assets_crowdsec_config = copy.deepcopy(base_crowdsec_config)
                assets_crowdsec_config.update(captcha_config)
                assets_crowdsec_config['crowdsecAppsecEnabled'] = False
                traefik_dynamic_conf['http']['middlewares'][f"crowdsec-check-assets{suffix}"] = {
                    'plugin': {
                        'crowdsec': assets_crowdsec_config
                    }
                }

            # When captcha sets use suffixed names, the unsuffixed pair is
            # free to serve domains without captcha: 'crowdsec-check' as a
            # plain ban-only middleware and 'crowdsec-check-assets' as its
            # lightweight variant for the static-assets routers (both names
            # are what captcha_mw_name() returns for the empty suffix).
            if len(_captcha_sets) > 1:
                traefik_dynamic_conf['http']['middlewares']['crowdsec-check'] = {
                    'plugin': {
                        'crowdsec': copy.deepcopy(base_crowdsec_config)
                    }
                }
                assets_only_config = copy.deepcopy(base_crowdsec_config)
                assets_only_config['crowdsecAppsecEnabled'] = False
                traefik_dynamic_conf['http']['middlewares']['crowdsec-check-assets'] = {
                    'plugin': {
                        'crowdsec': assets_only_config
                    }
                }

    # Blocked Paths Middleware (Conditional)
    if BLOCKED_PATHS:
        traefik_dynamic_conf['http']['middlewares']['block-unwanted-paths'] = {
            'ipAllowList': {
                'sourceRange': ['127.0.0.1/32']
            }
        }

    # Blocked User Agents Middleware (Conditional)
    if BAD_USER_AGENTS:
        traefik_dynamic_conf['http']['middlewares']['block-unwanted-user-agents'] = {
            'ipAllowList': {
                'sourceRange': ['127.0.0.1/32'] # Reject everyone (except technically localhost if it hit this router)
            }
        }

    # -------------------------------------------------------------------------
    # TLS Grouping Logic (SAN / Chunking) - SKIPPED IN LOCAL DEV
    # -------------------------------------------------------------------------
    domain_to_cert_def = {}
    tls_configs = []

    if not IS_LOCAL_DEV:
        # 1. Group all domains by their root
        domains_by_root = defaultdict(list)
        for entry in raw_entries:
            domains_by_root[entry['root']].append(entry['domain'])

            if entry['anubis_sub']:
                full_anubis_url = f"{entry['anubis_sub']}.{entry['root']}"
                domains_by_root[entry['root']].append(full_anubis_url)

        # 2. Generate the chunked 'tls.domains' configuration
        for root_domain, subdomains in domains_by_root.items():
            # Deduplicate preserving order (Python 3.7+ dicts preserve insertion order)
            unique_subs = list(dict.fromkeys(subdomains))
            
            # Chunking loop in batches of TRAEFIK_TLS_BATCH_SIZE
            for i in range(0, len(unique_subs), TRAEFIK_TLS_BATCH_SIZE):
                batch = unique_subs[i:i + TRAEFIK_TLS_BATCH_SIZE]
                
                # The first one is Main, the rest are SANs
                cert_def = {"main": batch[0]}
                if len(batch) > 1:
                    cert_def["sans"] = batch[1:]
                
                tls_configs.append(cert_def)

        for idx, batch in enumerate(tls_configs, 1):
            domains_in_batch = [batch['main']] + batch.get('sans', [])
            for d in domains_in_batch:
                domain_to_cert_def[d] = batch

    protected_groups = {}
    anubis_service_names = set() 

    for entry in raw_entries:
        if entry['anubis_sub']:
            key = (entry['root'], entry['anubis_sub'])
            if key not in protected_groups:
                protected_groups[key] = []
            protected_groups[key].append(entry)

        # Pass the reference to the HTTP section of the config AND the cert map
        process_router(entry, traefik_dynamic_conf['http'], domain_to_cert_def)

    # -------------------------------------------------------------------------
    # API & Dozzle Routers (Conditionally Generated inheriting Dashboard security)
    # -------------------------------------------------------------------------
    # Retrieve the base middleware chain generated for the dashboard by process_router
    safe_dash_domain = sanitize_name(dashboard_domain)
    base_router_name = f"router-{safe_dash_domain}"
    
    # We copy the base middlewares that contain crowdsec, anubis, etc.
    base_middlewares = traefik_dynamic_conf['http']['routers'][base_router_name]['middlewares'].copy()
    sso_middlewares = ["dashboard-error@docker", "dashboard-auth@docker"]

    # --- Dashboard Admin API Router (/dm-api) ---
    # Uses the AppSec-disabled CrowdSec middleware variant (still enforces IP bans
    # and CAPTCHA) so large authenticated JSON payloads (hundreds of domains in
    # domains.csv) do not trip Coraza's SecArgumentsLimit (1000 args).
    # All /dm-api/* endpoints enforce Flask session auth (@login_required) + CSRF.
    dm_api_mw = [
        (
            mw.replace('crowdsec-check', 'crowdsec-check-assets', 1)
            if mw.startswith('crowdsec-check') and not mw.startswith('crowdsec-check-assets')
            else mw
        )
        for mw in base_middlewares
    ]
    traefik_dynamic_conf['http']['routers']['dashboard-api'] = {
        'rule': f"Host(`{dashboard_domain}`) && PathPrefix(`/dm-api`)",
        'entryPoints': ["websecure"],
        'service': "dashboard@docker",
        'priority': 1000,
        'tls': traefik_dynamic_conf['http']['routers'][base_router_name]['tls'],
        'middlewares': dm_api_mw
    }

    # --- Traefik API Router ---
    api_mw = base_middlewares.copy()
    # Insert redirects, strip and SSO middlewares right before global-compress (which is the last one)
    for mw in ["traefik-redirect", "traefik-strip"] + sso_middlewares:
        api_mw.insert(-1, mw)
        
    traefik_dynamic_conf['http']['routers']['traefik-dashboard'] = {
        'rule': f"Host(`{dashboard_domain}`) && (PathPrefix(`/traefik`) || PathPrefix(`/api`) || PathPrefix(`/dashboard`))",
        'entryPoints': ["websecure"],
        'service': "api@internal",
        'priority': 1000,
        'tls': traefik_dynamic_conf['http']['routers'][base_router_name]['tls'],
        'middlewares': api_mw
    }

    traefik_dynamic_conf['http']['middlewares']['traefik-redirect'] = {
        'redirectRegex': {
            'regex': '^https?://([^/]+)/(?:traefik/?|dashboard)$',
            'replacement': 'https://${1}/dashboard/',
            'permanent': True
        }
    }

    traefik_dynamic_conf['http']['middlewares']['traefik-strip'] = {
        'stripPrefix': {
            'prefixes': ['/traefik']
        }
    }
    
    # --- Dozzle Router ---
    dozzle_mw = base_middlewares.copy()
    if 'global-compress' in dozzle_mw:
        dozzle_mw.remove('global-compress')
    if 'global-buffering' in dozzle_mw:
        dozzle_mw.remove('global-buffering')
    if 'error-pages' in dozzle_mw:
        dozzle_mw.remove('error-pages')
    dozzle_mw.extend(sso_middlewares)
        
    traefik_dynamic_conf['http']['routers']['traefik-dozzle'] = {
        'rule': f"Host(`{dashboard_domain}`) && PathPrefix(`/dozzle`)",
        'entryPoints': ["websecure"],
        'service': "dozzle@docker",
        'priority': 1000,
        'tls': traefik_dynamic_conf['http']['routers'][base_router_name]['tls'],
        'middlewares': dozzle_mw
    }

    # --- Grafana Router (only when Grafana is enabled) ---
    if GRAFANA_ENABLED:
        grafana_mw = base_middlewares.copy()
        for mw in sso_middlewares:
            grafana_mw.insert(-1, mw)

        traefik_dynamic_conf['http']['routers']['grafana-frontend'] = {
            'rule': f"Host(`{dashboard_domain}`) && PathPrefix(`/grafana`)",
            'entryPoints': ["websecure"],
            'service': "grafana-frontend@docker",
            'priority': 1000,
            'tls': traefik_dynamic_conf['http']['routers'][base_router_name]['tls'],
            'middlewares': grafana_mw
        }

        # Grafana loads dozens of JS/plugin chunks in parallel over HTTP/2;
        # give /grafana/public/ a higher burst and no 25-request concurrency cap
        # so plugin modules (loki, prometheus) never fail with 429.
        traefik_dynamic_conf['http']['middlewares']['grafana-assets-ratelimit'] = {
            'rateLimit': {
                'average': 200,
                'burst': 500
            }
        }
        grafana_assets_mw = [
            'grafana-assets-ratelimit' if mw == 'global-ratelimit' else mw
            for mw in grafana_mw
            if mw != 'global-concurrency'
        ]
        traefik_dynamic_conf['http']['routers']['grafana-assets'] = {
            'rule': f"Host(`{dashboard_domain}`) && PathPrefix(`/grafana/public/`)",
            'entryPoints': ["websecure"],
            'service': "grafana-frontend@docker",
            'priority': 1100,
            'tls': traefik_dynamic_conf['http']['routers'][base_router_name]['tls'],
            'middlewares': grafana_assets_mw
        }

    # --- CrowdSec Web UI Router (only when CrowdSec is enabled) ---
    if CROWDSEC_ENABLE:
        cswebui_mw = base_middlewares.copy()
        for mw in sso_middlewares:
            cswebui_mw.insert(-1, mw)

        traefik_dynamic_conf['http']['routers']['crowdsec-web-ui'] = {
            'rule': f"Host(`{dashboard_domain}`) && PathPrefix(`/crowdsec`)",
            'entryPoints': ["websecure"],
            'service': "crowdsec-web-ui@docker",
            'priority': 1000,
            'tls': traefik_dynamic_conf['http']['routers'][base_router_name]['tls'],
            'middlewares': cswebui_mw
        }

    # --- Backrest Router (only when BACKREST_ENABLE=true) ---
    if BACKREST_ENABLE:
        # Pattern: same as other SSO-protected sub-routes.
        # Insert redirect + SSO middlewares before the last entry (global-compress),
        # then add the strip prefix after SSO so the backend receives paths without /backrest.
        backrest_mw = base_middlewares.copy()
        if 'global-buffering' in backrest_mw:
            backrest_mw.remove('global-buffering')
        for mw in ['backrest-redirect'] + sso_middlewares + ['backrest-strip']:
            backrest_mw.insert(-1, mw)

        traefik_dynamic_conf['http']['routers']['backrest-frontend'] = {
            'rule': f"Host(`{dashboard_domain}`) && PathPrefix(`/backrest`)",
            'entryPoints': ["websecure"],
            'service': "backrest@docker",
            'priority': 1000,
            'tls': traefik_dynamic_conf['http']['routers'][base_router_name]['tls'],
            'middlewares': backrest_mw
        }

        traefik_dynamic_conf['http']['middlewares']['backrest-redirect'] = {
            'redirectRegex': {
                'regex': '^https?://([^/]+)/backrest$',
                'replacement': 'https://${1}/backrest/',
                'permanent': True
            }
        }

        traefik_dynamic_conf['http']['middlewares']['backrest-strip'] = {
            'stripPrefix': {
                'prefixes': ['/backrest']
            }
        }

    # --- phpMyAdmin Router (only when PHPMYADMIN_ENABLE=true) ---
    if PHPMYADMIN_ENABLE:
        phpmyadmin_mw = base_middlewares.copy()
        if 'global-buffering' in phpmyadmin_mw:
            phpmyadmin_mw.remove('global-buffering')
        for mw in ['phpmyadmin-redirect'] + sso_middlewares + ['phpmyadmin-strip']:
            phpmyadmin_mw.insert(-1, mw)

        traefik_dynamic_conf['http']['routers']['phpmyadmin-frontend'] = {
            'rule': f"Host(`{dashboard_domain}`) && PathPrefix(`/phpmyadmin`)",
            'entryPoints': ["websecure"],
            'service': "phpmyadmin@docker",
            'priority': 1000,
            'tls': traefik_dynamic_conf['http']['routers'][base_router_name]['tls'],
            'middlewares': phpmyadmin_mw
        }

        traefik_dynamic_conf['http']['middlewares']['phpmyadmin-redirect'] = {
            'redirectRegex': {
                'regex': '^https?://([^/]+)/phpmyadmin$',
                'replacement': 'https://${1}/phpmyadmin/',
                'permanent': True
            }
        }

        traefik_dynamic_conf['http']['middlewares']['phpmyadmin-strip'] = {
            'stripPrefix': {
                'prefixes': ['/phpmyadmin']
            }
        }

    # --- Filebrowser Router (only when FILEBROWSER_ENABLE=true) ---
    if FILEBROWSER_ENABLE:
        filebrowser_mw = base_middlewares.copy()
        if 'global-buffering' in filebrowser_mw:
            filebrowser_mw.remove('global-buffering')
        for mw in ['filebrowser-redirect'] + sso_middlewares:
            filebrowser_mw.insert(-1, mw)

        traefik_dynamic_conf['http']['routers']['filebrowser-frontend'] = {
            'rule': f"Host(`{dashboard_domain}`) && PathPrefix(`/filebrowser`)",
            'entryPoints': ["websecure"],
            'service': "filebrowser@docker",
            'priority': 1000,
            'tls': traefik_dynamic_conf['http']['routers'][base_router_name]['tls'],
            'middlewares': filebrowser_mw
        }

        traefik_dynamic_conf['http']['middlewares']['filebrowser-redirect'] = {
            'redirectRegex': {
                'regex': '^https?://([^/]+)/filebrowser$',
                'replacement': 'https://${1}/filebrowser/',
                'permanent': True
            }
        }

    # -------------------------------------------------------------------------
    # Anubis Services & Routers Generation
    # -------------------------------------------------------------------------
    for (root, auth_sub), entries in protected_groups.items():
        safe_root = sanitize_name(root)
        safe_auth = sanitize_name(auth_sub)

        anubis_service_name = f"anubis-{safe_root}-{safe_auth}"
        anubis_service_names.add(anubis_service_name)

        all_subdomains = [e['domain'] for e in entries]
        redirect_domains_str = ",".join(all_subdomains)
        auth_domain = f"{auth_sub}.{root}"
        public_url = f"https://{auth_domain}"

        services[anubis_service_name] = {
            'extends': {
                'file': BASE_FILENAME,
                'service': 'anubis-base'
            },
            'environment': [
                f"PUBLIC_URL={public_url}",
                f"REDIRECT_DOMAINS={redirect_domains_str}",
                f"COOKIE_PREFIX={safe_root}"
            ],
            'labels': [
                "traefik.enable=true",
                "traefik.docker.network=traefik",
                f"traefik.http.services.{anubis_service_name}.loadbalancer.server.port=8080"
            ],
            'networks': [
                "traefik",
                "anubis"
            ]
        }

        # Middleware for Anubis
        mw_auth_name = f"anubis-mw-{safe_root}-{safe_auth}"
        traefik_dynamic_conf['http']['middlewares'][mw_auth_name] = {
            'forwardAuth': {
                'address': f"http://{anubis_service_name}:8080/.within.website/x/cmd/anubis/api/check",
                'trustForwardHeader': True,
                'authResponseHeaders': ["X-Anubis-Ray-Id"],
                'maxResponseBodySize': 1048576  # 1MB – Anubis challenge HTML is always small
            }
        }

        # 1. Anubis: Router for Images
        assets_router_name = f"anubis-assets-img-{safe_root}-{safe_auth}"
        traefik_dynamic_conf['http']['routers'][assets_router_name] = {
            'rule': f"Host(`{auth_sub}.{root}`) && (Path(`/.within.website/x/cmd/anubis/static/img/pensive.webp`) || Path(`/.within.website/x/cmd/anubis/static/img/reject.webp`))",
            'entryPoints': ["websecure"],
            'service': "anubis-assets@docker", 
            'priority': 2000, 
            'tls': {},
            'middlewares': ["security-headers", "anubis-assets-stripper", "anubis-assets-headers", "global-compress"]
        }
        apply_tls_config(traefik_dynamic_conf['http']['routers'][assets_router_name], auth_domain, domain_to_cert_def)

        # 2. Anubis: Router for CSS
        css_router_name = f"anubis-assets-css-{safe_root}-{safe_auth}"
        traefik_dynamic_conf['http']['routers'][css_router_name] = {
            'rule': f"Host(`{auth_sub}.{root}`) && Path(`/.within.website/x/xess/xess.min.css`)",
            'entryPoints': ["websecure"],
            'service': "anubis-assets@docker", 
            'priority': 2000, 
            'tls': {},
            'middlewares': ["security-headers", "anubis-css-replace", "anubis-assets-headers", "global-compress"]
        }
        apply_tls_config(traefik_dynamic_conf['http']['routers'][css_router_name], auth_domain, domain_to_cert_def)

        # 3. Anubis: Main Router
        panel_router_name = f"anubis-panel-{safe_root}-{safe_auth}"
        traefik_dynamic_conf['http']['routers'][panel_router_name] = {
            'rule': f"Host(`{auth_sub}.{root}`)",
            'entryPoints': ["websecure"],
            'service': f"{anubis_service_name}@docker",
            'tls': {}, 
            'middlewares': ["security-headers", "anubis-preload-headers"]
        }
        apply_tls_config(traefik_dynamic_conf['http']['routers'][panel_router_name], auth_domain, domain_to_cert_def)

    # Audit A5: warn when the aggregate worst-case Anubis memory
    # (instances x ANUBIS_MEM_LIMIT) exceeds half of the host RAM.
    # Limits are per-instance ceilings, not reservations: idle instances
    # use ~20MB each, so this only matters under simultaneous attack.
    if services:
        try:
            raw = get_env_safe('ANUBIS_MEM_LIMIT', '256M').upper().strip()
            m = re.match(r'^([0-9]+(?:\.[0-9]+)?)\s*([MG])$', raw)
            host_total_mb = None
            with open('/proc/meminfo', 'r') as mf:
                for line in mf:
                    if line.startswith('MemTotal:'):
                        host_total_mb = int(line.split()[1]) / 1024
                        break
            if m and host_total_mb:
                per_instance_mb = float(m.group(1)) * (1024 if m.group(2) == 'G' else 1)
                worst_case_mb = per_instance_mb * len(services)
                if worst_case_mb > host_total_mb * 0.5:
                    print(f"   ⚠️ Anubis worst-case memory: {len(services)} instances × {raw} = "
                          f"{worst_case_mb / 1024:.1f} GB on a {host_total_mb / 1024:.1f} GB host. "
                          f"Consider lowering ANUBIS_MEM_LIMIT in .env")
        except Exception:
            pass  # Never fail config generation over a warning

    anubis_flag = ".anubis_available"
    if services:
        compose_yaml = { 
            'services': services,
            'networks': {
                'traefik': {'name': 'traefik', 'external': True},
                'anubis': {'external': True}
            }
        }
        atomic_write_yaml(compose_yaml, OUTPUT_COMPOSE, "# AUTOMATICALLY GENERATED BY PYTHON")
        try:
            with open(anubis_flag, 'a'):
                os.utime(anubis_flag, None)
        except OSError:
            pass
    else:
        compose_yaml = { 
            'services': {},
            'networks': {
                'traefik': {'name': 'traefik', 'external': True},
                'anubis': {'external': True}
            }
        }
        atomic_write_yaml(compose_yaml, OUTPUT_COMPOSE, "# AUTOMATICALLY GENERATED - NO ANUBIS INSTANCES")
        if os.path.exists(anubis_flag):
            try:
                os.remove(anubis_flag)
            except OSError:
                pass

    os.makedirs(os.path.dirname(OUTPUT_TRAEFIK), exist_ok=True)
    atomic_write_yaml(traefik_dynamic_conf, OUTPUT_TRAEFIK, "# AUTOMATICALLY GENERATED BY PYTHON")

def generate_policy_file():
    input_policy = 'config/anubis/botPolicy.yaml'
    output_policy = 'config/anubis/botPolicy-generated.yaml'

    if not os.path.exists(input_policy):
        print(f"   ⚠️ WARN: {input_policy} not found, skipping policy generation.")
        return

    try:
        with open(input_policy, 'r') as f:
            policy_data = yaml.safe_load(f)

        if REDIS_PASSWORD:
            # Quote the password: characters like @ : / # would break the URL.
            quoted = urllib.parse.quote(REDIS_PASSWORD, safe='')
            policy_data['store']['parameters']['url'] = f"redis://:{quoted}@redis:6379/1"
        else:
            print("   ⚠️ WARN: REDIS_PASSWORD not set. Redis will be exposed.")
            policy_data['store']['parameters']['url'] = "redis://redis:6379/1"

        atomic_write_yaml(policy_data, output_policy, "# AUTOMATICALLY GENERATED - DO NOT EDIT")

    except Exception as e:
        print(f"   ❌ Error generating policy: {e}")
        global had_errors
        had_errors = True

def generate_minified_css():
    import tempfile
    assets_dir = 'config/anubis/assets'
    css_path = os.path.join(assets_dir, 'custom.css')
    css_dist_path = os.path.join(assets_dir, 'custom.css.dist')
    min_css_path = os.path.join(assets_dir, 'custom.min.css')

    # Read from custom.css if exists, else from custom.css.dist
    src_path = None
    if os.path.exists(css_path):
        src_path = css_path
    elif os.path.exists(css_dist_path):
        src_path = css_dist_path
    
    if not src_path:
        print("   ⚠️  Anubis: Neither custom.css nor custom.css.dist was found. Skipping minification.")
        return

    try:
        with open(src_path, 'r', encoding='utf-8') as f:
            content = f.read()
        
        # Simple CSS Minification regex
        # 1. Remove comments
        minified = re.sub(r'/\*.*?\*/', '', content, flags=re.DOTALL)
        # 2. Remove whitespace around delimiters ({ } : ; ,)
        minified = re.sub(r'\s*([\{\}:;,])\s*', r'\1', minified)
        # 3. Collapse multiple whitespace chars to single space
        minified = re.sub(r'\s+', ' ', minified)
        # 4. Trim
        minified = minified.strip()

        # Atomic write
        temp_fd, temp_path = tempfile.mkstemp(dir=assets_dir, text=True)
        try:
            with os.fdopen(temp_fd, 'w', encoding='utf-8') as f:
                f.write(minified)
            os.chmod(temp_path, 0o644)
            os.replace(temp_path, min_css_path)
            orig_size = os.path.getsize(src_path)
            min_size = len(minified.encode('utf-8'))
        except Exception as e:
            if os.path.exists(temp_path):
                os.remove(temp_path)
            raise e

    except Exception as e:
        print(f"   ❌ Anubis: Error minifying CSS: {e}")
        global had_errors
        had_errors = True

if __name__ == "__main__":
    generate_configs()
    generate_minified_css()
    if had_errors:
        print("   🛑 Config generation finished with errors — aborting so the stack is not booted on a stale or partial config.")
        sys.exit(1)
    generate_policy_file()