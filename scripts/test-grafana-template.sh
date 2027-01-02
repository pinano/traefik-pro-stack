#!/usr/bin/env bash
# scripts/test-grafana-template.sh
# Evaluates the LIVE Telegram contact point through Grafana's notification
# pipeline: posts a synthetic alert to the receiver-test endpoint of the
# notifications API (/apis/notifications.alerting.grafana.app/v1beta1/
# namespaces/{ns}/receivers/{name}/test — the legacy
# /api/alertmanager/grafana/config/api/v1/receivers/test was removed in
# Grafana 13). Grafana builds the message with the real text/template and
# delivers it, so a template using a function the engine does not define
# (2026-12-31: a Sprig helper dropped every alert on all 8 hosts with
# "400 Bad Request: message text is empty") fails HERE instead of silently
# eating real alerts.
#
# Grafana 13 API facts this script encodes (verified live on 13.4.1):
#   - The legacy provisioning contact-point uid is the INTEGRATION uid; the
#     test endpoint addresses the receiver by its own metadata.name,
#     resolved from GET .../receivers by integration uid or spec.title.
#   - The test body needs the FULL integration object: uid, type, version,
#     disableResolveMessage and settings including the bot token. The
#     provisioning GET redacts stored secrets ("[REDACTED]") and the test
#     does not re-read the store, so the live token is injected from
#     WATCHDOG_TELEGRAM_BOT_TOKEN. secureFields is a GET-time marker and
#     must not be sent back.
#   - The body and the basic-auth credentials travel in a stdin curl config:
#     nothing secret may appear in argv (readable from ps on the host).
#
# 'make grafana-test-alert' runs the direct Telegram Bot API check first
# (bot token + chat id) and then this script (template evaluation).
#
# Exit codes:
#   0 — test message delivered (or clean skip: Grafana/Telegram not configured)
#   1 — contact point missing, or template evaluation/delivery failed

set -euo pipefail

# ─── Guard: skip if Grafana is disabled ─────────────────────────────────
GRAFANA_ENABLED_VAL="${GRAFANA_ENABLED:-true}"
GRAFANA_ENABLED_VAL=$(echo "$GRAFANA_ENABLED_VAL" | tr -d '\"'\'' ' | tr '[:upper:]' '[:lower:]')
if [[ "$GRAFANA_ENABLED_VAL" == "false" ]]; then
    echo "      ✔ Grafana is disabled (GRAFANA_ENABLED=false) — skipping template test."
    exit 0
fi

# ─── Guard: skip if Telegram is not configured ───────────────────────────
if [[ -z "${WATCHDOG_TELEGRAM_BOT_TOKEN:-}" || "${WATCHDOG_TELEGRAM_BOT_TOKEN}" == "REPLACE_ME" ]]; then
    echo "      ✔ Telegram not configured — skipping Grafana template test."
    exit 0
fi

if ! command -v docker &>/dev/null; then
    echo "      ❌ docker not found in PATH."
    exit 1
fi

CONTACT_POINT_NAME="Telegram"
NS="default"  # notifications-API namespace of the default org

# ─── Locate the Grafana container (same detection as setup-grafana-alerting) ─
DETECTED_GRAFANA=$(docker ps --quiet --filter "label=com.docker.compose.project=${PROJECT_NAME:-stack}" --filter "label=com.docker.compose.service=grafana" 2>/dev/null | head -n 1)
GRAFANA_CONTAINER="${DETECTED_GRAFANA:-${PROJECT_NAME:-stack}-grafana-1}"

if ! docker inspect --format '{{.State.Running}}' "${GRAFANA_CONTAINER}" 2>/dev/null | grep -q "true"; then
    echo "      ❌ Grafana container '${GRAFANA_CONTAINER}' is not running."
    exit 1
fi

# All API calls INSIDE the Grafana container (no DNS/TLS/Traefik dependency).
grafana_api() {
    # Basic-auth credentials travel in a stdin curl config: nothing secret
    # may appear in argv. curl treats a backslash as an escape inside quoted
    # config values, so both \ and " must be escaped.
    local auth="${DASHBOARD_ADMIN_USER:-admin}:${DASHBOARD_ADMIN_PASSWORD}"
    auth="${auth//\\/\\\\}"
    auth="${auth//\"/\\\"}"
    printf 'user = "%s"\n' "$auth" | docker exec -i "${GRAFANA_CONTAINER}" curl -sk -K - "$@"
}

# grafana_api_post DATA [curl args...] — POST DATA as the request body. Both
# the credentials and the body (which embeds the bot token) ride the stdin
# curl config: argv stays secret-free. curl's -d strips CR/LF from the body,
# so the config line stays single-line.
grafana_api_post() {
    local data="$1"; shift
    local auth="${DASHBOARD_ADMIN_USER:-admin}:${DASHBOARD_ADMIN_PASSWORD}"
    # strip CR/LF first (curl -d semantics), then escape for the config value
    data="${data//$'\r'/}"
    data="${data//$'\n'/}"
    local esc_data="${data//\\/\\\\}"
    auth="${auth//\\/\\\\}"
    auth="${auth//\"/\\\"}"
    esc_data="${esc_data//\"/\\\"}"
    printf 'user = "%s"\ndata = "%s"\n' "$auth" "$esc_data" |
        docker exec -i "${GRAFANA_CONTAINER}" curl -sk -K - "$@"
}

# ─── Step 1: the contact point (legacy provisioning API) ─────────────────
# NOTE: its uid is the INTEGRATION uid in the notifications API, NOT the
# receiver's metadata.name.
CP_JSON=$(grafana_api "http://localhost:3000/api/v1/provisioning/contact-points" 2>/dev/null || true)
CP_ITEM=$(python3 -c '
import sys, json
try:
    data = json.loads(sys.stdin.read())
except ValueError:
    data = []
for cp in data:
    if cp.get("name") == sys.argv[1]:
        print(json.dumps(cp))
        break
' "$CONTACT_POINT_NAME" <<< "${CP_JSON:-}")

if [[ -z "${CP_ITEM}" ]]; then
    echo "      ❌ Contact point '${CONTACT_POINT_NAME}' not found (or credentials rejected) — run 'make grafana-setup-telegram' first."
    exit 1
fi

# ─── Step 2: resolve the receiver (notifications API) �────────────────────
# The receiver is addressed by its own metadata.name, matched from the
# receiver list by integration uid (the legacy contact-point uid) or, as a
# fallback, by spec.title.
RECEIVERS_JSON=$(grafana_api "http://localhost:3000/apis/notifications.alerting.grafana.app/v1beta1/namespaces/${NS}/receivers" 2>/dev/null || true)
RECEIVER_ITEM=$(python3 -c '
import sys, json
cp = json.loads(sys.argv[1])
try:
    data = json.loads(sys.stdin.read())
except ValueError:
    data = {}
items = data.get("items", []) if isinstance(data, dict) else (data or [])
for r in items:
    spec = r.get("spec") or {}
    integ_uids = [i.get("uid") for i in (spec.get("integrations") or [])]
    if cp["uid"] in integ_uids or spec.get("title") == cp["name"]:
        print(json.dumps(r))
        break
' "$CP_ITEM" <<< "${RECEIVERS_JSON:-}")

if [[ -z "${RECEIVER_ITEM}" ]]; then
    echo "      ❌ Receiver for '${CONTACT_POINT_NAME}' not found in the notifications API. Response: ${RECEIVERS_JSON:-<empty>}"
    exit 1
fi
RECEIVER_NAME=$(python3 -c 'import sys, json; print(json.loads(sys.argv[1])["metadata"]["name"])' "$RECEIVER_ITEM")

# ─── Step 3: full integration body, evaluated and delivered by Grafana ────
DOMAIN="${DOMAIN:-$(grep -E '^DOMAIN=' ./.env 2>/dev/null | head -n 1 | cut -d= -f2- | tr -d '"')}"
TEST_BODY=$(CONTACT_POINT="${CP_ITEM}" RECEIVER_ITEM="${RECEIVER_ITEM}" DOMAIN="${DOMAIN}" WATCHDOG_TELEGRAM_BOT_TOKEN="${WATCHDOG_TELEGRAM_BOT_TOKEN}" python3 - <<'PYEOF'
import json, os

cp = json.loads(os.environ["CONTACT_POINT"])
receiver = json.loads(os.environ["RECEIVER_ITEM"])
integrations = (receiver.get("spec") or {}).get("integrations") or []
version = integrations[0].get("version", "1") if integrations else "1"

# The test endpoint does not fall back to stored secrets, and the
# provisioning GET redacts them anyway ("bottoken": "[REDACTED]"): the FULL
# integration object must be sent with the LIVE bot token injected from the
# environment, or Grafana would call
# api.telegram.org/bot[REDACTED]/sendMessage (404 Not Found, verified live
# on 13.4.1). secureFields is a GET-time marker and is dropped.
integration = {
    "uid":                   cp["uid"],
    "type":                  cp["type"],
    "version":               version,
    "disableResolveMessage": bool(cp.get("disableResolveMessage", False)),
    "settings":              dict(cp.get("settings") or {}),
}
integration.pop("secureFields", None)
integration["settings"]["bottoken"] = os.environ["WATCHDOG_TELEGRAM_BOT_TOKEN"]

body = {
    "integration": integration,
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

RESPONSE=$(grafana_api_post "${TEST_BODY}" -X POST \
    -H "Content-Type: application/json" \
    "http://localhost:3000/apis/notifications.alerting.grafana.app/v1beta1/namespaces/${NS}/receivers/${RECEIVER_NAME}/test")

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
