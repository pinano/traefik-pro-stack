#!/usr/bin/env bash
# Smoke test for the compiled-Traefik experiment image.
#
# Starts a throwaway Traefik whose dynamic config registers the embedded
# crowdsec plugin while the static config has NO experimental.plugins block.
# Success = routers come up enabled, a request through the bouncer is enforced
# (403, live mode fail-closed with the LAPI unreachable), and the logs show the
# natively-compiled plugin being built (yaegi never involved).
#
# Usage: ./run.sh [image:tag] [port]      (defaults: local/traefik-compiled:latest, 8099)
# macOS bash 3.2 compatible.
set -euo pipefail
cd "$(dirname "$0")"

IMAGE="${1:-local/traefik-compiled:latest}"
PORT="${2:-8099}"
NAME="traefik-compiled-smoke-$$"

cleanup() {
    docker rm -f "${NAME}" >/dev/null 2>&1 || true
}
trap cleanup EXIT

echo "🔍 Image version:"
docker run --rm "${IMAGE}" version

echo ""
echo "⚠️  LAPI is intentionally unreachable (127.0.0.1:1): the bouncer must come"
echo "   up, register natively, and fail CLOSED (403) on requests through it."

echo ""
echo "🚀 Starting throwaway Traefik on :${PORT}..."
docker run -d --rm --name "${NAME}" \
  -p "${PORT}:8080" \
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
echo "🔎 Routers via API (must be enabled):"
echo "$API" | python3 -c "import json,sys; [print('  '+r.get('name','?')+' -> '+r.get('status','?')) for r in json.load(sys.stdin)]" 2>/dev/null \
  || echo "  ❌ API did not answer — check: docker logs ${NAME}"

echo ""
echo "🔎 Request through the bouncer (403 = enforcing, live mode fail-closed):"
curl -s -o /dev/null -w '  /protected -> HTTP %{http_code}\n' --max-time 10 "http://127.0.0.1:${PORT}/protected" || true

echo ""
echo "🔎 Native registration in logs:"
docker logs "${NAME}" 2>&1 | grep -m1 'natively-compiled' || echo "  ⚠️  no native registration line"

echo ""
echo "🔎 Real yaegi activity (must print 'clean'):"
docker logs "${NAME}" 2>&1 | grep -i 'yaegi' | grep -v 'yaegi not involved' || echo "  clean"
