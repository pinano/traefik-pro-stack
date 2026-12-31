#!/bin/bash

# =============================================================================
# start.sh - Stack Deployment Script
# =============================================================================
# Loads configuration, prepares networks, and deploys the stack safely,
# ensuring security components (CrowdSec/Redis) are operational first.
# =============================================================================

set -eo pipefail  # Exit on any error or pipeline failure

# Error handler: print the failing command and line number for easier debugging
error_handler() {
    local line_no=$1
    local exit_code=$2
    echo ""
    echo "❌ Error on line $line_no (exit code $exit_code)."
    echo "   Command: ${BASH_COMMAND}"
    echo "   If this is a 'command not found' error, ensure the required tool is installed."
    exit $exit_code
}
trap 'error_handler ${LINENO} $?' ERR

# Suppress LibreSSL warnings on macOS (urllib3 v2 compatibility)
export PYTHONWARNINGS="ignore:urllib3 v2 only supports"

# ⏲️ Start Timer
START_TIME=$(date +%s)

# 0. Check if Docker is running
if ! docker info >/dev/null 2>&1; then
    echo "❌ Error: Docker is not running. Please start Docker and try again."
    exit 1
fi

# ─── Mutex: one stack operation at a time ───────────────────────────────────
# Uses the SAME lockfile as restart-internal.sh (dashboard soft-restarts), so
# a full deployment can never race another 'make start' or a soft-restart on
# the compose phases (incident 2026-12-21: two concurrent 'make start' runs
# collided recreating the same container). Exit code 75 (EX_TEMPFAIL) means
# "skipped: another stack operation is already running".
# Some hosts cannot write /run/lock (macOS): same /tmp fallback as
# restart-internal.sh and the dashboard's _LOCK_FILE_CANDIDATES.
LOCK_BASE="${STACK_RESTART_LOCK_DIR:-/run/lock}"
mkdir -p "$LOCK_BASE" 2>/dev/null || true
if [ ! -w "$LOCK_BASE" ]; then
    LOCK_BASE="${TMPDIR:-/tmp}"
    mkdir -p "$LOCK_BASE" 2>/dev/null || true
fi
LOCKFILE="${LOCK_BASE}/stack-restart.lock"
if command -v flock >/dev/null 2>&1; then
    # Debian 13 enables fs.protected_regular=2: O_CREAT on an existing
    # foreign-owned file in a sticky world-writable dir (/run/lock) is denied
    # even for root. Create the lock best-effort, then flock it read-only —
    # flock(2) only needs a valid descriptor, never write access.
    touch "$LOCKFILE" 2>/dev/null || true
    if [ ! -r "$LOCKFILE" ]; then
        echo "❌ Cannot open lock file at $LOCKFILE (permission denied?). Aborting."
        exit 1
    fi
    exec 200<"$LOCKFILE"
    if ! flock -n 200; then
        echo "⚠️ Another stack start/restart is already running. Skipping concurrent execution (exit 75)."
        exit 75
    fi
else
    # macOS bash 3.2 fallback (no flock): mkdir is atomic.
    STACK_LOCKDIR="${LOCK_BASE}/stack-restart.lockdir"
    if ! mkdir "$STACK_LOCKDIR" 2>/dev/null; then
        echo "⚠️ Another stack start/restart is already running. Skipping concurrent execution (exit 75)."
        exit 75
    fi
fi

echo ""
echo "────────────────────────────────────────────────────────────────────────"
echo "🚀 DEPLOYMENT STARTING..."
echo "────────────────────────────────────────────────────────────────────────"

# ─── domains.csv relocation (one-time migration) ───────────────────────────
# domains.csv lives in config/ now: the dashboard container writes it through
# the config/ directory mount, where atomic os.replace() works (the old
# repo-root file was a single-file bind mount — every save was a truncating
# in-place rewrite). Move the legacy file on the first boot after upgrading;
# a harmless no-op afterwards.
if [ -f "domains.csv" ]; then
    if [ ! -f "config/domains.csv" ]; then
        mv domains.csv config/domains.csv
        echo "   📦 Migrated domains.csv → config/domains.csv (atomic dashboard saves)"
    else
        echo "   ⚠️ domains.csv exists both at the repo root and in config/. Using config/domains.csv."
        echo "      If the root file has newer content, merge it into config/domains.csv and delete it."
    fi
fi

# ─── Security-tier self-heal (pinned-IP chicken-and-egg) ────────────────────
# Moved into scripts/init.d/03-security-tier.sh: on a clean clone the tier
# bind-mount sources (valkey-generated.conf, config.yaml.local, acquis.yaml,
# profiles.yaml) must be rendered BEFORE 'docker compose up' creates the
# containers, and the tier must be up BEFORE generate-config.py pins the live
# IPs. The init.d chain encodes exactly that order; sourcing it here (before
# 02-credentials.sh) started postgres with empty credentials on clean clones.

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

# Determine which hosts file to use (support for running inside dashboard container)
HOSTS_FILE="/etc/hosts"
if [ -f "/etc/hosts-host" ]; then
    HOSTS_FILE="/etc/hosts-host"
fi

# Verify if DASHBOARD_INTERNAL is set but we are not in a container (L7)
if [[ "$DASHBOARD_INTERNAL" == "true" ]]; then
    if [ ! -f /.dockerenv ] && ! grep -qE 'docker|lxc' /proc/1/cgroup 2>/dev/null; then
        echo "   ⚠️ WARNING: DASHBOARD_INTERNAL=true was set in host environment. Ignoring container logic."
        export DASHBOARD_INTERNAL="false"
    fi
fi

trap cleanup EXIT INT TERM


# =============================================================================
# EXECUTE MODULES
# =============================================================================
for script in ./scripts/init.d/*.sh; do
    if [ -x "$script" ] || [ -f "$script" ]; then
        source "$script"
    fi
done

# =============================================================================
# DONE
# =============================================================================


# ⏲️ Calculate Duration
END_TIME=$(date +%s)
DURATION=$((END_TIME - START_TIME))

echo ""
echo "────────────────────────────────────────────────────────────────────────"
echo "✅ DEPLOYMENT COMPLETE! (Total time: ${DURATION}s)"
echo "────────────────────────────────────────────────────────────────────────"
echo "🌐 SSO ADMIN DASHBOARD:"
echo "   ➜ https://${DASHBOARD_SUBDOMAIN:-dashboard}.${DOMAIN}/"
echo "────────────────────────────────────────────────────────────────────────"
echo ""
