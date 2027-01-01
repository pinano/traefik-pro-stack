#!/bin/bash

# =============================================================================
# lib-crowdsec-collections.sh - Single source of truth for COLLECTIONS
# =============================================================================
# docker-compose-security.yaml interpolates COLLECTIONS from CROWDSEC_COLLECTIONS
# (.env), while acquis.yaml on disk gains an AppSec listener block whenever
# CROWDSEC_ENABLED=true && CROWDSEC_APPSEC_ENABLED=true (03-config-generator.sh).
# That listener requires the crowdsecurity/appsec-* collections or CrowdSec
# dies at startup: 'no appsec-config found for crowdsecurity/appsec-default'.
#
# Every compose invocation that may (re)create the crowdsec container must
# therefore see the SAME value acquis.yaml was generated with — not just the
# shell running 'make start' (production incident 2026-12-30: a plain
# 'docker compose up -d traefik watchdog dashboard' detected env drift against
# a stale .env, recreated crowdsec without the AppSec collections and left it
# crash-looping). 03-config-generator.sh persists the computed value to .env;
# the helpers below cover every other compose call site.

CROWDSEC_APPSEC_COLLECTIONS="crowdsecurity/appsec-virtual-patching crowdsecurity/appsec-generic-rules"

# crowdsec_collections_append CURRENT — appends the AppSec collections that the
# AppSec listener requires. Append-only: user-defined collections are never
# removed. Whitespace-normalized output (quote-cleaning compatible).
crowdsec_collections_append() {
    local collections="$1"
    local col
    for col in $CROWDSEC_APPSEC_COLLECTIONS; do
        case " $collections " in
            *" $col "*) ;;
            *) collections="$collections $col" ;;
        esac
    done
    echo "$collections" | xargs
}

# crowdsec_collections_for_flags [COLLECTIONS] — canonical value for the
# CROWDSEC_ENABLED / CROWDSEC_APPSEC_ENABLED settings visible in the current
# environment (same guard 03-config-generator.sh uses to build acquis.yaml).
crowdsec_collections_for_flags() {
    local collections="${1:-}"
    if [ "${CROWDSEC_ENABLED:-false}" = "true" ] && [ "${CROWDSEC_APPSEC_ENABLED:-false}" = "true" ]; then
        collections=$(crowdsec_collections_append "$collections")
    fi
    echo "$collections" | xargs
}

# crowdsec_collections_for_acquis [COLLECTIONS] [ACQUIS_PATH] — canonical value
# required by the acquis.yaml currently ON DISK. This is the coherence rule for
# call sites that never run 03-config-generator.sh (dashboard self-heal,
# external playbooks): if the file demands an AppSec listener, the AppSec
# collections must be in the container env, whatever the local flags say.
crowdsec_collections_for_acquis() {
    local collections="${1:-}"
    local acquis="${2:-./config/crowdsec/acquis.yaml}"
    if [ -f "$acquis" ] && grep -q "appsec_configs:" "$acquis" 2>/dev/null; then
        collections=$(crowdsec_collections_append "$collections")
    fi
    echo "$collections" | xargs
}

# crowdsec_collections_persist VALUE [ENV_FILE] — idempotently writes the value
# into the env file so a plain 'docker compose up' is self-sufficient. Only the
# CROWDSEC_COLLECTIONS key is touched; missing file is a no-op (nothing to make
# self-sufficient). The value is written DOUBLE-QUOTED: it contains spaces and
# several boot paths source the env file as bash (01-env-sync, restart-internal,
# stop, health, maintenance, upgrade-postgres) — an unquoted space makes
# 'source' try to execute the second collection name as a command (exit 127,
# broke the 2nd make start and every Dashboard soft-restart; incident
# 2026-12-30, first two hosts of the v2026.12.30.1 rollout). Compose strips the
# quotes when interpolating (.env has always shipped this key quoted from
# .env.dist). Atomic rewrite (no sed -i: not portable to macOS bash 3.2 hosts).
crowdsec_collections_persist() {
    local value="$1"
    local envfile="${2:-.env}"
    [ -f "$envfile" ] || return 0
    local tmpfile
    tmpfile=$(mktemp "$(dirname "$envfile")/.env.tmp.XXXXXX") || return 1
    awk -v repl="CROWDSEC_COLLECTIONS=\"$value\"" '
        /^CROWDSEC_COLLECTIONS=/ { if (!done) { print repl; done = 1 } next }
        { print }
        END { if (!done) print repl }
    ' "$envfile" > "$tmpfile" && mv "$tmpfile" "$envfile"
}
