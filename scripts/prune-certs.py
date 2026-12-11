import sys
import os

# Check for virtual environment redirection if dependencies are missing
try:
    import tldextract
except ImportError:
    script_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    for venv in ['.venv', 'venv']:
        venv_python = os.path.join(script_dir, venv, 'bin', 'python3')
        if os.path.exists(venv_python):
            if venv_python != sys.executable:
                os.execv(venv_python, [venv_python] + sys.argv)
    print("❌ Error: Missing required dependency 'tldextract'.", file=sys.stderr)
    print("👉 Please run 'make init' to set up the virtual environment.", file=sys.stderr)
    sys.exit(1)

def load_dotenv():
    # Look for .env in current directory or parent directory
    for path in ['.env', '../.env']:
        if os.path.exists(path):
            try:
                with open(path, 'r') as f:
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
                            # Strip quotes if present
                            if (val.startswith('"') and val.endswith('"')) or (val.startswith("'") and val.endswith("'")):
                                val = val[1:-1]
                            if key not in os.environ:
                                os.environ[key] = val
            except Exception:
                pass
            break

load_dotenv()

import json
import csv
import base64
import subprocess
import argparse
from datetime import datetime, timezone

# Shared prune core (also used by the dashboard's Certificates Inspector) so
# the CLI and the UI can never disagree on what counts as a dead certificate.
sys.path.insert(0, os.path.join(
    os.path.dirname(os.path.abspath(__file__)), '..', 'config', 'dashboard'))
from utils.cert_prune import plan_prune, apply_prune  # noqa: E402


def extract_domains_from_cert(cert_b64):
    try:
        cert_pem = base64.b64decode(cert_b64).decode('utf-8')
        cmd = ['openssl', 'x509', '-noout', '-ext', 'subjectAltName']
        process = subprocess.Popen(
            cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
        )
        stdout, _ = process.communicate(input=cert_pem)
        if process.returncode == 0:
            actual_domains = []
            for line in stdout.splitlines():
                line = line.strip()
                if line.startswith('DNS:'):
                    for part in line.split(','):
                        part = part.strip()
                        if part.startswith('DNS:'):
                            actual_domains.append(part[4:].lower())
            return actual_domains
    except Exception:
        pass
    return []

from collections import defaultdict

ACME_FILE = 'config/traefik/acme.json'
DOMAINS_FILE = 'domains.csv'

def get_root_domain(domain):
    extracted = tldextract.extract(domain)
    if extracted.suffix:
        return f"{extracted.domain}.{extracted.suffix}"
    return domain

def load_expected_batch_sets():
    """
    Identifies the exact sets of domains that should be covered by certificates.
    Returns a set of frozensets.
    """
    expected_batch_sets = set()
    csv_raw_domains = []
    
    # 1. Load from domains.csv (Exactly as generate-config.py does)
    if os.path.exists(DOMAINS_FILE):
        try:
            with open(DOMAINS_FILE, 'r') as f:
                lines = [line for line in f if line.strip() and not line.strip().startswith('#')]
                reader = csv.reader(lines, skipinitialspace=True)
                for row in reader:
                    if not row or len(row) < 1: continue
                    domain = row[0].strip().lower()
                    if not domain: continue
                    
                    root = get_root_domain(domain)
                    csv_raw_domains.append({'domain': domain, 'root': root})
                    
                    if len(row) > 3 and row[3].strip():
                        anubis_sub = row[3].strip().lower()
                        csv_raw_domains.append({'domain': f"{anubis_sub}.{root}", 'root': root})
        except Exception as e:
            print(f"❌ Error reading {DOMAINS_FILE}: {e}")
    
    # Group by root and chunk into batches (Matching generate-config.py logic)
    domains_by_root = defaultdict(list)
    for entry in csv_raw_domains:
        domains_by_root[entry['root']].append(entry['domain'])

    batch_size = int(os.getenv('TRAEFIK_TLS_BATCH_SIZE', 30))
    all_valid_domains = set()

    for root_domain, subdomains in domains_by_root.items():
        unique_subs = list(dict.fromkeys(subdomains))
        all_valid_domains.update(unique_subs)
        
        for i in range(0, len(unique_subs), batch_size):
            batch = unique_subs[i:i + batch_size]
            expected_batch_sets.add(frozenset(batch))
            
    # 2. Add System Domains as single-domain batches
    domain_env = os.getenv('DOMAIN', '').lower()
    dash_sub = os.getenv('DASHBOARD_SUBDOMAIN', '').lower()
    
    if domain_env:
        if dash_sub:
            dash_fqdn = f"{dash_sub}.{domain_env}"
            all_valid_domains.add(dash_fqdn)
            expected_batch_sets.add(frozenset([dash_fqdn]))
        else:
            # If no dashboard subdomain, the dashboard is on the bare domain
            all_valid_domains.add(domain_env)
            expected_batch_sets.add(frozenset([domain_env]))
                
    return expected_batch_sets, all_valid_domains

def extract_cert_expiration(cert_b64):
    if not cert_b64:
        return 0
    try:
        der = base64.b64decode(cert_b64)
        import re
        matches = re.findall(b'\x17\x0d([0-9]{12}Z)', der)
        if len(matches) >= 2:
            date_str = matches[1].decode('ascii')
            # notAfter is UTC in X.509; tag it explicitly so .timestamp()
            # does not interpret it in the host's local timezone.
            dt = datetime.strptime(date_str, '%y%m%d%H%M%SZ').replace(tzinfo=timezone.utc)
            return dt.timestamp()
    except Exception:
        pass
    try:
        cert_pem = base64.b64decode(cert_b64).decode('utf-8')
        cmd = ['openssl', 'x509', '-noout', '-enddate']
        process = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        stdout, _ = process.communicate(input=cert_pem)
        if process.returncode == 0 and '=' in stdout:
            date_str = stdout.strip().split('=', 1)[1]
            dt = datetime.strptime(date_str, '%b %d %H:%M:%S %Y GMT').replace(tzinfo=timezone.utc)
            return dt.timestamp()
    except Exception:
        pass
    return 0

def is_traefik_running():
    try:
        res = subprocess.run(
            ['docker', 'ps', '--filter', 'label=com.docker.compose.service=traefik', '--filter', 'status=running', '-q'],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=3
        )
        return bool(res.stdout.strip())
    except Exception:
        return False

def prune_certs(dry_run=True):
    action = "Dry-run pruning" if dry_run else "Pruning"
    print(f"🧹 {action} Certificates in {ACME_FILE}...")

    traefik_running = is_traefik_running()
    if traefik_running:
        print("\n⚠️  WARNING: Traefik is currently RUNNING.")
        print("   Modifying acme.json while Traefik is active will NOT take effect because Traefik")
        print("   will overwrite acme.json with its in-memory cache upon shutdown/restart.")
        print("   👉 Required sequence: 1) 'make stop traefik'  2) 'make certs-prune-force'  3) 'make start traefik'\n")

    if not os.path.exists(ACME_FILE) or os.path.getsize(ACME_FILE) == 0:
        print(f"⚠️  {ACME_FILE} is empty or missing. Nothing to prune.")
        return True

    try:
        with open(ACME_FILE, 'r') as f:
            acme_data = json.load(f)
    except Exception as e:
        print(f"❌ Error parsing {ACME_FILE}: {e}")
        return False

    expected_batch_sets, all_valid_domains = load_expected_batch_sets()
    if not expected_batch_sets:
        print("❌ No expected domains or batches found. Aborting.")
        return False

    print(f"✅ Calculated {len(expected_batch_sets)} expected certificate configurations.")

    # Classification is shared with the dashboard's Certificates Inspector:
    # expired, obsolete, or superseded certificates get removed here.
    new_acme_data, removals = plan_prune(
        acme_data,
        all_valid_domains,
        expiration_extractor=extract_cert_expiration,
        domain_extractor=extract_domains_from_cert,
    )

    for r in removals:
        print(f"   🗑️  Removing: {r['main']} (Reason: {r['reason']})")

    if not removals:
        print("\n✨ All certificates are 100% active. acme.json is already clean.")
        return True

    kept_count = sum(
        len(r['Certificates'])
        for r in new_acme_data.values()
        if isinstance(r, dict) and isinstance(r.get('Certificates'), list)
    )
    print("\n📊 PRUNE SUMMARY:")
    print(f"   - Kept active certificates:   {kept_count}")
    print(f"   - Removed dirty certificates: {len(removals)}")

    if dry_run:
        print("\n⚠️  DRY RUN: No changes were written to disk.")
        print("👉 Run 'make certs-prune-force' to apply changes.")
        return True

    try:
        backup_path = apply_prune(ACME_FILE, new_acme_data)
        print(f"📦 Backup created: {backup_path}")
        print("✅ Successfully updated acme.json")
    except Exception as e:
        print(f"❌ Error writing {ACME_FILE}: {e}")
        return False

    if is_traefik_running():
        print("⚠️  REMINDER: Traefik is currently RUNNING. These changes will be overwritten when Traefik restarts!")
        print("👉 You must STOP Traefik ('make stop traefik'), run 'make certs-prune-force', and then START Traefik ('make start traefik').")
    else:
        print("👉 Start Traefik to apply changes: 'make start traefik'")
    return True


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Prune Traefik acme.json of unused certificates.")
    parser.add_argument("--force", action="store_true", help="Actually apply the changes (default is dry-run)")
    args = parser.parse_args()
    
    # We need environment variables for load_expected_domains
    # If they are not set, we might delete too much.
    # The Makefile loads .env, so if run via make it should be fine.
    
    ok = prune_certs(dry_run=not args.force)
    sys.exit(0 if ok else 1)
