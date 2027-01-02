#!/usr/bin/env bash
# scripts/test-grafana-template.sh
# Evaluates the LIVE Telegram contact point through Grafana's notification
# pipeline: posts a synthetic alert to the receiver-test endpoint of the
# notifications API (/apis/notifications.alerting.grafana.app/v1beta1/
# namespaces/{ns}/receivers/{uid}/test — the legacy
# /api/alertmanager/grafana/config/api/v1/receivers/test was removed in
# Grafana 13). Grafana builds the message with the real text/template and
# delivers it, so a template using a function the engine does not define
# (2026-12-31: a Sprig helper dropped every alert on all 8 hosts with
# "400 Bad Request: message text is empty") fails HERE instead of silently
# eating real alerts.
#
# 'make grafana-test-alert' runs the direct Telegram Bot API check first
# (bot token + chat id) and then this script (template evaluation). Stored
# secrets are reused: the bot token is never re-sent.
#
# Exit codes:
#   0 — test message delivered (or clean skip: Grafana/Telegram not configured)
#   1 — contact point missing, or template evaluation/delivery failed

set -euo pipefail

# ─── Guard: skip if Grafana is disabled ─────────────────────────────────────
GRAFANA_ENABLED_VAL="${GRAFANA_ENABLED:-true}"
GRAFANA_ENABLED_VAL=$(echo "$GRAFANA_ENABLED_VAL" | tr -d '\"'\'' ' | tr '[:upper:]' '[:lower:]')
if [[ "$GRAFANA_ENABLED_VAL" == "false" ]]; then
    echo "      ✔ Grafana is disabled (GRAFANA_ENABLED=false) — skipping template test."
    exit 0
fi

# ─── Guard: skip if Telegram is not configured ───────────────────────────────
if [[ -z "${WATCHDOG_TELEGRAM_BOT_TOKEN:-}" || "${WATCHDOG_TELEGRAM_BOT_TOKEN}" == "REPLACE_ME" ]]; then
    echo "      ✔ Telegram not configured — skipping Grafana template test."
    exit 0
fi

if ! command -v docker &>/dev/null; then
    echo "      ❌ docker not found in PATH."
    exit 1
fi

AUTH="${DASHBOARD_ADMIN_USER:-admin}:${DASHBOARD_ADMIN_PASSWORD}"
CONTACT_POINT_NAME="Telegram"
NS="default"  # notifications-API namespace of the default org

# ─── Locate the Grafana container (same detection as setup-grafana-alerting) ─
DETECTED_GRAFANA=$(docker ps --quiet --filter "label=com.docker.compose.project=${PROJECT_NAME:-stack}" --filter "label=com.docker.compose.service=grafana" 2>/dev/null | head -n 1)
GRAFANA_CONTAINER="${DETECTED_GRAFANA:-${PROJECT_NAME:-stack}-grafana-1}"

if ! docker inspect --format '{{.State.Running}}' "${GRAFANA_CONTAINER}" 2>/dev/null | grep -q "true"; then
    echo "      ❌ Grafana container '${GRAFANA_CONTAINER}' is not running."
    exit 1
fi

# All API calls INSIDE the Grafana container (no DNS/TLS/Traefik dependency)
grafana_api() {
    docker exec "${GRAFANA_CONTAINER}" \
        curl -sk -u "${AUTH}" "$@"
}

# ─── Step 1: find the contact point (legacy provisioning API) ────────────────
# Its uid is the metadata.name the notifications API addresses it by.
CP_JSON=$(grafana_api "http://localhost:3000/api/v1/provisioning/contact-points" 2>/dev/null || true)
RECEIVER_UID=$(python3 -c '
import sys, json
try:
    data = json.loads(sys.stdin.read())
except ValueError:
    data = []
print(next((cp["uid"] for cp in data if cp.get("name") == sys.argv[1]), ""))
' "$CONTACT_POINT_NAME" <<< "${CP_JSON:-}")

if [[ -z "${RECEIVER_UID}" ]]; then
    echo "      ❌ Contact point '${CONTACT_POINT_NAME}' not found (or credentials rejected) — run 'make grafana-setup-telegram' first."
    exit 1
fi

# ─── Step 2: integration uid inside the saved receiver ───────────────────────
RECEIVER_JSON=$(grafana_api "http://localhost:3000/apis/notifications.alerting.grafana.app/v1beta1/namespaces/${NS}/receivers/${RECEIVER_UID}" 2>/dev/null || true)
INTEGRATION_UID=$(python3 -c '
import sys, json
try:
    data = json.loads(sys.stdin.read())
except ValueError:
    sys.exit(0)
integrations = ((data.get("spec") or {}).get("integrations") or [])
if integrations:
    print(integrations[0].get("uid", ""))
' <<< "${RECEIVER_JSON:-}")

if [[ -z "${INTEGRATION_UID}" ]]; then
    echo "      ❌ Could not read the integration from the notifications API. Response: ${RECEIVER_JSON:-<empty>}"
    exit 1
fi

# ─── Step 3: evaluate + deliver through Grafana (real template execution) �────
DOMAIN="${DOMAIN:-$(grep -E '^DOMAIN=' ./.env 2>/dev/null | head -n 1 | cut -d= -f2- | tr -d '"')}"
TEST_BODY=$(RECEIVER_UID="${RECEIVER_UID}" \
           INTEGRATION_UID="${INTEGRATION_UID}" \
           DOMAIN="${DOMAIN}" \
           python3 - <<'PYEOF'
import json, os

body = {
    # uid only: stored secrets (the bot token) are reused, never re-sent
    "integration": {"uid": os.environ["INTEGRATION_UID"]},
    "alert": {
        "labels": {
            "alertname": "TelegramTemplateTest",
            "host": os.environ.get("DOMAIN", "template-test"),
            "severity": "warning",
        },
        "annotations": {
            "summary": "Grafana template test — if you can read this, the contact point template evaluated correctly."
        },
    },
}
print(json.dumps(body))
PYEOF
)

RESPONSE=$(grafana_api -X POST \
    -H "Content-Type: application/json" \
    "http://localhost:3000/apis/notifications.alerting.grafana.app/v1beta1/namespaces/${NS}/receivers/${RECEIVER_UID}/test" \
    --data-raw "${TEST_BODY}")

if python3 -c '
import sys, json
try:
    data = json.loads(sys.stdin.read())
except ValueError:
    sys.exit(1)
sys.exit(0 if data.get("status") == "success" else 1)
' <<< "${RESPONSE:-}"; then
    echo "      ✅ Contact point template evaluated and delivered — check your Telegram."
else
    echo "      ❌ Contact point template FAILED. Response: ${RESPONSE:-<empty>}"
    echo "         A text/template error here (e.g. a function the engine does not define)"
    echo "         drops EVERY notification with '400 Bad Request: message text is empty'."
    exit 1
fi
