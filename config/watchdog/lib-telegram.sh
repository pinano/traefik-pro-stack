#!/bin/sh
# =============================================================================
# lib-telegram.sh — Shared Telegram helper for the watchdog check scripts.
# =============================================================================
# Implements the unified visual contract for every alert this stack
# sends to Telegram:
#
#   <EMOJI> [Watchdog-Stack] <short_host> · <Short title>
#   • <what happened / readable value>
#   • <key context (severity / service / threshold)>
#   ↳ <direct action — only when useful>
#
# - parse_mode=HTML with disable_web_page_preview=true, always.
# - Safe truncation to <=3900 chars (line-aligned, never leaving a partial
#   HTML tag) with a single plain-text retry when Telegram rejects the HTML.
# - Graceful degradation: without credentials everything is logged locally.
#
# Sourced (never executed) by the check-*.sh scripts; bind-mounted at
# /lib-telegram.sh by docker-compose-watchdog.yaml. POSIX sh only (busybox).

# short_host HOST — strip the deployment domain (SERVER_DOMAIN, passed by
# docker-compose-watchdog.yaml from .env) so alerts read 'host-d' instead of
# 'host-d.host-g.pinano.org'. Bare domains, foreign hosts and an unset
# SERVER_DOMAIN pass through untouched.
short_host() {
    [ -n "${SERVER_DOMAIN:-}" ] || { printf '%s' "$1"; return; }
    suffix=".$SERVER_DOMAIN"
    case "$1" in
        *"$suffix")
            stripped="${1%"$suffix"}"
            [ -n "$stripped" ] && printf '%s' "$stripped" || printf '%s' "$1"
            ;;
        *) printf '%s' "$1" ;;
    esac
}

# escape_html STRING — escape the characters Telegram's HTML parser treats as
# markup. Every dynamic value interpolated into a message must pass through
# this (internal, static tags in the message templates stay unescaped).
escape_html() {
    printf '%s' "$1" | sed -e 's/&/\&amp;/g' -e 's/</\&lt;/g' -e 's/>/\&gt;/g' -e 's/"/\&quot;/g'
}

# tg_truncate TEXT — Telegram hard-caps messages at 4096 chars; we truncate at
# 3900. The cut is line-aligned (byte counting over-counts emoji, which is the
# safe direction). A single line longer than the limit is hard-cut with any
# dangling partial HTML tag stripped, so we never send broken markup.
tg_truncate() {
    MAX=3900
    RESERVE=20  # room for the '\n… (truncated)' marker
    TEXT="$1"

    if [ "$(printf '%s' "${TEXT}" | wc -c)" -le "${MAX}" ]; then
        printf '%s' "${TEXT}"
        return
    fi

    # Drop the last (possibly partial) line: print every line except the final
    # one held in 'prev'.
    HEAD="$(printf '%s' "${TEXT}" | head -c $((MAX - RESERVE)) | awk '{if (NR>1) print prev; prev=$0}')"
    if [ -z "${HEAD}" ]; then
        # One oversized line: hard cut, then back off any partial trailing tag.
        HEAD="$(printf '%s' "${TEXT}" | head -c $((MAX - RESERVE)) | sed 's/<[^>]*$//')"
    fi
    # A cut can also leave an element OPEN (its '<tag>' survived the cut but
    # the '</tag>' did not — e.g. '... <b>bold'): char counts look balanced,
    # yet Telegram rejects the message exactly like a partial tag. Innermost
    # first, drop the last unmatched tag together with its trailing content.
    for TAG in code i b; do
        OPENS=$(printf '%s' "${HEAD}" | grep -oE "<${TAG}>" | wc -l)
        CLOSES=$(printf '%s' "${HEAD}" | grep -oE "</${TAG}>" | wc -l)
        if [ "${OPENS}" -gt "${CLOSES}" ]; then
            HEAD="$(printf '%s' "${HEAD}" | sed "s/<${TAG}>[^<]*\$//")"
        fi
    done
    printf '%s\n… (truncated)' "${HEAD}"
}

# _tg_post PAYLOAD_JSON — POST the JSON body, echo Telegram's raw response.
# The bot token goes to curl via a stdin config file (-K -), never as part of
# the argv: argv is readable from ps by anything on the host (standard set in
# 32c10e4 for the AppSec/LAPI keys).
_tg_post() {
    printf 'url = "https://api.telegram.org/bot%s/sendMessage"\n' \
        "${WATCHDOG_TELEGRAM_BOT_TOKEN}" |
        curl -s --max-time 20 -K - -X POST \
            -H "Content-Type: application/json" \
            -d "$1"
}

# tg_send TEXT_HTML — build the JSON payload (jq does the string escaping) and
# deliver it with truncation + the single plain-text fallback of the contract.
tg_send() {
    if [ -z "${WATCHDOG_TELEGRAM_BOT_TOKEN:-}" ] || [ -z "${WATCHDOG_TELEGRAM_RECIPIENT_ID:-}" ]; then
        echo "[TELEGRAM DISABLED] $1"
        return 0
    fi

    TEXT="$(tg_truncate "$1")"

    REQ="$(jq -n --arg chat_id "${WATCHDOG_TELEGRAM_RECIPIENT_ID}" --arg text "${TEXT}" \
        '{chat_id: $chat_id, text: $text, parse_mode: "HTML", disable_web_page_preview: true}')"
    RESP="$(_tg_post "${REQ}")"
    case "${RESP}" in
        *'"ok":true'*) return 0 ;;
        *"can't parse entities"*|*"can't find end of"*)
            # Fallback: one retry as plain text (tags stripped, no parse_mode)
            # so a malformed entity can never swallow an alert.
            echo "$(date '+%Y-%m-%d %H:%M:%S') - WARNING: Telegram rejected the HTML payload; retrying once as plain text." >&2
            PLAIN="$(printf '%s' "${TEXT}" | sed 's/<[^>]*>//g')"
            REQ="$(jq -n --arg chat_id "${WATCHDOG_TELEGRAM_RECIPIENT_ID}" --arg text "${PLAIN}" \
                '{chat_id: $chat_id, text: $text}')"
            RESP="$(_tg_post "${REQ}")"
            case "${RESP}" in
                *'"ok":true'*) return 0 ;;
            esac
            ;;
    esac

    # A dropped alert must not be silent.
    echo "$(date '+%Y-%m-%d %H:%M:%S') - WARNING: Telegram alert send failed: ${RESP:-<no response from Telegram>}" >&2
    return 1
}

# tg_event EMOJI TITLE BODY_HTML [ACTION_HTML] — the 3-block message structure.
tg_event() {
    EMOJI="$1"
    TITLE="$2"
    BODY="${3:-}"
    ACTION="${4:-}"

    TEXT="${EMOJI} <b>[Watchdog-Stack]</b> <code>${TG_HOST_SHORT}</code> · <b>${TITLE}</b>"
    if [ -n "${BODY}" ]; then
        TEXT="${TEXT}
• ${BODY}"
    fi
    if [ -n "${ACTION}" ]; then
        TEXT="${TEXT}
↳ ${ACTION}"
    fi
    tg_send "${TEXT}"
}

# tg_resolved SCOPE KEY — the green recovery notice. It carries its own green
# header and is never wrapped in the alert's error/warning header.
tg_resolved() {
    tg_event "🟢" "Resolved: ${1}" "Check: <code>$(escape_html "$2")</code> is back to normal"
}

TG_HOST_SHORT="$(escape_html "$(short_host "${SERVER_DOMAIN:-}")")"
