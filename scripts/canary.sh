#!/bin/bash
# =============================================================================
# canary.sh — isolated mini-edge to validate traefik/plugin upgrades safely.
# =============================================================================
# Spins up a disposable traefik (same image as prod) with the SAME crowdsec
# middleware definition currently running in production (extracted from the
# generated config), pointed at a whoami backend on its own network and ports.
#
#   ./scripts/canary.sh up      build & start the canary edge
#   ./scripts/canary.sh test    validate: router 200 + AppSec 403 + captcha E2E
#   ./scripts/canary.sh down    remove everything
#
# Probes run from a container pinned to 203.0.113.7 on a dedicated canary-ext
# network (203.0.113.0/24, TEST-NET-3). A curl from the host itself would be
# useless: its source lands in clientTrustedIPs private ranges and the bouncer
# skips every check (verified: the plugin ignores client-supplied X-Forwarded-For).
#
# Why: the CrowdSec bouncer runs interpreted by yaegi and can deadlock the
# whole edge on bad version combinations (incidents 2026-12-19/20). Never
# upgrade traefik or the plugin directly in production — canary first.
# =============================================================================
set -uo pipefail
cd "$(dirname "$0")/.."

CANARY_DIR=/tmp/traefik-canary
NET=canary-net
# Untrusted source network for probes: TEST-NET-3, outside clientTrustedIPs.
EXTNET=canary-ext
EXT_TRAEFIK_IP=203.0.113.2
EXT_PROBE_IP=203.0.113.7
CT=canary-traefik
PROBE=canary-probe
WHOAMI=canary-whoami
HTTP_PORT=8081
API_PORT=8082

PY=.venv/bin/python
[ -x "$PY" ] || PY=python3

die() { echo "❌ $1"; exit 1; }

cmd_down() {
    docker rm -f "$CT" "$WHOAMI" "$PROBE" >/dev/null 2>&1
    docker network rm "$NET" "$EXTNET" >/dev/null 2>&1
    rm -rf "$CANARY_DIR"
    echo "🧹 Canary removed."
}

cmd_up() {
    command -v docker >/dev/null 2>&1 || die "docker not found"
    [ -f config/traefik/dynamic-config/routers-generated.yaml ] || die "generated config not found — run make start first"
    [ -f config/traefik/traefik-generated.yaml ] || die "static config not found"

    rm -rf "$CANARY_DIR" 2>/dev/null || sudo -n rm -rf "$CANARY_DIR" 2>/dev/null
    mkdir -p "$CANARY_DIR"

    # 1. Canary image: CANARY_IMAGE override (e.g. the compiled edge before a
    #    phase-2 swap) or prod's running image (true version parity)
    if [ -n "${CANARY_IMAGE:-}" ]; then
        IMAGE="${CANARY_IMAGE}"
        echo "🐧 Canary image: $IMAGE (CANARY_IMAGE override)"
    else
        PROD_CT=$(docker ps -aq --filter "label=com.docker.compose.service=traefik" 2>/dev/null | head -n 1)
        [ -n "$PROD_CT" ] || die "prod traefik container not running"
        IMAGE=$(docker inspect "$PROD_CT" --format '{{.Config.Image}}')
        echo "🐧 Canary image: $IMAGE (same as prod)"
    fi
    # Compiled image (bouncer embedded): the canary static config must NOT
    # declare experimental.plugins — traefik would yaegi-download the same
    # module needlessly; the embedded registry needs no declaration.
    case "$IMAGE" in
        *traefik-compiled*) export CANARY_COMPILED=1 ;;
        *) export CANARY_COMPILED=0 ;;
    esac

    # 2. Extract the live crowdsec middleware + plugin version from prod config
    "$PY" - "$CANARY_DIR" <<'EOF' || die "config extraction failed (is the bouncer enabled?)"
import os, sys, yaml
outdir = sys.argv[1]
with open('config/traefik/dynamic-config/routers-generated.yaml') as f:
    dyn = yaml.safe_load(f)
mws = (dyn.get('http', {}) or {}).get('middlewares', {})
def cfg(m):
    return (m.get('plugin') or {}).get('crowdsec') or {}
def has_captcha(m):
    return 'captchaProvider' in cfg(m)
def has_appsec(m):
    return cfg(m).get('crowdsecAppsecEnabled') is not False
mw = mws.get('crowdsec-check')
mw_name = 'crowdsec-check'
if mw is not None and not (has_captcha(mw) and has_appsec(mw)):
    # Multi-key hosts emit the unsuffixed pair ban-only, and the -assets pair
    # AppSec-free: neither can validate the full flow. Borrow the first
    # full-featured instance (captcha AND AppSec) instead.
    for name, candidate in sorted(mws.items()):
        if not name.startswith('crowdsec-check'):
            continue
        if has_captcha(candidate) and has_appsec(candidate):
            print(f"🔧 plain crowdsec-check is not full-featured on this host — validating via '{name}'")
            mw = candidate
            mw_name = name
            break
if mw is None:
    sys.exit(2)
open(os.path.join(outdir, 'mw-name'), 'w').write(mw_name)
if has_captcha(mw):
    open(os.path.join(outdir, 'captcha-enabled'), 'w').close()
if has_appsec(mw):
    open(os.path.join(outdir, 'appsec-enabled'), 'w').close()
with open('config/traefik/traefik-generated.yaml') as f:
    st = yaml.safe_load(f)
compiled = os.getenv('CANARY_COMPILED') == '1'
canary_dyn = {'http': {
    'routers': {
        'canary': {
            'rule': 'PathPrefix(`/`)',
            'entryPoints': ['web'],
            'service': 'whoami',
            'middlewares': ['crowdsec-check'],
        },
        # The API is not auto-exposed (insecure defaults to false): route it
        # explicitly so the test can inspect the runtime middleware state.
        'canary-api': {
            'rule': 'PathPrefix(`/api`)',
            'entryPoints': ['canaryapi'],
            'service': 'api@internal',
        },
    },
    'services': {'whoami': {'loadBalancer': {'servers': [{'url': 'http://canary-whoami:80'}]}}},
    'middlewares': {'crowdsec-check': mw},
}}
canary_st = {
    'entryPoints': {'web': {'address': ':80'}, 'canaryapi': {'address': ':8080'}},
    'api': {},
    'log': {'level': 'WARN'},
    'providers': {'file': {'directory': '/etc/traefik/dynamic'}},
}
if not compiled:
    # Official (yaegi) image: declare the plugin exactly as prod does.
    plugin = (st.get('experimental', {}) or {}).get('plugins', {}).get('crowdsec')
    if not plugin:
        sys.exit(3)
    canary_st['experimental'] = {'plugins': {'crowdsec': plugin}}
with open(os.path.join(outdir, 'dynamic.yaml'), 'w') as f:
    yaml.safe_dump(canary_dyn, f, sort_keys=False)
with open(os.path.join(outdir, 'static.yaml'), 'w') as f:
    yaml.safe_dump(canary_st, f, sort_keys=False)
# Isolate the canary's cache from prod's: prod bouncers share the same
# Redis DB, and whichever instance holds the update lease ingests the
# canary's test decision into the shared cache — a prod instance with a
# broken captcha client would cache a ban for the probe IP. DB 1 belongs
# to the canary alone, so only its own (full-featured) middleware decides.
mw.setdefault('plugin', {}).setdefault('crowdsec', {})['redisCacheDatabase'] = '1'
with open(os.path.join(outdir, 'dynamic.yaml'), 'w') as f:
    yaml.safe_dump(canary_dyn, f, sort_keys=False)
with open(os.path.join(outdir, 'static.yaml'), 'w') as f:
    yaml.safe_dump(canary_st, f, sort_keys=False)
print("🔧 Canary config written (middleware + plugin version extracted from prod)")
print("🗄️  canary cache isolated in Redis DB 1 (prod keeps DB 0)")
EOF

    # 3. Clean leftover containers/network (keep CANARY_DIR — configs already
    # written), then build
    docker rm -f "$CT" "$WHOAMI" "$PROBE" >/dev/null 2>&1
    docker network rm "$NET" "$EXTNET" >/dev/null 2>&1
    docker network create "$NET" >/dev/null 2>&1
    docker network create --subnet 203.0.113.0/24 "$EXTNET" >/dev/null 2>&1
    docker run -d --rm --name "$WHOAMI" --label DCB-Notifications=none --network "$NET" traefik/whoami >/dev/null || die "whoami failed to start"
    docker create --name "$CT" \
        --label DCB-Notifications=none \
        --network "$NET" \
        -p "$HTTP_PORT":80 -p "$API_PORT":8080 \
        -v "$CANARY_DIR/static.yaml":/etc/traefik/traefik.yaml:ro \
        -v "$CANARY_DIR/dynamic.yaml":/etc/traefik/dynamic/dynamic.yaml:ro \
        -v "$PWD/config/traefik/captcha.html":/captcha.html:ro \
        "$IMAGE" >/dev/null || die "canary traefik failed to create"

    # Join the isolated networks so the pinned LAPI/AppSec/Redis IPs are
    # reachable, plus the untrusted source network the probes will come from.
    # The generated config pins container IPs resolved at generation time and
    # they may live on different networks per host: resolve which network
    # holds each pinned IP instead of hardcoding network names. A pinned IP
    # in no network means config drift (stale generation) — say so.
    ip_in_net() {
        python3 -c "import sys,ipaddress; sys.exit(0 if ipaddress.ip_address(sys.argv[1]) in ipaddress.ip_network(sys.argv[2]) else 1)" "$1" "$2" 2>/dev/null
    }
    connect_net() { docker network connect "$1" "$CT" >/dev/null 2>&1 || true; }
    for net in crowdsec anubis; do
        connect_net "$net"
    done
    for ip in $(grep -oE '(crowdsecLapiHost|crowdsecAppsecHost|redisCacheHost): [0-9.]+' "$CANARY_DIR/dynamic.yaml" | awk '{print $2}' | cut -d: -f1 | sort -u); do
        holder=$(docker network ls --format '{{.Name}}' | while read -r net; do
            for subnet in $(docker network inspect "$net" --format '{{range .IPAM.Config}}{{.Subnet}} {{end}}' 2>/dev/null); do
                if ip_in_net "$ip" "$subnet"; then
                    echo "$net"
                    break
                fi
            done
        done | head -1)
        if [ -n "$holder" ]; then
            connect_net "$holder"
        else
            echo "⚠️  Pinned endpoint $ip is not in any docker network — the generated config on this host may be stale (regenerate with 'make start' and re-run the canary)."
        fi
    done
    docker network connect --ip "$EXT_TRAEFIK_IP" "$EXTNET" "$CT" >/dev/null 2>&1
    # Start only after every network is attached: if the edge boots before its
    # LAPI/Redis networks are joined, the bouncer's first connections fail and
    # the cache stays marked unreachable (the captcha probe then 403s).
    docker start "$CT" >/dev/null || die "canary traefik failed to start"

    echo "✅ Canary up: http://127.0.0.1:$HTTP_PORT (Host: canary.local) — API: :$API_PORT"
    echo "   Validate with: ./scripts/canary.sh test"
}

cmd_test() {
    # Guard: the canary edge (and its canary-ext network) only exists after
    # `make canary`. Fail with the fix instead of a raw docker error.
    if ! docker network inspect "$EXTNET" >/dev/null 2>&1; then
        die "canary edge is not running (network '$EXTNET' missing) — run 'make canary' first"
    fi

    # All probes run inside a container pinned to 203.0.113.7 (TEST-NET-3) on
    # canary-ext: a genuinely untrusted source IP, exactly like a real client.
    # (The plugin ignores client-supplied X-Forwarded-For, so a host curl would
    # be seen as the gateway IP — trusted — and skip every check.)
    TARGET="http://$EXT_TRAEFIK_IP"
    docker run -d --rm --name "$PROBE" --label DCB-Notifications=none --network "$EXTNET" --ip "$EXT_PROBE_IP" \
        --entrypoint sleep curlimages/curl:latest 300 >/dev/null \
        || die "probe container failed to start"

    probe_code() {
        docker exec "$PROBE" curl -s -m 10 -o /dev/null -w '%{http_code}' "$@"
    }

    echo "⏳ Waiting for the canary edge to come up..."
    CODE=""
    for _ in $(seq 1 30); do
        CODE=$(probe_code "$TARGET/")
        [ "$CODE" = "200" ] && break
        sleep 2
    done
    if [ "$CODE" = "200" ]; then
        echo "✅ Router + bouncer + LAPI + Redis: 200 (untrusted source IP evaluated)"
    else
        echo "🚨 Router did not come up (last code: ${CODE:-none}). Logs:"
        docker logs "$CT" 2>&1 | tail -10
        docker rm -f "$PROBE" >/dev/null 2>&1
        exit 1
    fi

    if [ ! -f "$CANARY_DIR/appsec-enabled" ]; then
        echo "⏭️  AppSec probe skipped: borrowed middleware has AppSec disabled"
    else
    # The bouncer's AppSec hook warms up asynchronously after the edge starts,
    # and the middleware is fail-open (crowdsecAppsecFailureBlock: false):
    # requests can slip through with 200 until the hook is active.
    APPSEC=""
    for _ in $(seq 1 15); do
        APPSEC=$(probe_code "$TARGET/.env")
        [ "$APPSEC" = "403" ] && break
        sleep 2
    done
    if [ "$APPSEC" = "403" ]; then
        echo "✅ AppSec probe: 403 on /.env (WAF rules evaluated for the untrusted IP)"
    else
        echo "🚨 AppSec probe returned $APPSEC (expected 403)"
        docker rm -f "$PROBE" >/dev/null 2>&1
        exit 1
    fi
    fi  # end appsec-enabled guard

    # The captcha E2E only applies when the extracted middleware actually has
    # a captcha provider (hosts with several captcha key sets emit the
    # unsuffixed crowdsec-check ban-only; the extraction borrows a captcha
    # instance in that case and leaves the flag file behind).
    if [ ! -f "$CANARY_DIR/captcha-enabled" ]; then
        echo "⏭️  CAPTCHA E2E skipped: no captcha-enabled bouncer middleware on this host"
    else
    echo "⏳ CAPTCHA E2E: adding captcha decision for $EXT_PROBE_IP..."
    CS_CONTAINER=$(docker ps --format '{{.Names}}' | grep 'crowdsec' | grep -Ev 'db|web-ui|exporter' | head -1)
    # Clean slate: the /.env AppSec probe above can feed alerts that a local
    # profile turns into ban decisions on the probe IP, and any ban outranks
    # the captcha decision (the Security Check page would never be served).
    docker exec "$CS_CONTAINER" cscli decisions remove -i "$EXT_PROBE_IP" >/dev/null 2>&1
    if ! ADD_OUT=$(docker exec "$CS_CONTAINER" cscli decisions add -i "$EXT_PROBE_IP" -t captcha -d 2m -R canary-test 2>&1); then
        echo "🚨 captcha decision add failed: $ADD_OUT"
    fi
    sleep 20   # bouncer stream refresh runs every updateIntervalSeconds (15s)
    # Retry within the 2m decision validity: the captcha hook can also lag a
    # few seconds behind the stream refresh on a cold edge.
    CAPTCHA=""
    for _ in $(seq 1 3); do
        CAPTCHA=$(docker exec "$PROBE" curl -s -m 10 -w '\n[HTTP %{http_code}]' "$TARGET/" 2>/dev/null)
        echo "$CAPTCHA" | grep -qiE 'cf-turnstile|Security Check' && break
        sleep 10
    done
    if echo "$CAPTCHA" | grep -qiE 'cf-turnstile|Security Check'; then
        echo "✅ CAPTCHA E2E: Security Check page served for the captcha decision"
        docker exec "$CS_CONTAINER" cscli decisions remove -i "$EXT_PROBE_IP" >/dev/null 2>&1
    else
        echo "🚨 CAPTCHA E2E: expected the Security Check page — got:"
        echo "$CAPTCHA" | head -3
        echo "🚨 decisions still active on the probe IP (a ban outranks the captcha):"
        docker exec "$CS_CONTAINER" cscli decisions list -i "$EXT_PROBE_IP" 2>&1 | head -8
        echo "🚨 alerts on the probe IP (AppSec may feed ban profiles):"
        docker exec "$CS_CONTAINER" cscli alerts list -i "$EXT_PROBE_IP" --limit 5 2>&1 | head -12
        echo "🚨 probe repeat with headers (shows which component answers):"
        docker exec "$PROBE" curl -s -D - -o /dev/null -m 10 "$TARGET/" 2>/dev/null | head -12
        echo "🚨 Redis cache value for the probe IP in DB 1 (t=banned, f=not-banned, c=captcha):"
        PW=$(grep -m1 'redisCachePassword:' "$CANARY_DIR/dynamic.yaml" | awk '{print $2}')
        docker exec stack-redis-1 redis-cli -n 1 -a "$PW" GET "$EXT_PROBE_IP" 2>/dev/null | tail -1
        echo "🚨 captcha config the canary extracted from prod:"
        grep -E 'captchaProvider|captchaSiteKey|captchaSecretKey' "$CANARY_DIR/dynamic.yaml" | sed 's/\(Key: ....\).*/\1…/' | head -6
        echo "🚨 canary-traefik full log (last 40 lines — startup config + request handling):"
        docker logs "$CT" 2>&1 | tail -40
        echo "🚨 canary-traefik bouncer errors (last 3 min):"
        docker logs "$CT" --since 3m 2>&1 | grep -iE "error|panic|crowdsec|captcha" | tail -15
        if docker logs "$CT" --since 3m 2>&1 | grep -q 'redisUnreachable=true'; then
            echo "🚨 hint: the bouncer cannot reach the Redis pinned in redisCacheHost — the captcha flow needs it."
            echo "        Compare redisCacheHost in config/traefik/dynamic-config/routers-generated.yaml with the live redis container IP on this host:"
            echo "        if they differ, the config is stale — regenerate ('make start') and re-run this canary."
        fi
        echo "🚨 decision state at probe time matters: re-run manually if empty"
        docker rm -f "$PROBE" >/dev/null 2>&1
        exit 1
    fi
    fi  # end captcha-enabled guard

    MW_NAME=$(cat "$CANARY_DIR/mw-name" 2>/dev/null || echo "crowdsec-check")
    API_MW=$(curl -s -m 5 "http://127.0.0.1:$API_PORT/api/http/middlewares" 2>/dev/null | grep -o "${MW_NAME}@file" | head -1)
    if [ -n "$API_MW" ]; then
        echo "✅ API state: ${MW_NAME}@file instantiated without errors"
    else
        echo "🚨 API state: ${MW_NAME} middleware not instantiated"
        docker rm -f "$PROBE" >/dev/null 2>&1
        exit 1
    fi

    docker rm -f "$PROBE" >/dev/null 2>&1
    echo ""
    echo "🏁 CANARY PASSED — the traefik/plugin combination is safe to deploy."
}

case "${1:-}" in
    up)    cmd_up ;;
    test)  cmd_test ;;
    down)  cmd_down ;;
    *)     echo "Usage: $0 up|test|down"; exit 1 ;;
esac
