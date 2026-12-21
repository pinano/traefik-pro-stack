"""Certificate store pruning — single source of truth shared by both
frontends:

- scripts/prune-certs.py (CLI: make certs-prune / certs-prune-force)
- the Certs Manager API (POST /dm-api/certs-prune)

The module is deliberately free of I/O assumptions: plan_prune() is pure and
apply_prune() only touches the file it is handed. Callers provide the
expiration/domain extractors, so neither frontend needs the other's
dependencies (openssl CLI, tldextract, Docker).
"""

import glob
import json
import os
import shutil
import tempfile
from datetime import datetime

SUPERSEDED_REASON = 'Superseded by newer certificate'


def covers_any_valid_subdomain(cert_doms, valid_domains):
    """True if any wildcard domain in cert_doms covers at least one valid
    domain (e.g. '*.foo.com' covers 'anon.foo.com'). Wildcard certificates
    never literally intersect the valid-domain set, so without this check
    they would be classified as obsolete and deleted while still needed.
    """
    for d in cert_doms:
        if d.startswith('*.'):
            base = d[2:]
            if any(v.endswith('.' + base) for v in valid_domains):
                return True
    return False


def cert_scope_domains(csv_rows, domain, dash_subdomain, get_root_domain_fn):
    """Return the set of domains considered 'in use' for certificate
    decisions: enabled domains.csv rows (+ their anubis subdomains) plus the
    dashboard's own FQDN. Both the Certs Manager view and the pruner must agree
    on this set, so it is computed in exactly one place.
    """
    domains = set()
    for row in csv_rows:
        if not row.get('enabled', True):
            continue
        d = (row.get('domain') or '').strip().lower()
        if not d:
            continue
        domains.add(d)
        anubis = (row.get('anubis_subdomain') or '').strip()
        if anubis:
            domains.add(f"{anubis}.{get_root_domain_fn(d)}".lower())
    if domain:
        dash_fqdn = f"{dash_subdomain}.{domain}" if dash_subdomain else domain
        domains.add(dash_fqdn.strip().lower())
    return domains


def plan_prune(acme_data, valid_domains, expiration_extractor,
               now_ts=None, domain_extractor=None):
    """Classify every certificate in acme_data against the valid domains.

    Returns (new_acme_data, removals): the pruned acme.json structure ready
    to write, and a list of {resolver, main, domains, reason, exp_ts} dicts
    describing every certificate that must go, in the order the removal
    should be reported (newest valid first within each resolver).

    The three checks mirror the Certs Manager view's classification:
      1. expired   — notAfter <= now
      2. obsolete  — no domain left in domains.csv
      3. superseded— every domain already covered by a newer certificate
    """
    if now_ts is None:
        now_ts = datetime.now().timestamp()
    valid = {d.lower() for d in valid_domains}

    new_acme_data = {}
    removals = []

    for resolver_name, resolver_data in acme_data.items():
        if not isinstance(resolver_data, dict) or not isinstance(resolver_data.get('Certificates'), list):
            new_acme_data[resolver_name] = resolver_data
            continue
        if not resolver_data['Certificates']:
            new_acme_data[resolver_name] = resolver_data
            continue

        processed = []
        for cert in resolver_data['Certificates']:
            main = (cert.get('domain', {}) or {}).get('main', '').lower()
            sans = [s.lower() for s in cert.get('domain', {}).get('sans', [])]
            cert_b64 = cert.get('certificate', '')
            actual = None
            if domain_extractor:
                try:
                    actual = domain_extractor(cert_b64)
                except Exception:
                    actual = None
            if actual:
                all_doms = set(actual)
                if main not in actual:
                    main = actual[0]
            else:
                all_doms = ({main} if main else set()) | set(sans)

            try:
                exp_ts = expiration_extractor(cert_b64) or 0
            except Exception:
                exp_ts = 0
            processed.append({'raw': cert, 'main': main, 'domains': all_doms, 'exp_ts': exp_ts})

        processed.sort(key=lambda x: x['exp_ts'], reverse=True)

        kept = []
        covered = set()
        for item in processed:
            doms = item['domains']
            exp_ts = item['exp_ts']

            # Check 1: Expired?
            if exp_ts > 0 and exp_ts <= now_ts:
                removals.append({
                    'resolver': resolver_name,
                    'main': item['main'],
                    'domains': sorted(doms),
                    'reason': f"Expired on {datetime.fromtimestamp(exp_ts).strftime('%Y-%m-%d')}",
                    'exp_ts': exp_ts,
                })
                continue

            # Check 2: Obsolete (no domain left in domains.csv)? Wildcard
            # certificates stay alive while they still cover at least one
            # valid subdomain.
            if not doms.intersection(valid) and not covers_any_valid_subdomain(doms, valid):
                unknown = sorted(doms - valid)
                reason = f"Obsolete domains: {', '.join(unknown[:3])}" if unknown else "Obsolete (Not in domains.csv)"
                removals.append({
                    'resolver': resolver_name,
                    'main': item['main'],
                    'domains': sorted(doms),
                    'reason': reason,
                    'exp_ts': exp_ts,
                })
                continue

            # Check 3: Superseded by a newer certificate?
            if doms.issubset(covered):
                removals.append({
                    'resolver': resolver_name,
                    'main': item['main'],
                    'domains': sorted(doms),
                    'reason': SUPERSEDED_REASON,
                    'exp_ts': exp_ts,
                })
                continue

            kept.append(item['raw'])
            covered.update(doms)

        new_acme_data[resolver_name] = dict(resolver_data, Certificates=kept)

    return new_acme_data, removals


def apply_prune(acme_path, new_acme_data):
    """Persist the pruned acme.json safely.

    Always leaves a timestamped backup next to the original, writes
    atomically (temp file + rename) and restores the 600 permissions
    Traefik requires. Returns the backup path.
    """
    backup_path = f"{acme_path}.{datetime.now().strftime('%Y%m%d%H%M%S')}.bak"
    shutil.copy2(acme_path, backup_path)

    target_dir = os.path.dirname(acme_path) or '.'
    fd, tmp_path = tempfile.mkstemp(dir=target_dir, suffix='.tmp')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump(new_acme_data, f, indent=2)
            f.flush()
            # Traefik may be stopped right after this: a power loss before
            # the data hits disk would leave a truncated store.
            os.fsync(f.fileno())
        os.replace(tmp_path, acme_path)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise
    os.chmod(acme_path, 0o600)
    _prune_old_backups(acme_path)
    return backup_path


def _prune_old_backups(acme_path, keep=10):
    """Keep only the newest `keep` timestamped acme.json backups."""
    backups = sorted(glob.glob(f"{acme_path}.*.bak"))
    for old in backups[:-keep]:
        try:
            os.unlink(old)
        except OSError:
            pass
