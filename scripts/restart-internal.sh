#!/bin/bash

# =============================================================================
# restart-internal.sh - Targeted Stack Restart for Dashboard UI
# =============================================================================
# A lightweight restart that regenerates config and applies changes
# WITHOUT recreating existing containers.
#
# Designed to run INSIDE the dashboard container.
#
# Strategy:
#   1. Regenerate dynamic config (Traefik routes, Anubis compose, policies)
#   2. Fix file permissions (container runs as root)
#   3. Use `docker compose up -d --no-build --no-recreate --remove-orphans` to:
#      - Create NEW containers (e.g., new Anubis instances)
#      - Remove ORPHANED containers (e.g., deleted Anubis instances)
#      - Leave EXISTING containers untouched (no environment drift risk)
#
# Traefik picks up routing changes via its built-in file watcher — no
# container restart needed for new/changed domains. ACME certificates
# for new domains are requested automatically by Traefik when it detects
# a new router with certResolver=le.
#
# This replaces the previous approach of calling the full start.sh,
# which caused Docker Compose environment drift and recreated all
# containers on every restart from the UI.
# =============================================================================

set -eo pipefail

# Suppress LibreSSL warnings on macOS (urllib3 v2 compatibility)
export PYTHONWARNINGS="ignore:urllib3 v2 only supports"
export PYTHONUNBUFFERED=1

# Load environment variables if .env exists
if [ -f "./.env" ]; then
    set -a
    source "./.env"
    set +a
elif [ -f "../.env" ]; then
    set -a
    source "../.env"
    set +a
fi

# Normalize CROWDSEC_ENABLE (strip quotes, whitespace, convert to lowercase)
CROWDSEC_ENABLE=$(echo "${CROWDSEC_ENABLE:-true}" | tr -d '\"'\'' ' | tr '[:upper:]' '[:lower:]')
export CROWDSEC_ENABLE

# Normalize GRAFANA_ENABLED (strip quotes, whitespace, convert to lowercase)
GRAFANA_ENABLED=$(echo "${GRAFANA_ENABLED:-${GRAFANA_ENABLE:-true}}" | tr -d '\"'\'' ' | tr '[:upper:]' '[:lower:]')
export GRAFANA_ENABLED

# Normalize WATCHDOG_ENABLE (strip quotes, whitespace, convert to lowercase)
WATCHDOG_ENABLE=$(echo "${WATCHDOG_ENABLE:-${WATCHDOG_ENABLED:-true}}" | tr -d '\"'\'' ' | tr '[:upper:]' '[:lower:]')
export WATCHDOG_ENABLE

# ─── Mutex: Prevent concurrent executions ────────────────────────
# /run/lock is root-only (symlink-safe); /tmp is world-writable (audit A6).
# Some hosts cannot write /run/lock at all (macOS): fall back to the temp dir
# — the same second candidate the dashboard's _LOCK_FILE_CANDIDATES uses.
# Exit code 75 (EX_TEMPFAIL) means "skipped: another restart already running"
# so callers (dashboard stream) can distinguish it from a successful run.
LOCK_BASE="${STACK_RESTART_LOCK_DIR:-/run/lock}"
mkdir -p "$LOCK_BASE" 2>/dev/null || true
if [ ! -w "$LOCK_BASE" ]; then
    LOCK_BASE="${TMPDIR:-/tmp}"
    mkdir -p "$LOCK_BASE" 2>/dev/null || true
fi
LOCKFILE="${LOCK_BASE}/stack-restart.lock"
if command -v flock >/dev/null 2>&1; then
    # See start.sh: best-effort create + read-only flock (fs.protected_regular).
    touch "$LOCKFILE" 2>/dev/null || true
    if [ ! -r "$LOCKFILE" ]; then
        echo "❌ Cannot open lock file at $LOCKFILE (permission denied?). Aborting."
        exit 1
    fi
    exec 200<"$LOCKFILE"
    if ! flock -n 200; then
        echo "⚠️ Another stack restart process is already running. Skipping concurrent execution."
        exit 75
    fi
else
    LOCKDIR="${LOCK_BASE}/stack-restart.lockdir"
    if ! mkdir "$LOCKDIR" 2>/dev/null; then
        echo "⚠️ Another stack restart process is already running. Skipping concurrent execution."
        exit 75
    fi
    trap 'rm -rf "$LOCKDIR"' EXIT INT TERM
fi

echo ""
echo "────────────────────────────────────────────────────────────────────────"
echo "🔄 APPLYING CONFIGURATION CHANGES..."
echo "────────────────────────────────────────────────────────────────────────"
echo ""

# ─── Step 1: Regenerate Config ──────────────────────────────────
echo "─── [1/3] 🎨 Regenerating configuration ────────────────────────────────"

# Safety checks (same as start.sh)
# ─── domains.csv relocation (one-time migration) ─────────────────
# Lives in config/ now so the dashboard can save it atomically (see
# start.sh). Move the legacy repo-root file on the first run after
# upgrading; a harmless no-op afterwards.
if [ -f "domains.csv" ]; then
    if [ ! -f "config/domains.csv" ]; then
        mv domains.csv config/domains.csv
        echo "   📦 Migrated domains.csv → config/domains.csv (atomic dashboard saves)"
    else
        echo "   ⚠️ domains.csv exists both at the repo root and in config/. Using config/domains.csv."
    fi
fi

if [ -d "docker-compose-anubis-generated.yaml" ]; then
    echo "   ⚠️ Cleaning up directory collision: docker-compose-anubis-generated.yaml"
    rm -rf docker-compose-anubis-generated.yaml
fi

if [ -d "domains.csv" ]; then
    echo "   ⚠️ Cleaning up directory collision: domains.csv"
    rm -rf domains.csv
fi

mkdir -p ./config/traefik/dynamic-config
mkdir -p ./config/anubis

# Ensure domains.csv exists
if [ ! -f "config/domains.csv" ]; then
    echo "   📄 Creating default domains.csv..."
    echo "# domain, redirection, service, anubis_subdomain, rate, burst, concurrency" > config/domains.csv
fi

# Determine Python interpreter
if [ -f ".venv/bin/python3" ]; then
    PYTHON_CMD=".venv/bin/python3"
elif [ -f "venv/bin/python3" ]; then
    PYTHON_CMD="venv/bin/python3"
else
    PYTHON_CMD="python3"
fi

# Security-tier self-heal: the generator below pins live crowdsec/redis IPs
# and aborts when the containers are missing (e.g. after a docker compose
# down). Create/start them first when needed; no-op when they are running.
source ./scripts/ensure-security-tier.sh

$PYTHON_CMD scripts/generate-config.py | sed 's/^/   /'

# ─── Step 1b: Regenerate CrowdSec profiles.yaml ─────────────────
# profiles.yaml depends on captcha_keys.csv (managed from the Captchas UI).
# If the CAPTCHA config changed, regenerate the file and reload CrowdSec
# (SIGHUP triggers a profiles reload in CrowdSec v1.x without container restart).

PROFILES_BASE="./config/crowdsec/profiles-base.yaml"
PROFILES_OUT="./config/crowdsec/profiles.yaml"
CAPTCHA_KEYS_CSV="./config/crowdsec/captcha_keys.csv"

if [ -f "$PROFILES_BASE" ]; then
    # Same-filesystem mktemp: mv below must stay atomic (a /tmp temp file on
    # a different filesystem would fall back to copy+unlink and CrowdSec's
    # watcher could read a half-written profiles.yaml).
    TMP_PROFILES=$(mktemp ./config/crowdsec/.profiles.yaml.XXXXXX)
    cp "$PROFILES_BASE" "$TMP_PROFILES"

    # Inject CAPTCHA profile if captcha_keys.csv has active entries
    if [ -f "$CAPTCHA_KEYS_CSV" ] && grep -v -E '^(#|$|[[:space:]]*$)' "$CAPTCHA_KEYS_CSV" | grep -q ','; then
        cat >> "$TMP_PROFILES" << 'CAPTCHA_EOF'

---

# -----------------------------------------------------------------------------
# Profile 2: CAPTCHA Remediation for HTTP Scenarios (4 hours)
# -----------------------------------------------------------------------------
name: captcha_remediation
filters:
 - Alert.Remediation == true && Alert.GetScope() == "Ip" && Alert.GetScenario() contains "http" && !(Alert.GetScenario() contains "appsec")
decisions:
 - type: captcha
   duration: 4h
on_success: break
CAPTCHA_EOF
    fi

    cat >> "$TMP_PROFILES" << 'FALLBACK_EOF'

---

# -----------------------------------------------------------------------------
# Profile 3: Standard Aggressive Ban (24 hours)
# -----------------------------------------------------------------------------
name: aggressive_ban
filters:
 - Alert.Remediation == true && Alert.GetScope() == "Ip"
decisions:
 - type: ban
   duration: 24h
on_success: break

---

# -----------------------------------------------------------------------------
# Profile 4: Range-based Attacks (48 hours)
# -----------------------------------------------------------------------------
name: range_ban
filters:
 - Alert.Remediation == true && Alert.GetScope() == "Range"
decisions:
 - type: ban
   duration: 48h
on_success: break
FALLBACK_EOF

    if [ -f "$PROFILES_OUT" ] && cmp -s "$TMP_PROFILES" "$PROFILES_OUT"; then
        rm "$TMP_PROFILES"
        echo "   ✔ profiles.yaml unchanged — no CrowdSec reload needed."
    else
        # Atomic replacement: mv is atomic on the same filesystem
        chmod 644 "$TMP_PROFILES" 2>/dev/null || true
        mv -f "$TMP_PROFILES" "$PROFILES_OUT"
        echo "   🔄 profiles.yaml updated."

        # Reload CrowdSec if it's running (SIGHUP reloads profiles without restart)
        if [ "${CROWDSEC_ENABLE:-true}" = "true" ]; then
            CS_ID=$(docker ps -q --filter "label=com.docker.compose.project=${PROJECT_NAME:-stack}" --filter "label=com.docker.compose.service=crowdsec" 2>/dev/null | head -n 1)
            if [ -n "$CS_ID" ]; then
                docker exec "$CS_ID" kill -HUP 1 > /dev/null 2>&1 && \
                    echo "   ✔ CrowdSec reloaded (SIGHUP) to apply new profiles." || \
                    echo "   ⚠️  Could not send SIGHUP to CrowdSec. Run 'make restart crowdsec' to apply CAPTCHA profile changes."
                # SIGHUP can kill the AppSec listener permanently (upstream #4545)
                # while the LAPI healthcheck stays green — probe and self-heal.
                bash scripts/appsec-self-heal.sh "$CS_ID" || true
            fi
        fi
    fi
fi

# ─── Step 1c: Sync CrowdSec ip-whitelist.yaml ───────────────────
if [ "${CROWDSEC_ENABLE:-true}" = "true" ] && [ -f "./scripts/crowdsec-whitelist.py" ]; then
    $PYTHON_CMD scripts/crowdsec-whitelist.py sync --reload-if-changed | sed 's/^/   /'
fi


# ─── Step 2: Fix Permissions ────────────────────────────────────
echo "─── [2/3] 🔧 Fixing permissions ────────────────────────────────────────"

# Robust permission fix: Directories 755, Files 644
find ./config/traefik -type d -exec chmod 755 {} \; 2>/dev/null || true
find ./config/traefik -type f -name "*.yaml" -exec chmod 644 {} \; 2>/dev/null || true
find ./config/traefik -type f -name "*.json" -exec chmod 600 {} \; 2>/dev/null || true
chmod 644 ./config/domains.csv 2>/dev/null || true
chmod 644 ./config/crowdsec/*.yaml 2>/dev/null || true

# Ensure docker-compose-anubis-generated.yaml is readable
if [ -f "docker-compose-anubis-generated.yaml" ]; then
    chmod 644 docker-compose-anubis-generated.yaml 2>/dev/null || true
fi

# Ensure anubis policy is readable
if [ -f "./config/anubis/botPolicy-generated.yaml" ]; then
    chmod 644 ./config/anubis/botPolicy-generated.yaml 2>/dev/null || true
fi

# Ensure captcha_keys.csv has secure permissions
if [ -f "./config/crowdsec/captcha_keys.csv" ]; then
    chmod 600 ./config/crowdsec/captcha_keys.csv 2>/dev/null || true
fi

# Ensure whitelist.csv and ip-whitelist.yaml are readable
if [ -f "./config/crowdsec/whitelist.csv" ]; then
    chmod 644 ./config/crowdsec/whitelist.csv 2>/dev/null || true
fi
if [ -f "./config/crowdsec/s02-enrich/ip-whitelist.yaml" ]; then
    chmod 644 ./config/crowdsec/s02-enrich/ip-whitelist.yaml 2>/dev/null || true
fi

# Match ownership to parent directory (host user)
# Linux stat uses -c, macOS uses -f; try Linux first.
TARGET_UID=$(stat -c '%u' ./config/traefik 2>/dev/null) || TARGET_UID=$(stat -f '%u' ./config/traefik 2>/dev/null) || TARGET_UID=""
TARGET_GID=$(stat -c '%g' ./config/traefik 2>/dev/null) || TARGET_GID=$(stat -f '%g' ./config/traefik 2>/dev/null) || TARGET_GID=""

if [ -n "$TARGET_UID" ] && [ -n "$TARGET_GID" ]; then
    chown -R "$TARGET_UID:$TARGET_GID" ./config/traefik/dynamic-config 2>/dev/null || true
    chown "$TARGET_UID:$TARGET_GID" ./config/domains.csv 2>/dev/null || true
    if [ -f "docker-compose-anubis-generated.yaml" ]; then
        chown "$TARGET_UID:$TARGET_GID" docker-compose-anubis-generated.yaml 2>/dev/null || true
    fi
    if [ -f "./config/anubis/botPolicy-generated.yaml" ]; then
        chown "$TARGET_UID:$TARGET_GID" ./config/anubis/botPolicy-generated.yaml 2>/dev/null || true
    fi
    if [ -f "./config/crowdsec/captcha_keys.csv" ]; then
        chown "$TARGET_UID:$TARGET_GID" ./config/crowdsec/captcha_keys.csv 2>/dev/null || true
    fi
    if [ -f "./config/crowdsec/profiles.yaml" ]; then
        chown "$TARGET_UID:$TARGET_GID" ./config/crowdsec/profiles.yaml 2>/dev/null || true
    fi
    if [ -f "./config/crowdsec/acquis.yaml" ]; then
        chown "$TARGET_UID:$TARGET_GID" ./config/crowdsec/acquis.yaml 2>/dev/null || true
    fi
    if [ -f "./config/crowdsec/whitelist.csv" ]; then
        chown "$TARGET_UID:$TARGET_GID" ./config/crowdsec/whitelist.csv 2>/dev/null || true
    fi
    if [ -f "./config/crowdsec/s02-enrich/ip-whitelist.yaml" ]; then
        chown "$TARGET_UID:$TARGET_GID" ./config/crowdsec/s02-enrich/ip-whitelist.yaml 2>/dev/null || true
    fi
else
    echo "   ⚠️ Could not determine target ownership. Files left as-is."
fi

# ─── Step 3: Apply Changes ──────────────────────────────────────
echo "─── [3/3] 🚀 Applying changes to the stack ─────────────────────────────"

# --- Apache Detection ---
# Probe port 8080 on the host — the only source of truth.
APACHE_FLAG_FILE=".apache_host_available"
APACHE_CHECK_PORT="${APACHE_HOST_PORT:-8080}"

if [ -f /.dockerenv ] || [ "${DASHBOARD_INTERNAL:-}" == "true" ]; then
    APACHE_CHECK_HOST="${APACHE_HOST_IP:-172.17.0.1}"
else
    APACHE_CHECK_HOST="localhost"
fi

if python3 -c '
import socket, sys
s = socket.socket()
s.settimeout(1)
sys.exit(0 if s.connect_ex((sys.argv[1], int(sys.argv[2]))) == 0 else 1)
' "$APACHE_CHECK_HOST" "$APACHE_CHECK_PORT" 2>/dev/null; then
    export APACHE_HOST_AVAILABLE="true"
    touch "$APACHE_FLAG_FILE"
else
    export APACHE_HOST_AVAILABLE="false"
    rm -f "$APACHE_FLAG_FILE"
fi

# Build compose file list (same logic as compose-files.sh)
source scripts/compose-files.sh

# Filter COMPOSE_FILES to only include files that actually exist in the current environment
VALID_COMPOSE_FILES=""
skip_next=false
for arg in $COMPOSE_FILES; do
    if [ "$skip_next" = true ]; then
        if [ -f "$arg" ]; then
            VALID_COMPOSE_FILES="$VALID_COMPOSE_FILES -f $arg"
        else
            echo "   ⚠️ Notice: Compose file $arg not found in container filesystem, skipping."
        fi
        skip_next=false
    elif [ "$arg" = "-f" ]; then
        skip_next=true
    else
        VALID_COMPOSE_FILES="$VALID_COMPOSE_FILES $arg"
    fi
done
COMPOSE_FILES="$VALID_COMPOSE_FILES"

# Build compose command with explicit project name
COMPOSE_CMD="docker compose -p ${PROJECT_NAME:-stack}"
if [[ "$CROWDSEC_ENABLE" == "true" ]]; then
    COMPOSE_CMD="$COMPOSE_CMD --profile crowdsec"
else
    # If CrowdSec is disabled, ensure no CrowdSec containers remain running
    for cs_svc in crowdsec crowdsec-db crowdsec-web-ui postgres-exporter; do
        CS_IDS=$(docker ps -aq --filter label=com.docker.compose.project="${PROJECT_NAME:-stack}" --filter label=com.docker.compose.service="$cs_svc" 2>/dev/null || true)
        if [ -z "$CS_IDS" ]; then
            CS_IDS=$(docker ps -aq --filter label=com.docker.compose.service="$cs_svc" 2>/dev/null || true)
        fi
        if [ -n "$CS_IDS" ]; then
            docker rm -f $CS_IDS >/dev/null 2>&1 || true
        fi
    done
fi

# If Grafana / Observability is disabled, ensure no Observability containers remain running
if [[ "$GRAFANA_ENABLED" == "false" ]]; then
    for obs_svc in grafana loki alloy prometheus redis-exporter; do
        OBS_IDS=$(docker ps -aq --filter label=com.docker.compose.project="${PROJECT_NAME:-stack}" --filter label=com.docker.compose.service="$obs_svc" 2>/dev/null || true)
        if [ -z "$OBS_IDS" ]; then
            OBS_IDS=$(docker ps -aq --filter label=com.docker.compose.service="$obs_svc" 2>/dev/null || true)
        fi
        if [ -n "$OBS_IDS" ]; then
            docker rm -f $OBS_IDS >/dev/null 2>&1 || true
        fi
    done
fi

# If Anubis is not in use, ensure no Anubis containers remain running
if [ ! -f ".anubis_available" ]; then
    for anubis_svc in anubis-base anubis-assets; do
        ANUBIS_IDS=$(docker ps -aq --filter label=com.docker.compose.project="${PROJECT_NAME:-stack}" --filter label=com.docker.compose.service="$anubis_svc" 2>/dev/null || true)
        if [ -z "$ANUBIS_IDS" ]; then
            ANUBIS_IDS=$(docker ps -aq --filter label=com.docker.compose.service="$anubis_svc" 2>/dev/null || true)
        fi
        if [ -n "$ANUBIS_IDS" ]; then
            docker rm -f $ANUBIS_IDS >/dev/null 2>&1 || true
        fi
    done
    DYN_ANUBIS_IDS=$(docker ps -aq --filter label=com.docker.compose.project="${PROJECT_NAME:-stack}" --filter "name=anubis-" 2>/dev/null || true)
    if [ -n "$DYN_ANUBIS_IDS" ]; then
        docker rm -f $DYN_ANUBIS_IDS >/dev/null 2>&1 || true
    fi
else
    BASE_ID=$(docker ps -aq --filter label=com.docker.compose.project="${PROJECT_NAME:-stack}" --filter label=com.docker.compose.service=anubis-base 2>/dev/null || true)
    if [ -n "$BASE_ID" ]; then
        docker rm -f $BASE_ID >/dev/null 2>&1 || true
    fi
fi

# If Watchdog is disabled, ensure no Watchdog containers remain running
if [[ "$WATCHDOG_ENABLE" == "false" ]]; then
    WATCHDOG_IDS=$(docker ps -aq --filter label=com.docker.compose.project="${PROJECT_NAME:-stack}" --filter label=com.docker.compose.service="watchdog" 2>/dev/null || true)
    if [ -n "$WATCHDOG_IDS" ]; then
        docker rm -f $WATCHDOG_IDS >/dev/null 2>&1 || true
    fi
fi

# Ensure all external Docker networks exist before applying compose changes
./scripts/ensure-networks.sh >/dev/null 2>&1 || true

# Resolve local image tags for locally built services (dashboard, watchdog) when
# the tag read from .env does not exist locally (e.g., stale .env bind-mount inode
# after `make rebuild` rewrote .env, or :latest was removed after a versioned build).
# Without this, `docker compose up` sees a missing image and attempts a `/build`
# against docker-socket-proxy-dashboard (where BUILD=0 -> 403 Forbidden).
for _svc_pair in "dashboard:STACK_DASHBOARD_TAG" "watchdog:STACK_WATCHDOG_TAG"; do
    _svc="${_svc_pair%%:*}"
    _var="${_svc_pair##*:}"
    _cur_tag="${!_var:-latest}"
    if ! docker image inspect "stack-${_svc}:${_cur_tag}" >/dev/null 2>&1; then
        _resolved_tag=""
        _running_img=$(docker ps -a \
            --filter "label=com.docker.compose.project=${PROJECT_NAME:-stack}" \
            --filter "label=com.docker.compose.service=${_svc}" \
            --format '{{.Image}}' 2>/dev/null | head -n 1 || true)
        if [[ "$_running_img" == "stack-${_svc}:"* ]]; then
            _resolved_tag="${_running_img#stack-${_svc}:}"
        else
            _resolved_tag=$(docker images --format '{{.Tag}}' "stack-${_svc}" 2>/dev/null | grep -v '^<none>$' | head -n 1 || true)
        fi
        if [ -n "$_resolved_tag" ]; then
            export "$_var=$_resolved_tag"
        fi
    fi
done

# Audit config for drift (helpful for debugging in modal log)
$COMPOSE_CMD $COMPOSE_FILES config --quiet || echo "   ⚠️ Warning: Config validation produced warnings."

# Apply changes with --no-recreate:
#   - Creates NEW containers (new Anubis instances from updated compose)
#   - Removes ORPHANED containers (deleted Anubis instances)
#   - Does NOT touch existing containers (avoids env drift recreation)
#
# Routing changes are picked up by Traefik's file watcher automatically.
# ACME certs for new domains are requested by Traefik when it sees a new
# router with certResolver=le in the dynamic config.
UP_ERROR_FILE="$(mktemp)"
if $COMPOSE_CMD --progress quiet $COMPOSE_FILES up -d --no-build --no-recreate --remove-orphans > /dev/null 2>"$UP_ERROR_FILE"; then
    echo "   ✅ Stack configuration up-to-date."
else
    # There is no 'set -e' here: a bare failure would fall through to the
    # success banner. Dump the captured compose stderr before aborting.
    echo "   ❌ Failed to apply stack configuration — compose said:"
    sed 's/^/      /' "$UP_ERROR_FILE"
    rm -f "$UP_ERROR_FILE"
    exit 1
fi
rm -f "$UP_ERROR_FILE"

# Re-attach Traefik to every <project>_app network. Compose only wires the
# networks declared in the compose files, so a (re)created Traefik container
# loses any live-attached app networks until this runs. Idempotent, no-op
# when nothing is missing.
./scripts/ensure-networks.sh >/dev/null 2>&1 || true

echo ""
echo "────────────────────────────────────────────────────────────────────────"
echo "✅ CONFIGURATION APPLIED SUCCESSFULLY"
echo "────────────────────────────────────────────────────────────────────────"
echo ""
