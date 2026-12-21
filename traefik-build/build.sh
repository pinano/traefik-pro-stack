#!/usr/bin/env bash
# Build the compiled-Traefik experiment image.
# Usage: ./build.sh [tag]        (default tag = traefik version, e.g. v3.8.3)
# macOS bash 3.2 compatible.
set -euo pipefail
cd "$(dirname "$0")"

# shellcheck source=versions.conf
. ./versions.conf

TAG="${1:-${TRAEFIK_VERSION}}"
IMAGE="${IMAGE_NAME:-local/traefik-compiled}"

# Record the exact source commit (OCI label org.opencontainers.image.revision).
# Fail-open: offline builds just ship an empty revision label.
TRAEFIK_COMMIT="$(git ls-remote https://github.com/traefik/traefik.git "${TRAEFIK_VERSION}" 2>/dev/null | cut -f1 || true)"

echo "🔨 Building ${IMAGE}:${TAG}"
echo "   Traefik ${TRAEFIK_VERSION} + embedded crowdsec-bouncer ${PLUGIN_CROWDSEC_VERSION} (no yaegi)"

docker build \
  --build-arg GO_VERSION="${GO_VERSION}" \
  --build-arg TRAEFIK_VERSION="${TRAEFIK_VERSION}" \
  --build-arg TRAEFIK_COMMIT="${TRAEFIK_COMMIT}" \
  --build-arg PLUGIN_CROWDSEC_REPO="${PLUGIN_CROWDSEC_REPO}" \
  --build-arg PLUGIN_CROWDSEC_VERSION="${PLUGIN_CROWDSEC_VERSION}" \
  -t "${IMAGE}:${TAG}" \
  -t "${IMAGE}:latest" \
  .

echo ""
echo "✅ Built ${IMAGE}:${TAG} — next step (smoke test):"
echo "   cd smoke-test && ./run.sh ${IMAGE}:${TAG}"
