#!/bin/bash

# initialize_env.sh
# Automates the setup of the .env file from .env.dist

set -e

# Suppress LibreSSL warnings on macOS (urllib3 v2 compatibility)
export PYTHONWARNINGS="ignore:urllib3 v2 only supports"

# =============================================================================
# TERMINAL RESTORATION
# =============================================================================

cleanup() {
    set +e
    if [ -t 0 ]; then
        tput cnorm 2>/dev/null || true
        stty echo 2>/dev/null || true
    fi
    return 0
}

trap cleanup EXIT INT TERM

DIST_FILE=".env.dist"
ENV_FILE=".env"

# ASCII Art / Header
echo "========================================================"
echo "      🤖 TRAEFIK + CROWDSEC + ANUBIS SETUP 🤖            "
echo "========================================================"

# ==============================================================================
# PYTHON ENVIRONMENT SETUP
# ==============================================================================
echo "🐍 Checking Python environment..."

# Check if python3 is installed
if ! command -v python3 &> /dev/null; then
    echo "❌ Error: python3 is not installed."
    exit 1
fi

# Create virtual environment if it doesn't exist or is invalid (e.g. path or OS changes)
if [ ! -d ".venv" ] || ! ./.venv/bin/python3 -c "import sys" &>/dev/null; then
    echo "📦 Creating/Repairing virtual environment (.venv)..."
    rm -rf .venv
    python3 -m venv .venv
fi

# Install requirements
if [ -f "scripts/requirements.txt" ]; then
    if ! ./.venv/bin/python3 -c "import yaml, tldextract, bcrypt" &>/dev/null; then
        echo "⬇️  Installing/Updating Python dependencies..."
        # Bootstrap pip if it is missing (common on Debian without python3-full)
        ./.venv/bin/python3 -m pip --version &>/dev/null || ./scripts/bootstrap-pip.sh ./.venv/bin/python3
        ./.venv/bin/python3 -m pip install -q -r scripts/requirements.txt || echo "⚠️  Warning: Failed to install dependencies. Check your internet connection."
    fi
else
    echo "⚠️  Warning: scripts/requirements.txt not found. Skipping dependency installation."
fi

echo "✅ Python environment ready."
echo ""

# 1. File Setup
if [ ! -f "$DIST_FILE" ]; then
    echo "❌ Error: $DIST_FILE not found."
    exit 1
fi

if [ -f "$ENV_FILE" ]; then
    echo "⚠️  $ENV_FILE already exists."
    read -p "   Overwrite it? (y/N): " confirm
    if [[ "$confirm" != "y" && "$confirm" != "Y" ]]; then
        echo "   Aborted."
        exit 0
    fi
    cp "$ENV_FILE" "${ENV_FILE}.save"
    echo "   Backup created at ${ENV_FILE}.save"
fi

echo "📋 Copying $DIST_FILE to $ENV_FILE..."
cp "$DIST_FILE" "$ENV_FILE"
# .env holds every credential in the stack — owner-only from the very first
# second of a fresh install (audit M5).
chmod 600 "$ENV_FILE"

# Helper function to prompt and replace
# usage: prompt_val VAR_NAME DESCRIPTION [CUSTOM_DEFAULT]
prompt_val() {
    local var_name=$1
    local desc=$2
    local custom_default=$3
    # Grep the current value from the file (handles defaults from dist)
    local current_val
    current_val=$(grep "^${var_name}=" "$ENV_FILE" | cut -d'=' -f2-)
    
    # Remove single and double quotes if present for display
    local display_val
    if [ -n "$custom_default" ]; then
        display_val="$custom_default"
    else
        display_val=$(echo "$current_val" | tr -d "'\"")
    fi

    echo ""
    echo "👉 $desc"
    read -p "   Enter value [${display_val}]: " input_val

    if [ -n "$input_val" ]; then
        replace_val "$var_name" "$input_val"
        echo "   ✅ Set to: $input_val"
    else
        replace_val "$var_name" "$display_val"
        echo "   ⏭️ Keeping default: $display_val"
    fi
}

# Helper to blindly replace without prompt
replace_val() {
    local var_name=$1
    local new_val=$2
    # Ensure values containing whitespace are wrapped in quotes for shell safety
    if [[ "$new_val" =~ [[:space:]] ]] && [[ ! "$new_val" =~ ^\".*\"$ ]] && [[ ! "$new_val" =~ ^\'.*\'$ ]]; then
        new_val="\"$new_val\""
    fi
    # Use a temporary file in the same directory for an atomic rename (audit M2/M5).
    local TMP_FILE=$(mktemp "${ENV_FILE}.XXXXXX")
    NEW_VAL="$new_val" awk -v name="$var_name" '
        BEGIN { FS="="; val=ENVIRON["NEW_VAL"]; found=0 }
        $1 == name { print name "=" val; found=1; next }
        { print }
        END { if (found == 0) print name "=" val }
    ' "$ENV_FILE" > "$TMP_FILE"
    mv -f "$TMP_FILE" "$ENV_FILE"
}

echo ""
echo "🔧 CONFIGURING VARIABLES..."
# =============================================================================
# 1. ENVIRONMENT SELECTION (Universal)
# =============================================================================
echo ""
echo "👉 Select Environment (local / staging / production)"
echo "   • local: Development environment with self-signed local certs, minimal background services"
echo "   • staging: Pre-production testing with Let's Encrypt Staging"
echo "   • production: Live production with real Let's Encrypt certificates and active shields"
read -p "   Enter environment [local]: " input_env
input_env="${input_env:-local}"
input_env=$(echo "$input_env" | tr '[:upper:]' '[:lower:]' | tr -d ' ')

if [[ "$input_env" != "staging" && "$input_env" != "production" ]]; then
    input_env="local"
fi

replace_val "TRAEFIK_ACME_ENV_TYPE" "$input_env"
echo "   ✅ Environment set to: $input_env"

# PROJECT_NAME is never prompted, defaults to 'stack' across all environments
replace_val "PROJECT_NAME" "stack"

if [ "$input_env" = "local" ]; then
    # =========================================================================
    # LOCAL ENVIRONMENT FLOW (Streamlined)
    # =========================================================================
    echo ""
    echo "🏠 Local environment selected: applying streamlined development setup."

    # Pre-flight: 'make start' needs mkcert on the host to generate the local
    # certificates. Warn now instead of failing mid-deployment later.
    if ! command -v mkcert >/dev/null 2>&1 && [ ! -f "config/traefik/certs-local-dev/local-cert.pem" ]; then
        echo ""
        echo "   ⚠️  WARNING: 'mkcert' is not installed on this host and no local certificates were found."
        echo "      'make start' will abort when trying to generate the local TLS certificates."
        echo "      Install mkcert first and run 'mkcert -install' to trust its local CA:"
        if command -v apt-get >/dev/null 2>&1; then
            echo "         👉 Debian/Ubuntu: sudo apt-get update && sudo apt-get install -y mkcert libnss3-tools"
        elif command -v dnf >/dev/null 2>&1; then
            echo "         👉 Fedora: sudo dnf install -y mkcert"
        elif command -v pacman >/dev/null 2>&1; then
            echo "         👉 Arch: sudo pacman -S mkcert"
        elif command -v brew >/dev/null 2>&1; then
            echo "         👉 macOS: brew install mkcert"
        else
            echo "         👉 Binaries & docs: https://github.com/FiloSottile/mkcert#installation"
        fi
    fi

    # 1. Core domain & Dashboard configuration
    prompt_val "DOMAIN" "Core domain (e.g. localhost)" "localhost"
    prompt_val "DASHBOARD_SUBDOMAIN" "Dashboard Subdomain (e.g. 'dashboard')" "dashboard"
    prompt_val "DASHBOARD_ADMIN_USER" "Dashboard Admin User" "admin"
    prompt_val "DASHBOARD_ADMIN_PASSWORD" "Dashboard Admin Password" "password"

    # 2. Timezone
    prompt_val "TZ" "Timezone (e.g. Europe/Madrid)" "Europe/Madrid"

    # Auto-configure local settings silently
    replace_val "DASHBOARD_ANUBIS_SUBDOMAIN" ""
    replace_val "CROWDSEC_ENABLE" "false"
    replace_val "GRAFANA_ENABLED" "false"
    replace_val "BACKREST_ENABLE" "false"
    replace_val "PHPMYADMIN_ENABLE" "false"
    replace_val "FILEBROWSER_ENABLE" "false"
    replace_val "WATCHDOG_ENABLE" "false"

    echo ""
    echo "   ⚡ Disabled background services for local development: CrowdSec, Grafana, Backrest, phpMyAdmin, Filebrowser, Watchdog."

else
    # =========================================================================
    # STAGING / PRODUCTION ENVIRONMENT FLOW (Full Configuration)
    # =========================================================================
    echo ""
    echo "🚀 $input_env environment selected: configuring production security and services."

    # Core domain & Dashboard configuration
    prompt_val "DOMAIN" "Core domain (e.g. example.com)"
    CURRENT_DOMAIN=$(grep "^DOMAIN=" "$ENV_FILE" | cut -d'=' -f2- | tr -d "'\"")
    prompt_val "DASHBOARD_SUBDOMAIN" "Dashboard Subdomain (e.g. 'dashboard' for dashboard.${CURRENT_DOMAIN:-example.com})" "dashboard"
    prompt_val "DASHBOARD_ADMIN_USER" "Dashboard Admin User" "admin"
    SUGGESTED_PASS=$(openssl rand -hex 12)
    prompt_val "DASHBOARD_ADMIN_PASSWORD" "Dashboard Admin Password" "$SUGGESTED_PASS"
    prompt_val "DASHBOARD_ANUBIS_SUBDOMAIN" "Dashboard Anubis subdomain (e.g. 'auth', leave empty for none)" ""

    # General & Network configuration
    prompt_val "TZ" "Timezone (e.g. Europe/Madrid)"
    DEFAULT_ACME_EMAIL="admin@${CURRENT_DOMAIN:-example.com}"
    prompt_val "TRAEFIK_ACME_EMAIL" "Let's Encrypt email" "$DEFAULT_ACME_EMAIL"
    prompt_val "TRAEFIK_LISTEN_IP" "Traefik Listen IP (default: 0.0.0.0 for all)"

    prompt_val "ANUBIS_DIFFICULTY" "Anubis challenge difficulty (1-5)"
    prompt_val "ANUBIS_CPU_LIMIT" "Anubis CPU limit per instance"
    prompt_val "ANUBIS_MEM_LIMIT" "Anubis memory limit per instance"

    prompt_val "CROWDSEC_UPDATE_INTERVAL" "CrowdSec update interval (seconds)"

    echo ""
    read -p "👉 Disable CrowdSec Firewall completely? (y/N): " disable_cs
    if [[ "$disable_cs" == "y" || "$disable_cs" == "Y" ]]; then
        replace_val "CROWDSEC_ENABLE" "false"
        echo "   ✅ CrowdSec DISABLED"
    else
        replace_val "CROWDSEC_ENABLE" "true"
        echo "   ✅ CrowdSec ENABLED"
    fi

    echo ""
    echo "👉 CrowdSec Console Enrollment (optional)"
    echo "   Get your key from https://app.crowdsec.net"
    read -p "   Enter enrollment key (leave empty to skip): " cs_enroll_key
    if [ -n "$cs_enroll_key" ]; then
        replace_val "CROWDSEC_ENROLLMENT_KEY" "$cs_enroll_key"
        echo "   ✅ Set CROWDSEC_ENROLLMENT_KEY"
    else
        echo "   ⏭️ Skipping console enrollment"
    fi

    echo ""
    echo "👉 CrowdSec Collections (scenarios/parsers)"
    echo "   Remove 'crowdsecurity/http-dos' if you get too many false positives"
    echo "   ⚠️  If you modify this on an existing installation, you may need to reset CrowdSec volumes:"
    echo "      docker volume rm \$(docker volume ls -q | grep crowdsec)"
    prompt_val "CROWDSEC_COLLECTIONS" "CrowdSec collections to load (space-separated)"

    echo ""
    echo "👉 CrowdSec IP Whitelist (optional, .env read-only fallback)"
    echo "   Enter static infrastructure IPs/CIDRs (comma-separated); day-to-day entries live in config/crowdsec/whitelist.csv & Dashboard."
    echo "   Example: 203.0.113.10,198.51.100.0/24"
    prompt_val "CROWDSEC_WHITELIST_IPS" "CrowdSec .env whitelist IPs (leave empty for none)"

    prompt_val "TRAEFIK_GLOBAL_RATE_AVG" "Traefik default rate limit (requests/sec)"
    prompt_val "TRAEFIK_GLOBAL_RATE_BURST" "Traefik default burst limit"
    prompt_val "TRAEFIK_GLOBAL_CONCURRENCY" "Traefik global concurrency"
    prompt_val "TRAEFIK_TIMEOUT_ACTIVE" "Traefik active read timeout in seconds"
    prompt_val "TRAEFIK_TIMEOUT_WRITE" "Traefik write timeout in seconds (0 = unlimited)"
    prompt_val "TRAEFIK_TIMEOUT_IDLE" "Traefik idle timeout in seconds"
    prompt_val "TRAEFIK_BLOCKED_PATHS" "Global Blocked Paths (e.g. /wp-admin/,/admin/)"
    prompt_val "TRAEFIK_BAD_USER_AGENTS" "Bad User Agents (regex, comma-separated)"
    prompt_val "TRAEFIK_ACCESS_LOG_BUFFER" "Access Log Buffer Size"
    prompt_val "TRAEFIK_LOG_LEVEL" "Traefik Log Level (DEBUG/INFO/WARN/ERROR)"
    prompt_val "TRAEFIK_HSTS_MAX_AGE" "HSTS max age (seconds)"
    prompt_val "TRAEFIK_FRAME_ANCESTORS" "Allowed Iframe Ancestors (e.g. https://my-other-web.com)"

    # Backrest (Cloud Backups)
    prompt_val "BACKREST_ENABLE" "Enable Backrest (Cloud Backups)? (true/false)" "true"

    prompt_val "WATCHDOG_TELEGRAM_BOT_TOKEN" "Telegram Bot Token (for Let's Encrypt renewal alerts)"
    prompt_val "WATCHDOG_TELEGRAM_RECIPIENT_ID" "Telegram Chat/Group ID (for Let's Encrypt renewal alerts)"
    prompt_val "WATCHDOG_CERT_DAYS_WARNING" "Days before SSL certificate expiration to send alert (default: 10)"
    prompt_val "WATCHDOG_CROWDSEC_CHECK_INTERVAL" "CrowdSec Watchdog check interval (seconds)"
    prompt_val "WATCHDOG_DNS_CHECK_INTERVAL" "DNS check interval (seconds)"
fi
# --- AUTOMATED GENERATION ---



echo ""
echo "========================================================"
echo "✅ SETUP COMPLETE! settings saved to $ENV_FILE"
echo "========================================================"
