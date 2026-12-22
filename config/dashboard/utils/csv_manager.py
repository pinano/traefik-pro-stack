import os
import csv
import ipaddress
import re
import tempfile
import tldextract
import logging
from config import BASE_DIR, DOMAINS_CSV_PATH, CAPTCHA_CSV_PATH, WHITELIST_CSV_PATH, read_dotenv

log = logging.getLogger(__name__)

# CAPTCHA keys validation patterns
TURNSTILE_SITE_KEY_RE = re.compile(r'^(0x4|[123]x)[A-Za-z0-9-_]{15,30}$')
TURNSTILE_SECRET_KEY_RE = re.compile(r'^(0x4|[123]x)[A-Za-z0-9-_]{30,50}$')

HCAPTCHA_SITE_KEY_RE = re.compile(r'^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$')
HCAPTCHA_SECRET_KEY_RE = re.compile(r'^(0x[0-9a-fA-F]{40}|[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})$')

RECAPTCHA_KEY_RE = re.compile(r'^[A-Za-z0-9-_]{35,50}$')

# Domain entry validation patterns (compiled once at import).
# The negative lookahead rejects consecutive dots ('example..com'), which the
# original character-class pattern let slip through via backtracking.
DOMAIN_PATTERN = re.compile(r'^(?!.*\.\.)[a-zA-Z0-9][-a-zA-Z0-9\.]*\.[a-zA-Z0-9][-a-zA-Z0-9]*[a-zA-Z0-9]$')
REDIR_PATTERN = re.compile(r'^[a-zA-Z0-9\.\-\_\/\:\?\&\=\#\%\+]+$')
# Must match the generator's check exactly (generate-config.py lowercases the
# column then requires ^[a-z0-9-]+$): anything looser here passes the UI save
# but the generator silently drops the row on next boot (domain down).
SERVICE_PATTERN = re.compile(r'^[a-z0-9-]+$')
ANUBIS_PATTERN = re.compile(r'^[a-zA-Z0-9\-]+$')

def get_domain_data_error(entry):
    """
    Return a human-readable error message describing why the entry is invalid,
    or None if it is valid. Single source of truth shared by read_csv (filter),
    write_csv (guard) and the /dm-api/domains POST validation.
    """
    domain = entry.get('domain', '').strip()
    service_name = entry.get('service_name', '').strip().lower()

    if not domain:
        return 'Domain is required.'
    if not service_name:
        return 'Service is required.'
    if service_name in ('noop', 'none', 'ping'):
        return f"Deprecated service '{service_name}'. Use 'redirect' for redirect-only domains."
    if not DOMAIN_PATTERN.match(domain):
        return f"Invalid domain format '{domain}'."
    if not SERVICE_PATTERN.match(service_name):
        return f"Invalid service name '{service_name}' (only lowercase letters, numbers and hyphens)."
    redir = entry.get('redirection', '').strip()
    if redir and not REDIR_PATTERN.match(redir):
        return f"Invalid redirection '{redir}'."
    anubis = entry.get('anubis_subdomain', '').strip()
    if anubis and not ANUBIS_PATTERN.match(anubis):
        return f"Invalid Anubis subdomain '{anubis}'."
    for field in ['rate', 'burst', 'concurrency']:
        val = entry.get(field, '')
        # ASCII digits only: str.isdigit() also accepts unicode digits
        # ('²') which int() rejects downstream in the generator.
        if val and not re.fullmatch(r'\d+', str(val)):
            return f"Invalid {field} value '{val}' (must be a whole number)."
    return None

def validate_domain_data(entry):
    return get_domain_data_error(entry) is None

def get_root_domain(domain):
    extracted = tldextract.extract(domain)
    if extracted.suffix:
        return f"{extracted.domain}.{extracted.suffix}"
    return domain

def read_csv_report():
    """Read domains.csv, returning (valid_rows, skipped_rows).

    `skipped_rows` lists the rows that failed validation as dicts with the
    offending domain and the reason, so callers can surface them (UI banner,
    logs) instead of dropping them silently. A skipped row is also excluded
    from any subsequent full-replace save, which is why it must be visible.
    """
    data = []
    skipped = []
    if not os.path.exists(DOMAINS_CSV_PATH):
        return data, skipped
    with open(DOMAINS_CSV_PATH, mode='r', encoding='utf-8-sig') as f:
        reader = csv.reader(f)
        for row in reader:
            if not row:
                continue

            enabled = True
            first_col = row[0].strip()

            if first_col.startswith('#'):
                clean_content = first_col.lstrip('#').strip()
                if 'domain' in clean_content.lower() and len(row) > 1 and 'redirection' in row[1].lower():
                    continue
                if ' ' in clean_content or not clean_content:
                    continue
                enabled = False
                row[0] = clean_content

            while len(row) < 7:
                row.append('')

            entry = {
                'domain': row[0].strip(),
                'redirection': row[1].strip(),
                'service_name': row[2].strip(),
                'anubis_subdomain': row[3].strip(),
                'rate': row[4].strip(),
                'burst': row[5].strip(),
                'concurrency': row[6].strip(),
                'enabled': enabled
            }

            error = get_domain_data_error(entry)
            if error is None:
                data.append(entry)
            else:
                log.warning("Skipping invalid row in domains.csv (domain=%r): %s", entry['domain'], error)
                skipped.append({'domain': entry['domain'], 'error': error})

    return data, skipped


def read_csv():
    data, _ = read_csv_report()
    return data

def write_csv(data):
    header = "# domain, redirection, service_name, anubis_subdomain, rate, burst, concurrency"
    dest_dir = os.path.dirname(DOMAINS_CSV_PATH)

    tmp_fd, tmp_path = tempfile.mkstemp(dir=dest_dir, suffix='.tmp', prefix='domains_')
    try:
        with os.fdopen(tmp_fd, mode='w', encoding='utf-8', newline='') as f:
            f.write(header + '\n\n')
            writer = csv.writer(f)
            for entry in data:
                if not validate_domain_data(entry):
                    log.warning("Skipping invalid entry during write: %s", entry.get('domain', '?'))
                    continue

                domain_val = entry['domain']
                if not entry.get('enabled', True):
                    domain_val = f"# {domain_val}"
            
                writer.writerow([
                    domain_val,
                    entry['redirection'],
                    entry['service_name'],
                    entry['anubis_subdomain'],
                    entry['rate'],
                    entry['burst'],
                    entry['concurrency']
                ])
            f.flush()
            os.fsync(f.fileno())
        try:
            os.replace(tmp_path, DOMAINS_CSV_PATH)
        except OSError:
            # Legacy/edge fallback only: since domains.csv moved under config/
            # (a directory mount), os.replace() works and this path is not
            # taken in production. Kept for exotic single-file-mount setups:
            # an in-place copy truncates first, so keep a same-dir backup and
            # fsync so a mid-write crash can be recovered from the backup.
            import shutil
            try:
                shutil.copy2(DOMAINS_CSV_PATH, DOMAINS_CSV_PATH + '.bak')
            except OSError:
                pass
            shutil.copyfile(tmp_path, DOMAINS_CSV_PATH)
            try:
                with open(DOMAINS_CSV_PATH, 'r+b') as f:
                    os.fsync(f.fileno())
            except OSError:
                pass
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        finally:
            # mkstemp creates the temp file 0600 root-owned: normalize to
            # 0644 owned by the config/ directory's owner (the operator uid
            # the boot scripts enforce), so host-side runs of
            # generate-config.py can still read and auto-append to the file.
            try:
                os.chmod(DOMAINS_CSV_PATH, 0o644)
                dir_stat = os.stat(dest_dir)
                os.chown(DOMAINS_CSV_PATH, dir_stat.st_uid, dir_stat.st_gid)
            except OSError:
                pass
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise

def get_captcha_data_error(entry):
    """Return a human-readable error for a captcha entry, or None if valid."""
    domain = entry.get('root_domain', '').strip().lower()
    if not domain or not DOMAIN_PATTERN.match(domain):
        return f"Invalid root domain '{domain or 'Empty'}'."
    if not entry.get('enabled', True):
        return None
    provider = entry.get('provider', '').strip().lower()
    if provider not in ['recaptcha', 'turnstile', 'hcaptcha']:
        return f"Unknown provider '{provider}'."
    if not entry.get('site_key', '').strip() or not entry.get('secret_key', '').strip():
        return 'Site Key and Secret Key are required for enabled entries.'
    return None


def validate_captcha_data(entry):
    return get_captcha_data_error(entry) is None

def read_captcha_csv():
    data = []
    if not os.path.exists(CAPTCHA_CSV_PATH):
        return data
    with open(CAPTCHA_CSV_PATH, mode='r', encoding='utf-8-sig') as f:
        reader = csv.reader(f)
        for row in reader:
            if not row:
                continue
            first_col = row[0].strip()
            enabled = True

            if first_col.startswith('#'):
                clean_content = first_col.lstrip('#').strip()
                if 'root_domain' in clean_content.lower():
                    continue
                if not clean_content or ' ' in clean_content:
                    continue
                enabled = False
                row[0] = clean_content

            while len(row) < 4:
                row.append('')
            entry = {
                'root_domain': row[0].strip().lower(),
                'provider': row[1].strip().lower(),
                'site_key': row[2].strip(),
                'secret_key': row[3].strip(),
                'enabled': enabled
            }
            error = get_captcha_data_error(entry)
            if error is None:
                data.append(entry)
            else:
                log.warning("Skipping invalid row in captcha_keys.csv (root_domain=%r): %s", entry['root_domain'], error)
    return data

def write_captcha_csv(data):
    header = "# root_domain, provider, site_key, secret_key"
    dest_dir = os.path.dirname(CAPTCHA_CSV_PATH)

    tmp_fd, tmp_path = tempfile.mkstemp(dir=dest_dir, suffix='.tmp', prefix='captcha_')
    try:
        with os.fdopen(tmp_fd, mode='w', encoding='utf-8', newline='') as f:
            f.write(header + '\n\n')
            writer = csv.writer(f)
            for entry in data:
                if not validate_captcha_data(entry):
                    log.warning("Skipping invalid captcha entry: %s", entry.get('root_domain', '?'))
                    continue
                root_domain_val = entry['root_domain'].strip().lower()
                if not entry.get('enabled', True):
                    root_domain_val = f"# {root_domain_val}"
                writer.writerow([
                    root_domain_val,
                    entry.get('provider', '').strip().lower(),
                    entry.get('site_key', '').strip(),
                    entry.get('secret_key', '').strip()
                ])
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, CAPTCHA_CSV_PATH)
        try:
            os.chmod(CAPTCHA_CSV_PATH, 0o600)
        except OSError:
            pass
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


BUILTIN_WHITELIST_ENTRIES = [
    {'ip': '127.0.0.1', 'comment': 'Localhost (loopback)'},
    {'ip': '10.0.0.0/8', 'comment': 'RFC 1918 private network'},
    {'ip': '172.16.0.0/12', 'comment': 'Docker / RFC 1918 private network'},
    {'ip': '192.168.0.0/16', 'comment': 'RFC 1918 private network'},
]

WHITELIST_MIN_IPV4_PREFIX = 16
WHITELIST_MIN_IPV6_PREFIX = 48
WHITELIST_MAX_COMMENT_LEN = 120


def sanitize_whitelist_comment(comment):
    cleaned = re.sub(r'[\r\n\t]+', ' ', str(comment or ''))
    cleaned = re.sub(r'\s+', ' ', cleaned).strip()
    if len(cleaned) > WHITELIST_MAX_COMMENT_LEN:
        cleaned = cleaned[:WHITELIST_MAX_COMMENT_LEN].rstrip()
    return cleaned


def validate_whitelist_entry(raw_ip, enforce_min_prefix=True):
    """
    Validate and normalize an IPv4/IPv6 address or CIDR.
    Returns (canonical_str, None) on success or (None, error_message) on failure.
    """
    cleaned = str(raw_ip or '').strip().strip('"').strip("'")
    if not cleaned:
        return None, 'IP address or CIDR cannot be empty.'

    try:
        if '/' in cleaned:
            net = ipaddress.ip_network(cleaned, strict=False)
            if net.prefixlen == 0:
                return None, "Prefix '/0' is not allowed because it would whitelist the entire internet."
            if enforce_min_prefix:
                if net.version == 4 and net.prefixlen < WHITELIST_MIN_IPV4_PREFIX:
                    return None, f"IPv4 CIDR prefix must be /{WHITELIST_MIN_IPV4_PREFIX} or narrower (got /{net.prefixlen})."
                if net.version == 6 and net.prefixlen < WHITELIST_MIN_IPV6_PREFIX:
                    return None, f"IPv6 CIDR prefix must be /{WHITELIST_MIN_IPV6_PREFIX} or narrower (got /{net.prefixlen})."
            return str(net), None

        ip = ipaddress.ip_address(cleaned)
        return str(ip), None
    except ValueError:
        return None, f"Invalid IP address or CIDR '{cleaned}'."


def read_whitelist_csv():
    data = []
    if not os.path.exists(WHITELIST_CSV_PATH) or os.path.isdir(WHITELIST_CSV_PATH):
        return data

    with open(WHITELIST_CSV_PATH, mode='r', encoding='utf-8') as f:
        reader = csv.reader(f)
        for row in reader:
            if not row:
                continue
            first_col = row[0].strip()
            if not first_col:
                continue

            comment = sanitize_whitelist_comment(row[1]) if len(row) > 1 else ''
            enabled = True
            candidate = first_col

            if first_col.startswith('#'):
                clean = first_col.lstrip('#').strip()
                if not clean or 'ip_or_cidr' in clean.lower():
                    continue
                canonical, err = validate_whitelist_entry(clean, enforce_min_prefix=False)
                if err:
                    continue
                enabled = False
                candidate = canonical
            else:
                canonical, err = validate_whitelist_entry(first_col, enforce_min_prefix=False)
                if err:
                    log.warning("Ignoring invalid whitelist entry '%s': %s", first_col, err)
                    continue
                candidate = canonical

            data.append({
                'ip': candidate,
                'comment': comment,
                'enabled': enabled,
            })
    return data


def _match_host_ownership(path):
    try:
        if os.geteuid() != 0:
            return
        ref_dir = os.path.join(BASE_DIR, 'config/traefik')
        if not os.path.exists(ref_dir):
            return
        st = os.stat(ref_dir)
        os.chown(path, st.st_uid, st.st_gid)
    except OSError:
        pass


def write_whitelist_csv(data):
    header = "# ip_or_cidr, comment"
    dest_dir = os.path.dirname(WHITELIST_CSV_PATH)
    os.makedirs(dest_dir, exist_ok=True)

    tmp_fd, tmp_path = tempfile.mkstemp(dir=dest_dir, suffix='.tmp', prefix='whitelist_')
    try:
        with os.fdopen(tmp_fd, mode='w', encoding='utf-8', newline='') as f:
            f.write(header + '\n\n')
            writer = csv.writer(f)
            for entry in data:
                canonical, err = validate_whitelist_entry(entry.get('ip', ''), enforce_min_prefix=False)
                if err:
                    log.warning("Skipping invalid whitelist entry during write: %s", entry.get('ip', '?'))
                    continue
                ip_val = canonical if entry.get('enabled', True) else f"# {canonical}"
                writer.writerow([ip_val, sanitize_whitelist_comment(entry.get('comment', ''))])
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp_path, 0o644)
        _match_host_ownership(tmp_path)
        os.replace(tmp_path, WHITELIST_CSV_PATH)
        _match_host_ownership(WHITELIST_CSV_PATH)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def read_env_whitelist():
    dotenv = read_dotenv()
    raw = dotenv.get('CROWDSEC_WHITELIST_IPS', os.environ.get('CROWDSEC_WHITELIST_IPS', ''))
    entries = []
    seen = set()
    for part in str(raw or '').split(','):
        cleaned = part.strip().strip('"').strip("'")
        if not cleaned:
            continue
        canonical, err = validate_whitelist_entry(cleaned, enforce_min_prefix=False)
        val = canonical if not err else cleaned
        if val not in seen:
            seen.add(val)
            entries.append({
                'ip': val,
                'comment': 'Defined in .env (CROWDSEC_WHITELIST_IPS)'
            })
    return entries


def is_ip_covered_by_entries(client_ip, ip_list):
    if not client_ip:
        return False
    try:
        addr = ipaddress.ip_address(str(client_ip).strip())
    except ValueError:
        return False

    for raw in ip_list:
        cleaned = str(raw or '').strip()
        if not cleaned:
            continue
        try:
            if '/' in cleaned:
                net = ipaddress.ip_network(cleaned, strict=False)
                if addr.version == net.version and addr in net:
                    return True
            else:
                if addr == ipaddress.ip_address(cleaned):
                    return True
        except ValueError:
            continue
    return False


def is_covered_by_builtin(canonical_ip):
    """Return True if an IP or CIDR is identical to or strictly inside a built-in internal range."""
    try:
        net = ipaddress.ip_network(str(canonical_ip).strip(), strict=False)
    except ValueError:
        return False

    for entry in BUILTIN_WHITELIST_ENTRIES:
        try:
            builtin_net = ipaddress.ip_network(entry['ip'], strict=False)
            if net.version == builtin_net.version and net.subnet_of(builtin_net):
                return True
        except ValueError:
            continue
    return False
