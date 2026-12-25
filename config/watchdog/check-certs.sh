#!/bin/sh

# Configuration
ACME_FILE="/acme.json"
WATCHDOG_CERT_DAYS_WARNING=${WATCHDOG_CERT_DAYS_WARNING:-10}
TELEGRAM_BOT_TOKEN="${WATCHDOG_TELEGRAM_BOT_TOKEN}"
TELEGRAM_RECIPIENT_ID="${WATCHDOG_TELEGRAM_RECIPIENT_ID}"

# Guard: Skip check in local dev environment
if [ "${TRAEFIK_ACME_ENV_TYPE:-}" = "local" ]; then
    echo "🏠 Local development environment detected (TRAEFIK_ACME_ENV_TYPE=local)."
    echo "   Bypassing certificate checks (using local trusted certificates)."
    exit 0
fi

# Colors for local logs
RED='\033[0;31m'
GREEN='\033[0;32m'
NC='\033[0m'


echo "🔍 Starting certificate audit on $ACME_FILE..."

# Add a startup delay to avoid race conditions with other services booting
if [ ! -f "/tmp/certs_check_settled" ]; then
    echo "⏳ Sleeping 5s to allow the stack to settle..."
    sleep 5
    touch "/tmp/certs_check_settled"
fi

# Guard: if Telegram credentials are not configured, degrade gracefully
if [ -z "$TELEGRAM_BOT_TOKEN" ] || [ -z "$TELEGRAM_RECIPIENT_ID" ]; then
    echo "⚠️  Warning: Telegram credentials not configured — alerts will be logged locally only."
    send_telegram() { echo "[TELEGRAM DISABLED] $1"; }
else
    send_telegram() {
        MSG="$1"
        TEXT=$(printf '%s' "⚠️ <b>WATCHDOG - SSL Alert</b>
🌐 <b>${SERVER_DOMAIN}</b>

${MSG}" | awk '{gsub(/%0A/, "\n"); print}')
        # Hard timeout + logged failures: a dropped alert must not be silent.
        if ! curl -s --max-time 20 -X POST "https://api.telegram.org/bot${TELEGRAM_BOT_TOKEN}/sendMessage" \
            -d chat_id="${TELEGRAM_RECIPIENT_ID}" \
            -d parse_mode="HTML" \
            --data-urlencode "text=${TEXT}" > /dev/null; then
            echo "$(date '+%Y-%m-%d %H:%M:%S') - WARNING: Telegram alert send failed (curl exit $?)" >&2
        fi
    }
fi

# --- Alert dedup (same policy as check-system.sh) -----------------------------
# First occurrence pages; repeats are suppressed for WATCHDOG_ALERT_REPEAT_HOURS;
# clearing the key on the OK path sends a single recovery notice per episode.
ALERT_STATE_DIR="/tmp/watchdog_alert_state"
ALERT_REPEAT_S=$(( ${WATCHDOG_ALERT_REPEAT_HOURS:-24} * 3600 ))

alert_key() {
    KEY="$1"; MSG="$2"
    STATE_FILE="$ALERT_STATE_DIR/$KEY"
    if [ -f "$STATE_FILE" ]; then
        LAST=$(cat "$STATE_FILE" 2>/dev/null || echo 0)
        case "$LAST" in ''|*[!0-9]*) LAST=0;; esac
        NOW=$(date +%s)
        if [ $((NOW - LAST)) -lt "$ALERT_REPEAT_S" ]; then
            echo "🔇 '$KEY' suppressed (re-reminds every $(( ALERT_REPEAT_S / 3600 ))h)"
            return
        fi
    fi
    send_telegram "$MSG"
    mkdir -p "$ALERT_STATE_DIR"
    echo "$(date +%s)" > "$STATE_FILE"
}

clear_key() {
    KEY="$1"
    STATE_FILE="$ALERT_STATE_DIR/$KEY"
    if [ -f "$STATE_FILE" ]; then
        rm -f "$STATE_FILE"
        send_telegram "✅ <b>Resolved</b>: <code>$KEY</code> is back to normal."
    fi
}

# Verify requirements (jq, openssl and date are required)
if ! command -v jq > /dev/null 2>&1 || ! command -v openssl > /dev/null 2>&1 || ! command -v date > /dev/null 2>&1; then
    echo "❌ Error: jq, openssl, and date (from coreutils) are required."
    exit 1
fi

if [ ! -f "$ACME_FILE" ]; then
    echo "❌ Error: $ACME_FILE not found."
    alert_key "acme_file" "ACME certificate file <code>$ACME_FILE</code> not found!%0A👉 <b>Action Required:</b> Verify that Traefik is running and the acme.json volume is correctly mapped."
    exit 1
fi

if ! jq empty "$ACME_FILE" 2>/dev/null; then
    echo "❌ Error: $ACME_FILE contains invalid JSON."
    alert_key "acme_file" "ACME certificate file <code>$ACME_FILE</code> contains invalid JSON!%0A👉 <b>Action Required:</b> Inspect the acme.json file to locate and repair corrupted data."
    exit 1
fi

clear_key "acme_file"


# Extract all certificates (base64 encoded) from JSON into a temp file.
# Using a temp file instead of a variable avoids two problems:
#   1. Word-splitting: 'for X in $VAR' breaks multi-line base64 values on whitespace.
#   2. Subshell scope: piping into 'while' would prevent COUNT/ERRORS from accumulating.
CERTS_FILE=$(mktemp /tmp/certs_XXXXXX)
trap 'rm -f "$CERTS_FILE"' EXIT INT TERM

jq -r '.. | .Certificates? | select(. != null) | .[] | .certificate' "$ACME_FILE" > "$CERTS_FILE"

CURRENT_DATE=$(date +%s)
WARNING_SECONDS=$((WATCHDOG_CERT_DAYS_WARNING * 86400))

# Helper to extract root domain (e.g. sub.example.com -> example.com)
# Handles common double TLDs (co.uk, com.es, com.br, etc.)
get_root_domain() {
    local input_domain="$1"
    # Lowercase the domain
    input_domain=$(echo "$input_domain" | tr '[:upper:]' '[:lower:]')
    
    # Check if domain has at least 3 parts (e.g. a.b.c)
    local dots_count=$(echo "$input_domain" | tr -cd '.' | wc -c)
    if [ "$dots_count" -lt 2 ]; then
        echo "$input_domain"
        return
    fi
    
    # Check for common two-part TLDs (e.g. .co.uk, .com.es, etc.)
    if echo "$input_domain" | grep -qE '\.(co|com|org|net|edu|gov|mil|nom|biz|info)\.[a-z]{2,3}$'; then
        if [ "$dots_count" -ge 3 ]; then
            echo "$input_domain" | awk -F. '{print $(NF-2)"."$(NF-1)"."$NF}'
        else
            echo "$input_domain"
        fi
    else
        echo "$input_domain" | awk -F. '{print $(NF-1)"."$NF}'
    fi
}

# Helper to check if an expected domain matches a certificate domain (including wildcard support)
match_wildcard() {
    local expected="$1"
    local cert_dom="$2"
    
    if [ "$expected" = "$cert_dom" ]; then
        return 0
    fi
    
    if echo "$cert_dom" | grep -q '^\*\.'; then
        local suffix=$(echo "$cert_dom" | cut -c 3-)
        local without_suffix=${expected%.$suffix}
        if [ "$without_suffix" != "$expected" ] && [ -n "$without_suffix" ]; then
            if ! echo "$without_suffix" | grep -q '\.'; then
                return 0
            fi
        fi
    fi
    
    return 1
}


# Load expected domains (from domains.csv and environment)
EXPECTED_DOMAINS=""
if [ -f "/stack-config/domains.csv" ]; then
    while IFS=, read -r domain redir svc anubis_sub rest || [ -n "$domain" ]; do
        # Strip spaces and quotes
        domain=$(echo "$domain" | tr -d ' "')
        # Skip comments and empty lines
        case "$domain" in
            ""|"#"*) continue ;;
        esac
        domain=$(echo "$domain" | tr '[:upper:]' '[:lower:]')
        EXPECTED_DOMAINS="$EXPECTED_DOMAINS $domain"
        
        # Parse anubis subdomain if present
        anubis_sub=$(echo "$anubis_sub" | tr -d ' "')
        if [ -n "$anubis_sub" ]; then
            root_dom=$(get_root_domain "$domain")
            EXPECTED_DOMAINS="$EXPECTED_DOMAINS ${anubis_sub}.${root_dom}"
        fi
    done < "/stack-config/domains.csv"
fi

# Add system domains
if [ -n "$SERVER_DOMAIN" ]; then
    if [ -n "$DASHBOARD_SUBDOMAIN" ]; then
        EXPECTED_DOMAINS="$EXPECTED_DOMAINS $DASHBOARD_SUBDOMAIN.$SERVER_DOMAIN"
    else
        EXPECTED_DOMAINS="$EXPECTED_DOMAINS $SERVER_DOMAIN"
    fi
fi

# Clean up list
EXPECTED_DOMAINS=$(echo $EXPECTED_DOMAINS | tr ' ' '\n' | sort -u)

# Counters
COUNT=0
ERRORS=0

# Keep track of domains found in certificates
FOUND_DOMAINS=""

while IFS= read -r CERT_B64; do
    [ -z "$CERT_B64" ] && continue

    # Decode and read expiration date
    # Force the ISO 8601 format with '-dateopt iso_8601' to avoid parsing problems in Alpine
    CERT_TEXT=$(echo "$CERT_B64" | base64 -d | openssl x509 -noout -enddate -subject -dateopt iso_8601 2>/dev/null)

    if [ -z "$CERT_TEXT" ]; then
        continue
    fi

    # Clean whitespaces with xargs after trimming the openssl string
    END_DATE_STR=$(echo "$CERT_TEXT" | grep "notAfter=" | cut -d= -f2 | xargs)
    CN=$(echo "$CERT_B64" | base64 -d | openssl x509 -noout -subject -nameopt RFC2253 | sed -n 's/^subject=CN=\([^,]*\).*$/\1/p')
    SANS=$(echo "$CERT_B64" | base64 -d | openssl x509 -noout -ext subjectAltName 2>/dev/null | grep -oE 'DNS:[^, ]+' | cut -d: -f2)

    # Combine CN and SANs to get all domains in this cert
    DOMAINS_IN_CERT=$(printf "%s\n%s" "$CN" "$SANS" | grep -v '^$' | sort -u | xargs)

    # Convert date to timestamp with date (GNU date from coreutils) which supports the -d flag.
    EXP_DATE=$(date -d "$END_DATE_STR" +%s 2>/dev/null)

    # Fallback for systems where date -d fails or formats differ
    if [ -z "$EXP_DATE" ]; then
        echo "⚠️ Warning: Could not parse date for $CN ($END_DATE_STR). Check 'date' command compatibility."
        continue
    fi

    DIFF=$((EXP_DATE - CURRENT_DATE))

    # Check if this certificate covers any of our expected domains
    IS_EXPECTED=false
    COVERED_EXPECTED_DOMAINS=""
    for ED in $EXPECTED_DOMAINS; do
        for DIC in $DOMAINS_IN_CERT; do
            if match_wildcard "$ED" "$DIC"; then
                IS_EXPECTED=true
                FOUND_DOMAINS="$FOUND_DOMAINS $ED"
                COVERED_EXPECTED_DOMAINS="$COVERED_EXPECTED_DOMAINS $ED"
                break # Move to next expected domain
            fi
        done
    done

    # If it covers none of our expected domains, skip it
    if [ "$IS_EXPECTED" = "false" ]; then
        printf '%b\n' "${NC}[SKIP] $CN (does not cover any expected domains)${NC}"
        continue
    fi

    DISPLAY_DOMAINS=$(echo "$COVERED_EXPECTED_DOMAINS" | xargs | tr ' ' ',')

    if [ $DIFF -lt $WARNING_SECONDS ]; then
        DAYS_LEFT=$((DIFF / 86400))
        if [ $DIFF -lt 0 ]; then
            EXPIRY_NOTE="EXPIRED $(( (-DIFF) / 86400 )) days ago"
        else
            EXPIRY_NOTE="expires in ${DAYS_LEFT} days"
        fi
        printf '%b\n' "${RED}[DANGER] Cert covering [$DISPLAY_DOMAINS] ${EXPIRY_NOTE} ($END_DATE_STR)${NC}"

        # Send Telegram alert (deduplicated: the key includes the domain set so
        # one cert's OK path cannot clear another cert's alert state)
        alert_key "cert_expiry:$DISPLAY_DOMAINS" "The certificate covering <b>${DISPLAY_DOMAINS}</b> <b>${EXPIRY_NOTE}</b> (warning threshold: ${WATCHDOG_CERT_DAYS_WARNING} days).%0AAutomatic renewal has failed or is delayed.%0A👉 <b>Action Required:</b> Review Traefik renewal process immediately."
        ERRORS=$((ERRORS + 1))
    else
        clear_key "cert_expiry:$DISPLAY_DOMAINS"
        printf '%b\n' "${GREEN}[OK] Cert covering [$DISPLAY_DOMAINS] ($((DIFF / 86400)) days left)${NC}"
    fi
    COUNT=$((COUNT + 1))
done < "$CERTS_FILE"

# Clean up lists of domains
FOUND_DOMAINS=$(echo $FOUND_DOMAINS | tr ' ' '\n' | sort -u)

# Find missing expected domains
MISSING_DOMAINS=""
MISSING_COUNT=0

# Fetch Traefik rawdata if accessible to inspect router error states
TRAEFIK_RAWDATA=$(curl -s --max-time 3 "http://traefik:8080/api/rawdata" 2>/dev/null || true)

for ED in $EXPECTED_DOMAINS; do
    FOUND=false
    for FD in $FOUND_DOMAINS; do
        if [ "$ED" = "$FD" ]; then
            FOUND=true
            break
        fi
    done
    if [ "$FOUND" = "false" ]; then
        # Inspect if Traefik rawdata contains specific ACME errors for this domain
        REASON=""
        if [ -n "$TRAEFIK_RAWDATA" ]; then
            ROUTER_ERR=$(echo "$TRAEFIK_RAWDATA" | jq -r --arg dom "$ED" '
                (.routers // {}) | to_entries[] | select(.value.rule | contains($dom)) | .value.error // empty
            ' 2>/dev/null | head -n 1)

            if echo "$ROUTER_ERR" | grep -qi "CAA"; then
                REASON=" [<b>Cause:</b> Blocked by CAA record in DNS]"
            elif echo "$ROUTER_ERR" | grep -qi "rateLimited"; then
                REASON=" [<b>Cause:</b> ACME burst rate limit reached (429)]"
            elif echo "$ROUTER_ERR" | grep -qi "unauthorized"; then
                REASON=" [<b>Cause:</b> DNS does not point to this server or port 80/443 closed]"
            elif [ -n "$ROUTER_ERR" ]; then
                REASON=" [<b>Error:</b> ${ROUTER_ERR}]"
            fi
        fi

        MISSING_DOMAINS="${MISSING_DOMAINS}• <b>${ED}</b>${REASON}%0A"
        MISSING_COUNT=$((MISSING_COUNT + 1))
        printf '%b\n' "${RED}[MISSING] Expected domain $ED has no certificate in acme.json!${REASON}${NC}"
    fi
done

if [ $MISSING_COUNT -gt 0 ]; then
    alert_key "cert_missing" "Found <b>${MISSING_COUNT}</b> domain(s) <b>without SSL certificate</b> in acme.json:%0A%0A${MISSING_DOMAINS}%0ATraefik could not generate the certificate for these domains.%0A👉 <b>Required action:</b> Check the DNS records or the domain's CAA configuration."
    ERRORS=$((ERRORS + MISSING_COUNT))
else
    clear_key "cert_missing"
fi

echo "✅ Audit finished. $COUNT certificates checked. $MISSING_COUNT missing domains. $ERRORS alert condition(s)."