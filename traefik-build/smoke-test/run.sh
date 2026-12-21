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
#
# PIPE SAFETY: the script runs with set -o pipefail, so no assertion may grep
# a stream with an early-exit matcher (grep -q / grep -m1 / head): when the
# upstream `docker logs` output exceeds the pipe buffer, the early exit kills
# the writer with SIGPIPE and pipefail flips a MATCH into a failure (CI amd64
# incident 2026-12-21). docker logs is read to EOF into a variable once, and
# every matcher then consumes its input to the end.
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

# Wait for the API to answer with a VALID router list (up to ~30s): the API
# may answer earlier with an error body while the dynamic config is still
# being applied — breaking on that would race every log-based assertion below.
API=""
for _ in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20 21 22 23 24 25 26 27 28 29 30; do
    API=$(curl -s --max-time 2 "http://127.0.0.1:${PORT}/api/http/routers" 2>/dev/null || true)
    if echo "$API" | python3 -c 'import json,sys; json.load(sys.stdin)' 2>/dev/null; then break; fi
    API=""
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
# Retry: same race as above — the router must be up and the middleware built.
CODE="000"
for _ in 1 2 3 4 5 6 7 8 9 10; do
    CODE=$(curl -s -o /dev/null -w '%{http_code}' --max-time 10 "http://127.0.0.1:${PORT}/protected" || true)
    [ "${CODE}" = "403" ] && break
    sleep 1
done
echo "  /protected -> HTTP ${CODE}"
[ "${CODE}" = "403" ] || fail "expected 403 through the bouncer, got HTTP ${CODE}"

# Read the logs to EOF ONCE (no early-exit readers — see PIPE SAFETY above).
LOGS="$(docker logs "${NAME}" 2>&1)" || true

echo ""
echo "🔎 Native registration in logs (must appear):"
# Retry instead of a single-shot check: the line is emitted during the config
# build, which may complete AFTER the API first answers (slow or emulated
# hosts) — a premature check would fail a perfectly good image.
REGISTERED=""
for _ in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15; do
    MATCHES="$(printf '%s\n' "${LOGS}" | grep -c 'natively-compiled')" || true
    if [ "${MATCHES}" -ge 1 ]; then
        REGISTERED=1
        printf '%s\n' "${LOGS}" | grep 'natively-compiled' | sed -n '1s/^/  /p'
        break
    fi
    sleep 1
    LOGS="$(docker logs "${NAME}" 2>&1)" || true
done
if [ -z "${REGISTERED}" ]; then
    fail "no natively-compiled registration line in logs"
    echo "  └ last 30 log lines for diagnosis:"
    printf '%s\n' "${LOGS}" | tail -n 30 | sed 's/^/  │ /'
fi

echo ""
echo "🔎 Real yaegi activity (must be none):"
BAD_YAEGI="$(printf '%s\n' "${LOGS}" | grep -i 'yaegi' | grep -iv 'yaegi not involved' | grep -c .)" || true
if [ -z "${LOGS}" ]; then
    fail "docker logs is EMPTY — nothing was captured, log assertions are void"
elif [ "${BAD_YAEGI}" -ge 1 ]; then
    printf '%s\n' "${LOGS}" | grep -i 'yaegi' | grep -iv 'yaegi not involved' | sed 's/^/  /'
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
