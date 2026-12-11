import os
import json
import time
import socket
import http.client
import logging
from collections import defaultdict
from flask import Blueprint, render_template, current_app, jsonify
from extensions import limiter
from blueprints.auth import login_required
from config import DOMAIN, DASHBOARD_SUBDOMAIN, TRAEFIK_RATE_AVG, TRAEFIK_RATE_BURST, TRAEFIK_CONCURRENCY, ACME_FILE, BASE_DIR
from utils.csv_manager import read_csv, read_csv_report, get_root_domain
from utils.certs_manager import parse_certificate_data

log = logging.getLogger(__name__)

views_bp = Blueprint('views', __name__)

@views_bp.route('/healthz')
@limiter.exempt
def healthz():
    """Liveness/readiness probe for container orchestration."""
    checks = {}

    # 1. Can we write to the working directory?
    try:
        test_file = os.path.join(BASE_DIR, '.healthz_write_test')
        with open(test_file, 'w') as f:
            f.write('ok')
        os.remove(test_file)
        checks['writable'] = 'ok'
    except Exception as e:
        checks['writable'] = f'fail: {e}'

    # 2. Is the Docker socket proxy reachable?
    docker_host = os.environ.get('DOCKER_HOST', '')
    if docker_host.startswith('tcp://'):
        try:
            host_port = docker_host[6:]
            host, port_str = host_port.rsplit(':', 1)
            conn = http.client.HTTPConnection(host, int(port_str), timeout=2)
            conn.request('GET', '/_ping')
            res = conn.getresponse()
            checks['docker_proxy'] = 'ok' if res.status == 200 else f'http_{res.status}'
        except Exception as e:
            checks['docker_proxy'] = f'fail: {e}'
    else:
        checks['docker_proxy'] = 'skipped (no proxy configured)'

    all_ok = all(v == 'ok' for v in checks.values())
    status_code = 200 if all_ok else 503
    return jsonify({'status': 'healthy' if all_ok else 'degraded', 'checks': checks}), status_code

@views_bp.route('/')
@login_required
def dashboard():
    cs_enable = os.environ.get('CROWDSEC_ENABLE', 'true').lower() == 'true'
    certs_enabled = os.environ.get('TRAEFIK_ACME_ENV_TYPE', 'production').lower() != 'local'
    grafana_enabled = os.environ.get('GRAFANA_ENABLED', os.environ.get('GRAFANA_ENABLE', 'true')).lower() == 'true'
    backrest_enabled = os.environ.get('BACKREST_ENABLE', 'true').lower() == 'true'
    phpmyadmin_enabled = os.environ.get('PHPMYADMIN_ENABLE', 'true').lower() == 'true'
    filebrowser_enabled = os.environ.get('FILEBROWSER_ENABLE', 'true').lower() == 'true'
    return render_template('index.html', domain=DOMAIN, crowdsec_enabled=cs_enable, certs_enabled=certs_enabled, grafana_enabled=grafana_enabled, backrest_enabled=backrest_enabled, phpmyadmin_enabled=phpmyadmin_enabled, filebrowser_enabled=filebrowser_enabled)

@views_bp.route('/domains')
@login_required
def index():
    # Surface rows dropped at read time (invalid syntax) instead of letting
    # them silently vanish from both the UI and the next full-replace save.
    _, skipped_rows = read_csv_report()
    return render_template('domains.html',
                           domain=DOMAIN,
                           skipped_rows=skipped_rows,
                           rate_avg=TRAEFIK_RATE_AVG,
                           rate_burst=TRAEFIK_RATE_BURST,
                           concurrency=TRAEFIK_CONCURRENCY)

def _covers_any_valid_subdomain(cert_doms, valid_domains):
    """True if any '*.x' wildcard in cert_doms covers a valid subdomain.

    domains.csv only holds exact domains, so a wildcard certificate never
    intersects all_valid_domains directly even while Traefik is actively
    serving it for every matching subdomain.
    """
    for d in cert_doms:
        if d.startswith('*.'):
            base = d[2:]
            if any(v.endswith('.' + base) for v in valid_domains):
                return True
    return False


@views_bp.route('/certs')
@login_required
def certs_view():
    expected_domains = set()
    csv_data = read_csv()
    for row in csv_data:
        if row.get('enabled', True):
             d = row.get('domain', '').strip().lower()
             if d:
                 expected_domains.add(d)

             anubis = row.get('anubis_subdomain', '').strip()
             if anubis and d:
                 root = get_root_domain(d)
                 expected_domains.add(f"{anubis}.{root}".lower())

    # Traefik issues the dashboard's own certificate like any other domain, so
    # it belongs in the expected set: if its issuance fails (e.g. after a
    # 'make clean' or a DASHBOARD_SUBDOMAIN change) it must be reported here.
    if DOMAIN:
        dash_fqdn = f"{DASHBOARD_SUBDOMAIN}.{DOMAIN}" if DASHBOARD_SUBDOMAIN else DOMAIN
        expected_domains.add(dash_fqdn.strip().lower())

    acme_data = {}
    if os.path.exists(ACME_FILE) and os.path.getsize(ACME_FILE) > 0:
        try:
            with open(ACME_FILE, 'r') as f:
                acme_data = json.load(f)
        except Exception as e:
            log.error(f"Error loading acme.json: {e}")

    # Only certificates that are still live (not expired, not obsolete, not
    # superseded) count as covering a domain: an expired cert for foo.com must
    # NOT suppress foo.com from the missing-domains report below.
    certificates_details = []

    for resolver_name, resolver_data in acme_data.items():
        if isinstance(resolver_data, dict) and isinstance(resolver_data.get('Certificates'), list):
            for cert in resolver_data['Certificates']:
                if 'domain' in cert and cert.get('certificate'):
                    cert_info = parse_certificate_data(cert['certificate'], cert.get('domain'))
                    
                    real_main = cert_info['cn'].lower() if cert_info['cn'] else "unknown"
                    real_sans = [s.lower() for s in cert_info['sans']]
                    
                    ui_sans = sorted(list(set([real_main] + real_sans))) if real_main != 'unknown' else sorted(real_sans)

                    if cert_info['expiration_timestamp'] > 0:
                        status = 'expired'
                        if cert_info['valid_days'] > 30:
                            status = 'valid'
                        elif cert_info['valid_days'] > 0:
                            status = 'warning'
                    else:
                        # The notAfter date could not be parsed (and the
                        # openssl CLI fallback cannot help: this container
                        # ships no openssl binary). Report an explicit unknown
                        # state instead of a false "expired".
                        status = 'unknown'
                    
                    certificates_details.append({
                        'main': real_main,
                        'sans': ui_sans,
                        'root': get_root_domain(real_main) if real_main != 'unknown' else 'Unknown',
                        'expiration': cert_info['expiration_text'] or ('Unknown' if status == 'unknown' else ''),
                        'valid_days': cert_info['valid_days'],
                        'expiration_timestamp': cert_info.get('expiration_timestamp', 0),
                        'status': status,
                        'superseded': False
                    })

    domains_by_root = defaultdict(list)
    all_valid_domains = set()
    
    csv_raw_domains = []
    for row in csv_data:
        if row.get('enabled', True):
            d = row.get('domain', '').strip().lower()
            if d:
                root = get_root_domain(d)
                csv_raw_domains.append({'domain': d, 'root': root})
                anubis = row.get('anubis_subdomain', '').strip()
                if anubis:
                    csv_raw_domains.append({'domain': f"{anubis}.{root}".lower(), 'root': root})
                    
    for entry in csv_raw_domains:
        domains_by_root[entry['root']].append(entry['domain'])

    for root_domain, subdomains in domains_by_root.items():
        unique_subs = list(dict.fromkeys(subdomains))
        all_valid_domains.update(unique_subs)

    domain_env = os.environ.get('DOMAIN', '').lower()
    dash_sub = os.environ.get('DASHBOARD_SUBDOMAIN', '').lower()
    if domain_env:
        if dash_sub:
            dash_fqdn = f"{dash_sub}.{domain_env}"
            all_valid_domains.add(dash_fqdn)
        else:
            all_valid_domains.add(domain_env)

    # Sort certificates by expiration date descending (newest/longest valid first)
    certificates_details.sort(key=lambda x: x.get('expiration_timestamp', 0), reverse=True)

    now_ts = time.time()
    covered_active_domains = set()

    for cert in certificates_details:
        cert_doms = set(cert['sans'])
        exp_ts = cert.get('expiration_timestamp', 0)

        # Check 1: Expired certificate
        if exp_ts > 0 and exp_ts <= now_ts:
            cert['superseded'] = True
            cert['status'] = 'expired'
            continue

        # Check 2: Obsolete certificate (domains no longer in domains.csv).
        # Wildcard certs stay alive while they still cover at least one
        # valid subdomain.
        valid_in_cert = cert_doms.intersection(all_valid_domains)
        if not valid_in_cert and not _covers_any_valid_subdomain(cert_doms, all_valid_domains):
            cert['superseded'] = True
            cert['status'] = 'superseded'
            continue

        # Check 3: Superseded certificate (all domains covered by a newer cert)
        if cert_doms.issubset(covered_active_domains):
            cert['superseded'] = True
            cert['status'] = 'superseded'
            continue

        # Active valid certificate
        cert['superseded'] = False
        covered_active_domains.update(cert_doms)

    final_certificates = certificates_details
    final_certificates.sort(key=lambda x: (x['root'], x['main']))

    total_certs = len(final_certificates)
    
    unique_domains = set()
    for c in final_certificates:
        if not c.get('superseded', False):
            if c['main'] != 'unknown':
                unique_domains.add(c['main'])
            unique_domains.update(c['sans'])
            
    total_unique_domains = len(unique_domains)
    
    wildcards = {d for d in covered_active_domains if d.startswith('*.')}
    missing_domains = set()
    for exp in expected_domains:
        if exp in covered_active_domains:
            continue
        parts = exp.split('.')
        is_covered = False
        for i in range(1, len(parts) - 1):
            w = '*.' + '.'.join(parts[i:])
            if w in wildcards:
                is_covered = True
                break
        if not is_covered:
            missing_domains.add(exp)

    missing_count = len(missing_domains)

    missing_domains_details = []
    try:
        from utils.system import get_ssl_status_map, get_domain_ssl_info
        import socket
        from concurrent.futures import ThreadPoolExecutor

        ssl_map = get_ssl_status_map()
        sorted_missing = sorted(list(missing_domains))

        def check_missing(d):
            info = get_domain_ssl_info(d, ssl_map)
            reason = info.get('message', '')
            remediation = info.get('remediation', '')

            if not reason or reason == 'No SSL Certificate in acme.json':
                # NOTE: gethostbyname is a blocking libc call that does not
                # honour Python's socket timeout (a previous attempt to bound
                # it with socket.setdefaulttimeout() mutated process-global
                # state and broke unrelated Docker socket reads). Lookups are
                # bounded by the OS resolver and parallelised in the executor.
                try:
                    ip = socket.gethostbyname(d)
                    reason = "Pending Traefik ACME Request"
                    remediation = f"Domain resolves to IP ({ip}). Click 'Deploy Changes' or perform a Soft Restart to trigger ACME issuance."
                except Exception:
                    reason = "DNS Record Missing / Unresolved (NXDOMAIN)"
                    remediation = "Create an A/AAAA record pointing to this server IP in your DNS provider before requesting SSL."

            return {
                'domain': d,
                'reason': reason,
                'remediation': remediation
            }

        with ThreadPoolExecutor(max_workers=min(len(sorted_missing) or 1, 20)) as executor:
            missing_domains_details = list(executor.map(check_missing, sorted_missing))
    except Exception as e:
        current_app.logger.warning(f"Error fetching ssl_map for certs_view: {e}")
        for d in sorted(list(missing_domains)):
            missing_domains_details.append({
                'domain': d,
                'reason': 'No Certificate Found',
                'remediation': 'Deploy changes to request SSL certificate.'
            })

    return render_template('certs.html', 
                           domain=DOMAIN,
                           certificates=final_certificates,
                           total_certs=total_certs,
                           total_unique_domains=total_unique_domains,
                           missing_count=missing_count,
                           missing_domains=sorted(list(missing_domains)),
                           missing_domains_details=missing_domains_details)

@views_bp.route('/captchas')
@login_required
def captchas_view():
    return render_template('captchas.html', domain=DOMAIN)

@views_bp.route('/whitelist')
@login_required
def whitelist_view():
    cs_enable = os.environ.get('CROWDSEC_ENABLE', 'true').lower() == 'true'
    return render_template('whitelist.html', domain=DOMAIN, crowdsec_enabled=cs_enable)
