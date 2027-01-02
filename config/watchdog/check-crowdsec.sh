#!/bin/sh

# CrowdSec Health Check Script - Monitors CrowdSec status via Docker
# Sends Telegram alert if CrowdSec or bouncers are having issues

# Configuration
CROWDSEC_CONTAINER="${CROWDSEC_CONTAINER:-crowdsec}"
CROWDSEC_CHECK_INTERVAL=${WATCHDOG_CROWDSEC_CHECK_INTERVAL:-3600}
PROJECT_NAME="${PROJECT_NAME:-stack}"

# Colors for local logs
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[0;33m'
NC='\033[0m'

# Temp file paths declared here so the cleanup trap can always reference them,
# even if the script exits before they are created.
LOCK_DIR="/tmp/check-crowdsec.lock"
LOCK_OWNED=0
GROUP_DIR=""
BOUNCER_LIST_FILE=""
ACTIVE_BANS_FILE=""
REDIS_KEYS_FILE=""
ORPHAN_KEYS_FILE=""

cleanup() {
    rm -rf "$GROUP_DIR"
    rm -f  "$BOUNCER_LIST_FILE" "$ACTIVE_BANS_FILE" "$REDIS_KEYS_FILE" "$ORPHAN_KEYS_FILE"
    if [ "$LOCK_OWNED" -eq 1 ]; then
        rm -rf "$LOCK_DIR"
    fi
}
trap cleanup EXIT INT TERM

# Prevent overlapping cron runs
if ! mkdir "$LOCK_DIR" 2>/dev/null; then
    if [ -f "$LOCK_DIR/pid" ]; then
        LOCK_PID=$(cat "$LOCK_DIR/pid" 2>/dev/null)
        if [ -n "$LOCK_PID" ] && kill -0 "$LOCK_PID" 2>/dev/null; then
            echo "⏳ Previous CrowdSec health check still running (PID $LOCK_PID), skipping."
            exit 0
        fi
    fi
    # Stale lock from a crashed/killed run
    rm -rf "$LOCK_DIR"
    if ! mkdir "$LOCK_DIR" 2>/dev/null; then
        echo "⏳ Could not acquire lock, skipping."
        exit 0
    fi
fi
LOCK_OWNED=1
echo "$$" > "$LOCK_DIR/pid"

echo "🛡️ Starting CrowdSec health check..."

# Add a startup delay to avoid race conditions with other services booting
if [ ! -f "/tmp/crowdsec_check_settled" ]; then
    echo "⏳ Sleeping 30s to allow the stack and docker daemon to settle..."
    sleep 30
    touch "/tmp/crowdsec_check_settled"
fi

# Guard: if Telegram credentials are not configured, degrade gracefully
if [ -z "${WATCHDOG_TELEGRAM_BOT_TOKEN:-}" ] || [ -z "${WATCHDOG_TELEGRAM_RECIPIENT_ID:-}" ]; then
    echo "⚠️  Warning: Telegram credentials not configured — alerts will be logged locally only."
fi
# Shared Telegram helper (visual contract): escape_html,
# tg_event/tg_resolved and tg_send with safe truncation + plain-text fallback.
. "${WATCHDOG_LIB_TELEGRAM:-/lib-telegram.sh}"

# --- Alert dedup (same policy as check-system.sh) -----------------------------
# First occurrence pages; repeats are suppressed for WATCHDOG_ALERT_REPEAT_HOURS;
# clearing the key on the OK path sends a single recovery notice per episode.
ALERT_STATE_DIR="${WATCHDOG_ALERT_STATE_DIR:-/tmp/watchdog_alert_state}"
ALERT_REPEAT_S=$(( ${WATCHDOG_ALERT_REPEAT_HOURS:-24} * 3600 ))

alert_key() {
    KEY="$1"; EMOJI="$2"; TITLE="$3"; BODY="$4"; ACTION="${5:-}"
    STATE_FILE="$ALERT_STATE_DIR/$KEY"
    if [ -f "$STATE_FILE" ]; then
        LAST=$(cat "$STATE_FILE" 2>/dev/null || echo 0)
        case "$LAST" in ''|*[!0-9]*) LAST=0;; esac
        NOW=$(date +%s)
        if [ $((NOW - LAST)) -lt "$ALERT_REPEAT_S" ]; then
            echo "🔇 '$KEY' suppressed (re-reminds every $(( ALERT_REPEAT_S / 3600 ))h)"
            return
        fi
    fi
    # Seal the state only when the delivery succeeded: a failed send (network
    # blip, Telegram rate limit) must let the next cycle retry naturally
    # instead of suppressing this alert for a full repeat cycle.
    if tg_event "$EMOJI" "$TITLE" "$BODY" "$ACTION"; then
        mkdir -p "$ALERT_STATE_DIR"
        echo "$(date +%s)" > "$STATE_FILE"
    fi
}

clear_key() {
    KEY="$1"
    STATE_FILE="$ALERT_STATE_DIR/$KEY"
    if [ -f "$STATE_FILE" ]; then
        rm -f "$STATE_FILE"
        tg_resolved "CrowdSec" "$KEY"
    fi
}

# Helper: Convert IPv4 to long integer
ip2long() {
    IFS='.' read -r ip1 ip2 ip3 ip4 <<EOF
$1
EOF
    echo "$(( (ip1 << 24) + (ip2 << 16) + (ip3 << 8) + ip4 ))"
}

# Helper: Check if IPv4 is in CIDR range
in_cidr() {
    _ip=$1
    _cidr=$2
    
    _net=$(echo "$_cidr" | cut -d/ -f1)
    _mask=$(echo "$_cidr" | cut -s -d/ -f2)
    
    if [ -z "$_mask" ]; then
        [ "$_ip" = "$_net" ] && return 0 || return 1
    fi
    
    # Ensure both are valid IPv4 (simple check)
    if ! echo "$_ip" | grep -qE '^([0-9]{1,3}\.){3}[0-9]{1,3}$' || ! echo "$_net" | grep -qE '^([0-9]{1,3}\.){3}[0-9]{1,3}$'; then
        return 1
    fi
    
    _ip_long=$(ip2long "$_ip")
    _net_long=$(ip2long "$_net")
    
    _mask_long=$(( 0xFFFFFFFF << (32 - _mask) ))
    
    [ $(( _ip_long & _mask_long )) -eq $(( _net_long & _mask_long )) ] && return 0 || return 1
}


# Verify docker socket is available
if [ ! -S /var/run/docker.sock ]; then
    printf '%b\n' "${RED}❌ Error: Docker socket not available.${NC}"
    exit 1
fi

# Check if CrowdSec container is running (with retries for robustness)
MAX_RETRIES=5
RETRY_COUNT=0
CONTAINER_STATUS=""
REAL_CONTAINER_ID=""

while [ $RETRY_COUNT -lt $MAX_RETRIES ]; do
    # 1. Try finding by project + service labels (standard compose)
    if [ -n "$PROJECT_NAME" ]; then
        REAL_CONTAINER_ID=$(docker ps -aq --filter "label=com.docker.compose.project=$PROJECT_NAME" --filter "label=com.docker.compose.service=crowdsec" 2>/dev/null | head -n 1)
    fi

    # 2. Try finding by service label alone (handles project name mismatches)
    if [ -z "$REAL_CONTAINER_ID" ]; then
        REAL_CONTAINER_ID=$(docker ps -aq --filter "label=com.docker.compose.service=crowdsec" 2>/dev/null | head -n 1)
    fi

    # 3. Try finding by exact name match (handles custom non-compose setups)
    if [ -z "$REAL_CONTAINER_ID" ]; then
        REAL_CONTAINER_ID=$(docker ps -aq --filter "name=^/${CROWDSEC_CONTAINER}$" 2>/dev/null | head -n 1)
    fi

    # 4. Fallback to name substring match, excluding crowdsec-web-ui to avoid false matching
    if [ -z "$REAL_CONTAINER_ID" ]; then
        REAL_CONTAINER_ID=$(docker ps -a --filter "name=$CROWDSEC_CONTAINER" --format "{{.ID}}|{{.Names}}" 2>/dev/null | grep -v "web-ui" | head -n 1 | cut -d'|' -f1)
    fi

    # Only break the loop if we found the ID AND successfully queried its status
    if [ -n "$REAL_CONTAINER_ID" ]; then
        CONTAINER_STATUS=$(docker inspect -f '{{.State.Status}}' "$REAL_CONTAINER_ID" 2>/dev/null)
        if [ -n "$CONTAINER_STATUS" ]; then
            break
        fi
    fi

    RETRY_COUNT=$((RETRY_COUNT + 1))
    if [ $RETRY_COUNT -lt $MAX_RETRIES ]; then
        printf '%b\n' "${YELLOW}⚠️ Warning: CrowdSec container not found or Docker API error (Attempt $RETRY_COUNT/$MAX_RETRIES). Retrying in 5s...${NC}"
        sleep 5
    fi
done

if [ -z "$REAL_CONTAINER_ID" ] || [ -z "$CONTAINER_STATUS" ]; then
    printf '%b\n' "${RED}❌ CrowdSec container not found or Docker API error after $MAX_RETRIES attempts!${NC}"
    alert_key "crowdsec_down" "🔴" "CrowdSec: container down" \
        "CrowdSec container not found or Docker API error" \
        "Check if the container exists and is properly configured. If necessary, restart it (<code>make restart crowdsec</code>)."
    exit 1
fi

# Update variable to use the ID for subsequent commands
CROWDSEC_CONTAINER="$REAL_CONTAINER_ID"

if [ "$CONTAINER_STATUS" != "running" ]; then
    printf '%b\n' "${RED}❌ CrowdSec container is not running (status: $CONTAINER_STATUS)${NC}"
    alert_key "crowdsec_down" "🔴" "CrowdSec: container down" \
        "CrowdSec container is <b>not running</b> (status: <code>$(escape_html "${CONTAINER_STATUS}")</code>)" \
        "Restart the CrowdSec container (<code>make restart crowdsec</code>)."
    exit 1
fi

clear_key "crowdsec_down"
printf '%b\n' "${GREEN}✅ CrowdSec container is running${NC}"

# Check CrowdSec PostgreSQL Database status (if container exists)
DB_CONTAINER_ID=""
if [ -n "$PROJECT_NAME" ]; then
    DB_CONTAINER_ID=$(docker ps -aq --filter "label=com.docker.compose.project=$PROJECT_NAME" --filter "label=com.docker.compose.service=crowdsec-db" 2>/dev/null | head -n 1)
fi
if [ -z "$DB_CONTAINER_ID" ]; then
    DB_CONTAINER_ID=$(docker ps -aq --filter "label=com.docker.compose.service=crowdsec-db" 2>/dev/null | head -n 1)
fi

if [ -n "$DB_CONTAINER_ID" ]; then
    DB_STATUS=$(docker inspect -f '{{.State.Status}}' "$DB_CONTAINER_ID" 2>/dev/null || echo "none")
    DB_HEALTH=$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' "$DB_CONTAINER_ID" 2>/dev/null || echo "none")

    if [ "$DB_STATUS" != "running" ] || [ "$DB_HEALTH" = "unhealthy" ]; then
        printf '%b\n' "${RED}❌ CrowdSec PostgreSQL DB is not healthy (status: $DB_STATUS, health: $DB_HEALTH)${NC}"
        alert_key "crowdsec_db" "🔴" "CrowdSec: database unhealthy" \
            "CrowdSec PostgreSQL database is <b>unhealthy or stopped</b> (status: <code>$(escape_html "${DB_STATUS}")</code>, health: <code>$(escape_html "${DB_HEALTH}")</code>)" \
            "Check Postgres logs (<code>make logs crowdsec-db</code>)."
        exit 1
    fi
    clear_key "crowdsec_db"
    printf '%b\n' "${GREEN}✅ CrowdSec PostgreSQL DB is healthy${NC}"
fi

# Check LAPI status.
#
# Classification MUST precede any self-heal: under load, cscli fails at the
# transport layer and CrowdSec v1.8.3 prefixes that with the SAME "failed to
# authenticate to Local API (LAPI): ..." wording used for real credential
# errors (2027-01-02, production: a connection-refused during a traffic peak
# triggered `cscli machines add --force` + a container restart mid-peak).
# So: retry first (most failures are transient), then classify strictly —
# transport errors only alert, only unambiguous credential errors self-heal.
lapi_status() {
    LAPI_STATUS=$(docker exec "$CROWDSEC_CONTAINER" cscli lapi status 2>&1)
    LAPI_EXIT_CODE=$?
}

lapi_status
LAPI_RETRY=0
while [ $LAPI_EXIT_CODE -ne 0 ] && [ "$LAPI_RETRY" -lt "${LAPI_RETRY_ATTEMPTS:-2}" ]; do
    LAPI_RETRY=$((LAPI_RETRY + 1))
    printf '%b\n' "${YELLOW}⏳ LAPI check failed — retrying ($LAPI_RETRY/${LAPI_RETRY_ATTEMPTS:-2}) in ${LAPI_RETRY_DELAY:-3}s...${NC}"
    sleep "${LAPI_RETRY_DELAY:-3}"
    lapi_status
done

AUTH_ERROR=0
if [ $LAPI_EXIT_CODE -ne 0 ]; then
    if echo "$LAPI_STATUS" | grep -qiE "dial tcp|read tcp|write tcp|broken pipe|connection refused|connection reset|timeout|deadline exceeded|(^|[^a-zA-Z])EOF([^a-zA-Z]|$)|(^|[^0-9])50[234]([^0-9]|$)"; then
        # Transport/network failure: the LAPI is unreachable (saturation,
        # restart in progress, network). Re-registering machines cannot help
        # and a container restart would worsen a load peak — alert only.
        printf '%b\n' "${YELLOW}⚠️  LAPI failure looks like a transport/network error, NOT a credential mismatch — skipping credential self-heal.${NC}"
    elif echo "$LAPI_STATUS" | grep -qiE "machine.*not found|unauthorized|(^|[^0-9])401([^0-9]|$)|incorrect username or password|invalid login"; then
        AUTH_ERROR=1
    fi
fi

if [ "$AUTH_ERROR" = "1" ]; then
    printf '%b\n' "${YELLOW}🔧 Self-healing: CrowdSec machine credentials mismatch. Re-registering...${NC}"
    docker exec "$CROWDSEC_CONTAINER" cscli machines add --auto -f /etc/crowdsec/local_api_credentials.yaml --force >/dev/null 2>&1 || true
    docker restart "$CROWDSEC_CONTAINER" >/dev/null 2>&1 || true
    # CrowdSec takes ~15-25s to serve again (hub reload + collections + CAPI
    # pull): poll until the LAPI answers instead of a fixed sleep 5 — the
    # worst case is 10s settle + 8 polls x 4s = 42s before giving up.
    sleep "${LAPI_RESTART_SETTLE:-10}"
    lapi_status
    LAPI_POLL=0
    while [ $LAPI_EXIT_CODE -ne 0 ] && [ "$LAPI_POLL" -lt "${LAPI_RESTART_POLL_TRIES:-8}" ]; do
        LAPI_POLL=$((LAPI_POLL + 1))
        printf '%b\n' "${YELLOW}⏳ LAPI still starting after re-registration — polling ($LAPI_POLL/${LAPI_RESTART_POLL_TRIES:-8})...${NC}"
        sleep "${LAPI_RESTART_POLL_DELAY:-4}"
        lapi_status
    done
    if [ $LAPI_EXIT_CODE -eq 0 ]; then
        printf '%b\n' "${GREEN}✅ Self-healing succeeded: CrowdSec machine registered and healthy.${NC}"
        tg_event "🟡" "CrowdSec: auto-repair completed" \
            "CrowdSec machine credentials were desynchronized and have been successfully <b>re-registered</b> in the database."
    fi
fi

if [ $LAPI_EXIT_CODE -ne 0 ]; then
    printf '%b\n' "${RED}❌ CrowdSec LAPI is not healthy!${NC}"
    echo "$LAPI_STATUS"
    # Strip HTML special characters from LAPI output before embedding in the alert
    # to prevent broken HTML formatting in Telegram.
    LAPI_SAFE=$(echo "$LAPI_STATUS" | head -5 | sed 's/&/\&amp;/g; s/</\&lt;/g; s/>/\&gt;/g')
    alert_key "lapi_down" "🔴" "CrowdSec: LAPI unhealthy" \
        "CrowdSec LAPI is <b>not healthy</b>. Error output:
<pre>${LAPI_SAFE}</pre>" \
        "Check CrowdSec logs, and if necessary, restart the container (<code>make restart crowdsec</code>)."
    exit 1
fi

clear_key "lapi_down"
printf '%b\n' "${GREEN}✅ CrowdSec LAPI is healthy${NC}"

# Check AppSec status (if enabled)
if [ "${CROWDSEC_APPSEC_ENABLED:-true}" != "false" ]; then
    # Probe with the dedicated healthcheck key (registered as the
    # 'watchdog-appsec-healthcheck' bouncer): an authorized request gets a
    # clean 200 {"action":"allow"} without flooding CrowdSec logs (a keyless
    # or headerless probe logs an error per probe, ~288/day). NOTE: AppSec
    # authenticates via X-Crowdsec-Appsec-Api-Key — X-Api-Key is the LAPI
    # header and is ignored here — AND requires the protocol headers
    # (Ip/Host/Uri/Verb). Degrades safely: ANY HTTP response (401/403/405/500)
    # proves the listener is serving — only a network failure means down.
    # The key is piped via stdin (read inside the container) instead of an
    # exec env flag, so it never appears in the process argv (ps).
    APPSEC_STATUS=$(printf '%s\n' "${WATCHDOG_APPSEC_API_KEY:-}" | docker exec -i "$CROWDSEC_CONTAINER" sh -c 'read -r AK; wget -qO- -S -U "watchdog-probe/1.0" --header "X-Crowdsec-Appsec-Api-Key: $AK" --header "X-Crowdsec-Appsec-Ip: 127.0.0.1" --header "X-Crowdsec-Appsec-Host: localhost" --header "X-Crowdsec-Appsec-Uri: /" --header "X-Crowdsec-Appsec-Verb: GET" http://localhost:7422/ 2>&1')
    APPSEC_RC=$?
    if [ "$APPSEC_RC" -ne 0 ] && ! echo "$APPSEC_STATUS" | grep -q "HTTP/1\."; then
        printf '%b\n' "${RED}❌ CrowdSec AppSec WAF is not healthy / not listening on port 7422!${NC}"
        alert_key "appsec_down" "🔴" "CrowdSec: AppSec WAF unhealthy" \
            "CrowdSec AppSec WAF is <b>not healthy / not listening on port 7422</b>" \
            "Check CrowdSec logs. Verify if the AppSec block is in <code>acquis.yaml</code> and rules are loaded."
        exit 1
    fi
    clear_key "appsec_down"
    printf '%b\n' "${GREEN}✅ CrowdSec AppSec WAF is healthy${NC}"
fi

# Check registered bouncers.
# CROWDSEC_BOUNCER_ENABLED=false is a supported configuration (the in-traefik
# plugin can deadlock under yaegi): skip bouncer self-heal/registration and
# staleness alerts entirely — otherwise the watchdog re-registers a bouncer
# that will never connect and pages hourly with false "stale bouncer" alerts.
BOUNCER_CHECK=1
if [ "${CROWDSEC_BOUNCER_ENABLED:-true}" = "false" ]; then
    BOUNCER_CHECK=0
    echo "ℹ️  Bouncer plugin disabled (CROWDSEC_BOUNCER_ENABLED=false) — skipping bouncer self-heal/staleness checks."
fi
BOUNCERS=$(docker exec "$CROWDSEC_CONTAINER" cscli bouncers list -o json 2>/dev/null)
BOUNCER_COUNT=$(echo "$BOUNCERS" | jq 'length' 2>/dev/null || echo "0")

# A transient listing failure must not look like "no bouncers": the self-heal
# would delete the live bouncer and a failed re-add would leave its key gone
# (LAPI 403 fail-open). Skip the delete/re-add and staleness paths instead.
if [ "$BOUNCER_CHECK" = "1" ] && ! echo "$BOUNCERS" | jq -e 'type=="array"' >/dev/null 2>&1; then
    echo "⚠️ Could not list bouncers from LAPI (transient docker/cscli failure) — skipping bouncer self-heal/staleness checks this run."
    alert_key "bouncer_list_error" "🟠" "CrowdSec: bouncer check failed" \
        "The watchdog could not list bouncers from LAPI — bouncer self-heal and staleness checks were <b>skipped</b> this run."
    BOUNCER_CHECK=0
    BOUNCERS="[]"
    BOUNCER_COUNT="unknown"
fi

if [ "$BOUNCER_CHECK" = "1" ] && [ -n "$WATCHDOG_APPSEC_API_KEY" ]; then
    # LAPI auth probe with the DEDICATED healthcheck key — never with the
    # traefik-bouncer key: LAPI registers every authenticated source IP as an
    # auto-created 'traefik-bouncer@<ip>' clone, so probing from the watchdog
    # polluted the registry with stale 'curl' clones on every watchdog IP
    # change. Running inside the crowdsec container the source IP is 127.0.0.1
    # (stable) and any clone lands under the already-excluded
    # 'watchdog-appsec-healthcheck' identity. Key piped via stdin (never argv).
    HTTP_CODE=$(printf '%s\n' "$WATCHDOG_APPSEC_API_KEY" | docker exec -i "$CROWDSEC_CONTAINER" sh -c 'read -r KEY; wget -qO- -S -U "watchdog-probe/1.0" --header "X-Api-Key: $KEY" -T 20 "http://localhost:8080/v1/decisions/stream?startup=true" 2>&1' | sed -n 's/^ *HTTP\/1\.[01] \([0-9]*\).*/\1/p' | head -n 1)

    # Check if traefik-bouncer is registered
    HAS_TRAEFIK_BOUNCER=$(echo "$BOUNCERS" | jq -r '.[] | select(.name == "traefik-bouncer") | .name' 2>/dev/null)

    if [ -n "$HTTP_CODE" ] && [ "$HTTP_CODE" != "200" ]; then
        # The healthcheck identity itself is broken (boot registration failed,
        # key rotated out-of-band). Never re-register traefik-bouncer because
        # of it: the traefik key lives in the generated edge config.
        printf '%b\n' "${RED}❌ LAPI auth probe failed with the dedicated healthcheck key (HTTP $HTTP_CODE)${NC}"
        alert_key "lapi_probe_auth" "🔴" "CrowdSec: LAPI rejected watchdog key" \
            "CrowdSec LAPI rejected the watchdog's healthcheck key (HTTP <code>$(escape_html "${HTTP_CODE}")</code>)" \
            "Re-run <code>make start</code> so 06-boot.sh re-registers <code>watchdog-appsec-healthcheck</code>."
    elif [ "$HTTP_CODE" = "200" ]; then
        clear_key "lapi_probe_auth"
    fi

    if [ -z "$HAS_TRAEFIK_BOUNCER" ]; then
        printf '%b\n' "${YELLOW}🔧 Self-healing: traefik-bouncer is missing from LAPI. Re-registering...${NC}"

        # Delete the bouncer if it exists to avoid duplicate/mismatched registration
        docker exec "$CROWDSEC_CONTAINER" cscli bouncers delete traefik-bouncer >/dev/null 2>&1 || true

        # Register the bouncer securely
        ADD_OUTPUT=$(echo "${CROWDSEC_LAPI_KEY}" | docker exec -i "$CROWDSEC_CONTAINER" sh -c 'read -r KEY && cscli bouncers add traefik-bouncer --key "$KEY"' 2>&1)
        ADD_EXIT=$?

        if [ $ADD_EXIT -eq 0 ]; then
            printf '%b\n' "${GREEN}✅ Self-healing succeeded: traefik-bouncer registered successfully.${NC}"
            # Refresh bouncer list and count
            BOUNCERS=$(docker exec "$CROWDSEC_CONTAINER" cscli bouncers list -o json 2>/dev/null)
            BOUNCER_COUNT=$(echo "$BOUNCERS" | jq 'length' 2>/dev/null || echo "0")
            tg_event "🟡" "CrowdSec: auto-repair completed" \
                "traefik-bouncer was missing from LAPI and has been successfully <b>re-registered</b>."
        else
            printf '%b\n' "${RED}❌ Self-healing failed: $ADD_OUTPUT${NC}"
            tg_event "🔴" "CrowdSec: auto-repair failed" \
                "traefik-bouncer is missing, and re-registration failed. Error: <code>$(escape_html "$ADD_OUTPUT")</code>"
        fi
    fi
fi

if [ "$BOUNCER_CHECK" = "0" ]; then
    : # bouncer intentionally disabled — no "no bouncers registered" alert
elif [ "$BOUNCER_COUNT" = "0" ] || [ -z "$BOUNCER_COUNT" ]; then
    printf '%b\n' "${YELLOW}⚠️ No bouncers registered with CrowdSec${NC}"
    alert_key "no_bouncers" "🔴" "CrowdSec: no bouncers registered" \
        "No bouncers are registered with CrowdSec — no enforcement is active" \
        "Register the Traefik bouncer to enable protection. If they should be registered, try restarting the container (<code>make restart crowdsec</code>)."
else
    clear_key "no_bouncers"
    clear_key "bouncer_list_error"
    printf '%b\n' "${GREEN}✅ $BOUNCER_COUNT bouncer(s) registered${NC}"

    CURRENT_TIME=$(date +%s)
    STALE_THRESHOLD=600    # 10 minutes (to avoid false positives with Traefik plugins)
    PRUNE_THRESHOLD=172800 # 48 hours (to cleanup very old stale entries)

    # Use a temp directory to group bouncers
    GROUP_DIR=$(mktemp -d /tmp/crowdsec_bouncers_XXXXXX)

    # Process bouncers and group them by base name
    # NOTE: We read into a temp file first to avoid subshell variable scope issues
    BOUNCER_LIST_FILE=$(mktemp /tmp/crowdsec_list_XXXXXX)
    PRUNED_PARENTS=" "
    echo "$BOUNCERS" | jq -r '.[] | "\(.name)|\(.last_pull)|\(.created_at)"' 2>/dev/null > "$BOUNCER_LIST_FILE"

    while IFS='|' read -r full_name last_pull created_at; do
        # Extract base name (e.g., traefik-bouncer from traefik-bouncer@172.19.0.6)
        base_name=$(echo "$full_name" | cut -d'@' -f1)

        # The AppSec healthcheck identity never does a decisions pull: its
        # last_pull only updates when AppSec's internal auth cache re-validates
        # the key, so it can legitimately look older than STALE_THRESHOLD.
        # Its liveness is already covered by the AppSec probe above — skip it.
        if [ "$base_name" = "watchdog-appsec-healthcheck" ]; then
            continue
        fi

        IS_STALE=1
        IS_REALLY_OLD=0
        LAST_PULL_TS=""

        if [ -n "$last_pull" ] && [ "$last_pull" != "null" ]; then
            # Handle possible multiple instances by taking the first one if jq returned multiple
            last_pull_actual=$(echo "$last_pull" | head -n 1)
            LAST_PULL_TS=$(date -d "$last_pull_actual" +%s 2>/dev/null)

            # Only proceed if we got a valid timestamp
            if [ -n "$LAST_PULL_TS" ] && echo "$LAST_PULL_TS" | grep -q '^[0-9]\+$'; then
                DIFF=$((CURRENT_TIME - LAST_PULL_TS))
                [ $DIFF -le $STALE_THRESHOLD ] && IS_STALE=0
                [ $DIFF -gt $PRUNE_THRESHOLD ] && IS_REALLY_OLD=1
            fi
        else
            # last_pull is null: bouncer has never pulled yet.
            # Give it a grace period equal to STALE_THRESHOLD based on its creation time.
            # This avoids false positives on stack startup (Traefik takes ~1-2 min to connect).
            if [ -n "$created_at" ] && [ "$created_at" != "null" ]; then
                CREATED_TS=$(date -d "$created_at" +%s 2>/dev/null)
                if [ -n "$CREATED_TS" ] && echo "$CREATED_TS" | grep -q '^[0-9]\+$'; then
                    AGE=$((CURRENT_TIME - CREATED_TS))
                    [ $AGE -le $STALE_THRESHOLD ] && IS_STALE=0
                fi
            fi
        fi

        # NEVER auto-prune the main static bouncer
        if [ "$full_name" = "traefik-bouncer" ]; then
            # Record status for the group (always active, or staleness handled separately)
            if [ $IS_STALE -eq 0 ]; then
                touch "$GROUP_DIR/${base_name}.active"
            else
                echo "$full_name" >> "$GROUP_DIR/${base_name}.stale_list"
            fi
            continue
        fi

        # Auto-prune very old bouncers — do this BEFORE recording group status.
        # Guard LAST_PULL_TS: if it's empty (last_pull was null), use 0 to avoid arithmetic errors.
        if [ $IS_REALLY_OLD -eq 1 ]; then
            _lpts=${LAST_PULL_TS:-0}
            if [ $_lpts -gt 0 ]; then
                DIFF_H=$(( (CURRENT_TIME - _lpts) / 3600 ))
            else
                DIFF_H=0
            fi
            # Auto-created 'name@<ip>' clones (one per traefik container IP over
            # time) cannot be deleted directly: cscli only warns ("delete parent
            # bouncer instead") AND returns 0. Re-register the parent instead —
            # dropping it removes the stale clones; the same key recreates a
            # fresh entry on the next pull. Requires CROWDSEC_LAPI_KEY.
            # Only for the traefik-bouncer parent: re-registering any other
            # bouncer with the LAPI key would overwrite its own identity.
            if echo "$full_name" | grep -q "@"; then
                PARENT=$(echo "$full_name" | cut -d'@' -f1)
                if [ "$PARENT" != "traefik-bouncer" ]; then
                    printf '%b\n' "${YELLOW}🧹 Skipping auto-created bouncer $full_name (parent '$PARENT' is not auto-pruned)${NC}"
                    continue
                fi
                if [ -n "${CROWDSEC_LAPI_KEY:-}" ] && [ "$CROWDSEC_LAPI_KEY" != "REPLACE_ME" ]; then
                    case " $PRUNED_PARENTS " in
                        *" $PARENT "*) continue ;;
                    esac
                    PRUNED_PARENTS="$PRUNED_PARENTS $PARENT"
                    printf '%b\n' "${YELLOW}🧹 Re-registering bouncer '$PARENT' to drop stale auto-created clones (oldest: ${DIFF_H}h ago)${NC}"
                    docker exec "$CROWDSEC_CONTAINER" cscli bouncers delete "$PARENT" > /dev/null 2>&1
                    echo "${CROWDSEC_LAPI_KEY}" | docker exec -i "$CROWDSEC_CONTAINER" sh -c 'read -r KEY && cscli bouncers add '"$PARENT"' --key "$KEY"' > /dev/null 2>&1 || \
                        printf '%b\n' "${RED}   ⚠️ Failed to re-register '$PARENT' — check the key!${NC}"
                else
                    printf '%b\n' "${YELLOW}🧹 Skipping auto-created bouncer $full_name (CROWDSEC_LAPI_KEY not available in the watchdog)${NC}"
                fi
                continue # Skip to next bouncer — don't record this one in group status
            fi
            printf '%b\n' "${YELLOW}🧹 Auto-pruning very old bouncer: $full_name (last pull: ${DIFF_H}h ago)${NC}"
            docker exec "$CROWDSEC_CONTAINER" cscli bouncers delete "$full_name" > /dev/null 2>&1
            continue # Skip to next bouncer — don't record this one in group status
        fi

        # Record status for the group (only for non-pruned bouncers)
        if [ $IS_STALE -eq 0 ]; then
            touch "$GROUP_DIR/${base_name}.active"
        else
            echo "$full_name" >> "$GROUP_DIR/${base_name}.stale_list"
        fi
    done < "$BOUNCER_LIST_FILE"
    rm -f "$BOUNCER_LIST_FILE"
    BOUNCER_LIST_FILE=""

    # Evaluate groups and build alert message
    STALE_ALERTS=""
    for group_file in "$GROUP_DIR"/*.stale_list; do
        [ ! -f "$group_file" ] && continue

        base_name=$(basename "$group_file" .stale_list)

        # Only alert if there are NO active instances in this group
        if [ ! -f "$GROUP_DIR/${base_name}.active" ]; then
            while read -r name; do
                # Find the specific minutes for this name to include in alert
                last_pull=$(echo "$BOUNCERS" | jq -r ".[] | select(.name==\"$name\") | .last_pull" | head -n 1)

                MSG_TIME=""
                if [ -n "$last_pull" ] && [ "$last_pull" != "null" ]; then
                    LAST_PULL_TS=$(date -d "$last_pull" +%s 2>/dev/null)
                    if [ -n "$LAST_PULL_TS" ] && echo "$LAST_PULL_TS" | grep -q '^[0-9]\+$'; then
                        MINUTES=$(((CURRENT_TIME - LAST_PULL_TS) / 60))
                        MSG_TIME="${MINUTES} minutes ago"
                    else
                        MSG_TIME="unknown time"
                    fi
                else
                    MSG_TIME="never"
                fi

                STALE_ALERTS="${STALE_ALERTS}• <b>$(escape_html "$name")</b>: last pull was $(escape_html "$MSG_TIME")
"
                printf '%b\n' "${YELLOW}⚠️ Bouncer '$name' is STALE (last pull: ${MSG_TIME})${NC}"
            done < "$group_file"
        else
            printf '%b\n' "${GREEN}✅ Group '$base_name' is active (some instances are stale but at least one is healthy)${NC}"
        fi
    done

    if [ "$BOUNCER_CHECK" = "1" ] && [ -n "$STALE_ALERTS" ]; then
        alert_key "bouncers_stale" "🟠" "CrowdSec: stale bouncer(s)" \
            "Some bouncers appear to be stale:
${STALE_ALERTS}" \
            "Access the host to check CrowdSec log/status. If the issue persists, try restarting it (<code>make restart crowdsec</code>)."
    else
        clear_key "bouncers_stale"
    fi

    rm -rf "$GROUP_DIR"
    GROUP_DIR=""
fi

# Get current ban statistics
DECISIONS=$(docker exec "$CROWDSEC_CONTAINER" cscli decisions list -o json 2>/dev/null)
DECISION_COUNT=$(echo "$DECISIONS" | jq 'length' 2>/dev/null || echo "0")

if [ "$DECISION_COUNT" = "null" ] || [ -z "$DECISION_COUNT" ]; then
    DECISION_COUNT="0"
fi

printf '%b\n' "${GREEN}📊 Active decisions (bans): $DECISION_COUNT${NC}"

# Get metrics summary
ALERTS_24H=$(docker exec "$CROWDSEC_CONTAINER" cscli alerts list --since 24h -o json 2>/dev/null | jq 'length' 2>/dev/null || echo "0")
if [ "$ALERTS_24H" = "null" ] || [ -z "$ALERTS_24H" ]; then
    ALERTS_24H="0"
fi

printf '%b\n' "${GREEN}📊 Alerts in last 24h: $ALERTS_24H${NC}"

# A transient decisions fetch failure must not look like "zero active bans":
# the reconciler would classify every cached key as an orphan and mass-delete
# the ban cache. Only reconcile on a valid LAPI listing.
RECONCILER_OK=1
if ! echo "$DECISIONS" | jq -e 'type=="array"' >/dev/null 2>&1; then
    RECONCILER_OK=0
    echo "⚠️ Reconciler: could not fetch active decisions from LAPI — skipping cache reconciliation this run."
fi

# -------------------------------------------------------------------------
# Active CrowdSec Redis Cache Reconciliation (Strategy B)
# -------------------------------------------------------------------------
if [ "${CROWDSEC_ENABLED:-true}" != "false" ] && [ -n "${REDIS_PASSWORD:-}" ] && [ "$RECONCILER_OK" = "1" ]; then
    echo "🧹 Reconciler: Running cache check against Redis..."
    
    # 1. Locate Redis container
    REDIS_CONTAINER=""
    if [ -n "$PROJECT_NAME" ]; then
        REDIS_CONTAINER=$(docker ps -aq --filter "label=com.docker.compose.project=$PROJECT_NAME" --filter "label=com.docker.compose.service=redis" 2>/dev/null | head -n 1)
    fi
    if [ -z "$REDIS_CONTAINER" ]; then
        REDIS_CONTAINER=$(docker ps -aq --filter "label=com.docker.compose.service=redis" 2>/dev/null | head -n 1)
    fi
    
    if [ -n "$REDIS_CONTAINER" ] && [ "$(docker inspect -f '{{.State.Status}}' "$REDIS_CONTAINER" 2>/dev/null)" = "running" ]; then
        ACTIVE_BANS_FILE=$(mktemp /tmp/crowdsec_bans_XXXXXX)
        REDIS_KEYS_FILE=$(mktemp /tmp/crowdsec_rkeys_XXXXXX)
        ORPHAN_KEYS_FILE=$(mktemp /tmp/crowdsec_orphans_XXXXXX)

        # 2. Get active bans from CrowdSec LAPI
        echo "$DECISIONS" | jq -r '.[].decisions[].value' 2>/dev/null | sort -u > "$ACTIVE_BANS_FILE"

        # 3. Get all keys in DB 0
        docker exec "$REDIS_CONTAINER" valkey-cli -a "$REDIS_PASSWORD" --no-auth-warning -n 0 KEYS "*" 2>/dev/null | tr -d '\r' > "$REDIS_KEYS_FILE"

        # 4. Filter orphaned IP/CIDR keys in a single awk pass (avoids O(N*M) subshells)
        awk '
        function ip2int(ip,   o) {
            if (split(ip, o, ".") != 4) return -1
            if (o[1] < 0 || o[1] > 255 || o[2] < 0 || o[2] > 255 || o[3] < 0 || o[3] > 255 || o[4] < 0 || o[4] > 255) return -1
            return (((o[1] * 256) + o[2]) * 256 + o[3]) * 256 + o[4]
        }
        NR == FNR {
            if ($0 == "") next
            exact[$0] = 1
            if (index($0, "/") > 0 && $0 ~ /^([0-9]{1,3}\.){3}[0-9]{1,3}\/[0-9]{1,2}$/) {
                split($0, parts, "/")
                net = ip2int(parts[1])
                mask = parts[2] + 0
                if (net >= 0 && mask >= 0 && mask <= 32) {
                    div = 2 ^ (32 - mask)
                    cidrs[++nc] = int(net / div) "|" div
                }
            }
            next
        }
        {
            key = $0
            if (key == "") next
            base_ip = key
            sub(/^[^:]+:/, "", base_ip)
            sub(/_captcha$/, "", base_ip)
            is_v4 = (base_ip ~ /^([0-9]{1,3}\.){3}[0-9]{1,3}(\/[0-9]{1,2})?$/)
            is_v6 = (!is_v4 && base_ip ~ /^([0-9a-fA-F]{0,4}:){2,7}[0-9a-fA-F]{0,4}(\/[0-9]{1,3})?$/)
            if (!is_v4 && !is_v6) next

            if (base_ip in exact) next

            if (is_v4 && index(base_ip, "/") == 0 && nc > 0) {
                ipn = ip2int(base_ip)
                if (ipn >= 0) {
                    matched = 0
                    for (i = 1; i <= nc; i++) {
                        split(cidrs[i], c, "|")
                        if (int(ipn / c[2]) == c[1]) {
                            matched = 1
                            break
                        }
                    }
                    if (matched) next
                }
            }
            print key
        }
        ' "$ACTIVE_BANS_FILE" "$REDIS_KEYS_FILE" > "$ORPHAN_KEYS_FILE"

        ORPHAN_COUNT=$(wc -l < "$ORPHAN_KEYS_FILE" | tr -d ' ')
        if [ "${ORPHAN_COUNT:-0}" -gt 0 ]; then
            echo "🧹 Reconciler: Removing $ORPHAN_COUNT orphaned cache key(s) from Redis DB 0..."
            xargs -r -n 500 docker exec "$REDIS_CONTAINER" valkey-cli -a "$REDIS_PASSWORD" --no-auth-warning -n 0 DEL < "$ORPHAN_KEYS_FILE" >/dev/null 2>&1 || true
        fi

        rm -f "$ACTIVE_BANS_FILE" "$REDIS_KEYS_FILE" "$ORPHAN_KEYS_FILE"
        ACTIVE_BANS_FILE=""
        REDIS_KEYS_FILE=""
        ORPHAN_KEYS_FILE=""
        echo "✅ Reconciler: Cache reconciliation completed."
    else
        echo "⚠️ Reconciler: Redis container not found or not running."
    fi
fi

echo ""
echo "✅ CrowdSec health check completed successfully."
echo "📊 Summary:"
echo "   - Container status: running"
echo "   - LAPI: healthy"
echo "   - Registered bouncers: $BOUNCER_COUNT"
echo "   - Active bans: $DECISION_COUNT"
echo "   - Alerts (24h): $ALERTS_24H"

# =============================================================================
# Pinned-IP drift check
# The bouncer config pins crowdsecLapiHost / crowdsecAppsecHost /
# redisCacheHost to container IPs resolved at config-generation time. If the
# crowdsec or redis containers are recreated, those IPs change and the
# generated config goes stale (the bouncer then silently fail-opens on every
# request). Alert when the generated config no longer matches the live
# containers. Fix: regenerate the config (make start) + restart traefik.
# =============================================================================
DYN_CONFIG_FILE="${WATCHDOG_DYN_CONFIG_FILE:-/traefik-dynamic-config/routers-generated.yaml}"

# Docker 29.x renders .IPAddress (now netip.Addr) as the literal string
# 'invalid IP' when the container has no IP on that network yet (starting,
# recreated). Normalize it to empty so the drift check treats it as
# 'not resolvable yet' instead of comparing a bogus value against the pin.
is_valid_ip() {
    echo "$1" | grep -qE '^([0-9]{1,3}\.){3}[0-9]{1,3}$'
}

if [ -f "$DYN_CONFIG_FILE" ] && [ -n "$PROJECT_NAME" ]; then
    echo ""
    echo "🔍 Checking pinned-IP drift (generated config vs live containers)..."

    CS_ID=$(docker ps -aq --filter "label=com.docker.compose.project=$PROJECT_NAME" --filter "label=com.docker.compose.service=crowdsec" 2>/dev/null | head -n 1)
    RD_ID=$(docker ps -aq --filter "label=com.docker.compose.project=$PROJECT_NAME" --filter "label=com.docker.compose.service=redis" 2>/dev/null | head -n 1)
    LIVE_LAPI=$(docker inspect -f '{{(index .NetworkSettings.Networks "crowdsec").IPAddress}}' "$CS_ID" 2>/dev/null)
    LIVE_REDIS=$(docker inspect -f '{{(index .NetworkSettings.Networks "anubis").IPAddress}}' "$RD_ID" 2>/dev/null)
    is_valid_ip "$LIVE_LAPI" || LIVE_LAPI=""
    is_valid_ip "$LIVE_REDIS" || LIVE_REDIS=""

    # Pinned values from the generated config (first occurrence wins).
    CFG_LAPI=$(grep -m1 'crowdsecLapiHost:' "$DYN_CONFIG_FILE" | sed 's/^.*crowdsecLapiHost: *//' | cut -d: -f1)
    CFG_REDIS=$(grep -m1 'redisCacheHost:' "$DYN_CONFIG_FILE" | sed 's/^.*redisCacheHost: *//' | cut -d: -f1)

    if [ -z "$CFG_LAPI" ] || [ -z "$CFG_REDIS" ]; then
        echo "ℹ️  Drift check: bouncer not present in the generated config (CROWDSEC_BOUNCER_ENABLED=false) — nothing to compare."
    elif [ -z "$LIVE_LAPI" ] || [ -z "$LIVE_REDIS" ]; then
        echo "⚠️  Drift check: could not resolve live crowdsec/redis IPs — skipping."
    elif [ "$CFG_LAPI" != "$LIVE_LAPI" ] || [ "$CFG_REDIS" != "$LIVE_REDIS" ]; then
        # The net-watcher daemon regenerates the config seconds after a
        # container recreation. Give it a grace period and re-check: a drift
        # that is already healing must not page anyone.
        echo "🚨 Drift detected — re-checking in 30s (net-watcher auto-heal may be in flight)..."
        sleep 30
        LIVE_LAPI=$(docker inspect -f '{{(index .NetworkSettings.Networks "crowdsec").IPAddress}}' "$CS_ID" 2>/dev/null)
        LIVE_REDIS=$(docker inspect -f '{{(index .NetworkSettings.Networks "anubis").IPAddress}}' "$RD_ID" 2>/dev/null)
        is_valid_ip "$LIVE_LAPI" || LIVE_LAPI=""
        is_valid_ip "$LIVE_REDIS" || LIVE_REDIS=""
        CFG_LAPI=$(grep -m1 'crowdsecLapiHost:' "$DYN_CONFIG_FILE" | sed 's/^.*crowdsecLapiHost: *//' | cut -d: -f1)
        CFG_REDIS=$(grep -m1 'redisCacheHost:' "$DYN_CONFIG_FILE" | sed 's/^.*redisCacheHost: *//' | cut -d: -f1)
        if [ -z "$LIVE_LAPI" ] || [ -z "$LIVE_REDIS" ]; then
            echo "ℹ️  Drift re-check: live crowdsec/redis IPs still unresolvable (containers starting?) — skipping, no alert."
        elif [ "$CFG_LAPI" != "$LIVE_LAPI" ] || [ "$CFG_REDIS" != "$LIVE_REDIS" ]; then
            echo "🚨 Drift persists after the grace period! generated (LAPI=$CFG_LAPI, redis=$CFG_REDIS) vs live (LAPI=$LIVE_LAPI, redis=$LIVE_REDIS)"
            alert_key "config_drift" "🔴" "CrowdSec: config drift" \
                "The bouncer's pinned IPs no longer match the live containers and the net-watcher auto-heal did not resolve it.
- generated: LAPI <code>$(escape_html "${CFG_LAPI:-?}")</code>, Redis <code>$(escape_html "${CFG_REDIS:-?}")</code>
- live: LAPI <code>$(escape_html "${LIVE_LAPI:-?}")</code>, Redis <code>$(escape_html "${LIVE_REDIS:-?}")</code>" \
                "Regenerate the config (<code>make start</code>) and restart traefik. Check <code>journalctl -u traefik-net-watcher</code> for regeneration failures."
        else
            clear_key "config_drift"
            echo "✅ Drift self-healed within the grace period (net-watcher regenerated the config)."
        fi
    else
        clear_key "config_drift"
        echo "✅ Drift check: pinned IPs match the live containers (LAPI=$LIVE_LAPI, redis=$LIVE_REDIS)."
    fi
fi

# =============================================================================
# Traefik network-attachment check
# Pinned IPs are only reachable if the traefik container is attached to the
# `crowdsec` (LAPI/AppSec) and `anubis` (redis) networks. Those attachments
# come from docker-compose-edge.yaml + ensure-networks.sh; a container
# recreated before that fix silently loses them and the bouncer fail-opens
# on every request even though the pinned IPs still match. Alert on detach.
# Fix: run ensure-networks.sh (or make start) to re-attach.
# =============================================================================
if [ -f "$DYN_CONFIG_FILE" ] && [ -n "$PROJECT_NAME" ]; then
    echo ""
    echo "🔍 Checking traefik network attachments (crowdsec, anubis)..."

    TR_ID=$(docker ps -aq --filter "label=com.docker.compose.project=$PROJECT_NAME" --filter "label=com.docker.compose.service=traefik" 2>/dev/null | head -n 1)
    if [ -z "$TR_ID" ]; then
        echo "⚠️  Attachment check: traefik container not found — skipping."
    else
        DETACHED=""
        for net in crowdsec anubis; do
            if ! docker inspect "$TR_ID" --format '{{range $k,$v := .NetworkSettings.Networks}}{{$k}} {{end}}' 2>/dev/null | grep -q "\b$net\b"; then
                DETACHED="$DETACHED $net"
            fi
        done
        if [ -n "$DETACHED" ]; then
            echo "🚨 Attachment check: traefik is NOT attached to:$DETACHED"
            alert_key "net_detach" "🔴" "CrowdSec: network detach" \
                "The traefik container is not attached to: <code>$(escape_html "${DETACHED}")</code> — the bouncer cannot reach LAPI/Redis and every request is failing open (no WAF, no bans)" \
                "Run <code>scripts/ensure-networks.sh</code> (or <code>make start</code>) to re-attach."
        else
            clear_key "net_detach"
            echo "✅ Attachment check: traefik is attached to crowdsec and anubis."
        fi
    fi
fi
