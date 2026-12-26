#!/bin/bash

# =============================================================================
# PHASE 3b: Security-tier bootstrap (assets render + crowdsec/redis/db up)
# =============================================================================
# On a clean clone the bind-mount FILE sources of the security tier do not
# exist yet: valkey-generated.conf, config.yaml.local, acquis.yaml and
# profiles.yaml are generated on every boot and never committed. Docker
# creates empty root-owned DIRECTORIES at missing bind-mount paths, so any
# 'docker compose up' before these files are rendered breaks the first
# deployment (an empty acquis.yaml is fatal for CrowdSec; postgres initializes
# with whatever placeholder password 02-credentials.sh has not generated yet).
#
# Ordering inside the init.d chain:
#   01-env-sync -> 02-credentials (real passwords) -> 03-config-generator
#   (acquis/profiles) -> THIS PHASE (valkey + config.yaml.local + tier up)
#   -> 04-assets (generate-config.py pins the live tier IPs).
#
# Idempotent: with the stack running this is a no-op (atomic same-content
# writes and the tier self-heal short-circuits).
# =============================================================================

# Generate valkey-generated.conf from template (idempotent write)
if [ -f "./config/valkey/valkey.conf" ]; then
    mkdir -p ./config/valkey
    # Atomic write (audit M2): stage next to the target, then rename.
    TMP_VALKEY=$(mktemp ./config/valkey/.valkey-generated.conf.XXXXXX)
    python3 -c '
import os, sys
with open("./config/valkey/valkey.conf", "r", encoding="utf-8") as f:
    content = f.read()
content = content.replace("REDIS_PASSWORD_PLACEHOLDER", os.getenv("REDIS_PASSWORD", ""))
with open(sys.argv[1], "w", encoding="utf-8") as f:
    f.write(content)
' "$TMP_VALKEY"

    TARGET_VALKEY="./config/valkey/valkey-generated.conf"
    if [ -f "$TARGET_VALKEY" ] && cmp -s "$TMP_VALKEY" "$TARGET_VALKEY"; then
        rm "$TMP_VALKEY"
    else
        mv -f "$TMP_VALKEY" "$TARGET_VALKEY"
    fi
    # This file embeds REDIS_PASSWORD — restrict to owner (600). The container
    # runs as the operator uid (HOST_UID, synced by 01-env-sync.sh), which can
    # read its own files.
    chmod 600 "$TARGET_VALKEY" 2>/dev/null || true
    # When the operator is root, the valkey image entrypoint re-executes the
    # server as its internal valkey user (uid 999) via setpriv, so the config
    # must be readable by that uid — still 600, just owned by 999:1000.
    if [ "$(id -u)" = "0" ]; then
        chown 999:1000 "$TARGET_VALKEY" 2>/dev/null || true
    fi
else
    echo "❌ Error: config/valkey/valkey.conf not found!"
    exit 1
fi

# Generate CrowdSec config.yaml.local from template (idempotent write)
if [ -f "./config/crowdsec/config.yaml.local.template" ]; then
    mkdir -p ./config/crowdsec
    # Atomic write (audit M2): stage next to the target, then rename.
    TMP_CS_CONF=$(mktemp ./config/crowdsec/.config.yaml.local.XXXXXX)
    python3 -c '
import os, sys
with open("./config/crowdsec/config.yaml.local.template", "r", encoding="utf-8") as f:
    content = f.read()
replacements = {
    "CROWDSEC_DB_USER_PLACEHOLDER": os.getenv("CROWDSEC_DB_USER", "crowdsec").replace(chr(34), "\\\""),
    "CROWDSEC_DB_PASSWORD_PLACEHOLDER": os.getenv("CROWDSEC_DB_PASSWORD", "").replace(chr(34), "\\\""),
    "CROWDSEC_DB_NAME_PLACEHOLDER": os.getenv("CROWDSEC_DB_NAME", "crowdsec").replace(chr(34), "\\\"")
}
for placeholder, value in replacements.items():
    content = content.replace(placeholder, value)
with open(sys.argv[1], "w", encoding="utf-8") as f:
    f.write(content)
' "$TMP_CS_CONF"

    TARGET_CS_CONF="./config/crowdsec/config.yaml.local"
    if [ -f "$TARGET_CS_CONF" ] && cmp -s "$TMP_CS_CONF" "$TARGET_CS_CONF"; then
        rm "$TMP_CS_CONF"
    else
        mv -f "$TMP_CS_CONF" "$TARGET_CS_CONF"
    fi
    # This file embeds CROWDSEC_DB_PASSWORD — restrict to owner (CrowdSec runs
    # as uid/gid 1000, matching the host owner, so 600 is safe).
    chmod 600 "$TARGET_CS_CONF" 2>/dev/null || true
fi

# Security-tier self-heal (pinned-IP chicken-and-egg): create/start the
# crowdsec/redis containers when missing — now that every bind-mount source
# exists and the credentials are real. Silent no-op with the stack running.
source ./scripts/ensure-security-tier.sh
