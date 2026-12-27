#!/bin/bash

echo "============================================="
echo "       STACK GLOBAL HEALTH CHECK             "
echo "============================================="

# Load environment
if [ -f .env ]; then
    set -a
    source ./.env
    set +a
fi

CROWDSEC_ENABLE_VAL=$(printf '%s' "${CROWDSEC_ENABLE:-true}" | tr -d '\"'\'' ' | tr '[:upper:]' '[:lower:]')
[ -z "$CROWDSEC_ENABLE_VAL" ] && CROWDSEC_ENABLE_VAL="true"

source scripts/compose-files.sh
if [ "$CROWDSEC_ENABLE_VAL" != "false" ]; then
    DOCKER_COMPOSE="docker compose -p ${PROJECT_NAME:-stack} --profile crowdsec $COMPOSE_FILES"
else
    DOCKER_COMPOSE="docker compose -p ${PROJECT_NAME:-stack} $COMPOSE_FILES"
fi

FAILURES=0

check_container() {
    local service=$1
    local cmd=$2
    local env_arg=${3:-}
    if [ -z "$($DOCKER_COMPOSE ps -q $service)" ]; then
        echo -e "🔴 \033[1m$service\033[0m: Container is down"
        FAILURES=$((FAILURES + 1))
        return 1
    fi
    if [ -n "$env_arg" ]; then
        if $DOCKER_COMPOSE exec -T -e "$env_arg" $service $cmd >/dev/null 2>&1; then
            echo -e "🟢 \033[1m$service\033[0m: Healthy & Responding"
            return 0
        fi
    else
        if $DOCKER_COMPOSE exec -T $service $cmd >/dev/null 2>&1; then
            echo -e "🟢 \033[1m$service\033[0m: Healthy & Responding"
            return 0
        fi
    fi
    echo -e "🔴 \033[1m$service\033[0m: Container is up, but healthcheck failed"
    FAILURES=$((FAILURES + 1))
    return 1
}

check_perms() {
    local file=$1
    if [ -f "$file" ]; then
        # Handle mac/linux stat differences to support running on macOS host
        perms=$(stat -c '%a' "$file" 2>/dev/null || stat -f '%A' "$file" 2>/dev/null)
        if [ "$perms" == "600" ]; then
            echo -e "🟢 \033[1mSecurity ($file)\033[0m: Correct permissions ($perms)"
        else
            echo -e "🔴 \033[1mSecurity ($file)\033[0m: WARNING! Insecure permissions ($perms, expected 600)"
            FAILURES=$((FAILURES + 1))
        fi
    else
        echo -e "🟡 \033[1mSecurity ($file)\033[0m: File not found (skipping)"
    fi
}

echo ""
echo "--- Security & Permissions ---"
check_perms ".env"
check_perms "config/traefik/acme.json"
check_perms "config/crowdsec/captcha_keys.csv"

echo ""
echo "--- Infrastructure ---"
check_container "docker-socket-proxy" "nc -z 127.0.0.1 2375"
check_container "docker-socket-proxy-dashboard" "nc -z 127.0.0.1 2375"
check_container "traefik" "traefik healthcheck"
check_container "error-pages" "wget --spider --quiet http://127.0.0.1:8080/healthz"

if [ "$CROWDSEC_ENABLE_VAL" != "false" ]; then
    check_container "crowdsec" "cscli lapi status"
    if [ "${CROWDSEC_APPSEC_ENABLE:-true}" != "false" ]; then
        # The key is piped via stdin (read inside the container) so it never
        # appears in the process argv (ps) of the compose exec client.
        APPSEC_OUT=$(printf '%s\n' "${WATCHDOG_APPSEC_API_KEY:-}" | $DOCKER_COMPOSE exec -T crowdsec sh -c 'read -r AK; wget -qO- -S -U "watchdog-probe/1.0" --header "X-Crowdsec-Appsec-Api-Key: $AK" --header "X-Crowdsec-Appsec-Ip: 127.0.0.1" --header "X-Crowdsec-Appsec-Host: localhost" --header "X-Crowdsec-Appsec-Uri: /" --header "X-Crowdsec-Appsec-Verb: GET" http://localhost:7422/ 2>&1')
        APPSEC_RC=$?
        if [ "$APPSEC_RC" -eq 0 ] || echo "$APPSEC_OUT" | grep -q "HTTP/1\."; then
            echo -e "🟢 \033[1mcrowdsec-appsec\033[0m: WAF Listening & Responding"
        else
            echo -e "🔴 \033[1mcrowdsec-appsec\033[0m: WAF is down / not listening on port 7422"
            FAILURES=$((FAILURES + 1))
        fi
    fi
else
    echo -e "🟡 \033[1mcrowdsec\033[0m: Disabled in .env"
fi

if [ "$CROWDSEC_ENABLE_VAL" != "false" ] || [ -f ".anubis_available" ]; then
    # Since the image is Valkey-based, valkey-cli is guaranteed to be available.
    check_container "redis" "valkey-cli --no-auth-warning ping" "REDISCLI_AUTH=${REDIS_PASSWORD:-}"
else
    echo -e "🟡 \033[1mredis\033[0m: Not required in current profile"
fi

echo ""
echo "--- Observability ---"
GRAFANA_ENABLED_VAL="${GRAFANA_ENABLED:-${GRAFANA_ENABLE:-true}}"
GRAFANA_ENABLED_VAL=$(echo "$GRAFANA_ENABLED_VAL" | tr -d '\"'\'' ' | tr '[:upper:]' '[:lower:]')
if [ "$GRAFANA_ENABLED_VAL" != "false" ]; then
    check_container "grafana" "wget -qO- http://localhost:3000/api/health"
else
    echo -e "🟡 \033[1mgrafana\033[0m: Disabled in .env"
fi

echo ""
echo "============================================="
if [ "$FAILURES" -gt 0 ]; then
    exit 1
fi
exit 0
