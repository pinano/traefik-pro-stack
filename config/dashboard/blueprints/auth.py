import os
import hmac
import secrets
import logging
from urllib.parse import urlparse
from functools import wraps
from flask import Blueprint, request, session, redirect, url_for, render_template, jsonify, Response, current_app
from extensions import limiter
from config import DOMAIN, DASHBOARD_SUBDOMAIN

log = logging.getLogger(__name__)

auth_bp = Blueprint('auth', __name__)

# Fail-closed (audit A4, 2026-11-21): this panel can restart containers via the
# docker socket proxy, so it must never come up with missing or trivial
# credentials in production. Local dev (TRAEFIK_ACME_ENV_TYPE != production)
# keeps the convenience of trivial passwords.
ADMIN_USER = os.environ.get('DASHBOARD_ADMIN_USER') or 'admin'
ADMIN_PASS = os.environ.get('DASHBOARD_ADMIN_PASSWORD') or ''

if not ADMIN_PASS:
    raise RuntimeError(
        "DASHBOARD_ADMIN_PASSWORD is not set. This panel can restart containers; "
        "refusing to start without credentials."
    )
if os.environ.get('TRAEFIK_ACME_ENV_TYPE', '') != 'local' and \
        ADMIN_PASS.strip().lower() in {'admin', 'password', 'changeme', '1234', '12345678'}:
    raise RuntimeError(
        "DASHBOARD_ADMIN_PASSWORD is a trivial default value. "
        "Refusing to start the dashboard outside local development with weak credentials."
    )

def generate_csrf_token():
    if 'csrf_token' not in session:
        session['csrf_token'] = secrets.token_hex(32)
    return session['csrf_token']

def login_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if not session.get('logged_in'):
            if request.path.startswith('/dm-api/') or request.path == '/dm-api/restart-stream':
                return jsonify({'error': 'Unauthorized', 'message': 'Authentication required'}), 401
            return redirect(url_for('auth.login', next=request.path))
        return f(*args, **kwargs)
    return decorated_function

@auth_bp.before_app_request
def check_csrf():
    # NOTE: the login POST is NOT exempt anymore — it validates the token
    # seeded by the login form (login CSRF). GET requests are never checked.
    if request.method == "POST":
        # This hook runs before login_required: a session that expired while
        # the page stayed open must answer 401 (ask for re-login), not fall
        # through to the misleading 403 CSRF below.
        if not session.get('logged_in') and request.path.startswith('/dm-api/'):
            return jsonify({'error': 'Unauthorized', 'message': 'Authentication required'}), 401
        token = (
            request.headers.get('X-CSRFToken')
            or request.form.get('csrf_token')
        )
        if not token or token != session.get('csrf_token'):
            return jsonify({
                'error': 'CSRF token missing or invalid',
                'message': 'Security token expired — reload the page and try again.'
            }), 403

    # NOTE (audit M9): the legacy query-string CSRF check for the restart/
    # apply SSE endpoints was removed — those endpoints are POST-only now and
    # send the token via the X-CSRFToken header (kept out of URLs and access
    # logs).

@auth_bp.app_context_processor
def inject_csrf_token():
    return dict(csrf_token=generate_csrf_token)

@auth_bp.route('/login', methods=['GET', 'POST'])
@limiter.limit("5 per minute")
def login():
    if request.method == 'POST':
        user = request.form.get('username', '')
        pw = request.form.get('password', '')
        
        next_url = request.form.get('next')
        if not next_url:
            next_url = request.headers.get('X-Replaced-Path')
        
        if not next_url and request.referrer:
            referrer = request.referrer
            if DOMAIN in referrer:
                try:
                    parsed = urlparse(referrer)
                    if parsed.path and parsed.path != '/login':
                        next_url = parsed.path
                except Exception:
                    pass
        
        # compare_digest requires ASCII-only str: a non-ASCII login attempt
        # would raise TypeError (500). Compare bytes instead.
        user_ok = hmac.compare_digest(user.encode('utf-8'), ADMIN_USER.encode('utf-8'))
        pass_ok = hmac.compare_digest(pw.encode('utf-8'), ADMIN_PASS.encode('utf-8'))
        if user_ok and pass_ok:
            session.clear()
            session['logged_in'] = True
            session.permanent = (request.form.get('remember') == 'on')
            
            if next_url:
                parsed = urlparse(next_url)
                # Reject anything that is not a plain local path. Backslashes
                # included: browsers normalize '\' to '/', so '/\evil.com'
                # would turn into a protocol-relative redirect to evil.com
                # despite passing the startswith('/') check.
                if (parsed.scheme in ('', 'https', 'http') and not parsed.netloc
                        and parsed.path.startswith('/') and '\\' not in next_url):
                    return redirect(next_url)
            
            return redirect(url_for('views.dashboard'))
        
        # Mask the submitted value: users often type their password into the
        # username field, and it must not persist in the container logs.
        masked_user = f"{user[:3]}***" if user else '<empty>'
        log.warning(f"SECURITY: Failed login attempt for user '{masked_user}' from {request.remote_addr}")
        return render_template('login.html', error='Invalid credentials', domain=DOMAIN, dashboard_subdomain=DASHBOARD_SUBDOMAIN, next=next_url)
    
    next_url = request.args.get('next') or request.headers.get('X-Replaced-Path') or request.referrer
    if next_url and '/login' in next_url:
        next_url = None
    
    return render_template('login.html', domain=DOMAIN, dashboard_subdomain=DASHBOARD_SUBDOMAIN, next=next_url)

@auth_bp.route('/logout', methods=['POST'])
def logout():
    session.pop('logged_in', None)
    return redirect(url_for('auth.login'))

@auth_bp.route('/auth-check')
@limiter.exempt
def auth_check():
    if session.get('logged_in'):
        resp = Response("OK", status=200)
        resp.headers['X-Webauth-User'] = ADMIN_USER
        resp.headers['X-Webauth-Role'] = 'Admin'
        return resp
    return Response("Unauthorized", status=401)
