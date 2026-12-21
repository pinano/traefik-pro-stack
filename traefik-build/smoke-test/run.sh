#!/usr/bin/env bash
# Smoke test for the compiled-Traefik experiment image.
#
# Starts a throwaway Traefik whose dynamic config registers the embedded
# crowdsec plugin while the static config has NO experimental.plugins block.
# The script ASSERTS (exit 1 on any failure):
#   1. `traefik version` answers with a Version line
#   2. every router in the API comes up enabled
#   3. a request through the bouncer is enforced (403, live mode fail-closed
#      with the LAPI unreachable)
#   4. the logs show the natively-compiled plugin being built
#   5. no real yaegi activity appears in the logs
#
# Usage: ./run.sh [image:tag] [port]      (defaults: local/traefik-compiled:latest, 8099)
# macOS bash 3.2 compatible.
set -euo pipefail
cd "$(dirname "$0")"

IMAGE="${1:-local/traefik-compiled:latest}"
PORT="${2:-8099}"
NAME="traefik-compiled-smoke-$$"
FAILURES=""

cleanup() {
    docker rm -f "${NAME}" >/dev/null 2>&1 || true
}
trap cleanup EXIT

fail() {
    FAILURES="${FAILURES}\n  ❌ $1"
    echo "  ❌ $1"
}

echo "🔍 Image version:"
VERSION_OUT="$(docker run --rm "${IMAGE}" version 2>&1)" || true
echo "${VERSION_OUT}" | sed 's/^/   /'
echo "${VERSION_OUT}" | grep -q '^Version:' || fail "no Version line in 'traefik version' output"

echo ""
echo "⚠️  LAPI is intentionally unreachable (127.0.0.1:1): the bouncer must come"
echo "   up, register natively, and fail CLOSED (403) on requests through it."

echo ""
echo "🚀 Starting throwaway Traefik on 127.0.0.1:${PORT}..."
# Port is bound to loopback only: the API router is unauthenticated by design
# and must never be reachable from other hosts (test may run on the edge host).
docker run -d --rm --name "${NAME}" \
  -p "127.0.0.1:${PORT}:8080" \
  -v "$PWD/static.yaml:/etc/traefik/traefik.yml:ro" \
  -v "$PWD/dynamic.yaml:/etc/traefik/dynamic/dynamic.yaml:ro" \
  "${IMAGE}" >/dev/null

# Wait for the API to answer (up to ~20s).
API=""
for _ in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20; do
    API=$(curl -s --max-time 2 "http://127.0.0.1:${PORT}/api/http/routers" 2>/dev/null || true)
    if [ -n "$API" ]; then break; fi
    sleep 1
done

echo ""
echo "🔎 Routers via API (all must be enabled):"
if [ -z "$API" ]; then
    fail "API never answered — check: docker logs ${NAME}"
else
    if ! ROUTERS_OK=$(echo "$API" | python3 -c '
import json, sys
routers = json.load(sys.stdin)
bad = [r.get("name", "?") for r in routers if r.get("status") != "enabled"]
for r in routers:
    print("  " + r.get("name", "?") + " -> " + r.get("status", "?"))
if bad:
    print("  not enabled: " + ", ".join(bad), file=sys.stderr)
    sys.exit(1)
'); then
        echo "$ROUTERS_OK"
        fail "some routers are not enabled"
    else
        echo "$ROUTERS_OK"
    fi
fi

echo ""
echo "🔎 Request through the bouncer (must be 403, live mode fail-closed):"
CODE=$(curl -s -o /dev/null -w '%{http_code}' --max-time 10 "http://127.0.0.1:${PORT}/protected" || true)
echo "  /protected -> HTTP ${CODE}"
[ "${CODE}" = "403" ] || fail "expected 403 through the bouncer, got HTTP ${CODE}"

echo ""
echo "🔎 Native registration in logs (must appear):"
if docker logs "${NAME}" 2>&1 | grep -q 'natively-compiled'; then
    docker logs "${NAME}" 2>&1 | grep -m1 'natively-compiled' | sed 's/^/  /'
else
    fail "no natively-compiled registration line in logs"
fi

echo ""
echo "🔎 Real yaegi activity (must be none):"
if docker logs "${NAME}" 2>&1 | grep -i 'yaegi' | grep -qv 'yaegi not involved'; then
    docker logs "${NAME}" 2>&1 | grep -i 'yaegi' | grep -v 'yaegi not involved' | sed 's/^/  /'
    fail "unexpected yaegi activity in logs"
else
    echo "  clean"
fi

echo ""
if [ -z "$FAILURES" ]; then
    echo "✅ SMOKE TEST PASSED — ${IMAGE}"
    exit 0
else
    echo "🛑 SMOKE TEST FAILED — ${IMAGE}"
    printf "%b\n" "$FAILURES"
    exit 1
fi
