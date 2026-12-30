#!/bin/sh

# Stack Health & System Resource Check Script
# Monitors container health, Valkey/Redis cache, disk space, and memory.
# Sends Telegram alerts on warnings/failures.

# Configuration
PROJECT_NAME="${PROJECT_NAME:-stack}"
REDIS_PASSWORD="${REDIS_PASSWORD}"
SERVER_DOMAIN="${SERVER_DOMAIN}"

# Thresholds
DISK_WARNING_THRESHOLD=90     # % disk usage
HOST_MEM_WARNING_THRESHOLD=95 # % host memory usage
CONTAINER_MEM_WARNING_THRESHOLD=90 # % container memory limit usage

# Colors for local logs
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[0;33m'
CYAN='\033[0;36m'
NC='\033[0m'

echo "🖥️ Starting stack health and system check..."

# Add a startup delay to avoid race conditions with other services booting
if [ ! -f "/tmp/system_check_settled" ]; then
    echo "⏳ Sleeping 15s to allow the stack and docker daemon to settle..."
    sleep 15
    touch "/tmp/system_check_settled"
fi

# Guard: if Telegram credentials are not configured, degrade gracefully
if [ -z "${WATCHDOG_TELEGRAM_BOT_TOKEN:-}" ] || [ -z "${WATCHDOG_TELEGRAM_RECIPIENT_ID:-}" ]; then
    echo "⚠️  Warning: Telegram credentials not configured — alerts will be logged locally only."
fi
# Shared Telegram helper (host-b visual contract): short_host, escape_html,
# tg_event/tg_resolved and tg_send with safe truncation + plain-text fallback.
. /lib-telegram.sh

# --- Alert dedup ---------------------------------------------------------------
# Persistent conditions must not page every cycle. Each condition has a state
# key: the first occurrence pages, repeats are suppressed for
# WATCHDOG_ALERT_REPEAT_HOURS (default 24h), and clearing the key on the OK
# path sends a single recovery notice per episode.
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
            echo "🔇 '$KEY' suppressed (sent $(( (NOW - LAST) / 60 )) min ago; re-reminds every $(( ALERT_REPEAT_S / 3600 ))h)"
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
        tg_resolved "System" "$KEY"
    fi
}

# Verify docker socket is available
if [ ! -S /var/run/docker.sock ]; then
    printf '%b\n' "${RED}❌ Error: Docker socket not available.${NC}"
    alert_key "docker_socket" "🔴" "System: docker socket unavailable" \
        "Docker socket is not available inside the watchdog container" \
        "Verify that <code>/var/run/docker.sock</code> is correctly mounted in the watchdog service volume configuration."
    exit 1
fi

# Helper function to run docker commands with retries in case of transient API/daemon issues
docker_retry() {
    MAX_RETRIES=5
    RETRY_COUNT=0
    CMD_OUTPUT=""
    EXIT_CODE=0
    
    while [ $RETRY_COUNT -lt $MAX_RETRIES ]; do
        # Run command, capture stdout and stderr together
        CMD_OUTPUT=$( "$@" 2>&1 )
        EXIT_CODE=$?
        
        # If exit code is 0 and output doesn't contain daemon connection errors, it's successful
        if [ $EXIT_CODE -eq 0 ] && ! echo "$CMD_OUTPUT" | grep -qi "Cannot connect to the Docker daemon"; then
            echo "$CMD_OUTPUT"
            return 0
        fi
        
        RETRY_COUNT=$((RETRY_COUNT + 1))
        if [ $RETRY_COUNT -lt $MAX_RETRIES ]; then
            sleep 3
        fi
    done
    
    # If we reached here, the command failed permanently
    echo "$CMD_OUTPUT"
    return $EXIT_CODE
}

ERRORS=0

# ==========================================
# 1. Container Status & Health Check
# ==========================================
echo "📋 Checking container statuses and healthchecks..."

# Get all containers belonging to this compose project with retries
DOCKER_OUT=$(docker_retry docker ps -a -q --filter "label=com.docker.compose.project=${PROJECT_NAME}")
DOCKER_EXIT=$?

if [ $DOCKER_EXIT -ne 0 ]; then
    printf '%b\n' "${RED}❌ Error: Docker API connection failed permanently after retries.${NC}"
    alert_key "docker_api" "🔴" "System: docker API failed" \
        "Docker API connection failed permanently. Error output:
<pre>$(escape_html "$(echo "$DOCKER_OUT" | head -n 5)")</pre>" \
        "Access the host to inspect if the Docker service is running or if there is a permission issue."
    exit 1
fi

CONTAINER_IDS="$DOCKER_OUT"

if [ -z "$CONTAINER_IDS" ]; then
    printf '%b\n' "${YELLOW}⚠️ No containers found for project '${PROJECT_NAME}'.${NC}"
else
    # Cache file to track container restarts
    RESTART_CACHE="/tmp/watchdog_restarts.cache"
    NEW_RESTART_CACHE=$(mktemp)
    
    for cid in $CONTAINER_IDS; do
        # Inspect container details using jq to handle missing fields (like healthcheck) safely
        C_INFO=$(docker_retry docker inspect "$cid" 2>/dev/null | jq -r '.[0] | [ .Name, .Config.Labels["com.docker.compose.service"], .State.Status, (.State.Health.Status // "none"), .RestartCount ] | join("|")' 2>/dev/null)
        if [ -z "$C_INFO" ] || [ "$C_INFO" = "|||none|" ]; then
            continue
        fi
        
        c_name=$(echo "$C_INFO" | cut -d'|' -f1 | sed 's/^\///')
        c_service=$(echo "$C_INFO" | cut -d'|' -f2)
        c_status=$(echo "$C_INFO" | cut -d'|' -f3)
        c_health=$(echo "$C_INFO" | cut -d'|' -f4)
        c_restarts=$(echo "$C_INFO" | cut -d'|' -f5)
        
        # Skip if container is invalid or was removed during execution
        if [ -z "$c_name" ] || [ -z "$c_status" ]; then
            continue
        fi
        
        # 1a. Check Running Status
        if [ "$c_status" != "running" ]; then
            printf '%b\n' "${RED}❌ Container $c_name ($c_service) is NOT running! Status: $c_status${NC}"
            alert_key "container_down:$c_name" "🔴" "System: container down" \
                "<code>$(escape_html "${c_name}")</code> (service <code>$(escape_html "${c_service}")</code>) is <b>$(escape_html "${c_status}")</b>"
            ERRORS=$((ERRORS + 1))
        else
            clear_key "container_down:$c_name"
            # 1b. Check Health Status
            if [ "$c_health" = "unhealthy" ]; then
                printf '%b\n' "${RED}❌ Container $c_name ($c_service) is UNHEALTHY!${NC}"
                alert_key "unhealthy:$c_name" "🔴" "System: container unhealthy" \
                    "<code>$(escape_html "${c_name}")</code> is <b>unhealthy</b>"
                ERRORS=$((ERRORS + 1))
            else
                clear_key "unhealthy:$c_name"
                printf '%b\n' "${GREEN}✅ Container $c_name is running ($c_status / health: $c_health)${NC}"
            fi
        fi
        
        # 1c. Monitor Restarts
        # Record restart count in new cache
        echo "${c_name}=${c_restarts}" >> "$NEW_RESTART_CACHE"
        
        # Skip restart alerts for non-essential UI services (crowdsec-web-ui)
        if [ "$c_service" = "crowdsec-web-ui" ]; then
            continue
        fi

        # If cache exists, check if restart count increased
        if [ -f "$RESTART_CACHE" ]; then
            cached_restarts=$(grep "^${c_name}=" "$RESTART_CACHE" | cut -d'=' -f2)
            if [ -n "$cached_restarts" ]; then
                if [ "$c_restarts" -gt "$cached_restarts" ]; then
                    diff=$((c_restarts - cached_restarts))
                    printf '%b\n' "${YELLOW}⚠️ Container $c_name restarted $diff times since last check! Total restarts: $c_restarts${NC}"
                    alert_key "restarted:$c_name" "🟠" "System: container restarted" \
                        "<code>$(escape_html "${c_name}")</code> restarted <b>${diff}</b> times (total: <b>${c_restarts}</b>)"
                    ERRORS=$((ERRORS + 1))
                else
                    clear_key "restarted:$c_name"
                fi
            else
                # New container not previously seen with restarts
                if [ "$c_restarts" -gt 0 ]; then
                    printf '%b\n' "${YELLOW}⚠️ Container $c_name has restarted $c_restarts times (newly tracked)${NC}"
                    alert_key "restarted:$c_name" "🟠" "System: container restarted" \
                        "<code>$(escape_html "${c_name}")</code> has <b>${c_restarts}</b> restarts (newly tracked)"
                    ERRORS=$((ERRORS + 1))
                fi
            fi
        fi
    done
    
    # Save the new restart cache
    cat "$NEW_RESTART_CACHE" > "$RESTART_CACHE"
    rm -f "$NEW_RESTART_CACHE"
fi


# ==========================================
# 2. Redis/Valkey Health & Memory Check
# ==========================================
echo "📋 Checking Redis/Valkey cache health..."

REDIS_CONTAINER=$(docker_retry docker ps -q --filter "label=com.docker.compose.project=${PROJECT_NAME}" --filter "label=com.docker.compose.service=redis" 2>/dev/null | head -n 1)

if [ -z "$REDIS_CONTAINER" ]; then
    printf '%b\n' "${YELLOW}⚠️ Redis/Valkey container not found.${NC}"
else
    # Ping Redis
    PING_RES=$(docker_retry docker exec -e REDISCLI_AUTH="$REDIS_PASSWORD" -e VALKEYCLI_AUTH="$REDIS_PASSWORD" "$REDIS_CONTAINER" sh -c 'CLI=$(command -v valkey-cli || command -v redis-cli || echo redis-cli); $CLI ping 2>/dev/null' 2>/dev/null | tr -d '\r')
    if [ "$PING_RES" != "PONG" ]; then
        printf '%b\n' "${RED}❌ Redis is not responding to PING! Response: $PING_RES${NC}"
        alert_key "redis_ping" "🔴" "System: redis unresponsive" \
            "Redis container is running but PING returned <code>$(escape_html "${PING_RES:-empty}")</code>"
        ERRORS=$((ERRORS + 1))
    else
        clear_key "redis_ping"
        printf '%b\n' "${GREEN}✅ Redis PING OK${NC}"
        
        # Check memory
        REDIS_MEM_INFO=$(docker_retry docker exec -e REDISCLI_AUTH="$REDIS_PASSWORD" -e VALKEYCLI_AUTH="$REDIS_PASSWORD" "$REDIS_CONTAINER" sh -c 'CLI=$(command -v valkey-cli || command -v redis-cli || echo redis-cli); $CLI info memory 2>/dev/null' 2>/dev/null)
        if [ $? -eq 0 ]; then
            used_mem=$(echo "$REDIS_MEM_INFO" | grep "^used_memory:" | cut -d: -f2 | tr -d '\r')
            max_mem=$(echo "$REDIS_MEM_INFO" | grep "^maxmemory:" | cut -d: -f2 | tr -d '\r')
            
            case "$used_mem" in ''|*[!0-9]*) used_mem=0;; esac
            if [ -n "$max_mem" ] && [ "$max_mem" -gt 0 ]; then
                mem_pct=$(( used_mem * 100 / max_mem ))
                used_human=$(echo "$REDIS_MEM_INFO" | grep "^used_memory_human:" | cut -d: -f2 | tr -d '\r')
                max_human=$(echo "$REDIS_MEM_INFO" | grep "^maxmemory_human:" | cut -d: -f2 | tr -d '\r')
                
                if [ $mem_pct -gt 90 ]; then
                    printf '%b\n' "${RED}❌ Redis memory usage is critical: $used_human / $max_human ($mem_pct%)${NC}"
                    alert_key "redis_mem" "🟠" "System: redis memory high" \
                        "Redis memory at <b>${mem_pct}%</b> (<code>${used_human} / ${max_human}</code>) — OOM risk"
                    ERRORS=$((ERRORS + 1))
                else
                    clear_key "redis_mem"
                    printf '%b\n' "${GREEN}✅ Redis memory: $used_human / $max_human ($mem_pct%)${NC}"
                fi
            else
                printf '%b\n' "${GREEN}✅ Redis memory: $(echo "$REDIS_MEM_INFO" | grep "^used_memory_human:" | cut -d: -f2 | tr -d '\r') (no maxmemory configured)${NC}"
            fi
        else
            printf '%b\n' "${YELLOW}⚠️ Could not retrieve Redis memory metrics.${NC}"
        fi
    fi
fi


# ==========================================
# 3. System Resources (Disk Space & Host Memory)
# ==========================================
echo "📋 Checking host system resources..."

# Root-disk and host-RAM alerting can be delegated to an external monitor
# (e.g. Zabbix on the same host) via WATCHDOG_SKIP_HOST_RESOURCES=true —
# "one symptom, one owner". Stack-level checks (project disk, Redis, container
# memory, container health) always stay active here.
SKIP_HOST_RESOURCES="${WATCHDOG_SKIP_HOST_RESOURCES:-false}"

# 3a. Disk Space Check
DISK_PCT=$(df -h / | tail -n 1 | awk '{print $5}' | tr -d '% ')
PROJECT_DISK_PCT=$(df -h /stack-config | tail -n 1 | awk '{print $5}' | tr -d '% ')

case "$DISK_PCT" in ''|*[!0-9]*) DISK_PCT=0;; esac
case "$PROJECT_DISK_PCT" in ''|*[!0-9]*) PROJECT_DISK_PCT=0;; esac

if [ "$SKIP_HOST_RESOURCES" = "true" ]; then
    # Delegated: drop any stale dedup state silently, send nothing.
    rm -f "$ALERT_STATE_DIR/disk_root"
    echo "🔇 Root-disk check delegated to an external monitor."
elif [ "$DISK_PCT" -gt "$DISK_WARNING_THRESHOLD" ]; then
    printf '%b\n' "${RED}❌ Disk space is running low on root (/): ${DISK_PCT}%${NC}"
    alert_key "disk_root" "🟠" "System: root disk high" \
        "Root partition (/) is at <b>${DISK_PCT}%</b> usage (threshold: ${DISK_WARNING_THRESHOLD}%)"
    ERRORS=$((ERRORS + 1))
else
    clear_key "disk_root"
    printf '%b\n' "${GREEN}✅ Disk space (root /): ${DISK_PCT}%${NC}"
fi

if [ "$PROJECT_DISK_PCT" -gt "$DISK_WARNING_THRESHOLD" ] && [ "$PROJECT_DISK_PCT" != "$DISK_PCT" ]; then
    printf '%b\n' "${RED}❌ Disk space is running low on project partition: ${PROJECT_DISK_PCT}%${NC}"
    alert_key "disk_project" "🟠" "System: project disk high" \
        "Project directory partition is at <b>${PROJECT_DISK_PCT}%</b> usage (threshold: ${DISK_WARNING_THRESHOLD}%)"
    ERRORS=$((ERRORS + 1))
elif [ "$PROJECT_DISK_PCT" != "$DISK_PCT" ]; then
    clear_key "disk_project"
    printf '%b\n' "${GREEN}✅ Disk space (project): ${PROJECT_DISK_PCT}%${NC}"
fi

# 3b. Host Memory Check
if [ "$SKIP_HOST_RESOURCES" = "true" ]; then
    # Delegated to an external monitor — drop any stale dedup state silently.
    rm -f "$ALERT_STATE_DIR/host_mem"
else
    TOTAL_MEM=$(free -m | grep Mem | awk '{print $2}')
    AVAILABLE_MEM=$(free -m | grep Mem | awk '{print $7}')

    if [ -n "$TOTAL_MEM" ] && [ -n "$AVAILABLE_MEM" ] && [ "$TOTAL_MEM" -gt 0 ]; then
        USED_PCT=$(( (TOTAL_MEM - AVAILABLE_MEM) * 100 / TOTAL_MEM ))
        if [ "$USED_PCT" -gt "$HOST_MEM_WARNING_THRESHOLD" ]; then
            printf '%b\n' "${RED}❌ Host memory is critical: ${USED_PCT}% usage (${AVAILABLE_MEM}MB available of ${TOTAL_MEM}MB)${NC}"
            alert_key "host_mem" "🟠" "System: host memory high" \
                "Using <b>${USED_PCT}%</b> of total ${TOTAL_MEM}MB memory (available: ${AVAILABLE_MEM}MB, threshold: ${HOST_MEM_WARNING_THRESHOLD}%)"
            ERRORS=$((ERRORS + 1))
        else
            clear_key "host_mem"
            printf '%b\n' "${GREEN}✅ Host memory: ${USED_PCT}% usage (${AVAILABLE_MEM}MB available of ${TOTAL_MEM}MB)${NC}"
        fi
    else
        printf '%b\n' "${YELLOW}⚠️ Could not parse host memory info.${NC}"
    fi
fi


# ==========================================
# 4. Container Memory Limits vs Usage Check
# ==========================================
echo "📋 Checking container memory usage against limits..."

if [ -n "$CONTAINER_IDS" ]; then
    STATS_FILE=$(mktemp /tmp/container_stats_XXXXXX)
    # Write stats to a temp file to avoid subshell scope issues.
    # Piping into 'while' would run it in a subshell, preventing ERRORS
    # from propagating back to the parent process.
    docker_retry docker stats --no-stream --format "{{.Name}}|{{.MemPerc}}" $CONTAINER_IDS > "$STATS_FILE" 2>/dev/null

    if [ -s "$STATS_FILE" ]; then
        while IFS='|' read -r name perc; do
            [ -z "$name" ] && continue
            val=$(echo "$perc" | cut -d. -f1 | tr -d '% ')
            if [ -n "$val" ] && [ "$val" -gt "$CONTAINER_MEM_WARNING_THRESHOLD" ]; then
                printf '%b\n' "${RED}❌ Container $name is close to memory limit: $perc${NC}"
                alert_key "ctmem:$name" "🟠" "System: container memory high" \
                    "<code>$(escape_html "${name}")</code> is using <b>$(escape_html "${perc}")</b> of its memory limit"
                ERRORS=$((ERRORS + 1))
            else
                clear_key "ctmem:$name"
            fi
        done < "$STATS_FILE"
    fi
    rm -f "$STATS_FILE"
fi


# ==========================================
# 5. Send Alerts
# ==========================================
if [ $ERRORS -gt 0 ]; then
    printf '%b\n' "${RED}⚠️ Stack health check completed with $ERRORS warning/error condition(s) — per-key alerts already sent.${NC}"
    # Per-key alerts were already sent (deduplicated) by alert_key above.
else
    printf '%b\n' "${GREEN}✅ Stack health check completed successfully. All parameters within bounds.${NC}"
fi

echo "🖥️ Stack health check finished."
