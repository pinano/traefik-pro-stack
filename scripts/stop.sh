#!/bin/bash

# =============================================================================
# stop.sh - Stack Shutdown Script
# =============================================================================
# Stops all containers and cleans up orphaned containers from removed domains.
# =============================================================================

# =============================================================================
# PHASE 1: Load Environment Variables
# =============================================================================
# Load variables to avoid Docker warnings during the down process.

set -a
# Try to load .env if it exists
[ -f .env ] && source ./.env
set +a

export PROJECT_NAME=${PROJECT_NAME:-"stack"}

# Verify TRAEFIK_CERT_RESOLVER to suppress warnings
if [ -z "$TRAEFIK_CERT_RESOLVER" ]; then
    if [ "$TRAEFIK_ACME_ENV_TYPE" == "local" ]; then
        export TRAEFIK_CERT_RESOLVER=""
    else
        export TRAEFIK_CERT_RESOLVER="le"
    fi
fi

set -e  # Exit on any error

# =============================================================================
# TERMINAL RESTORATION
# =============================================================================
# Ensures the cursor is restored and echo is enabled if the script is interrupted.

cleanup() {
    set +e
    # Release the mkdir-based mutex (flock releases automatically on exit).
    if [ -n "${STACK_LOCKDIR:-}" ]; then
        rm -rf "${STACK_LOCKDIR}" 2>/dev/null
    fi
    if [ -t 0 ]; then
        tput cnorm 2>/dev/null || true
        stty echo 2>/dev/null || true
    fi
    return 0
}

trap cleanup EXIT INT TERM

# ─── Mutex: one stack operation at a time ───────────────────────────────────
# Same lockfile as start.sh / restart-internal.sh: a concurrent 'make start'
# may be recreating containers — racing it with 'down --remove-orphans' would
# remove containers being created. Exit code 75 (EX_TEMPFAIL) means
# "skipped: another stack operation is already running".
LOCK_BASE="${STACK_RESTART_LOCK_DIR:-/run/lock}"
mkdir -p "$LOCK_BASE" 2>/dev/null || true
if [ ! -w "$LOCK_BASE" ]; then
    LOCK_BASE="${TMPDIR:-/tmp}"
    mkdir -p "$LOCK_BASE" 2>/dev/null || true
fi
if command -v flock >/dev/null 2>&1; then
    # See start.sh: best-effort create + read-only flock (fs.protected_regular).
    touch "${LOCK_BASE}/stack-restart.lock" 2>/dev/null || true
    if [ ! -r "${LOCK_BASE}/stack-restart.lock" ]; then
        echo "❌ Cannot open lock file at ${LOCK_BASE}/stack-restart.lock (permission denied?). Aborting."
        exit 1
    fi
    exec 200<"${LOCK_BASE}/stack-restart.lock"
    if ! flock -n 200; then
        echo "⚠️ Another stack operation (start/restart/stop) is already running. Skipping concurrent stop (exit 75)."
        exit 75
    fi
else
    # macOS bash 3.2 fallback (no flock): mkdir is atomic.
    STACK_LOCKDIR="${LOCK_BASE}/stack-restart.lockdir"
    if ! mkdir "$STACK_LOCKDIR" 2>/dev/null; then
        echo "⚠️ Another stack operation (start/restart/stop) is already running. Skipping concurrent stop (exit 75)."
        exit 75
    fi
fi

# =============================================================================
# PHASE 2: Build Compose File List
# =============================================================================
# Uses shared script to ensure consistency with start.sh and Makefile.

# Safety check: if docker-compose-anubis-generated.yaml is a directory (Docker artifact), remove it
if [ -d "docker-compose-anubis-generated.yaml" ]; then
    echo "⚠️  Cleaning up directory collision: docker-compose-anubis-generated.yaml"
    rm -rf docker-compose-anubis-generated.yaml
fi

# Safety check: if domains.csv is a directory (Docker artifact), remove it
if [ -d "domains.csv" ]; then
    echo "⚠️  Cleaning up directory collision: domains.csv"
    rm -rf domains.csv
fi

source scripts/compose-files.sh

# =============================================================================
# PHASE 3: Stop All Services
# =============================================================================
# --remove-orphans cleans containers for domains that were deleted from the CSV
# and no longer exist in the generated docker-compose files.

echo "🛑 Stopping and cleaning the entire stack..."

# Enforce project name to avoid missing containers.
# Always include the crowdsec profile so that all containers in the stack
# (including crowdsec, crowdsec-db, crowdsec-web-ui, postgres-exporter) are stopped and removed.
COMPOSE_CMD="docker compose -p $PROJECT_NAME --profile crowdsec"

# 1. Graceful stop (allow containers to finish tasks)
# We use || true to ensure 'down' runs even if 'stop' encounters issues
echo "   ➜ Stopping services gracefully (20s timeout)..."
$COMPOSE_CMD $COMPOSE_FILES stop -t 20 || true

# 2. Complete removal
echo "   ➜ Removing containers and cleaning orphans..."
$COMPOSE_CMD $COMPOSE_FILES down --remove-orphans

# 3. Ensure any remaining CrowdSec containers are stopped and removed
for cs_svc in crowdsec crowdsec-db crowdsec-web-ui postgres-exporter; do
    CS_IDS=$(docker ps -aq --filter label=com.docker.compose.project="$PROJECT_NAME" --filter label=com.docker.compose.service="$cs_svc" 2>/dev/null || true)
    if [ -n "$CS_IDS" ]; then
        docker rm -f $CS_IDS >/dev/null 2>&1 || true
    fi
done

# 4. Ensure any remaining Grafana / Observability containers are stopped and removed
for obs_svc in grafana loki alloy prometheus redis-exporter; do
    OBS_IDS=$(docker ps -aq --filter label=com.docker.compose.project="$PROJECT_NAME" --filter label=com.docker.compose.service="$obs_svc" 2>/dev/null || true)
    if [ -n "$OBS_IDS" ]; then
        docker rm -f $OBS_IDS >/dev/null 2>&1 || true
    fi
done

# 5. Ensure any remaining Anubis containers are stopped and removed
for anubis_svc in anubis-base anubis-assets; do
    ANUBIS_IDS=$(docker ps -aq --filter label=com.docker.compose.project="$PROJECT_NAME" --filter label=com.docker.compose.service="$anubis_svc" 2>/dev/null || true)
    if [ -n "$ANUBIS_IDS" ]; then
        docker rm -f $ANUBIS_IDS >/dev/null 2>&1 || true
    fi
done
DYN_ANUBIS_IDS=$(docker ps -aq --filter label=com.docker.compose.project="$PROJECT_NAME" --filter "name=anubis-" 2>/dev/null || true)
if [ -n "$DYN_ANUBIS_IDS" ]; then
    docker rm -f $DYN_ANUBIS_IDS >/dev/null 2>&1 || true
fi

# =============================================================================
# DONE
# =============================================================================

echo ""
echo "✅ Project stopped and clean."
echo ""
