#!/bin/bash

echo ""
echo "── [5/6] 👮 Booting security layer ─────────────────────────────────────"

if [[ "$CROWDSEC_ENABLED" == "true" ]]; then
    # PostgreSQL version compatibility pre-flight check
    PG_VERSION_FILE=""
    if [ -f "./data/crowdsec/postgres/pgdata/PG_VERSION" ]; then
        PG_VERSION_FILE="./data/crowdsec/postgres/pgdata/PG_VERSION"
    elif [ -f "./data/crowdsec/postgres/PG_VERSION" ]; then
        PG_VERSION_FILE="./data/crowdsec/postgres/PG_VERSION"
    fi

    if [ -n "$PG_VERSION_FILE" ]; then
        DISK_PG_VERSION=$(cat "$PG_VERSION_FILE" 2>/dev/null | tr -d '[:space:]')
        COMPOSE_PG_IMG=$(grep -E '^\s*image:\s*postgres:' docker-compose-security.yaml 2>/dev/null | awk '{print $2}' | tr -d "'\"" | head -n 1)
        COMPOSE_PG_TAG="${COMPOSE_PG_IMG#postgres:}"
        COMPOSE_PG_MAJOR=$(echo "$COMPOSE_PG_TAG" | sed -E 's/^([0-9]+).*/\1/')

        if [ -n "$DISK_PG_VERSION" ] && [ -n "$COMPOSE_PG_MAJOR" ] && [ "$DISK_PG_VERSION" != "$COMPOSE_PG_MAJOR" ]; then
            echo ""
            echo "   ❌ FATAL: PostgreSQL version mismatch detected!"
            echo "      • Existing data directory version : PostgreSQL $DISK_PG_VERSION"
            echo "      • Configured Docker image version : PostgreSQL $COMPOSE_PG_MAJOR ($COMPOSE_PG_TAG)"
            echo ""
            echo "      PostgreSQL cannot start with data from a different major version."
            echo "      👉 To resolve this safely:"
            echo "         1. Temporarily revert 'image: postgres:...' in docker-compose-security.yaml to version $DISK_PG_VERSION"
            echo "         2. Start the stack: make start"
            echo "         3. Run the automated migration: make upgrade-postgres VERSION=$COMPOSE_PG_TAG"
            echo ""
            exit 1
        fi
    fi

    # Smart check: Is it already running and healthy?
    CROWDSEC_ID=$(docker ps -aq --filter label=com.docker.compose.project=$PROJECT_NAME --filter label=com.docker.compose.service=crowdsec | head -n 1)
    CS_STATUS=$(docker inspect --format='{{.State.Health.Status}}' "$CROWDSEC_ID" 2>/dev/null || echo "none")

    if [ "$CS_STATUS" == "healthy" ]; then
        $COMPOSE_CMD --progress quiet $COMPOSE_FILES up -d docker-socket-proxy crowdsec > /dev/null
        sleep 1 # Allow time for recreation if compose detected a change

        # Refresh ID — container may have been recreated due to config changes
        CROWDSEC_ID=$(docker ps -aq --filter label=com.docker.compose.project=$PROJECT_NAME --filter label=com.docker.compose.service=crowdsec | head -n 1)

        # Wait for healthy in case of recreation
        timeout=60
        while [ -z "$CROWDSEC_ID" ] || [ "$(docker inspect --format='{{.State.Health.Status}}' $CROWDSEC_ID 2>/dev/null)" != "healthy" ]; do
            sleep 2
            timeout=$((timeout - 2))
            if [ $timeout -le 0 ]; then
                echo "   ❌ Timeout waiting for CrowdSec to become healthy after config update."
                exit 1
            fi
            CROWDSEC_ID=$(docker ps -aq --filter label=com.docker.compose.project=$PROJECT_NAME --filter label=com.docker.compose.service=crowdsec | head -n 1)
        done
    else
        echo -n "   ⏳ Starting security services (Socket Proxy, CrowdSec, PostgreSQL & Redis)..."
        $COMPOSE_CMD --progress quiet $COMPOSE_FILES up -d docker-socket-proxy crowdsec-db crowdsec redis > /dev/null
        sleep 1 # Allow terminal to settle

        # Wait for CrowdSec to be healthy
        timeout=60
        # Refresh ID in case it was just created
        CROWDSEC_ID=$(docker ps -aq --filter label=com.docker.compose.project=$PROJECT_NAME --filter label=com.docker.compose.service=crowdsec | head -n 1)
        
        while [ -z "$CROWDSEC_ID" ] || [ "$(docker inspect --format='{{.State.Health.Status}}' $CROWDSEC_ID 2>/dev/null)" != "healthy" ]; do
            sleep 2
            echo -n "."
            timeout=$((timeout - 2))
            if [ $timeout -le 0 ]; then
                # Auto-recovery: Check if CrowdSec failed due to 401 watcher credentials mismatch against DB or missing machine
                if [ -n "$CROWDSEC_ID" ] && docker logs "$CROWDSEC_ID" 2>&1 | grep -qiE "authenticate watcher.*API error: incorrect Username or Password|ent: machine not found|Error machine login|POST /v1/watchers/login.*401"; then
                    echo ""
                    echo "   ⚠️ CrowdSec watcher authentication mismatch detected. Auto-registering local machine in DB..."
                    $COMPOSE_CMD --progress quiet $COMPOSE_FILES run --rm --no-deps crowdsec cscli machines add --auto -f /etc/crowdsec/local_api_credentials.yaml --force >/dev/null 2>&1 || true
                    $COMPOSE_CMD --progress quiet $COMPOSE_FILES restart crowdsec >/dev/null 2>&1 || true
                    CROWDSEC_ID=$(docker ps -aq --filter label=com.docker.compose.project=$PROJECT_NAME --filter label=com.docker.compose.service=crowdsec | head -n 1)
                    timeout=30
                    continue
                fi
                echo ""
                echo "   ❌ Timeout waiting for CrowdSec to become healthy."
                exit 1
            fi
            CROWDSEC_ID=$(docker ps -aq --filter label=com.docker.compose.project=$PROJECT_NAME --filter label=com.docker.compose.service=crowdsec | head -n 1)
        done
        echo " ready!"
    fi

    # =============================================================================
    # PHASE 5: Validate Machine Registration & Register Bouncer API Key
    # =============================================================================
    # Validate local machine registration with LAPI / PostgreSQL DB. If desynced, auto-heal.
    if ! docker exec "$CROWDSEC_ID" cscli machines list >/dev/null 2>&1; then
        echo -n "   🔧 Auto-healing: registering local machine credentials in database..."
        docker exec "$CROWDSEC_ID" cscli machines add --auto -f /etc/crowdsec/local_api_credentials.yaml --force >/dev/null 2>&1 || true
        docker restart "$CROWDSEC_ID" >/dev/null 2>&1 || true
        sleep 3
        CROWDSEC_ID=$(docker ps -aq --filter label=com.docker.compose.project=$PROJECT_NAME --filter label=com.docker.compose.service=crowdsec | head -n 1)
        echo " done!"
    fi

    # =============================================================================
    # PHASE 5: Refresh CrowdSec Hub (parsers, scenarios, collections)
    # =============================================================================
    # The hub lives in the persistent data volume; a host adopting the stack with
    # an old volume would otherwise run stale parsers forever (e.g. traefik-logs
    # without JSON access-log support: every edge line silently dropped as
    # unparsed). Idempotent and fail-open: on hosts without egress to
    # hub.crowdsec.net we warn and boot with the existing parsers. The container
    # is restarted ONLY when the hub actually changed, so the common case adds
    # ~2s to the boot.
    # 'timeout' is GNU coreutils; macOS only ships it as gtimeout (brew
    # coreutils) or not at all. Without it, run unbounded rather than failing
    # the boot: the hub refresh is idempotent and fail-open. The unquoted
    # expansion drops the empty word (bash 3.2-safe) when no timeout exists.
    HUB_TIMEOUT_CMD=""
    if command -v timeout >/dev/null 2>&1; then
        HUB_TIMEOUT_CMD="timeout 90"
    elif command -v gtimeout >/dev/null 2>&1; then
        HUB_TIMEOUT_CMD="gtimeout 90"
    else
        echo "   ⚠️ No timeout/gtimeout on this host — hub refresh runs unbounded."
    fi
    echo -n "   📦 Refreshing CrowdSec hub (parsers & scenarios)..."
    HUB_EXIT=0
    HUB_OUTPUT=$($HUB_TIMEOUT_CMD docker exec "$CROWDSEC_ID" sh -c 'cscli hub update && cscli hub upgrade' 2>&1) || HUB_EXIT=$?
    if [ "$HUB_EXIT" -ne 0 ]; then
        echo ""
        echo "   ⚠️ Hub refresh skipped: $(echo "$HUB_OUTPUT" | head -n 1)"
        echo "      Booting with existing parsers. Check egress to hub.crowdsec.net if this persists."
    elif echo "$HUB_OUTPUT" | grep -qi 'installed'; then
        echo " updated!"
        echo -n "      ↻ Restarting CrowdSec to load the new hub items..."
        docker restart "$CROWDSEC_ID" >/dev/null 2>&1 || true
        timeout=60
        while [ "$(docker inspect --format='{{.State.Health.Status}}' "$CROWDSEC_ID" 2>/dev/null)" != "healthy" ]; do
            sleep 2
            timeout=$((timeout - 2))
            if [ $timeout -le 0 ]; then
                echo ""
                echo "   ⚠️ CrowdSec did not re-become healthy after the hub refresh — check 'docker logs stack-crowdsec-1'."
                break
            fi
        done
        if [ "$timeout" -gt 0 ]; then echo " ready!"; fi
    else
        echo " up-to-date."
    fi

    # Database protection: ensure the mysql collection (mysql-logs parser +
    # mysql-bf bruteforce scenario) is present, so any database published
    # beyond loopback (<project>-db:3306) is protected by the firewall
    # bouncer. Install only when missing — the common boot adds no restarts.
    if docker exec "$CROWDSEC_ID" cscli hub list -o raw 2>/dev/null | grep -q '^crowdsecurity/mysql,'; then
        : # already installed
    else
        echo -n "   📦 Installing crowdsecurity/mysql collection (DB bruteforce protection)..."
        if docker exec "$CROWDSEC_ID" cscli collections install crowdsecurity/mysql >/dev/null 2>&1; then
            docker restart "$CROWDSEC_ID" >/dev/null 2>&1 || true
            sleep 3
            echo " done!"
        else
            echo ""
            echo "   ⚠️ mysql collection install skipped (offline?) — exposed databases may lack bruteforce protection."
        fi
    fi

    # Register/rotate bouncer keys. Idempotent: existence is pre-checked with
    # 'cscli bouncers list' so a repeated add never hits the LAPI's unique
    # constraint (raw 'duplicate key ... bouncers_name_key' ERROR in the
    # database logs on every start). Rotation (delete → add) only happens when
    # the key actually changed. The old behaviour (delete → add on every boot)
    # left a window where LAPI had no bouncer at all — and a permanent one if
    # the add failed mid-boot (bouncer fail-open).
    # Portability: sha256sum is GNU-only; macOS ships shasum instead
    # (same pattern as generate_hash in 02-credentials.sh).
    register_bouncer() {
        local NAME="$1" KEY="$2" FP_FILE="$3"
        local FP STORED LIST
        if command -v sha256sum >/dev/null 2>&1; then
            FP=$(printf '%s' "${KEY}" | sha256sum | awk '{print $1}')
        else
            FP=$(printf '%s' "${KEY}" | shasum -a 256 | awk '{print $1}')
        fi
        STORED=$(cat "$FP_FILE" 2>/dev/null || true)
        LIST=$(docker exec "$CROWDSEC_ID" cscli bouncers list -o json 2>/dev/null || echo "[]")
        if echo "$LIST" | grep -q "\"name\": *\"${NAME}\""; then
            if [ "$FP" = "$STORED" ]; then
                echo "   ✅ Bouncer '${NAME}' already registered with the current key."
                return 0
            fi
            # Key changed → rotate. Deleting first is safe here: the previous
            # entry no longer matches the key the consumer uses.
            docker exec "$CROWDSEC_ID" cscli bouncers delete "$NAME" > /dev/null 2>&1 || true
        fi
        if ! echo "${KEY}" | docker exec -i "$CROWDSEC_ID" sh -c 'read -r KEY && cscli bouncers add '"$NAME"' --key "$KEY"' > /dev/null 2>&1; then
            echo "❌ Error registering bouncer key for ${NAME}: check the CrowdSec database."
            return 1
        fi
        printf '%s\n' "$FP" > "$FP_FILE"
        echo "   ✅ Bouncer '${NAME}' registered."
    }

    if ! register_bouncer "traefik-bouncer" "${CROWDSEC_LAPI_KEY}" "./.bouncer_key.fingerprint"; then
        exit 1
    fi

    # Dedicated AppSec healthcheck identity for the watchdog/health probes:
    # an authorized request returns 200 silently, instead of logging an
    # 'Unauthorized request ... missing API key' error on every 5-minute
    # probe (~288/day/host). Non-fatal: without it the probes degrade to
    # keyless mode (401 = still a valid liveness signal, just noisier).
    if [ -n "${WATCHDOG_APPSEC_API_KEY:-}" ] && [ "${WATCHDOG_APPSEC_API_KEY:-}" != "REPLACE_ME" ]; then
        register_bouncer "watchdog-appsec-healthcheck" "${WATCHDOG_APPSEC_API_KEY}" "./.watchdog_appsec_key.fingerprint" || \
            echo "   ⚠️  AppSec healthcheck probes will fall back to keyless mode (noisy CrowdSec logs)."
    fi

    # ---------------------------------------------------------------------------
    # Host firewall bouncer reconciliation.
    # The host-level bouncer keeps its API key in /etc/crowdsec (root-owned).
    # If the LAPI database is ever recreated, its registration is lost while
    # the host keeps retrying with the stale key — "API error: access
    # forbidden" every update_frequency seconds and NO nftables enforcement
    # (seen on host-d & host-e, 2026-12). The traefik-bouncer cannot suffer
    # this (its key is re-registered above), so reconcile the host bouncer
    # here: silent when registered, auto-heal when the key is readable,
    # advisory otherwise.
    # ---------------------------------------------------------------------------
    if [ -f "/etc/crowdsec/bouncers/crowdsec-firewall-bouncer.yaml" ]; then
        if ! docker exec "$CROWDSEC_ID" cscli bouncers list -o raw 2>/dev/null | cut -d',' -f1 | grep -qx "firewall-bouncer"; then
            FW_KEY=$(awk '$1 == "api_key:" {print $2; exit}' /etc/crowdsec/bouncers/crowdsec-firewall-bouncer.yaml 2>/dev/null | tr -d '"') || true
            if [ -z "$FW_KEY" ]; then
                FW_KEY=$(sudo -n awk '$1 == "api_key:" {print $2; exit}' /etc/crowdsec/bouncers/crowdsec-firewall-bouncer.yaml 2>/dev/null | tr -d '"') || true
            fi
            if [ -n "$FW_KEY" ]; then
                if echo "$FW_KEY" | docker exec -i "$CROWDSEC_ID" sh -c 'read -r KEY && cscli bouncers add firewall-bouncer --key "$KEY"' > /dev/null 2>&1; then
                    echo "   ✅ Host firewall bouncer was missing from the LAPI — re-registered (nftables bans active again)."
                else
                    echo "   ⚠️  Host firewall bouncer is not registered in the LAPI and auto-registration failed."
                fi
            else
                echo "   ⚠️  Host firewall bouncer is installed but NOT registered in the LAPI (it logs"
                echo "      'API error: access forbidden' and does not enforce nftables bans). Re-register it:"
                echo "        sudo awk '/^api_key:/ {print \$2}' /etc/crowdsec/bouncers/crowdsec-firewall-bouncer.yaml | tr -d '\"' | \\"
                echo "          docker exec -i ${PROJECT_NAME:-stack}-crowdsec-1 sh -c 'read -r KEY && cscli bouncers add firewall-bouncer --key \"\$KEY\"'"
            fi
        fi
    fi

    # =============================================================================
    # PHASE 5: Register Web UI Machine
    # =============================================================================
    # Register the Web UI machine to allow it to communicate with LAPI.
    # We use -f /dev/null to avoid overwriting the local credentials of the crowdsec container itself.
    
    # Settings are loaded natively via mounted /etc/crowdsec/config.yaml.local override

    # Register the Web UI machine BEFORE 'kill -HUP 1' / self-heal: those can
    # docker-restart the container, and a 'docker exec' against a restarting
    # container fails silently — leaving the machine deleted but never
    # re-added (web-ui stuck on HTTP 401 until the next successful boot).
    docker exec "$CROWDSEC_ID" cscli machines delete "${CROWDSEC_WEB_UI_USER:-crowdsec-web-ui}" > /dev/null 2>&1 || true
    if ! docker exec -e CROWDSEC_WEB_UI_PASSWORD="${CROWDSEC_WEB_UI_PASSWORD}" "$CROWDSEC_ID" sh -c 'cscli machines add "${CROWDSEC_WEB_UI_USER:-crowdsec-web-ui}" --password "$CROWDSEC_WEB_UI_PASSWORD" -f /dev/null' > /dev/null 2>&1; then
        echo "   ❌ Failed to register the Web UI LAPI machine — the dashboard would get HTTP 401 against CrowdSec. Check CrowdSec logs."
        exit 1
    fi

    docker exec "$CROWDSEC_ID" kill -HUP 1 > /dev/null 2>&1 || true
    # SIGHUP can kill the AppSec listener permanently (upstream #4545) while
    # the LAPI healthcheck stays green — probe it and self-heal if needed.
    bash scripts/appsec-self-heal.sh "$CROWDSEC_ID" || true

    # =============================================================================
    # PHASE 5: CrowdSec Console Enrollment (Optional)
    # =============================================================================
    # If CROWDSEC_ENROLLMENT_KEY is set, enroll this instance with CrowdSec Console
    # for access to community blocklists and centralized management.

    if [ -n "$CROWDSEC_ENROLLMENT_KEY" ] && [ "$CROWDSEC_ENROLLMENT_KEY" != "REPLACE_ME" ]; then
        docker exec "$CROWDSEC_ID" cscli console enroll "$CROWDSEC_ENROLLMENT_KEY" --name "$(hostname)" >/dev/null 2>&1 || true
    fi

    echo "   ✅ Docker Socket Proxy, CrowdSec & Redis operational."
else
    echo "   ℹ️ CrowdSec is disabled, skipping security wait loop."
fi

# =============================================================================
# PHASE 6: Deploy Remaining Services
# =============================================================================
# Now that the security layer is ready, deploy everything else.
# --remove-orphans cleans up any old containers not in current config.

echo ""
echo "── [6/6] 🚀 Deploying remaining services ───────────────────────────────"
# If running inside dashboard, we perform a 'Config Audit' first to detect shifts.
if [[ "$DASHBOARD_INTERNAL" == "true" ]]; then
    echo "   🔍 Auditing docker-compose configuration for drift..."
    # This helps us see which variables are causing recreations in the modal log
    $COMPOSE_CMD $COMPOSE_FILES config --quiet || echo "      ⚠️ Warning: Config validation failed."
fi

# Purge lingering containers for any disabled services in a single batch
PROJECT_CONTAINERS=$(docker ps -a --filter label=com.docker.compose.project="$PROJECT_NAME" --format '{{.ID}} {{.Label "com.docker.compose.service"}}' 2>/dev/null || true)
if [ -n "$PROJECT_CONTAINERS" ]; then
    CLEANUP_IDS=()
    if [[ "$CROWDSEC_ENABLED" != "true" ]]; then
        for cs_svc in crowdsec crowdsec-db crowdsec-web-ui postgres-exporter; do
            ids=$(echo "$PROJECT_CONTAINERS" | awk -v s="$cs_svc" '$2 == s { print $1 }')
            for id in $ids; do CLEANUP_IDS+=("$id"); done
        done
    fi
    if [[ "$GRAFANA_ENABLED" == "false" ]]; then
        for obs_svc in grafana loki alloy prometheus redis-exporter; do
            ids=$(echo "$PROJECT_CONTAINERS" | awk -v s="$obs_svc" '$2 == s { print $1 }')
            for id in $ids; do CLEANUP_IDS+=("$id"); done
        done
    fi
    if [[ "$WATCHDOG_ENABLED" == "false" ]]; then
        ids=$(echo "$PROJECT_CONTAINERS" | awk '$2 == "watchdog" { print $1 }')
        for id in $ids; do CLEANUP_IDS+=("$id"); done
    fi
    if [ ! -f ".anubis_available" ]; then
        for anubis_svc in anubis-base anubis-assets; do
            ids=$(echo "$PROJECT_CONTAINERS" | awk -v s="$anubis_svc" '$2 == s { print $1 }')
            for id in $ids; do CLEANUP_IDS+=("$id"); done
        done
        dyn_ids=$(docker ps -aq --filter label=com.docker.compose.project="$PROJECT_NAME" --filter "name=anubis-" 2>/dev/null || true)
        for id in $dyn_ids; do CLEANUP_IDS+=("$id"); done
    else
        ids=$(echo "$PROJECT_CONTAINERS" | awk '$2 == "anubis-base" { print $1 }')
        for id in $ids; do CLEANUP_IDS+=("$id"); done
    fi

    if [ ${#CLEANUP_IDS[@]} -gt 0 ]; then
        UNIQUE_CLEANUP_IDS=($(printf "%s\n" "${CLEANUP_IDS[@]}" | sort -u))
        docker rm -f "${UNIQUE_CLEANUP_IDS[@]}" >/dev/null 2>&1 || true
    fi
fi

# Disconnect any foreign/stale containers lingering on isolated socket proxy networks (e.g. from an old PROJECT_NAME)
for net in socket-proxy socket-proxy-dashboard; do
    if docker network inspect "$net" >/dev/null 2>&1; then
        net_cids=$(docker network inspect "$net" --format '{{range $id, $c := .Containers}}{{$id}} {{end}}' 2>/dev/null || true)
        for cid in $net_cids; do
            c_proj=$(docker inspect --format '{{index .Config.Labels "com.docker.compose.project"}}' "$cid" 2>/dev/null || true)
            if [ -n "$c_proj" ] && [ "$c_proj" != "$PROJECT_NAME" ]; then
                echo "   ⚠️ Disconnecting foreign container from old project '$c_proj' on $net..."
                docker network disconnect -f "$net" "$cid" >/dev/null 2>&1 || true
            fi
        done
    fi
done

# Deploy stack containers
echo "   ⏳ Deploying stack containers:"
# A failed 'up -d' can leave containers in 'Created' state (e.g. a transient
# port-bind failure on traefik). Retry once, then fail loud listing whatever
# is stuck instead of falling through as a green boot.
if ! $COMPOSE_CMD $COMPOSE_FILES up -d --remove-orphans; then
    echo "   ⚠️ 'up -d' failed once — retrying after 5s..."
    sleep 5
    if ! $COMPOSE_CMD $COMPOSE_FILES up -d --remove-orphans; then
        echo "   ❌ Stack deployment failed twice."
        CREATED_CTR=$(docker ps -aq --filter status=created --filter "label=com.docker.compose.project=$PROJECT_NAME" 2>/dev/null || true)
        if [ -n "$CREATED_CTR" ]; then
            echo "      Containers stuck in 'Created' state (never started):"
            for cid in $CREATED_CTR; do
                docker inspect --format '        - {{.Name}} (image: {{.Config.Image}})' "$cid" 2>/dev/null || true
            done
        fi
        echo "      Check the error above (port bind, network, volume) and re-run 'make start'."
        exit 1
    fi
fi
echo "   ✅ Services started successfully."

# Single-file bind mounts (dashboard: VERSION; watchdog: check-*.sh,
# lib-telegram.sh) resolve to the inode present at container creation. Any
# git operation that rewrites those files (reset --hard, checkout, release
# bumps) leaves the container reading the OLD inode — the dashboard shows a
# stale VERSION and the watchdog runs stale checks — while compose sees no
# config change and silently skips recreation (2026-12-31: seen on the
# post-rewrite fleet rollout). When HEAD — or the bind-mounted .env inode —
# moved since the last boot, force-recreate the affected services; an
# unchanged state makes this a no-op.
HEAD_STAMP="./data/.last-boot-head"
LAST_HEAD=""
[ -f "$HEAD_STAMP" ] && LAST_HEAD=$(cat "$HEAD_STAMP" 2>/dev/null)
CURRENT_HEAD=$(git rev-parse HEAD 2>/dev/null || true)
# The dashboard additionally bind-mounts ./.env as a single file: any
# file-replacing write of .env (the atomic mv of the structure sync after a
# content change, or a manual atomic-save editor) orphans that mount on the
# old inode, and the dashboard keeps reading stale values. Track the inode:
# it moves exactly when the file was replaced, never on in-place edits.
ENV_INODE_STAMP="./data/.last-boot-env-inode"
LAST_ENV_INODE=""
[ -f "$ENV_INODE_STAMP" ] && LAST_ENV_INODE=$(cat "$ENV_INODE_STAMP" 2>/dev/null)
CURRENT_ENV_INODE=$(stat -c %i ./.env 2>/dev/null || stat -f %i ./.env 2>/dev/null || true)
if { [ -n "$CURRENT_HEAD" ] && [ "$CURRENT_HEAD" != "$LAST_HEAD" ]; } \
   || { [ -n "$CURRENT_ENV_INODE" ] && [ "$CURRENT_ENV_INODE" != "$LAST_ENV_INODE" ]; }; then
    echo "   🔄 Code or .env changed since last boot — recreating single-file bind-mount services..."
    $COMPOSE_CMD $COMPOSE_FILES up -d --no-deps --force-recreate dashboard > /dev/null 2>&1 || true
    if [[ "${WATCHDOG_ENABLED:-true}" != "false" ]]; then
        $COMPOSE_CMD $COMPOSE_FILES up -d --no-deps --force-recreate watchdog > /dev/null 2>&1 || true
    fi
fi
[ -n "$CURRENT_HEAD" ] && echo "$CURRENT_HEAD" > "$HEAD_STAMP" 2>/dev/null || true
[ -n "$CURRENT_ENV_INODE" ] && echo "$CURRENT_ENV_INODE" > "$ENV_INODE_STAMP" 2>/dev/null || true

echo "   🔍 Verifying Core DNS records..."
CORE_SUBS=("${DASHBOARD_SUBDOMAIN:-dashboard}")
MISSING_DNS=()

# Helper for DNS resolution (cross-platform)
resolve_host() {
    local host="$1"
    
    # 0. Check /etc/hosts first (Reliable for local dev, respects $HOSTS_FILE)
    local escaped_host="${host//./\\.}"
    if grep -qE "[[:space:]]${escaped_host}([[:space:]]|$)" "$HOSTS_FILE"; then
        return 0
    fi

    # 1. System-level resolution
    if command -v getent >/dev/null 2>&1; then
        getent ahosts "$host" >/dev/null 2>&1
        return $?
    elif command -v dscacheutil >/dev/null 2>&1; then
        # macOS specific resolution check
        dscacheutil -q host -a name "$host" | grep -q "ip_address:"
        return $?
    elif command -v ping >/dev/null 2>&1; then
        # Ping as fallback for resolution (timeout 1s)
        ping -c 1 -W 1 "$host" >/dev/null 2>&1 || ping -c 1 -t 1 "$host" >/dev/null 2>&1
        return $?
    elif command -v host >/dev/null 2>&1; then
        # DNS only (will ignore /etc/hosts)
        host -t A "$host" >/dev/null 2>&1
        return $?
    fi
    return 1
}

for sub in "${CORE_SUBS[@]}"; do
    TARGET_FQDN="$sub.$DOMAIN"
    if ! resolve_host "$TARGET_FQDN"; then
        MISSING_DNS+=("$TARGET_FQDN")
    fi
done

if [ ${#MISSING_DNS[@]} -gt 0 ]; then
    echo "      ⚠️ The following core subdomains are not resolvable:"
    for m in "${MISSING_DNS[@]}"; do
        echo "         ➜ $m"
    done
    echo "      👉 ACTION REQUIRED: Please create these DNS records (Type A) pointing to this server."
else
    echo "      ✅ All core DNS records verified."
fi

# =============================================================================
# Grafana Alerting Setup
# =============================================================================
if [[ "$GRAFANA_ENABLED" != "false" ]] && [ -f "./scripts/setup-grafana-alerting.sh" ]; then
    bash ./scripts/setup-grafana-alerting.sh
fi

