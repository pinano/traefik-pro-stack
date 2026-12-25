#!/bin/sh

# Traefik Health & Configuration Check Script
# Monitors Traefik dynamic configuration errors (routers, services, middlewares)
# via the internal Traefik API.
# Sends Telegram alerts on errors.

# Configuration
TELEGRAM_BOT_TOKEN="${WATCHDOG_TELEGRAM_BOT_TOKEN}"
TELEGRAM_RECIPIENT_ID="${WATCHDOG_TELEGRAM_RECIPIENT_ID}"
SERVER_DOMAIN="${SERVER_DOMAIN}"
WATCHDOG_TRAEFIK_CHECK_INTERVAL=${WATCHDOG_TRAEFIK_CHECK_INTERVAL:-300}

# Colors for local logs
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[0;33m'
NC='\033[0m'

echo "🔍 Starting Traefik configuration and health check..."

# Add a startup delay to avoid race conditions with other services booting
if [ ! -f "/tmp/traefik_check_settled" ]; then
    echo "⏳ Sleeping 45s to allow the stack and Traefik to settle..."
    sleep 45
    touch "/tmp/traefik_check_settled"
fi

# Guard: if Telegram credentials are not configured, degrade gracefully
if [ -z "$TELEGRAM_BOT_TOKEN" ] || [ -z "$TELEGRAM_RECIPIENT_ID" ]; then
    echo "⚠️  Warning: Telegram credentials not configured — alerts will be logged locally only."
    send_telegram() { echo "[TELEGRAM DISABLED] $1"; }
else
    send_telegram() {
        MSG="$1"
        TEXT=$(printf '%s' "🔀 <b>WATCHDOG - Traefik Alert</b>
🌐 <b>${SERVER_DOMAIN}</b>

${MSG}" | awk '{gsub(/%0A/, "\n"); print}')
        # Hard timeout + logged failures: a dropped alert must not be silent.
        if ! curl -s --max-time 20 -X POST "https://api.telegram.org/bot${TELEGRAM_BOT_TOKEN}/sendMessage" \
            -d chat_id="${TELEGRAM_RECIPIENT_ID}" \
            -d parse_mode="HTML" \
            --data-urlencode "text=${TEXT}" > /dev/null; then
            echo "$(date '+%Y-%m-%d %H:%M:%S') - WARNING: Telegram alert send failed (curl exit $?)" >&2
        fi
    }
fi

# --- Alert dedup (same policy as check-system.sh) -----------------------------
# First occurrence pages; repeats are suppressed for WATCHDOG_ALERT_REPEAT_HOURS;
# clearing the key on the OK path sends a single recovery notice per episode.
ALERT_STATE_DIR="/tmp/watchdog_alert_state"
ALERT_REPEAT_S=$(( ${WATCHDOG_ALERT_REPEAT_HOURS:-24} * 3600 ))

alert_key() {
    KEY="$1"; MSG="$2"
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
    send_telegram "$MSG"
    mkdir -p "$ALERT_STATE_DIR"
    echo "$(date +%s)" > "$STATE_FILE"
}

clear_key() {
    KEY="$1"
    STATE_FILE="$ALERT_STATE_DIR/$KEY"
    if [ -f "$STATE_FILE" ]; then
        rm -f "$STATE_FILE"
        send_telegram "✅ <b>Resolved</b>: <code>$KEY</code> is back to normal."
    fi
}

# =============================================================================
# Auto-restart on persistent unhealthy state
# If the traefik container healthcheck reports "unhealthy" for
# WATCHDOG_TRAEFIK_UNHEALTHY_THRESHOLD consecutive checks, restart it.
# Rate-limited to one automatic restart per hour; if it stays unhealthy after
# a recent restart, escalates with a human-intervention alert instead.
# The docker socket is mounted ro, but socket API calls (docker restart) are
# still permitted — same mechanism check-crowdsec.sh already uses.
# =============================================================================
PROJECT_NAME="${PROJECT_NAME:-stack}"
UNHEALTHY_THRESHOLD="${WATCHDOG_TRAEFIK_UNHEALTHY_THRESHOLD:-3}"
RESTART_COOLDOWN="${WATCHDOG_TRAEFIK_RESTART_COOLDOWN:-3600}"
COUNT_FILE=/tmp/traefik_unhealthy_count
RESTART_FILE=/tmp/traefik_last_restart
RECOVERED_FILE=/tmp/traefik_autorestarted
ESCALATED_FILE=/tmp/traefik_escalated

CONTAINER_ID=$(docker ps -aq --filter "label=com.docker.compose.project=$PROJECT_NAME" --filter "label=com.docker.compose.service=traefik" 2>/dev/null | head -n 1)

if [ -z "$CONTAINER_ID" ]; then
    echo "⚠️  Traefik container not found (project=$PROJECT_NAME) — skipping health auto-restart."
else
    HEALTH=$(docker inspect -f '{{.State.Health.Status}}' "$CONTAINER_ID" 2>/dev/null)

    if [ "$HEALTH" = "healthy" ]; then
        rm -f "$COUNT_FILE" "$ESCALATED_FILE"
        # Notify recovery once after an automatic restart did its job
        if [ -f "$RECOVERED_FILE" ]; then
            rm -f "$RECOVERED_FILE"
            send_telegram "✅ Traefik has <b>recovered</b> after the automatic restart. All is in order."
        fi
    else
        PREV_COUNT=$(cat "$COUNT_FILE" 2>/dev/null)
        case "$PREV_COUNT" in ''|*[!0-9]*) PREV_COUNT=0;; esac
        COUNT=$((PREV_COUNT + 1))
        echo "$COUNT" > "$COUNT_FILE"
        LAST_RESTART=$(cat "$RESTART_FILE" 2>/dev/null || echo 0)
        NOW=$(date +%s)

        if [ "$UNHEALTHY_THRESHOLD" -gt 0 ] && [ "$COUNT" -ge "$UNHEALTHY_THRESHOLD" ]; then
            if [ $((NOW - LAST_RESTART)) -ge "$RESTART_COOLDOWN" ]; then
                echo "🔄 Traefik unhealthy x$COUNT — restarting automatically..."
                docker restart "$CONTAINER_ID" >/dev/null 2>&1
                echo "$NOW" > "$RESTART_FILE"
                touch "$RECOVERED_FILE"
                rm -f "$COUNT_FILE"
                # A new restart opens a new episode: re-arm the escalation so a
                # failure after THIS attempt pages again.
                rm -f "$ESCALATED_FILE"
                send_telegram "🔄 Traefik was <b>unhealthy</b> for <b>$COUNT consecutive checks</b> — <b>automatic restart</b> executed. Watching for recovery..."
            elif [ ! -f "$ESCALATED_FILE" ]; then
                touch "$ESCALATED_FILE"
                send_telegram "🚨 Traefik was automatically restarted less than 1h ago and is <b>still unhealthy</b>. 👉 <b>Manual intervention required</b>: check the traefik container's <code>docker logs</code>."
            fi
        elif [ "$UNHEALTHY_THRESHOLD" -gt 0 ]; then
            echo "⏳ Traefik unhealthy ($COUNT/$UNHEALTHY_THRESHOLD checks) — waiting before restarting."
        else
            echo "⏳ Traefik unhealthy ($COUNT consecutive checks) — auto-restart disabled (threshold 0, alert-only)."
        fi
    fi
fi
# Fetch rawdata from Traefik API (internal port 8080) with retries
# During startup, Traefik might take a short while to initialize the API provider.
TRAEFIK_API_URL="http://traefik:8080/api/rawdata"
MAX_RETRIES=6
RETRY_COUNT=0
RAWDATA=""

while [ $RETRY_COUNT -lt $MAX_RETRIES ]; do
    RAWDATA=$(curl -s --max-time 10 "$TRAEFIK_API_URL")
    CURL_STATUS=$?
    
    # Check if curl succeeded and the response is valid JSON
    if [ $CURL_STATUS -eq 0 ] && [ -n "$RAWDATA" ] && echo "$RAWDATA" | jq empty 2>/dev/null; then
        break
    fi
    
    RETRY_COUNT=$((RETRY_COUNT + 1))
    if [ $RETRY_COUNT -lt $MAX_RETRIES ]; then
        printf '%b\n' "${YELLOW}⚠️ Warning: Traefik API not ready or invalid response (Attempt $RETRY_COUNT/$MAX_RETRIES). Retrying in 10s...${NC}"
        sleep 10
    fi
done

if [ -z "$RAWDATA" ] || ! echo "$RAWDATA" | jq empty 2>/dev/null; then
    printf '%b\n' "${RED}❌ Error: Could not retrieve valid configuration from Traefik API after $MAX_RETRIES attempts.${NC}"
    alert_key "api_unreachable" "Could not retrieve valid configuration from Traefik API!%0A👉 <b>Action Required:</b> Check if Traefik is running and has the API enabled on port 8080."
    exit 1
fi

# Parse errors (HTTP & TCP/UDP routers, services, middlewares)
ERRORS=$(echo "$RAWDATA" | jq -r '
  def escape_html: tostring | gsub("&"; "&amp;") | gsub("<"; "&lt;") | gsub(">"; "&gt;");
  def format_err: if . == null then "Configuration error" else (if type=="array" then join("; ") else tostring end | gsub("[\"\\[\\]]"; "")) end;
  (
    [(.routers // {}) | to_entries[] | select(.value.status == "error" or .value.error != null) | "🔸 <b>Router</b> \(.key | escape_html): \(.value.error | format_err | escape_html)"] +
    [(.services // {}) | to_entries[] | select(.value.status == "error" or .value.error != null) | "🔸 <b>Service</b> \(.key | escape_html): \(.value.error | format_err | escape_html)"] +
    [(.middlewares // {}) | to_entries[] | select(.value.status == "error" or .value.error != null) | "🔸 <b>Middleware</b> \(.key | escape_html): \(.value.error | format_err | escape_html)"] +
    [((.tcp // {}).routers // {}) | to_entries[] | select(.value.status == "error" or .value.error != null) | "🔸 <b>TCP Router</b> \(.key | escape_html): \(.value.error | format_err | escape_html)"] +
    [((.tcp // {}).services // {}) | to_entries[] | select(.value.status == "error" or .value.error != null) | "🔸 <b>TCP Service</b> \(.key | escape_html): \(.value.error | format_err | escape_html)"] +
    [((.tcp // {}).middlewares // {}) | to_entries[] | select(.value.status == "error" or .value.error != null) | "🔸 <b>TCP Middleware</b> \(.key | escape_html): \(.value.error | format_err | escape_html)"] +
    [((.udp // {}).routers // {}) | to_entries[] | select(.value.status == "error" or .value.error != null) | "🔸 <b>UDP Router</b> \(.key | escape_html): \(.value.error | format_err | escape_html)"] +
    [((.udp // {}).services // {}) | to_entries[] | select(.value.status == "error" or .value.error != null) | "🔸 <b>UDP Service</b> \(.key | escape_html): \(.value.error | format_err | escape_html)"]
  )[]
' 2>/dev/null)

if [ -n "$ERRORS" ]; then
    ERROR_COUNT=$(echo "$ERRORS" | grep -c .)
else
    ERROR_COUNT=0
fi

# If error count has any characters (not empty) and is greater than 0
if [ "$ERROR_COUNT" -gt 0 ] && [ -n "$ERRORS" ]; then
    printf '%b\n' "${RED}❌ Found $ERROR_COUNT misconfigured component(s) in Traefik!${NC}"
    echo "$ERRORS"
    
    # Errors are already escaped inside jq to preserve our bold formatting tags.
    SAFE_ERRORS="$ERRORS"
    
    # Convert newline characters to %0A for URL encoding compatibility with send_telegram.
    ENCODED_ERRORS=$(echo "$SAFE_ERRORS" | awk '{printf "%s%%0A", $0}')
    
    alert_key "router_errors" "Traefik check detected <b>${ERROR_COUNT}</b> component(s) in error state:%0A%0A${ENCODED_ERRORS}%0A👉 <b>Action Required:</b> Inspect the Traefik dashboard or check container logs."
    exit 1
else
    clear_key "api_unreachable"
    clear_key "router_errors"
    printf '%b\n' "${GREEN}✅ Traefik check completed successfully. All components are healthy.${NC}"
fi
