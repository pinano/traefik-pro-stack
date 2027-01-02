#!/bin/sh
# =============================================================================
# check-captcha.sh — Captcha key health probe (siteverify per key set)
# =============================================================================
# Why this exists: the bouncer plugin reads ONLY the boolean "success" of the
# provider's siteverify response (traefik-build/embedded-plugins/
# crowdsec-bouncer/pkg/captcha/captcha.go) and logs failures at Debug level —
# invisible with production (INFO) logs. A revoked/rotated secret therefore
# turns every captcha remediation into an UNRESOLVABLE loop for real users
# with zero footprint in the logs.
#
# The provider's siteverify endpoint does distinguish the failure modes when
# probed with a dummy token (verified live against Turnstile):
#     live secret  -> {"error-codes": ["invalid-input-response"]}  (ALIVE)
#     dead secret  -> {"error-codes": ["invalid-input-secret"]}    (DEAD)
#
# One HTTP call per distinct key set (provider, secret) of
# config/crowdsec/captcha_keys.csv. Secrets travel to curl via stdin
# (--data-binary @-): they must never appear in argv (readable via ps).
#
# Alert policy: dead key pages (deduped, re-reminds every
# WATCHDOG_ALERT_REPEAT_HOURS, single recovery notice when it comes back).
# An unreachable provider pages nobody (fail-open monitoring): the watchdog
# host losing egress must not page false captcha incidents.
# =============================================================================

CSV="${WATCHDOG_CAPTCHA_KEYS_FILE:-/stack-config/crowdsec/captcha_keys.csv}"

# Guard: hosts without captcha configured — nothing to check.
[ -f "$CSV" ] || exit 0

# Shared Telegram helper (visual contract): escape_html, tg_event/tg_resolved.
. "${WATCHDOG_LIB_TELEGRAM:-/lib-telegram.sh}"

# --- Alert dedup (same policy as check-crowdsec.sh) ---------------------------
# First occurrence pages; repeats are suppressed for WATCHDOG_ALERT_REPEAT_HOURS;
# clearing the key on the OK path sends a single recovery notice per episode.
ALERT_STATE_DIR="${WATCHDOG_ALERT_STATE_DIR:-/tmp/watchdog_alert_state}"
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
    # blip, Telegram rate limit) must let the next cycle retry naturally.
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
        tg_resolved "Captcha" "$KEY"
    fi
}

# siteverify_url PROVIDER — the validation endpoint per captcha provider
# (same mapping the bouncer plugin embeds in pkg/captcha/captcha.go).
siteverify_url() {
    case "$1" in
        turnstile) echo "https://challenges.cloudflare.com/turnstile/v0/siteverify" ;;
        hcaptcha)  echo "https://api.hcaptcha.com/siteverify" ;;
        recaptcha) echo "https://www.google.com/recaptcha/api/siteverify" ;;
        *) echo "" ;;
    esac
}

# Distinct key sets as "provider,secret" — the domain rows sharing a set are
# resolved per set below. Header/comment rows never match the provider check.
SETS=$(awk -F, '
    { line = $0; sub(/\r$/, "", line) }
    line !~ /^#/ && NF >= 4 && ($2 == "turnstile" || $2 == "recaptcha" || $2 == "hcaptcha") && $4 != "" { print $2 "," $4 }
' "$CSV" | sort -u)

while IFS= read -r SET; do
    [ -n "$SET" ] || continue
    PROVIDER="${SET%%,*}"
    SECRET="${SET#*,}"
    URL=$(siteverify_url "$PROVIDER")
    [ -n "$URL" ] || continue

    # Stable per-set identifier for the dedup state: a short fingerprint of
    # the secret (state files are local to the container; the fingerprint
    # never reaches Telegram).
    FP=$(printf '%s' "$SECRET" | md5sum | cut -c1-8)
    KEY="captcha-key-dead-$FP"

    DOMAINS=$(awk -F, -v p="$PROVIDER" -v s="$SECRET" '
        { line = $0; sub(/\r$/, "", line) }
        line !~ /^#/ && NF >= 4 && $2 == p && $4 == s { printf "%s%s", sep, $1; sep = ", " }
    ' "$CSV")

    RESP=$(printf 'secret=%s&response=watchdog-dummy-probe' "$SECRET" \
        | curl -s --max-time 20 --data-binary @- "$URL" 2>/dev/null)

    case "$RESP" in
        *invalid-input-secret*)
            alert_key "$KEY" "🔴" "Captcha key set is DEAD" \
                "provider <code>$(escape_html "$PROVIDER")</code> · domains: $(escape_html "$DOMAINS") — siteverify answered <code>invalid-input-secret</code> (secret revoked, rotated or wrong)" \
                "every captcha remediation on these domains is an unresolvable loop for users. Fix the secret in <code>config/crowdsec/captcha_keys.csv</code> and run <code>make start</code>."
            ;;
        '')
            # No answer at all: provider unreachable from this host. Log only —
            # a watchdog egress problem must not page a captcha incident.
            echo "⚠️  siteverify unreachable for provider '$PROVIDER' — skipping this cycle (no alert on network failures)."
            ;;
        *)
            echo "🟢 Captcha key set alive (provider: $PROVIDER; domains: $DOMAINS)"
            clear_key "$KEY"
            ;;
    esac
done <<EOF
$SETS
EOF

exit 0
