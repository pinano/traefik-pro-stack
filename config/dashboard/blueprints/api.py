import os
import re
import time
import json
import fcntl
import threading
import ipaddress
import tempfile
import subprocess
import requests
import logging
from concurrent.futures import ThreadPoolExecutor, as_completed
from flask import Blueprint, request, jsonify, Response
from blueprints.auth import login_required
from extensions import limiter
from config import BASE_DIR, GENERATE_CONFIG_SCRIPT, RESTART_INTERNAL_SCRIPT, WHITELIST_SCRIPT, DASHBOARD_SUBDOMAIN, DOMAIN, TRAEFIK_ACME_ENV_TYPE, ACME_FILE
from utils.system import get_subprocess_env, build_compose_env, get_external_services, resolve_domain, check_host_file, is_localhost_domain, get_ssl_status_map, redact_secrets, is_traefik_running, restart_traefik_container, sync_app_networks
from utils.csv_manager import (
    read_csv, write_csv, read_captcha_csv, write_captcha_csv,
    validate_captcha_data, get_root_domain, get_domain_data_error,
    BUILTIN_WHITELIST_ENTRIES, validate_whitelist_entry, sanitize_whitelist_comment,
    read_whitelist_csv, write_whitelist_csv, read_env_whitelist, is_ip_covered_by_entries, is_covered_by_builtin,
)
from utils.csv_manager import TURNSTILE_SITE_KEY_RE, TURNSTILE_SECRET_KEY_RE, HCAPTCHA_SITE_KEY_RE, HCAPTCHA_SECRET_KEY_RE, RECAPTCHA_KEY_RE

log = logging.getLogger(__name__)

api_bp = Blueprint('api', __name__)

def verify_secret_key_online(provider, secret_key):
    endpoints = {
        'turnstile': 'https://challenges.cloudflare.com/turnstile/v0/siteverify',
        'hcaptcha': 'https://api.hcaptcha.com/siteverify',
        'recaptcha': 'https://www.google.com/recaptcha/api/siteverify'
    }
    url = endpoints.get(provider.lower())
    if not url:
        return False, "Unknown provider"
    try:
        res = requests.post(url, data={'secret': secret_key, 'response': 'dummy_response_token'}, timeout=4)
        if res.status_code != 200:
            if res.status_code == 400 and provider.lower() == 'turnstile':
                try:
                    res_json = res.json()
                    error_codes = res_json.get('error-codes', [])
                    if 'invalid-input-secret' in error_codes:
                        return False, "Invalid secret key (rejected by Cloudflare)"
                except Exception:
                    pass
            return None, f"Provider API responded with HTTP status {res.status_code}"
            
        res_json = res.json()
        error_codes = res_json.get('error-codes', [])
        if 'invalid-input-secret' in error_codes:
            return False, f"Invalid secret key (rejected by {provider})"
            
        return True, None
    except requests.Timeout:
        return None, "Connection timed out while contacting the provider"
    except Exception as e:
        return None, f"Connection error: {str(e)}"


@api_bp.route('/dm-api/domains', methods=['GET', 'POST'])
@login_required
def api_domains():
    if request.method == 'GET':
        csv_data = read_csv()
        dashboard_domain = f"{DASHBOARD_SUBDOMAIN}.{DOMAIN}".lower()
        
        dashboard_entry = None
        for entry in csv_data:
            if entry.get('service_name', '').lower() == 'dashboard':
                dashboard_entry = entry
                break
                
        if dashboard_entry:
            if dashboard_entry.get('domain', '').lower() != dashboard_domain:
                log.info(f"Auto-migrating dashboard domain in CSV from '{dashboard_entry['domain']}' to '{dashboard_domain}'")
                dashboard_entry['domain'] = dashboard_domain
        else:
            dashboard_anubis_sub = os.environ.get('DASHBOARD_ANUBIS_SUBDOMAIN', '').strip().lower()
            csv_data.append({
                'domain': dashboard_domain,
                'redirection': '',
                'service_name': 'dashboard',
                'anubis_subdomain': dashboard_anubis_sub,
                'rate': '',
                'burst': '',
                'concurrency': '',
                'enabled': True
            })

        return jsonify(csv_data)

    if request.method == 'POST':
        data = request.json
        if not isinstance(data, list):
            return jsonify({'status': 'error', 'message': 'Expected a JSON array'}), 400

        seen_domains = {}
        duplicates = []
        for entry in data:
            if not isinstance(entry, dict) or not entry.get('enabled', True):
                continue
            domain = entry.get('domain', '').strip().lower()
            if not domain:
                continue
            if domain in seen_domains:
                if domain not in duplicates:
                    duplicates.append(domain)
            seen_domains[domain] = True

        if duplicates:
            return jsonify({
                'status': 'error',
                'message': f'Duplicate domains found: {", ".join(duplicates)}',
                'duplicates': duplicates
            }), 400

        # Row-level validation: reject the whole payload if any entry is
        # structurally invalid. write_csv() silently skips invalid rows, so
        # without this check a bad field (e.g. a rate of "60/m") would drop
        # the row from domains.csv while the UI reported success.
        errors = []
        for entry in data:
            if not isinstance(entry, dict):
                errors.append("[Invalid] Each entry must be an object.")
                continue
            err_msg = get_domain_data_error(entry)
            if err_msg:
                label = entry.get('domain', '').strip() or 'Empty'
                errors.append(f"[{label}] {err_msg}")

        if errors:
            return jsonify({
                'status': 'error',
                'message': 'Domain validation failed.',
                'errors': errors
            }), 400

        # Serialize read-modify-write against concurrent saves and config
        # regeneration (restart-internal.sh holds this lock while it reads
        # domains.csv to rebuild the Traefik dynamic config).
        lock_fd = _acquire_restart_lock(timeout_sec=5.0)
        if lock_fd is None:
            return jsonify({
                'status': 'error',
                'message': 'Another configuration reload is already in progress. Please try again in a few seconds.',
            }), 409

        try:
            current_data = read_csv()
            incoming_map = {}
            for entry in data:
                d = entry.get('domain', '').strip().lower()
                if d:
                    incoming_map[d] = entry

            final_list = []
            processed_domains = set()

            for existing_entry in current_data:
                d_existing = existing_entry.get('domain', '').strip().lower()
                if d_existing in incoming_map:
                    final_list.append(incoming_map[d_existing])
                    processed_domains.add(d_existing)

            for entry in data:
                d = entry.get('domain', '').strip().lower()
                if d and d not in processed_domains:
                    final_list.append(entry)
                    processed_domains.add(d)

            write_csv(final_list)
        except Exception as e:
            log.error("Failed to write domains.csv: %s", e)
            return jsonify({'status': 'error', 'message': 'Failed to save changes to disk. Check server logs.'}), 500
        finally:
            try:
                fcntl.flock(lock_fd.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            lock_fd.close()
        return jsonify({'status': 'success'})

@api_bp.route('/dm-api/captchas', methods=['GET', 'POST'])
@login_required
def api_captchas():
    if request.method == 'GET':
        return jsonify(read_captcha_csv())
    
    if request.method == 'POST':
        data = request.json
        if not isinstance(data, list):
            return jsonify({'status': 'error', 'message': 'Expected a JSON array'}), 400

        seen_domains = {}
        duplicates = []
        for entry in data:
            if not entry.get('enabled', True):
                continue
            domain = entry.get('root_domain', '').strip().lower()
            if not domain:
                continue
            if domain in seen_domains:
                if domain not in duplicates:
                    duplicates.append(domain)
            seen_domains[domain] = True

        if duplicates:
            return jsonify({
                'status': 'error',
                'message': f'Duplicate root domains found: {", ".join(duplicates)}',
                'duplicates': duplicates
            }), 400

        try:
            domains_data = read_csv()
            active_root_domains = {get_root_domain(d['domain']).lower() for d in domains_data if d.get('enabled', True) and d.get('domain')}
            active_root_domains.add(get_root_domain(DOMAIN).lower())
        except Exception as e:
            log.error("Failed to read domains.csv during captcha validation: %s", e)
            active_root_domains = set()

        # Only verify secret keys online when they (or their provider) actually
        # changed: re-verifying unchanged keys on every save adds latency and
        # spams the provider APIs with dummy-token requests.
        try:
            prev_keys = {
                e['root_domain']: (e.get('provider', ''), e.get('secret_key', ''))
                for e in read_captcha_csv()
            }
        except Exception as e:
            log.error("Failed to read captcha_keys.csv before verification: %s", e)
            prev_keys = {}

        errors = []
        warnings = []
        entries_to_verify = []

        for entry in data:
            domain = entry.get('root_domain', '').strip().lower()

            domain_pattern = re.compile(r'^[a-zA-Z0-9][-a-zA-Z0-9\.]*\.[a-zA-Z0-9][-a-zA-Z0-9]*[a-zA-Z0-9]$')
            if not domain or not domain_pattern.match(domain):
                errors.append(f"[{domain or 'Empty'}] The domain is invalid or empty.")
                continue

            if not entry.get('enabled', True):
                continue

            provider = entry.get('provider', '').strip().lower()
            site_key = entry.get('site_key', '').strip()
            secret_key = entry.get('secret_key', '').strip()

            has_structural_error = False

            if not validate_captcha_data(entry):
                errors.append(f"[{domain}] Site Key or Secret Key is missing.")
                has_structural_error = True
                continue

            if domain not in active_root_domains:
                errors.append(f"[{domain}] The domain is not configured as active in domains.csv.")
                has_structural_error = True

            if provider == 'turnstile':
                if not TURNSTILE_SITE_KEY_RE.match(site_key):
                    errors.append(f"[{domain}] Invalid Site Key format for Turnstile (must start with 0x4 and be 18-33 characters).")
                    has_structural_error = True
                if not TURNSTILE_SECRET_KEY_RE.match(secret_key):
                    errors.append(f"[{domain}] Invalid Secret Key format for Turnstile (must start with 0x4 and be 33-53 characters).")
                    has_structural_error = True
            elif provider == 'hcaptcha':
                if not HCAPTCHA_SITE_KEY_RE.match(site_key):
                    errors.append(f"[{domain}] hCaptcha Site Key must be a valid UUID format.")
                    has_structural_error = True
                if not HCAPTCHA_SECRET_KEY_RE.match(secret_key):
                    errors.append(f"[{domain}] hCaptcha Secret Key must be a UUID or start with 0x and be 40 hexadecimal characters.")
                    has_structural_error = True
            elif provider == 'recaptcha':
                if not RECAPTCHA_KEY_RE.match(site_key):
                    errors.append(f"[{domain}] Invalid Site Key format for reCAPTCHA.")
                    has_structural_error = True
                if not RECAPTCHA_KEY_RE.match(secret_key):
                    errors.append(f"[{domain}] Invalid Secret Key format for reCAPTCHA.")
                    has_structural_error = True

            if not has_structural_error and prev_keys.get(domain) != (provider, secret_key):
                entries_to_verify.append((domain, provider, secret_key))

        if entries_to_verify:
            with ThreadPoolExecutor(max_workers=5) as executor:
                futures = {
                    executor.submit(verify_secret_key_online, provider, sec): (dom, provider)
                    for dom, provider, sec in entries_to_verify
                }
                for future in as_completed(futures):
                    dom, prov = futures[future]
                    try:
                        is_valid, err_msg = future.result()
                        if is_valid is False:
                            errors.append(f"[{dom}] Secret key error for {prov}: {err_msg}")
                        elif is_valid is None:
                            warnings.append(f"[{dom}] Could not verify {prov} secret key online: {err_msg}")
                    except Exception as e:
                        warnings.append(f"[{dom}] Error verifying {prov} secret key: {str(e)}")

        if errors:
            return jsonify({
                'status': 'error',
                'message': 'CAPTCHA key validation failed.',
                'errors': errors
            }), 400

        lock_fd = _acquire_restart_lock(timeout_sec=5.0)
        if lock_fd is None:
            return jsonify({'status': 'error', 'message': 'Another configuration reload is already in progress. Please try again in a few seconds.'}), 409
        try:
            write_captcha_csv(data)
        finally:
            _release_restart_lock(lock_fd)
        return jsonify({
            'status': 'success',
            'warnings': warnings
        })

def _get_python_cmd():
    for candidate in ['.venv/bin/python3', 'venv/bin/python3', 'python3']:
        if candidate.startswith('python') or os.path.isfile(os.path.join(BASE_DIR, candidate)):
            return candidate if candidate.startswith('python') else os.path.join(BASE_DIR, candidate)
    return 'python3'

# Ordered candidates for the cross-process lock file: the first location
# that can be opened wins. Tests monkeypatch this to point at tmp_path.
_LOCK_FILE_CANDIDATES = [
    '/run/lock/stack-restart.lock',
    os.path.join(tempfile.gettempdir(), 'stack-restart.lock'),
]


def _acquire_restart_lock(timeout_sec=5.0):
    lock_fd = None
    for path in _LOCK_FILE_CANDIDATES:
        try:
            lock_dir = os.path.dirname(path)
            if lock_dir:
                os.makedirs(lock_dir, exist_ok=True)
            try:
                # fs.protected_regular=2 (Debian 13) denies O_CREAT on an
                # existing foreign-owned file in a sticky world-writable dir
                # (/run/lock) even for root; flock(2) only needs a valid
                # descriptor, so fall back to read-only instead of letting
                # the candidate be skipped.
                lock_fd = open(path, 'a+')
            except PermissionError:
                lock_fd = open(path, 'r')
            break
        except OSError:
            lock_fd = None
            continue
    if lock_fd is None:
        return None

    deadline = time.monotonic() + timeout_sec
    while True:
        try:
            fcntl.flock(lock_fd.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return lock_fd
        except BlockingIOError:
            if time.monotonic() >= deadline:
                lock_fd.close()
                return None
            time.sleep(0.2)
        except OSError:
            lock_fd.close()
            return None

def _whitelist_equivalence_key(canonical_ip):
    return str(ipaddress.ip_network(canonical_ip, strict=False))

@api_bp.route('/dm-api/whitelist', methods=['GET', 'POST'])
@login_required
def api_whitelist():
    env_entries = read_env_whitelist()
    builtin_entries = BUILTIN_WHITELIST_ENTRIES
    client_ip = (request.remote_addr or '').strip()
    crowdsec_enabled = os.environ.get('CROWDSEC_ENABLED', 'true').lower() == 'true'

    if request.method == 'GET':
        entries = read_whitelist_csv()
        readonly_list = [b['ip'] for b in builtin_entries] + [e['ip'] for e in env_entries]
        covered_list = readonly_list + [e['ip'] for e in entries if e.get('enabled', True)]
        return jsonify({
            'entries': entries,
            'env_entries': env_entries,
            'builtin_entries': builtin_entries,
            'client_ip': client_ip,
            'client_ip_covered': is_ip_covered_by_entries(client_ip, covered_list),
            'client_ip_covered_readonly': is_ip_covered_by_entries(client_ip, readonly_list),
            'crowdsec_enabled': crowdsec_enabled,
        })

    body = request.get_json(silent=True)
    if isinstance(body, dict) and 'entries' in body:
        data = body['entries']
    elif isinstance(body, list):
        data = body
    else:
        return jsonify({'status': 'error', 'message': 'Invalid request payload.'}), 400

    if not isinstance(data, list):
        return jsonify({'status': 'error', 'message': 'Invalid entries list.'}), 400

    env_keys = set()
    for e in env_entries:
        canon, err = validate_whitelist_entry(e['ip'], enforce_min_prefix=False)
        if not err:
            env_keys.add(_whitelist_equivalence_key(canon))

    existing_csv_keys = {
        _whitelist_equivalence_key(e['ip'])
        for e in read_whitelist_csv()
    }

    errors = []
    canonical_entries = []
    seen_keys = set()

    for row in data:
        if not isinstance(row, dict):
            errors.append("[Invalid] Each entry must be an object.")
            continue
        raw_ip = str(row.get('ip', '') or '').strip()
        label = raw_ip or 'Empty'
        comment = sanitize_whitelist_comment(row.get('comment', ''))
        enabled = bool(row.get('enabled', True))

        # Parse and reject malformed / '/0' entries first, then apply minimum prefix
        # guardrails to all new or modified entries (while preserving pre-existing CLI CIDRs).
        canonical, err_msg = validate_whitelist_entry(raw_ip, enforce_min_prefix=False)
        if err_msg:
            errors.append(f"[{label}] {err_msg}")
            continue

        eq_key = _whitelist_equivalence_key(canonical)
        if eq_key not in existing_csv_keys:
            canonical, err_msg = validate_whitelist_entry(raw_ip, enforce_min_prefix=True)
            if err_msg:
                errors.append(f"[{label}] {err_msg}")
                continue

        if is_covered_by_builtin(canonical):
            errors.append(f"[{label}] Already covered by built-in internal ranges.")
            continue
        if eq_key in env_keys:
            errors.append(f"[{label}] Already defined in .env (CROWDSEC_WHITELIST_IPS).")
            continue
        if eq_key in seen_keys:
            errors.append(f"[{label}] Duplicate IP or CIDR entry.")
            continue

        seen_keys.add(eq_key)
        canonical_entries.append({
            'ip': canonical,
            'comment': comment,
            'enabled': enabled,
        })

    if errors:
        return jsonify({
            'status': 'error',
            'message': 'Whitelist validation failed.',
            'errors': errors,
        }), 400

    lock_fd = _acquire_restart_lock(timeout_sec=5.0)
    if lock_fd is None:
        return jsonify({
            'status': 'error',
            'message': 'Another configuration reload is already in progress. Please try again in a few seconds.',
        }), 409

    warnings = []
    try:
        prev_enabled = {e['ip'] for e in read_whitelist_csv() if e.get('enabled', True)}
        newly_added = [e['ip'] for e in canonical_entries if e['enabled'] and e['ip'] not in prev_enabled]

        write_whitelist_csv(canonical_entries)

        python_cmd = _get_python_cmd()
        apply_env = build_compose_env()
        cmd = [python_cmd, WHITELIST_SCRIPT, 'sync', '--apply']
        if newly_added:
            cmd.extend(['--added', ','.join(newly_added)])

        proc = subprocess.run(
            cmd,
            cwd=BASE_DIR,
            env=apply_env,
            capture_output=True,
            text=True,
            timeout=90,
        )
        combined_out = redact_secrets(
            "\n".join(p for p in (proc.stdout, proc.stderr) if p).strip(),
            apply_env,
        )
        if proc.returncode != 0:
            detail = combined_out or f'sync --apply exited with code {proc.returncode}'
            return jsonify({
                'status': 'error',
                'message': 'Whitelist saved to disk, but live apply failed.',
                'errors': [detail],
            }), 500

        for line in combined_out.splitlines():
            stripped = line.strip()
            if '⚠️' in stripped or 'warning:' in stripped.lower():
                warnings.append(stripped)
    except subprocess.TimeoutExpired:
        return jsonify({
            'status': 'error',
            'message': 'Whitelist saved to disk, but live apply timed out.',
        }), 500
    except Exception as e:
        log.error("Failed to save/apply whitelist: %s", e)
        return jsonify({
            'status': 'error',
            'message': f'Failed to apply whitelist: {str(e)}',
        }), 500
    finally:
        try:
            fcntl.flock(lock_fd.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        lock_fd.close()

    readonly_list = [b['ip'] for b in builtin_entries] + [e['ip'] for e in env_entries]
    covered_list = readonly_list + [e['ip'] for e in canonical_entries if e['enabled']]
    return jsonify({
        'status': 'success',
        'message': 'Whitelist saved and applied.',
        'entries': canonical_entries,
        'warnings': warnings,
        'client_ip_covered': is_ip_covered_by_entries(client_ip, covered_list),
        'client_ip_covered_readonly': is_ip_covered_by_entries(client_ip, readonly_list),
    })

def _release_restart_lock(lock_fd):
    try:
        fcntl.flock(lock_fd.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass
    lock_fd.close()


def _restart_traefik_and_release(lock_fd):
    """Background task for the safe prune: restart Traefik so it loads the
    pruned acme.json from disk, then release the restart lock. The Docker
    daemon owns the stop+start cycle, so Traefik comes back up even if this
    thread dies mid-request.
    """
    try:
        time.sleep(0.5)  # let the prune response reach the browser first
        if restart_traefik_container():
            log.info("Safe prune: Traefik restarted and is loading the pruned store")
        else:
            log.error("Safe prune: Traefik restart failed — the running Traefik may resurrect the pruned certificates on its next store write")
    finally:
        _release_restart_lock(lock_fd)


@api_bp.route('/dm-api/certs-prune', methods=['POST'])
@login_required
def api_certs_prune():
    """Preview (dry_run) or remove dead certificates from acme.json.

    Classification is shared with scripts/prune-certs.py via
    utils/cert_prune.py, so the UI can only ever remove what the CLI
    would remove: expired, obsolete, or superseded certificates.
    """
    body = request.get_json(silent=True)
    dry_run = bool(body.get('dry_run', True)) if isinstance(body, dict) else True
    safe = bool(body.get('safe', False)) if isinstance(body, dict) else False

    # NOTE: lazy imports — the legacy unit suite (tests/unit) loads this file
    # with a synthetic 'utils' package stub; heavy submodule imports must not
    # run at module import time.
    from utils.certs_manager import parse_certificate_data
    from utils.cert_prune import plan_prune, apply_prune, cert_scope_domains

    if not os.path.exists(ACME_FILE) or os.path.getsize(ACME_FILE) == 0:
        return jsonify({'status': 'error', 'message': 'acme.json is missing or empty. Nothing to prune.'}), 400

    try:
        with open(ACME_FILE, 'r') as f:
            acme_data = json.load(f)
    except Exception as e:
        log.error(f"Error loading acme.json for prune: {e}")
        return jsonify({'status': 'error', 'message': 'acme.json could not be parsed.'}), 500

    parsed_cache = {}

    def _parsed(cert_b64):
        if cert_b64 not in parsed_cache:
            parsed_cache[cert_b64] = parse_certificate_data(cert_b64)
        return parsed_cache[cert_b64]

    def expiration_ts(cert_b64):
        return _parsed(cert_b64).get('expiration_timestamp', 0)

    def domains_ts(cert_b64):
        # Actual certificate contents (CN + SANs), matching what the CLI
        # pruner uses — the acme.json metadata can be stale or wrong.
        info = _parsed(cert_b64)
        main = (info.get('cn') or '').lower()
        sans = [s.lower() for s in info.get('sans', [])]
        return sorted({main} | set(sans)) if main else sorted(set(sans))

    valid_domains = cert_scope_domains(
        read_csv(), DOMAIN, DASHBOARD_SUBDOMAIN, get_root_domain)
    new_acme_data, removals = plan_prune(
        acme_data, valid_domains, expiration_extractor=expiration_ts,
        domain_extractor=domains_ts)

    traefik_running = is_traefik_running()

    if dry_run:
        return jsonify({
            'status': 'preview',
            'removals': removals,
            'traefik_running': traefik_running,
        })

    lock_fd = _acquire_restart_lock(timeout_sec=5.0)
    if lock_fd is None:
        return jsonify({'status': 'error', 'message': 'Another configuration reload is already in progress. Please try again in a few seconds.'}), 409

    try:
        # Re-read and re-plan under the lock: Traefik may have persisted a
        # renewed certificate between the preview and this call — applying
        # the stale snapshot would silently delete the renewed cert.
        with open(ACME_FILE, 'r') as f:
            acme_data = json.load(f)
        new_acme_data, removals = plan_prune(
            acme_data, valid_domains, expiration_extractor=expiration_ts,
            domain_extractor=domains_ts)
        if not removals:
            _release_restart_lock(lock_fd)
            return jsonify({'status': 'success', 'removals': [], 'message': 'acme.json is already clean. Nothing to prune.'})
        backup_path = apply_prune(ACME_FILE, new_acme_data)
    except Exception as e:
        _release_restart_lock(lock_fd)
        log.error(f"Failed to prune acme.json: {e}")
        return jsonify({'status': 'error', 'message': f'Failed to prune acme.json: {e}'}), 500

    # Safe mode: hand the lock over to a background thread that restarts
    # Traefik so it loads the pruned store. Traefik going down also cuts this
    # response's route, so the browser polls the dashboard until it returns.
    traefik_restarting = False
    if safe and traefik_running:
        threading.Thread(target=_restart_traefik_and_release, args=(lock_fd,), daemon=True).start()
        traefik_restarting = True
    else:
        _release_restart_lock(lock_fd)

    message = 'Certificates pruned successfully.'
    if traefik_restarting:
        message = 'Certificates pruned. Traefik is restarting to load the pruned store — expect a few seconds of downtime for all routes.'
    elif traefik_running:
        message += ' WARNING: Traefik is running and may overwrite these changes with its in-memory store. For a guaranteed purge, stop Traefik before pruning.'
    return jsonify({
        'status': 'success',
        'removals': removals,
        'backup_path': backup_path,
        'traefik_running': traefik_running,
        'traefik_restarting': traefik_restarting,
        'message': message,
    })

@api_bp.route('/dm-api/services', methods=['GET'])
@login_required
def api_services():
    try:
        final_list = get_external_services()
        return jsonify(final_list)
    except Exception as e:
        log.error(f"Error getting external services: {e}")
        return jsonify([])

def _resolve_for_check(target, expected_ip):
    if TRAEFIK_ACME_ENV_TYPE == 'local' and is_localhost_domain(target):
        return expected_ip
    resolved = resolve_domain(target)
    if not resolved and TRAEFIK_ACME_ENV_TYPE == 'local' and check_host_file(target):
        return expected_ip
    return resolved

def _resolve_expected_ip():
    host_domain = f"{DASHBOARD_SUBDOMAIN}.{DOMAIN}"
    if TRAEFIK_ACME_ENV_TYPE == 'local' and is_localhost_domain(host_domain):
        return '127.0.0.1', None
    expected_ip = resolve_domain(host_domain)
    if not expected_ip:
        if TRAEFIK_ACME_ENV_TYPE == 'local':
            if check_host_file(host_domain):
                return '127.0.0.1', None
            return None, {'status': 'error', 'message': f'Could not resolve host domain ({host_domain}) locally or in /etc/hosts'}
        return None, {'status': 'error', 'message': f'Could not resolve host domain ({host_domain})'}
    return expected_ip, None

def _check_single_domain(entry, expected_ip, services, known_domains=None):
    domain_to_check = entry.get('domain', '').strip()
    redirection_to_check = entry.get('redirection', '').strip()
    service_to_check = entry.get('service_name', '').strip()
    anubis_subdomain = entry.get('anubis_subdomain', '').strip()

    result = {
        'status': 'match',
        'domain': {'status': 'match'},
        'redirection': {'status': 'skipped'},
        'service': {'status': 'found'},
        'anubis': {'status': 'skipped'},
    }

    if not domain_to_check:
        result['domain'] = {'status': 'error', 'message': 'Empty domain'}
        result['status'] = 'mismatch'
    else:
        actual_ip = _resolve_for_check(domain_to_check, expected_ip)
        if not actual_ip:
            result['domain'] = {'status': 'error', 'message': 'Resolution failed'}
            result['status'] = 'mismatch'
        elif actual_ip != expected_ip:
            result['domain'] = {'status': 'mismatch', 'expected': expected_ip, 'actual': actual_ip}
            result['status'] = 'mismatch'

    if redirection_to_check:
        if known_domains is not None and redirection_to_check.lower() not in known_domains:
            # External target (not a domain of this stack): comparing its IP
            # against this host would flag a permanent false mismatch. Only
            # require the name to resolve so dead targets are still caught.
            if _resolve_for_check(redirection_to_check, expected_ip):
                result['redirection'] = {'status': 'skipped', 'message': 'External target'}
            else:
                result['redirection'] = {'status': 'error', 'message': 'Resolution failed'}
                result['status'] = 'mismatch'
        else:
            redir_ip = _resolve_for_check(redirection_to_check, expected_ip)
            if not redir_ip:
                result['redirection'] = {'status': 'error', 'message': 'Resolution failed'}
                result['status'] = 'mismatch'
            elif redir_ip != expected_ip:
                result['redirection'] = {'status': 'mismatch', 'expected': expected_ip, 'actual': redir_ip}
                result['status'] = 'mismatch'
            else:
                result['redirection']['status'] = 'match'

    if anubis_subdomain and domain_to_check:
        root_domain = get_root_domain(domain_to_check)
        if root_domain:
            anubis_full_domain = f"{anubis_subdomain}.{root_domain}"
            anubis_ip = _resolve_for_check(anubis_full_domain, expected_ip)
            if not anubis_ip:
                result['anubis'] = {'status': 'error', 'message': f'Resolution failed for {anubis_full_domain}'}
                result['status'] = 'mismatch'
            elif anubis_ip != expected_ip:
                result['anubis'] = {'status': 'mismatch', 'expected': expected_ip, 'actual': anubis_ip}
                result['status'] = 'mismatch'
            else:
                result['anubis']['status'] = 'match'
        else:
            result['anubis'] = {'status': 'error', 'message': 'Invalid domain for Anubis check'}
            result['status'] = 'mismatch'

    if service_to_check:
        if service_to_check not in services:
            result['service'] = {'status': 'missing'}
            result['status'] = 'mismatch'

    return result


@api_bp.route('/dm-api/check-domains-batch', methods=['POST'])
@limiter.exempt
@login_required
def check_domains_batch():
    entries = request.json
    if not isinstance(entries, list):
        return jsonify({'error': 'Expected a JSON array of domain entries'}), 400

    expected_ip, err = _resolve_expected_ip()
    if err:
        error_result = {'status': 'error', 'domain': err,
                        'redirection': {'status': 'skipped'},
                        'service': {'status': 'found'},
                        'anubis': {'status': 'skipped'}}
        return jsonify([error_result] * len(entries))

    services = get_external_services()
    # Domains this stack owns: a redirection to one of them must resolve to
    # the same IP. Anything else is an external target — no IP comparison.
    # NOTE: only the 'domain' column counts — including redirection values
    # here would make every target "known" and the external branch dead.
    known_domains = {e.get('domain', '').strip().lower() for e in entries if isinstance(e, dict)}
    known_domains.add(DOMAIN.strip().lower())
    known_domains.discard('')
    results = [None] * len(entries)
    max_workers = min(30, len(entries)) if entries else 1

    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        future_to_idx = {
            executor.submit(_check_single_domain, entry, expected_ip, services, known_domains): idx
            for idx, entry in enumerate(entries)
        }
        for future in as_completed(future_to_idx):
            idx = future_to_idx[future]
            try:
                results[idx] = future.result()
            except Exception as exc:
                log.error(f"Batch check error for index {idx}: {exc}")
                results[idx] = {
                    'status': 'error',
                    'domain': {'status': 'error', 'message': str(exc)},
                    'redirection': {'status': 'skipped'},
                    'service': {'status': 'found'},
                    'anubis': {'status': 'skipped'},
                }

    return jsonify(results)

@api_bp.route('/dm-api/apply-config-stream', methods=['POST'])
@login_required
def apply_config_stream():
    lock_fd = _acquire_restart_lock(timeout_sec=5.0)
    if lock_fd is None:
        def generate_busy():
            yield "data: ❌ Another configuration reload or restart is already in progress. Please wait for it to finish and try again.\n\n"
            yield "data: [Process finished with code 1]\n\n"
        return Response(generate_busy(), mimetype='text/event-stream')

    def generate():
        process = None
        try:
            python_cmd = _get_python_cmd()
            local_env = get_subprocess_env()

            process = subprocess.Popen(
                [python_cmd, GENERATE_CONFIG_SCRIPT],
                cwd=BASE_DIR,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
                env=local_env
            )

            for line in process.stdout:
                yield f"data: {redact_secrets(line, local_env)}\n\n"

            process.stdout.close()
            return_code = process.wait()
            yield f"data: [Process finished with code {return_code}]\n\n"

            if return_code == 0:
                # Wire Traefik into every <project>_app network so newly
                # registered domains route without manual network surgery.
                yield "data: 🔌 Syncing app networks...\n\n"
                connected, skipped = sync_app_networks()
                if connected is None:
                    yield "data: ⚠️ App network sync skipped (Docker unreachable or Traefik not found).\n\n"
                elif connected:
                    yield f"data: 🔌 Traefik connected to: {', '.join(connected)}\n\n"
                else:
                    yield f"data: 🔗 App networks already synced ({len(skipped)} attached).\n\n"
        finally:
            # If the client disconnected, the generator is closed while the
            # child is still generating. Terminate it BEFORE releasing the
            # lock, so a follow-up reload can never overlap an in-flight
            # generation. generate-config.py writes atomically, so killing it
            # is safe at any point: files end up either old or complete.
            if process is not None and process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
            try:
                fcntl.flock(lock_fd.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            lock_fd.close()

    return Response(generate(), mimetype='text/event-stream')

@api_bp.route('/dm-api/restart', methods=['POST'])
@login_required
def restart_stack():
    log.info("Initiating targeted stack restart...")
    try:
        process = subprocess.Popen(
            ['bash', RESTART_INTERNAL_SCRIPT],
            cwd=BASE_DIR,
            env=build_compose_env(),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True
        )
    except Exception as e:
        log.error(f"Failed to start restart script: {e}")
        return jsonify({'error': str(e)}), 500

    # restart-internal.sh exits 75 immediately when the stack mutex is held.
    # Wait just long enough to tell "restart started" from "restart refused"
    # without blocking the UI on the full restart; a still-running script is
    # the success case (the streaming endpoint reports live progress).
    try:
        output, _ = process.communicate(timeout=3)
    except subprocess.TimeoutExpired:
        process.stdout.close()
        return jsonify({'status': 'success', 'message': 'Stack restart initiated'})

    output = redact_secrets(output or '')
    if process.returncode == 75:
        log.warning("Restart skipped: another stack operation is in progress (exit 75)")
        return jsonify({'status': 'error', 'message': 'Another configuration reload is already in progress. Please try again in a few seconds.'}), 409
    if process.returncode != 0:
        log.error(f"Restart script failed (exit {process.returncode}): {output}")
        return jsonify({'status': 'error', 'message': f'Stack restart failed (exit {process.returncode}). Check the dashboard logs.'}), 500
    return jsonify({'status': 'success', 'message': 'Stack restart initiated'})

@api_bp.route('/dm-api/restart-stream', methods=['POST'])
@login_required
def restart_stream():
    def generate():
        yield "data: 🚀 Connecting to server and initiating regeneration...\n\n"

        stream_env = build_compose_env()
        process = subprocess.Popen(
            ['bash', RESTART_INTERNAL_SCRIPT],
            cwd=BASE_DIR,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
            env=stream_env
        )

        for line in process.stdout:
            yield f"data: {redact_secrets(line, stream_env)}\n\n"

        process.stdout.close()
        return_code = process.wait()
        yield f"data: [Process finished with code {return_code}]\n\n"

    return Response(generate(), mimetype='text/event-stream')
