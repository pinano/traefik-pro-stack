#!/bin/sh

# DNS Check Script - Verifies all domains in domains.csv point to the host IP
# Sends Telegram alert if any domain has mismatched DNS
# Includes double-check mechanism to reduce false positives

# Configuration
DOMAINS_FILE="/stack-config/domains.csv"
WATCHDOG_DNS_CHECK_INTERVAL=${WATCHDOG_DNS_CHECK_INTERVAL:-21600}
DNS_RECHECK_DELAY=${DNS_RECHECK_DELAY:-10}  # Seconds to wait before double-checking failed domains
TRAEFIK_LISTEN_IP="${TRAEFIK_LISTEN_IP}"

# Colors for local logs
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[0;33m'
CYAN='\033[0;36m'
NC='\033[0m'

echo "🔍 Starting DNS verification check..."

# Add a startup delay to avoid race conditions with other services booting
if [ ! -f "/tmp/dns_check_settled" ]; then
    echo "⏳ Sleeping 60s to allow the stack to settle..."
    sleep 60
    touch "/tmp/dns_check_settled"
fi

# Guard: if Telegram credentials are not configured, degrade gracefully
if [ -z "${WATCHDOG_TELEGRAM_BOT_TOKEN:-}" ] || [ -z "${WATCHDOG_TELEGRAM_RECIPIENT_ID:-}" ]; then
    echo "⚠️  Warning: Telegram credentials not configured — alerts will be logged locally only."
fi
# Shared Telegram helper (visual contract): short_host, escape_html,
# tg_event/tg_resolved and tg_send with safe truncation + plain-text fallback.
. /lib-telegram.sh

# --- Alert dedup (same policy as check-system.sh) -----------------------------
# First occurrence pages; repeats are suppressed for WATCHDOG_ALERT_REPEAT_HOURS;
# clearing the key on the OK path sends a single recovery notice per episode.
ALERT_STATE_DIR="/tmp/watchdog_alert_state"
ALERT_REPEAT_S=$(( ${WATCHDOG_ALERT_REPEAT_HOURS:-24} * 3600 ))

alert_key() {
    KEY="$1"; EMOJI="$2"; TITLE="$3"; BODY="$4"; ACTION="${5:-}"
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
    # Seal the state only when the delivery succeeded: a failed send (network
    # blip, Telegram rate limit) must let the next cycle retry naturally
    # instead of suppressing this alert for a full repeat cycle.
    if tg_event "$EMOJI" "$TITLE" "$BODY" "$ACTION"; then
        mkdir -p "$ALERT_STATE_DIR"
        echo "$(date +%s)" > "$STATE_FILE"
    fi
}

clear_key() {
    KEY="$1"
    STATE_FILE="$ALERT_STATE_DIR/$KEY"
    if [ -f "$STATE_FILE" ]; then
        rm -f "$STATE_FILE"
        tg_resolved "DNS" "$KEY"
    fi
}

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

# Function to check a single domain's DNS
# Returns: 0 if OK, 1 if no A record, 2 if IP mismatch
# Sets RESOLVED_IP variable with the resolved IP
check_domain_dns() {
    local domain="$1"
    RESOLVED_IPS=$(dig +short A "$domain" 2>/dev/null | grep -E '^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$')

    if [ -z "$RESOLVED_IPS" ]; then
        RESOLVED_IP=""
        return 1  # No A record
    fi

    # Check if host IP is in the list of resolved IPs
    for ip in $RESOLVED_IPS; do
        if [ "$ip" = "$HOST_IP" ]; then
            RESOLVED_IP="$ip"
            return 0  # Matches
        fi
    done

    # If no match, set RESOLVED_IP to the first one for the alert message
    RESOLVED_IP=$(echo "$RESOLVED_IPS" | head -n 1)
    return 2  # IP mismatch
}

verify_dns_for_domain() {
    local d="$1"
    check_domain_dns "$d"
    local res=$?
    if [ $res -eq 1 ]; then
        printf '%b\n' "${YELLOW}[WARN] $d - No A record found (will recheck)${NC}"
        FAILED_DOMAINS="${FAILED_DOMAINS}${d}|"
        FAILED_REASONS="${FAILED_REASONS}no_record|"
    elif [ $res -eq 2 ]; then
        printf '%b\n' "${YELLOW}[WARN] $d -> $RESOLVED_IP (expected: $HOST_IP) (will recheck)${NC}"
        FAILED_DOMAINS="${FAILED_DOMAINS}${d}|"
        FAILED_REASONS="${FAILED_REASONS}mismatch:${RESOLVED_IP}|"
    else
        printf '%b\n' "${GREEN}[OK] $d -> $RESOLVED_IP${NC}"
    fi
}

# Guard: Skip check in local dev environment
if [ "${TRAEFIK_ACME_ENV_TYPE:-}" = "local" ]; then
    echo "🏠 Local development environment detected (TRAEFIK_ACME_ENV_TYPE=local)."
    echo "   Bypassing external DNS checks (domains resolve locally to 127.0.0.1)."
    exit 0
fi

# Verify requirements
if ! command -v dig > /dev/null 2>&1 || ! command -v curl > /dev/null 2>&1; then
    echo "❌ Error: dig (bind-tools) and curl are required."
    exit 1
fi

if [ ! -f "$DOMAINS_FILE" ]; then
    echo "❌ Error: $DOMAINS_FILE not found."
    exit 1
fi

# Determine the expected IP
# If TRAEFIK_LISTEN_IP is empty or 0.0.0.0, auto-detect public IP
# Otherwise, use the configured IP
if [ -z "$TRAEFIK_LISTEN_IP" ] || [ "$TRAEFIK_LISTEN_IP" = "0.0.0.0" ]; then
    echo "📡 Auto-detecting public IP..."
    HOST_IP=$(curl -s --max-time 10 ifconfig.me)
    if [ -z "$HOST_IP" ]; then
        echo "⚠️ Warning: Could not detect public IP. Trying alternative..."
        HOST_IP=$(curl -s --max-time 10 icanhazip.com)
    fi
    if [ -z "$HOST_IP" ]; then
        echo "❌ Error: Could not detect public IP."
        tg_event "🟠" "DNS: public IP detection failed" \
            "Could not detect the public IP for DNS verification" \
            "Check the internet connectivity of the host and verify that public IP APIs (ifconfig.me, icanhazip.com) are accessible."
        exit 1
    fi
    # Validate that the detected value is a proper IPv4 address.
    # A CDN outage or captcha page could return HTML instead of an IP,
    # causing false-positive DNS alerts for every single domain.
    if ! echo "$HOST_IP" | grep -qE '^[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}$'; then
        echo "❌ Error: Detected value '$HOST_IP' is not a valid IPv4 address. Aborting."
        tg_event "🟠" "DNS: public IP detection failed" \
            "Detected value is not a valid IPv4 address (unexpected response from the IP detection service)" \
            "Inspect the network connectivity or verify if outgoing HTTP requests are blocked or being intercepted by a captcha page."
        exit 1
    fi
    echo "🌐 Detected public IP: $HOST_IP"
else
    HOST_IP="$TRAEFIK_LISTEN_IP"
    echo "🌐 Using configured IP: $HOST_IP"
fi

# Counters and lists
TOTAL=0
FAILED_DOMAINS=""  # Domains that failed initial check (for double-check)
FAILED_REASONS=""  # Parallel list of failure reasons

# First pass: Read domains from CSV and check each one
echo ""
echo "📋 First pass: Initial DNS check..."
CHECKED_DOMAINS=" "
while IFS=, read -r domain redir svc anubis_sub rest || [ -n "$domain" ]; do
    # Skip empty lines and comments
    domain=$(echo "$domain" | xargs)
    case "$domain" in
        ""|"#"*) continue ;;
    esac

    # Many rows often share the same SSO subdomain (e.g. auth.<root>):
    # check each domain once, not once per CSV row.
    case "$CHECKED_DOMAINS" in *" $domain "*) ;; *)
        CHECKED_DOMAINS="$CHECKED_DOMAINS$domain "
        TOTAL=$((TOTAL + 1))
        verify_dns_for_domain "$domain"
    ;; esac

    # Check for Anubis subdomain if configured
    anubis_sub=$(echo "$anubis_sub" | xargs)
    if [ -n "$anubis_sub" ]; then
        root_dom=$(get_root_domain "$domain")
        subdomain="${anubis_sub}.${root_dom}"
        case "$CHECKED_DOMAINS" in *" $subdomain "*) ;; *)
            CHECKED_DOMAINS="$CHECKED_DOMAINS$subdomain "
            TOTAL=$((TOTAL + 1))
            verify_dns_for_domain "$subdomain"
        ;; esac
    fi
done < "$DOMAINS_FILE"

# Second pass: Double-check failed domains after a delay
ERRORS=0
MISMATCHED_DOMAINS=""

if [ -n "$FAILED_DOMAINS" ]; then
    echo ""
    printf '%b\n' "${CYAN}⏳ Waiting ${DNS_RECHECK_DELAY} seconds before double-checking failed domains...${NC}"
    sleep "$DNS_RECHECK_DELAY"

    # Unique temp file for collecting errors from the subshell
    DNS_ERRORS_FILE=$(mktemp /tmp/dns_errors_XXXXXX)
    trap 'rm -f "$DNS_ERRORS_FILE"' EXIT INT TERM

    echo ""
    echo "📋 Second pass: Double-checking failed domains..."

    # Parse the failed domains list
    echo "$FAILED_DOMAINS" | tr '|' '\n' | while read -r domain; do
        [ -z "$domain" ] && continue

        check_domain_dns "$domain"
        result=$?

        if [ $result -eq 1 ]; then
            printf '%b\n' "${RED}[FAIL] $domain - No A record found (confirmed)${NC}"
            # Write to temp file since we're in a subshell
            echo "• <b>$(escape_html "${domain}")</b>: No A record found" >> "$DNS_ERRORS_FILE"
        elif [ $result -eq 2 ]; then
            printf '%b\n' "${RED}[FAIL] $domain -> $RESOLVED_IP (expected: $HOST_IP) (confirmed)${NC}"
            echo "• <b>$(escape_html "${domain}")</b>: Points to <code>$(escape_html "${RESOLVED_IP}")</code> instead of <code>$(escape_html "${HOST_IP}")</code>" >> "$DNS_ERRORS_FILE"
        else
            printf '%b\n' "${GREEN}[OK] $domain -> $RESOLVED_IP (recovered)${NC}"
        fi
    done

    # Read errors from unique temp file
    if [ -f "$DNS_ERRORS_FILE" ]; then
        MISMATCHED_DOMAINS=$(cat "$DNS_ERRORS_FILE")
        ERRORS=$(wc -l < "$DNS_ERRORS_FILE" | tr -d ' ')
        rm -f "$DNS_ERRORS_FILE"
    fi
fi

# Send alert if there are confirmed mismatches
if [ $ERRORS -gt 0 ]; then
    alert_key "dns_issues" "🟠" "DNS: mismatch detected" \
        "Found <b>${ERRORS}</b> domain(s) with DNS issues (confirmed after double-check):

${MISMATCHED_DOMAINS}" \
        "Update DNS records to point to <code>$(escape_html "${HOST_IP}")</code>"
    echo ""
    printf '%b\n' "${RED}⚠️ DNS check completed with $ERRORS confirmed error(s). Alert sent.${NC}"
else
    echo ""
    clear_key "dns_issues"
    printf '%b\n' "${GREEN}✅ DNS check completed. All $TOTAL domains point correctly to $HOST_IP${NC}"
fi

echo "📊 Summary: $TOTAL domains checked, $ERRORS with confirmed issues."
