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
# The verdict is read STRICTLY: only an explicit token-rejection error code
# proves the secret is live. Anything else (5xx, 429, an HTML error page,
# malformed JSON) is unverifiable — never "alive", so a provider outage can
# never clear the alert of a key that is still dead.
#
# One HTTP call per distinct key set (provider, secret) of
# config/crowdsec/captcha_keys.csv. Secrets travel to curl via stdin
# (--data-binary @-) and stay out of awk -v arguments alike: nothing secret
# may appear in argv (readable via ps).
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

# clear_key KEY LABEL — removes the dedup state and sends the single green
# recovery notice. LABEL is the human-readable identity (provider + domains);
# the fingerprinted KEY stays local to the state dir, never Telegram.
clear_key() {
    KEY="$1"
    LABEL="$2"
    STATE_FILE="$ALERT_STATE_DIR/$KEY"
    if [ -f "$STATE_FILE" ]; then
        rm -f "$STATE_FILE"
        tg_resolved "Captcha" "$LABEL"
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

# Distinct key sets as "provider<TAB>secret<TAB>dom1, dom2", grouped in a
# single awk pass so no secret ever reaches an awk -v argument (ps-readable).
# Field handling mirrors scripts/generate-config.py: strip every column and
# lowercase the provider; comment and malformed rows are skipped.
SETINFO=$(awk -F, '
    # Strip the CRLF carriage return on the RECORD itself: sub() on a copy of
    # the line would leave $4 carrying the \r and poison the probe secret.
    { sub(/\r$/, "") }
    {
        dom = $1; prov = tolower($2); sec = $4
        gsub(/^[ \t]+|[ \t]+$/, "", dom); gsub(/^[ \t]+|[ \t]+$/, "", prov); gsub(/^[ \t]+|[ \t]+$/, "", sec)
    }
    $0 !~ /^[ \t]*#/ && dom != "" && (prov == "turnstile" || prov == "recaptcha" || prov == "hcaptcha") && sec != "" {
        key = prov SUBSEP sec
        if (!(key in seen)) { order[++n] = key; seen[key] = 1 }
        domains[key] = domains[key] (domains[key] ? ", " : "") dom
    }
    END {
        for (i = 1; i <= n; i++) {
            split(order[i], parts, SUBSEP)
            print parts[1] "\t" parts[2] "\t" domains[order[i]]
        }
    }
' "$CSV")

while IFS="$(printf '\t')" read -r PROVIDER SECRET DOMAINS; do
    [ -n "$PROVIDER" ] || continue
    URL=$(siteverify_url "$PROVIDER")
    [ -n "$URL" ] || continue

    # Stable per-set identifier for the dedup state: a short fingerprint of
    # the secret (state files are local to the container; Telegram only ever
    # sees the readable LABEL below).
    FP=$(printf '%s' "$SECRET" | md5sum | cut -c1-8)
    KEY="captcha-key-dead-$FP"
    LABEL="$PROVIDER ($DOMAINS)"

    RESP=$(printf 'secret=%s&response=watchdog-dummy-probe' "$SECRET" \
        | curl -s --max-time 20 --data-binary @- "$URL" 2>/dev/null)

    case "$RESP" in
        *invalid-input-secret*|*missing-input-secret*)
            alert_key "$KEY" "🔴" "Captcha key set is DEAD" \
                "provider <code>$(escape_html "$PROVIDER")</code> · domains: $(escape_html "$DOMAINS") — siteverify answered <code>invalid-input-secret</code> (secret revoked, rotated or wrong)" \
                "every captcha remediation on these domains is an unresolvable loop for users. Fix the secret in <code>config/crowdsec/captcha_keys.csv</code> and run <code>make start</code>."
            ;;
        *invalid-input-response*|*invalid-or-already-seen-response*|*timeout-or-duplicate*)
            echo "🟢 Captcha key set alive (provider: $PROVIDER; domains: $DOMAINS)"
            clear_key "$KEY" "$LABEL"
            ;;
        '')
            # No answer at all: provider unreachable from this host. Log only —
            # a watchdog egress problem must not page a captcha incident.
            echo "⚠️  siteverify unreachable for provider '$PROVIDER' — skipping this cycle (no alert on network failures)."
            ;;
        *)
            # An answer that proves nothing either way (5xx, 429, HTML error
            # page, malformed JSON): no page and NO state change — a false
            # green "Resolved" would hide a key that is still dead.
            echo "⚠️  Unexpected siteverify response for provider '$PROVIDER' (HTTP error page? rate limit?) — unverifiable, no state change."
            ;;
    esac
done <<EOF
$SETINFO
EOF

exit 0
