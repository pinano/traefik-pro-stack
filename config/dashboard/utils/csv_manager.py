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

def validate_domain_data(entry):
    domain_pattern = re.compile(r'^[a-zA-Z0-9][-a-zA-Z0-9\.]*\.[a-zA-Z0-9][-a-zA-Z0-9]*[a-zA-Z0-9]$')
    redir_pattern = re.compile(r'^[a-zA-Z0-9\.\-\_\/\:\?\&\=\#\%\+]+$')
    service_pattern = re.compile(r'^[a-zA-Z0-9\-\_]+$')
    anubis_pattern = re.compile(r'^[a-zA-Z0-9\-]+$')
    
    domain = entry.get('domain', '').strip()
    service_name = entry.get('service_name', '').strip()
    
    if not domain or not service_name:
        return False
        
    if not domain_pattern.match(domain):
        return False
        
    if not service_pattern.match(service_name):
        return False
        
    redir = entry.get('redirection', '').strip()
    if redir and not redir_pattern.match(redir):
        return False
        
    anubis = entry.get('anubis_subdomain', '').strip()
    if anubis and not anubis_pattern.match(anubis):
        return False
        
    for field in ['rate', 'burst', 'concurrency']:
        val = entry.get(field, '')
        if val and not str(val).isdigit():
            return False
            
    return True

def get_root_domain(domain):
    extracted = tldextract.extract(domain)
    if extracted.suffix:
        return f"{extracted.domain}.{extracted.suffix}"
    return domain

def read_csv():
    data = []
    if not os.path.exists(DOMAINS_CSV_PATH):
        return data
    with open(DOMAINS_CSV_PATH, mode='r', encoding='utf-8') as f:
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
            
            if validate_domain_data(entry):
                data.append(entry)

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
            import shutil
            shutil.copyfile(tmp_path, DOMAINS_CSV_PATH)
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise

def validate_captcha_data(entry):
    domain = entry.get('root_domain', '').strip().lower()
    domain_pattern = re.compile(r'^[a-zA-Z0-9][-a-zA-Z0-9\.]*\.[a-zA-Z0-9][-a-zA-Z0-9]*[a-zA-Z0-9]$')
    if not domain or not domain_pattern.match(domain):
        return False
    if not entry.get('enabled', True):
        return True
    provider = entry.get('provider', '').strip().lower()
    site_key = entry.get('site_key', '').strip()
    secret_key = entry.get('secret_key', '').strip()
    if provider not in ['recaptcha', 'turnstile', 'hcaptcha']:
        return False
    if not site_key or not secret_key:
        return False
    return True

def read_captcha_csv():
    data = []
    if not os.path.exists(CAPTCHA_CSV_PATH):
        return data
    with open(CAPTCHA_CSV_PATH, mode='r', encoding='utf-8') as f:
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
            if validate_captcha_data(entry):
                data.append(entry)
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
