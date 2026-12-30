#!/bin/bash
# =============================================================================
# debug-traefik-leak-canary.sh — Leak-confirmation harness (P0-1)
# =============================================================================
# Reproduces the host-a OOM incident (2026-12-30) in an ISOLATED canary
# container using the host's REAL dynamic config:
#   - runs the same Traefik image as production (compiled, embedded plugin)
#   - no production ports touched: only 127.0.0.1:<METRICS_PORT> is exposed
#   - copies the dynamic config (production files are never modified)
#   - forces N dynamic reloads and records the leak trajectory
#   - captures /debug/pprof goroutine + heap dumps after every reload
#
# Usage (from the repo root of the host under study):
#   sudo ./scripts/debug-traefik-leak-canary.sh [RELOADS]
#     RELOADS        number of dynamic reloads to force (default 5)
# Env overrides:
#   CANARY_METRICS_PORT   host port for metrics/pprof (default 18080)
#   TRAEFIK_IMAGE         canary image (default: same as .env / v3.8.3)
#
# Output: ./data/leak-canary-<timestamp>/ with the timeline, pprof dumps and
# the canary config — attach the whole directory to the incident report.
set -u

RELOADS="${1:-5}"
METRICS_PORT="${CANARY_METRICS_PORT:-18080}"
CONTAINER="traefik-leak-canary"
IMAGE="${TRAEFIK_IMAGE:-ghcr.io/pinano/traefik-compiled:v3.8.3}"
OUT="./data/leak-canary-$(date +%Y%m%d-%H%M%S)"
SRC_DYNAMIC="./config/traefik/dynamic-config"
DYNAMIC_FILE="routers-generated.yaml"

# --- Pre-flight -------------------------------------------------------------
if [ ! -f "$SRC_DYNAMIC/$DYNAMIC_FILE" ]; then
    echo "   ❌ $SRC_DYNAMIC/$DYNAMIC_FILE not found — run this from the repo root of the host under study."
    exit 1
fi
if [ "$(id -u)" -ne 0 ] && ! docker info >/dev/null 2>&1; then
    echo "   ❌ docker is not accessible (run with sudo or add the user to the docker group)."
    exit 1
fi
if [ -f .env ]; then
    # The host .env is authoritative for the image (set -a so TRAEFIK_IMAGE
    # above can be overridden by the environment, not clobbered by .env).
    _CANARY_IMG_KEPT="$IMAGE"
    set -a
    . ./.env >/dev/null 2>&1
    set +a
    IMAGE="${_CANARY_IMG_KEPT:-${TRAEFIK_IMAGE:-$IMAGE}}"
    unset _CANARY_IMG_KEPT
fi

echo "   🧪 Leak canary: image=$IMAGE reloads=$RELOADS metrics=127.0.0.1:$METRICS_PORT"
docker rm -f "$CONTAINER" >/dev/null 2>&1
mkdir -p "$OUT"
cp -R "$SRC_DYNAMIC" "$OUT/dynamic"

# --- Canary static config: real scale, isolated, pprof on -------------------
cat > "$OUT/traefik.yaml" <<'EOF'
api:
  dashboard: false
  insecure: true      # serves the API (and pprof, with debug) on the internal
                      # :8080 entrypoint — bound to 127.0.0.1 only
  debug: true         # exposes /debug/pprof
entryPoints:
  web:
    address: ':8081'
  websecure:
    address: ':8443'
providers:
  file:
    directory: /dynamic
    watch: true
metrics:
  prometheus:
    addRoutersLabels: true
log:
  level: INFO
EOF

CAPTCHA_MOUNT=""
if [ -f ./config/traefik/captcha.html ]; then
    # Production parity: without it the bouncer middleware fails validation
    # and those routers build no chain (silently skews the repro).
    CAPTCHA_MOUNT="-v $(pwd)/config/traefik/captcha.html:/captcha.html:ro"
fi

docker run -d --name "$CONTAINER" \
    -v "$OUT/traefik.yaml:/etc/traefik/traefik.yaml:ro" \
    -v "$OUT/dynamic:/dynamic" \
    $CAPTCHA_MOUNT \
    -p "127.0.0.1:$METRICS_PORT:8080" \
    "$IMAGE" >/dev/null || { echo "   ❌ could not start the canary container."; exit 1; }

# --- Wait for readiness -----------------------------------------------------
READY=0
for _ in $(seq 1 15); do
    if docker exec "$CONTAINER" wget -qO- http://localhost:8080/metrics >/dev/null 2>&1; then
        READY=1
        break
    fi
    sleep 2
done
if [ "$READY" -ne 1 ]; then
    echo "   ❌ canary never became ready — logs:"
    docker logs --tail 20 "$CONTAINER" 2>&1
    docker rm -f "$CONTAINER" >/dev/null 2>&1
    exit 1
fi

snapshot() {
    docker exec "$CONTAINER" wget -qO- http://localhost:8080/metrics 2>/dev/null |
        grep -E '^(go_goroutines|traefik_config_reloads_total|process_resident_memory_bytes) '
}

# --- Baseline ---------------------------------------------------------------
snapshot > "$OUT/pprof-baseline-metrics.txt"
docker exec "$CONTAINER" wget -qO- "http://localhost:8080/debug/pprof/goroutine?debug=1" \
    > "$OUT/pprof-goroutine-0.txt" 2>/dev/null
BASE_GORO=$(grep '^go_goroutines' "$OUT/pprof-baseline-metrics.txt" | awk '{print $2}' | cut -d. -f1)
echo "   📊 baseline: goroutines=$BASE_GORO"

# --- Reload loop ------------------------------------------------------------
# Real reloads need a change in the PARSED config: comment-only edits are
# stripped by the YAML parser, so Traefik's hash check skips the apply and
# traefik_config_reloads_total stays flat. A tiny dedicated file is toggled
# instead — every iteration is a genuine full-config rebuild (all routers,
# all middleware chains) at unchanged scale.
MARKER="$OUT/dynamic/leak-canary.yaml"
apply_reload() {
    printf 'http:\n  services:\n    leakcanarynoop:\n      loadBalancer:\n        servers:\n          - url: "http://127.0.0.1:9/?r=%s"\n' "$1" \
        > "$OUT/dynamic/.leak-canary.yaml.tmp"
    mv "$OUT/dynamic/.leak-canary.yaml.tmp" "$MARKER"
}
echo "   🔄 reloads | goroutines | RSS"
TIMELINE="$OUT/timeline.txt"
echo "reload goroutines rss_mb plugin_builds" > "$TIMELINE"
for i in $(seq 1 "$RELOADS"); do
    apply_reload "$i"
    sleep 3
    SNAP=$(snapshot)
    R=$(echo "$SNAP" | grep '^traefik_config_reloads_total' | awk '{print $2}' | cut -d. -f1)
    G=$(echo "$SNAP" | grep '^go_goroutines' | awk '{print $2}' | cut -d. -f1)
    RSS=$(echo "$SNAP" | grep '^process_resident_memory_bytes' | awk '{printf "%.0f", $2/1048576}')
    BUILDS=$(docker logs --since 4s "$CONTAINER" 2>&1 |
        grep -c "Building natively-compiled plugin")
    echo "   🔄     $R |    $G | $RSS MB (plugin builds this reload: $BUILDS)"
    echo "$R $G $RSS $BUILDS" >> "$TIMELINE"
    docker exec "$CONTAINER" wget -qO- "http://localhost:8080/debug/pprof/goroutine?debug=1" \
        > "$OUT/pprof-goroutine-$i.txt" 2>/dev/null
    docker exec "$CONTAINER" wget -qO- "http://localhost:8080/debug/pprof/heap?debug=1" \
        > "$OUT/pprof-heap-$i.txt" 2>/dev/null
done

# --- Verdict ----------------------------------------------------------------
LAST_G=$(tail -n 1 "$TIMELINE" | awk '{print $2}')
DELTA=$((LAST_G - BASE_GORO))
PER_RELOAD=$((DELTA / (RELOADS > 0 ? RELOADS : 1)))
echo ""
echo "════════════════════════════════════════════════════════════"
if [ "$DELTA" -ge 100 ]; then
    echo "🔴 LEAK CONFIRMED: +$DELTA goroutines over $RELOADS reloads (~$PER_RELOAD/reload)."
elif [ "$DELTA" -ge 20 ]; then
    echo "🟠 possible leak: +$DELTA goroutines over $RELOADS reloads — raise RELOADS to 15+."
else
    echo "🟢 no goroutine leak detected at this scale (+$DELTA over $RELOADS reloads)."
fi
echo "   Artifacts: $OUT"
echo "   Analyze:   go tool pprof -top $OUT/pprof-goroutine-$RELOADS.txt"
echo "   Diff:      diff $OUT/pprof-goroutine-0.txt $OUT/pprof-goroutine-$RELOADS.txt | head -50"
echo "   Cleanup:   docker rm -f $CONTAINER"
echo "════════════════════════════════════════════════════════════"
