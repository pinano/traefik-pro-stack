#!/usr/bin/env bash
# scripts/setup-grafana-alerting.sh
# Configures Grafana Alerting (Telegram contact point + notification policy)
# via the Grafana Provisioning REST API.
#
# All API calls are made INSIDE the Grafana container via docker exec,
# so this works regardless of DNS resolution, TLS certificates, or
# whether Traefik is fully ready. No external URL needed.
#
# Called automatically from `make start` and can also be run manually:
#   make grafana-setup-telegram
#
# Exit codes:
#   0 — success or intentional skip (tokens not set, container not running)
#   1 — unexpected script error (set -e)
#
# Environment variables required (loaded from .env by Makefile):
#   PROJECT_NAME, DASHBOARD_ADMIN_USER, DASHBOARD_ADMIN_PASSWORD
#   WATCHDOG_TELEGRAM_BOT_TOKEN, WATCHDOG_TELEGRAM_RECIPIENT_ID

set -euo pipefail

# ─── Config ──────────────────────────────────────────────────────────────────
# Resolve container dynamically via Docker label or fallback to default pattern
DETECTED_GRAFANA=$(docker ps --quiet --filter "label=com.docker.compose.project=${PROJECT_NAME:-stack}" --filter "label=com.docker.compose.service=grafana" 2>/dev/null | head -n 1)
GRAFANA_CONTAINER="${DETECTED_GRAFANA:-${PROJECT_NAME:-stack}-grafana-1}"
CONTACT_POINT_NAME="Telegram"

# ─── Helpers ─────────────────────────────────────────────────────────────────
info()    { :; }  # Silent by default to keep startup logs clean
success() { :; }
warn()    { echo "      ⚠️  $*"; }
skip()    { echo "      ✔ $*"; exit 0; }

# ─── Provision the Host Resources alert group (Zabbix overlap) ───────────────
# The group is a generated file, rendered from the .dist at every boot with
# the pause state decided per host: GRAFANA_PAUSE_HOST_RESOURCES=true
# provisions it paused ("one symptom, one owner" — an external monitor such as
# Zabbix already owns CPU/RAM/root-disk there); the default false keeps the
# rules active for standalone hosts without an external monitor.
ALERTING_DIR="config/grafana/provisioning/alerting"
HOST_RESOURCES_RENDERED="${ALERTING_DIR}/rules-host-resources.yaml"
if [[ "${GRAFANA_PAUSE_HOST_RESOURCES:-false}" == "true" ]]; then
    sed 's/^        isPaused: false$/        isPaused: true/' "${ALERTING_DIR}/rules-host-resources.yaml.dist" > "${HOST_RESOURCES_RENDERED}.tmp"
    # Fail loud when the render is a silent no-op (a reformatted .dist would
    # provision the group ACTIVE and double-page with an external monitor).
    if ! grep -q 'isPaused: true' "${HOST_RESOURCES_RENDERED}.tmp"; then
        echo "      ❌ ERROR: isPaused pattern not matched in rules-host-resources.yaml.dist — Host Resources would stay ACTIVE. Fix the .dist indentation."
        exit 1
    fi
    mv "${HOST_RESOURCES_RENDERED}.tmp" "${HOST_RESOURCES_RENDERED}"
    echo "      🔇 Host Resources alert group provisioned PAUSED (GRAFANA_PAUSE_HOST_RESOURCES=true)."
else
    cp "${ALERTING_DIR}/rules-host-resources.yaml.dist" "${HOST_RESOURCES_RENDERED}.tmp"
    mv "${HOST_RESOURCES_RENDERED}.tmp" "${HOST_RESOURCES_RENDERED}"
fi


# Run a curl command INSIDE the Grafana container (avoids DNS/TLS/Traefik
# issues). Basic-auth credentials travel in a stdin curl config: nothing
# secret may appear in argv (readable from ps by anything on the host).
# curl treats a backslash as an escape inside quoted config values, so both
# \ and " must be escaped.
grafana_api() {
    local auth="${DASHBOARD_ADMIN_USER:-admin}:${DASHBOARD_ADMIN_PASSWORD}"
    auth="${auth//\\/\\\\}"
    auth="${auth//\"/\\\"}"
    printf 'user = "%s"\n' "$auth" | docker exec -i "${GRAFANA_CONTAINER}" curl -sk -K - "$@"
}

# grafana_api_with_body DATA [curl args...] — same transport with a request
# body: the provisioning payload embeds the bot token, so it joins the stdin
# config as a data line instead of riding argv in --data-raw. curl's -d
# strips CR/LF from the body, so the config line stays single-line.
grafana_api_with_body() {
    local data="$1"; shift
    # strip CR/LF first (curl -d semantics), then escape for the config value
    data="${data//$'\r'/}"
    data="${data//$'\n'/}"
    local esc_data="${data//\\/\\\\}"
    local auth="${DASHBOARD_ADMIN_USER:-admin}:${DASHBOARD_ADMIN_PASSWORD}"
    auth="${auth//\\/\\\\}"
    auth="${auth//\"/\\\"}"
    esc_data="${esc_data//\"/\\\"}"
    printf 'user = "%s"\ndata = "%s"\n' "$auth" "$esc_data" |
        docker exec -i "${GRAFANA_CONTAINER}" curl -sk -K - "$@"
}

# ─── Guard: skip if Grafana is disabled ─────────────────────────────────────
GRAFANA_ENABLED_VAL="${GRAFANA_ENABLED:-true}"
GRAFANA_ENABLED_VAL=$(echo "$GRAFANA_ENABLED_VAL" | tr -d '\"'\'' ' | tr '[:upper:]' '[:lower:]')
if [[ "$GRAFANA_ENABLED_VAL" == "false" ]]; then
    skip "Grafana is disabled (GRAFANA_ENABLED=false) — skipping Grafana alerting setup."
fi

# ─── Guard: skip if Telegram is not configured ───────────────────────────────
if [[ -z "${WATCHDOG_TELEGRAM_BOT_TOKEN:-}" || "${WATCHDOG_TELEGRAM_BOT_TOKEN}" == "REPLACE_ME" ]]; then
    skip "WATCHDOG_TELEGRAM_BOT_TOKEN not configured — skipping Grafana alerting setup."
fi
if [[ -z "${WATCHDOG_TELEGRAM_RECIPIENT_ID:-}" || "${WATCHDOG_TELEGRAM_RECIPIENT_ID}" == "REPLACE_ME" ]]; then
    skip "WATCHDOG_TELEGRAM_RECIPIENT_ID not configured — skipping Grafana alerting setup."
fi

echo -n "   🔔 Grafana Alerting setup (Telegram)..."

# ─── Guard: skip if Docker is not available ──────────────────────────────────
if ! command -v docker &>/dev/null; then
    echo ""
    skip "docker not found in PATH — skipping (run 'make grafana-setup-telegram' once Docker is available)."
fi

# ─── Wait for Grafana container to be running and healthy ─────────────────────
info "Waiting for Grafana container..."
GRAFANA_READY=false
for i in $(seq 1 60); do
    DETECTED_GRAFANA=$(docker ps --quiet --filter "label=com.docker.compose.project=${PROJECT_NAME:-stack}" --filter "label=com.docker.compose.service=grafana" 2>/dev/null | head -n 1)
    GRAFANA_CONTAINER="${DETECTED_GRAFANA:-${PROJECT_NAME:-stack}-grafana-1}"

    # Check container is running first (supports both container ID and container name)
    if ! docker inspect --format '{{.State.Running}}' "${GRAFANA_CONTAINER}" 2>/dev/null | grep -q "true"; then
        echo -n "."
        sleep 2
        continue
    fi
    # Then check Grafana's internal health endpoint
    if grafana_api "http://localhost:3000/api/health" 2>/dev/null | grep -q '"database": "ok"'; then
        GRAFANA_READY=true
        echo " ready!"
        break
    fi
    echo -n "."
    sleep 2
done

if [[ "${GRAFANA_READY}" == "false" ]]; then
    echo ""
    warn "Grafana container '${GRAFANA_CONTAINER}' did not become healthy after 2 minutes."
    warn "Run 'make grafana-setup-telegram' manually once Grafana is up."
    exit 0  # Non-fatal: don't break 'make start'
fi
success "Grafana is up (container: ${GRAFANA_CONTAINER})."

# ─── Pre-flight: verify credentials have admin access ────────────────────────
info "Verifying admin credentials..."
AUTH_CHECK=$(grafana_api "http://localhost:3000/api/org" 2>/dev/null)
if echo "${AUTH_CHECK}" | grep -q '"id"'; then
    : # OK — /api/org returns the current org details for authenticated users
else
    warn "Admin credentials rejected by Grafana (HTTP 401/403)."
    warn "The DASHBOARD_ADMIN_PASSWORD in .env may not match the password stored in Grafana's database."
    warn ""
    warn "To fix, reset the Grafana admin password to match .env:"
    warn "  docker exec ${GRAFANA_CONTAINER} grafana cli admin reset-admin-password \"\${DASHBOARD_ADMIN_PASSWORD}\""
    warn ""
    warn "  (Note: This command resets the password for the main admin user (ID 1)"
    warn "   even if you have changed their username to something other than 'admin')"
    warn ""
    warn "Then run: make grafana-setup-telegram"
    warn ""
    warn "Once credentials work, run 'make grafana-test-alert' to verify alert delivery."
    exit 0  # Non-fatal
fi
success "Admin credentials OK."

# ─── Check if Telegram contact point already exists ──────────────────────────
info "Checking existing contact points..."
EXISTING=$(grafana_api "http://localhost:3000/api/v1/provisioning/contact-points")

if echo "${EXISTING}" | grep -q "\"name\":\"${CONTACT_POINT_NAME}\""; then
    info "Contact point '${CONTACT_POINT_NAME}' already exists — skipping creation."
    CONTACT_POINT_EXISTS=true
else
    CONTACT_POINT_EXISTS=false
fi

# ─── Custom Telegram message template (Go text/template + HTML) ──────────────
# Unified visual contract, same 3-block structure as the watchdog:
#   <EMOJI> [Grafana] <host> · <alertname>
#   • description / summary
#   • Severity · Service
#   ↳ View Alert / Silence links
# All dynamic fields go through the `html` filter. The deployment domain
# (DOMAIN from .env) is trimmed from the host label so alerts read 'host-d'
# instead of 'host-d.host-g.pinano.org'; empty DOMAIN leaves hosts untouched.
#
# The suffix trim uses reReplaceAll: Grafana Alerting's text/template engine
# defines NO Sprig helpers, and a template calling an unknown function still
# provisions cleanly but then fails at SEND time — every notification dies
# with "400 Bad Request: message text is empty" (2026-12-31, all 8 hosts).
# The host label is guarded against missing values.
DOMAIN="${DOMAIN:-$(grep -E '^DOMAIN=' ./.env 2>/dev/null | head -n 1 | cut -d= -f2- | tr -d '"')}"
read -r -d '' TELEGRAM_TEMPLATE << 'GOTEMPLATE' || true
{{- $first := index .Alerts 0 -}}
{{- $host := (or $first.Labels.host "unknown")__TRIM_CHAIN__ -}}
{{- if eq .Status "firing" -}}
  {{- if eq $first.Labels.severity "warning" }}🟠{{ else }}🔴{{ end }} <b>[Grafana]</b> <code>{{ $host | html }}</code> · <b>{{ $first.Labels.alertname | html }}</b>
{{- else }}🟢 <b>[Grafana]</b> <code>{{ $host | html }}</code> · <b>Resolved: {{ $first.Labels.alertname | html }}</b>
{{- end }}
{{ range .Alerts }}• {{ if .Annotations.description }}{{ .Annotations.description | html }}{{ else }}{{ .Annotations.summary | html }}{{ end }}
• Severity: {{ .Labels.severity | html }}{{ if .Labels.service }} · Service: <code>{{ .Labels.service | html }}</code>{{ end }}
{{- if or .GeneratorURL .SilenceURL }}
↳ {{ if .GeneratorURL }}<a href="{{ .GeneratorURL | html }}">View Alert</a>{{ end }}{{ if and .GeneratorURL .SilenceURL }} · {{ end }}{{ if .SilenceURL }}<a href="{{ .SilenceURL | html }}">Silence</a>{{ end }}
{{- end }}
{{ end -}}
GOTEMPLATE

# Build the JSON payload safely with python3, passing all values as environment
# variables (never embedded in code). Using <<'PYEOF' (quoted delimiter) prevents
# bash from expanding ${{ }} in the Go template or any token in the bot token.
PAYLOAD=$(TELEGRAM_BOT_TOKEN="${WATCHDOG_TELEGRAM_BOT_TOKEN}" \
          TELEGRAM_CHAT_ID="${WATCHDOG_TELEGRAM_RECIPIENT_ID}" \
          TELEGRAM_TEMPLATE="${TELEGRAM_TEMPLATE}" \
          TELEGRAM_CONTACT_NAME="${CONTACT_POINT_NAME}" \
          DOMAIN="${DOMAIN}" \
          python3 - <<'PYEOF'
import json, os, re

# Render the deployment-domain suffix trim into the Go template here — not in
# bash — because bash's ${var//} replacement reinterprets backslashes
# (version-dependent), while str.replace is literal. The domain is RE2-escaped
# and its backslashes doubled so the Go string literal unquotes back to the
# regex: "\\.bogoai\\.com$" evaluates as \.bogoai\.com$
template = os.environ["TELEGRAM_TEMPLATE"]
domain = os.environ.get("DOMAIN", "").replace('"', '')
if domain:
    go_re = re.escape("." + domain).replace("\\", "\\\\")
    chain = ' | reReplaceAll "%s$" ""' % go_re
    template = template.replace("__TRIM_CHAIN__", chain)
else:
    template = template.replace("__TRIM_CHAIN__", "")

payload = {
    "name":    os.environ["TELEGRAM_CONTACT_NAME"],
    "type":    "telegram",
    "settings": {
        "chatid":                   os.environ["TELEGRAM_CHAT_ID"],
        "bottoken":                 os.environ["TELEGRAM_BOT_TOKEN"],
        "parse_mode":               "HTML",
        "disable_web_page_preview": True,
        "message":                  template,
    },
    "disableResolveMessage": False,
}
print(json.dumps(payload))
PYEOF
)

# ─── Create contact point (only if it doesn't exist) ─────────────────────────
if [[ "${CONTACT_POINT_EXISTS}" == "false" ]]; then
    info "Creating '${CONTACT_POINT_NAME}' contact point..."

    RESPONSE=$(grafana_api_with_body "${PAYLOAD}" -X POST \
        -H "Content-Type: application/json" \
        "http://localhost:3000/api/v1/provisioning/contact-points")

    if echo "${RESPONSE}" | grep -q '"uid"'; then
        success "Contact point created."
    else
        warn "Unexpected response: ${RESPONSE}"
    fi
else
    # Contact point exists — patch it to apply the latest message template.
    EXISTING_UID=$(python3 -c '
import sys, json
data = json.loads(sys.stdin.read())
print(next((cp["uid"] for cp in data if cp["name"] == sys.argv[1]), ""))
' "$CONTACT_POINT_NAME" <<< "${EXISTING}" 2>/dev/null || true)

    if [[ -n "${EXISTING_UID}" ]]; then
        info "Updating message template on existing '${CONTACT_POINT_NAME}' (uid: ${EXISTING_UID})..."
        RESPONSE=$(grafana_api_with_body "${PAYLOAD}" -X PUT \
            -H "Content-Type: application/json" \
            "http://localhost:3000/api/v1/provisioning/contact-points/${EXISTING_UID}")

        if echo "${RESPONSE}" | grep -qE '"uid"|"message"|^$'; then
            success "Contact point updated."
        else
            warn "Unexpected response while updating: ${RESPONSE}"
        fi
    else
        warn "Could not extract UID for '${CONTACT_POINT_NAME}' — skipping message template update."
    fi
fi

# ─── Set notification policy (only if not already routing to Telegram) ────────
info "Checking notification policy..."
CURRENT_POLICY=$(grafana_api "http://localhost:3000/api/v1/provisioning/policies")
CURRENT_RECEIVER=$(python3 -c "import sys, json; data = json.loads(sys.stdin.read()); print(data.get('receiver', ''))" <<< "${CURRENT_POLICY}" 2>/dev/null || true)

if [[ "${CURRENT_RECEIVER}" == "${CONTACT_POINT_NAME}" ]]; then
    info "Notification policy already routes to '${CONTACT_POINT_NAME}' — skipping."
else
    info "Setting notification policy → '${CONTACT_POINT_NAME}'..."
    POLICY_PAYLOAD="{
            \"receiver\": \"${CONTACT_POINT_NAME}\",
            \"group_by\": [\"alertname\", \"severity\"],
            \"group_wait\": \"30s\",
            \"group_interval\": \"5m\",
            \"repeat_interval\": \"4h\",
            \"routes\": [
                {
                    \"receiver\": \"${CONTACT_POINT_NAME}\",
                    \"matchers\": [\"severity = critical\"],
                    \"group_wait\": \"10s\",
                    \"group_interval\": \"2m\",
                    \"repeat_interval\": \"1h\"
                },
                {
                    \"receiver\": \"${CONTACT_POINT_NAME}\",
                    \"matchers\": [\"severity = warning\"],
                    \"group_wait\": \"30s\",
                    \"group_interval\": \"5m\",
                    \"repeat_interval\": \"4h\"
                }
            ]
        }"
    RESPONSE=$(grafana_api_with_body "${POLICY_PAYLOAD}" -X PUT \
        -H "Content-Type: application/json" \
        "http://localhost:3000/api/v1/provisioning/policies")

    if echo "${RESPONSE}" | grep -qE '"policies updated"|"receiver"'; then
        success "Notification policy set."
    else
        warn "Unexpected response: ${RESPONSE}"
    fi
fi

# ─── Re-load file-provisioned alerting rules ─────────────────────────────────
# Picks up the rendered rules-host-resources.yaml (pause state included) without
# waiting for the next Grafana restart. Non-fatal when unavailable.
if ! grafana_api -X POST "http://localhost:3000/api/admin/provisioning/alerting/reload" > /dev/null 2>&1; then
    warn "Could not trigger the alerting provisioning reload (rule pause changes apply on the next Grafana restart)."
fi

echo "      ✔ Grafana Alerting ready. Run 'make grafana-test-alert' to verify."
