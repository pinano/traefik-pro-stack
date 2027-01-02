#!/bin/sh

# Traefik Health & Configuration Check Script
# Monitors Traefik dynamic configuration errors (routers, services, middlewares)
# via the internal Traefik API.
# Sends Telegram alerts on errors.

# Configuration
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
if [ -z "${WATCHDOG_TELEGRAM_BOT_TOKEN:-}" ] || [ -z "${WATCHDOG_TELEGRAM_RECIPIENT_ID:-}" ]; then
    echo "⚠️  Warning: Telegram credentials not configured — alerts will be logged locally only."
fi
# Shared Telegram helper (visual contract): short_host, escape_html,
# tg_event/tg_resolved and tg_send with safe truncation + plain-text fallback.
. /lib-telegram.sh

# --- Alert dedup (same policy as check-system.sh) -----------------------------
# First occurrence pages; repeats are suppressed for WATCHDOG_ALERT_REPEAT_HOURS;
# clearing the key on the OK path sends a single recovery notice per episode.
ALERT_STATE_DIR="/tmp/watchdog_alert_state"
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
        tg_resolved "Traefik" "$KEY"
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
    # --- Crash-loop detector (bypasses the 24h alert cooldown) -----------------
    # A container dying every ~75s (OOM, port-bind failure) is 'healthy' or
    # 'restarting' between deaths: the health-based path below and the 24h
    # repeat cooldown both stay silent while the stack flaps (production
    # incident 2026-12-30: 35+ OOM kills in 50 minutes, one single Telegram alert).
    # RestartCount delta >= 3 within one cycle (5 min) pages immediately, with
    # its own short cooldown so an ongoing crash-loop still re-pages hourly.
    RC=$(docker inspect -f '{{.RestartCount}}' "$CONTAINER_ID" 2>/dev/null)
    OOM=$(docker inspect -f '{{.State.OOMKilled}}' "$CONTAINER_ID" 2>/dev/null)
    case "$RC" in ''|*[!0-9]*) RC=0;; esac
    CRASH_COUNT_FILE=/tmp/traefik_restart_count_prev
    CRASH_STATE_FILE=/tmp/traefik_crash_alert_state
    PREV_RC=$(cat "$CRASH_COUNT_FILE" 2>/dev/null)
    case "$PREV_RC" in ''|*[!0-9]*) PREV_RC="$RC";; esac
    DELTA=$((RC - PREV_RC))
    echo "$RC" > "$CRASH_COUNT_FILE"

    CRASH_THRESHOLD="${WATCHDOG_CRASH_LOOP_THRESHOLD:-3}"
    CRASH_COOLDOWN=$(( ${WATCHDOG_CRASH_ALERT_COOLDOWN_MIN:-60} * 60 ))
    if [ "$DELTA" -ge "$CRASH_THRESHOLD" ] || [ "$OOM" = "true" ]; then
        NOW_EPOCH=$(date +%s)
        LAST_CRASH_ALERT=$(cat "$CRASH_STATE_FILE" 2>/dev/null || echo 0)
        case "$LAST_CRASH_ALERT" in ''|*[!0-9]*) LAST_CRASH_ALERT=0;; esac
        if [ $((NOW_EPOCH - LAST_CRASH_ALERT)) -ge "$CRASH_COOLDOWN" ]; then
            echo "$NOW_EPOCH" > "$CRASH_STATE_FILE"
            if [ "$OOM" = "true" ]; then
                CRASH_REASON="was <b>OOMKilled</b> — the kernel killed it for exceeding its memory limit"
            else
                CRASH_REASON="restarted <b>${DELTA}</b> times within one watchdog cycle"
            fi
            tg_event "🔴" "Traefik: CRASH-LOOP detected" \
                "Traefik ${CRASH_REASON}. It is <b>flapping right now</b> — this alert bypasses the 24h repeat cooldown and re-pages hourly until it stabilizes." \
                "Check <code>docker inspect ${PROJECT_NAME}-traefik-1</code> and <code>docker logs --tail 100</code>."
        fi
    fi

    HEALTH=$(docker inspect -f '{{.State.Health.Status}}' "$CONTAINER_ID" 2>/dev/null)

    if [ "$HEALTH" = "healthy" ]; then
        rm -f "$COUNT_FILE" "$ESCALATED_FILE"
        # Notify recovery once after an automatic restart did its job
        if [ -f "$RECOVERED_FILE" ]; then
            rm -f "$RECOVERED_FILE"
            tg_event "🟢" "Resolved: Traefik" "Service has <b>recovered</b> after the automatic restart. All is in order."
        fi
    else
        PREV_COUNT=$(cat "$COUNT_FILE" 2>/dev/null)
        case "$PREV_COUNT" in ''|*[!0-9]*) PREV_COUNT=0;; esac
        COUNT=$((PREV_COUNT + 1))
        echo "$COUNT" > "$COUNT_FILE"
        LAST_RESTART=$(cat "$RESTART_FILE" 2>/dev/null || echo 0)
        case "$LAST_RESTART" in ''|*[!0-9]*) LAST_RESTART=0;; esac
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
                tg_event "🟡" "Traefik: automatic restart triggered" \
                    "Traefik was <b>unhealthy</b> for <b>${COUNT}</b> consecutive checks — automatic restart executed. Watching for recovery..."
            elif [ ! -f "$ESCALATED_FILE" ]; then
                touch "$ESCALATED_FILE"
                tg_event "🔴" "Traefik: still unhealthy after restart" \
                    "Traefik was automatically restarted less than 1h ago and is <b>still unhealthy</b>" \
                    "<b>Manual intervention required</b>: check the traefik container's <code>docker logs</code>."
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
    alert_key "api_unreachable" "🔴" "Traefik: API unreachable" \
        "Could not retrieve valid configuration from the Traefik API after ${MAX_RETRIES} attempts" \
        "Check if Traefik is running and has the API enabled on port 8080."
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

    alert_key "router_errors" "🔴" "Traefik: router errors" \
        "Detected <b>${ERROR_COUNT}</b> component(s) in error state:
${SAFE_ERRORS}" \
        "Inspect the Traefik dashboard or check container logs."
    exit 1
else
    clear_key "api_unreachable"
    clear_key "router_errors"
    printf '%b\n' "${GREEN}✅ Traefik check completed successfully. All components are healthy.${NC}"
fi
