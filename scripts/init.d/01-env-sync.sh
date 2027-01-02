#!/bin/bash

# Ensures .env exists and is up to date with .env.dist structure.

DIST_FILE=".env.dist"
ENV_FILE=".env"

JUST_INITIALIZED=0

# 1. Check if .env exists, if not, initialize
if [ ! -f "$ENV_FILE" ]; then
    echo "   ⚠️  $ENV_FILE not found. Running initialization..."
    if [ -f "./scripts/initialize-env.sh" ]; then
        [ -w "./scripts/initialize-env.sh" ] && chmod +x ./scripts/initialize-env.sh
        ./scripts/initialize-env.sh
        JUST_INITIALIZED=1
    else
        echo "   ❌ Error: initialize-env.sh not found. Please create $ENV_FILE manually."
        exit 1
    fi
fi

# 1. Environment Preparation
echo ""
echo "── [1/6] 📋 Preparing environment ──────────────────────────────────────"

if [ "$JUST_INITIALIZED" -eq 1 ]; then
    echo "   ✅ Environment freshly initialized and synchronized."
else
    # Safely create backup with 600 permissions
    rm -f "${ENV_FILE}.bak"
    (umask 077 && cp "$ENV_FILE" "${ENV_FILE}.bak")

    # Legacy key migrations (idempotent): rename obsolete variable names so
    # per-host values survive a rename. In-place edit (same inode — .env is
    # bind-mounted into the dashboard), after the .bak backup.
    python3 -c '
import re, sys
env_file = sys.argv[1]
migrations = (("GRAFANA_ENABLE", "GRAFANA_ENABLED"),
              ("WATCHDOG_ENABLE", "WATCHDOG_ENABLED"),
              ("CROWDSEC_ENABLE", "CROWDSEC_ENABLED"),
              ("CROWDSEC_BOUNCER_ENABLE", "CROWDSEC_BOUNCER_ENABLED"),
              ("CROWDSEC_APPSEC_ENABLE", "CROWDSEC_APPSEC_ENABLED"),
              ("BACKREST_ENABLE", "BACKREST_ENABLED"),
              ("PHPMYADMIN_ENABLE", "PHPMYADMIN_ENABLED"),
              ("FILEBROWSER_ENABLE", "FILEBROWSER_ENABLED"))
with open(env_file, "r+", encoding="utf-8", errors="surrogateescape") as f:
    content = f.read()
    changed = False
    for old, new in migrations:
        key_pat = re.compile(rf"^{re.escape(old)}=", re.M)
        line_pat = re.compile(rf"^{re.escape(old)}=.*\n?", re.M)
        if not key_pat.search(content):
            continue
        if re.search(rf"^{re.escape(new)}=", content, re.M):
            # Both spellings present: keep the explicit new key and drop the
            # stale legacy line, so the merge cannot resurrect the old value.
            content = line_pat.sub("", content)
            print(f"   ♻️ Legacy key {old} removed ({new} already set)")
        else:
            content = key_pat.sub(lambda _: f"{new}=", content)
            print(f"   🔄 Migrated legacy key {old} -> {new}")
        changed = True
    if changed:
        f.seek(0)
        f.write(content)
        f.truncate()
' "$ENV_FILE"

    TEMP_ENV=$(mktemp)

    # Perform instant single-pass structure synchronization
    SYNC_STATS=$(python3 -c '
import sys
dist_file = sys.argv[1]
env_file = sys.argv[2]
out_file = sys.argv[3]

env_vars = {}
with open(env_file, "r", encoding="utf-8", errors="replace") as f:
    for line in f:
        s = line.strip()
        if s and not s.startswith("#") and "=" in line:
            k = line.split("=", 1)[0].strip()
            if k not in env_vars:
                env_vars[k] = line.rstrip("\r\n")

dist_keys = set()
added_count = 0
output_lines = []

with open(dist_file, "r", encoding="utf-8", errors="replace") as f:
    for line in f:
        s = line.strip()
        if not s or s.startswith("#") or "=" not in line:
            output_lines.append(line.rstrip("\r\n"))
            continue
        k = line.split("=", 1)[0].strip()
        dist_keys.add(k)
        if k in env_vars:
            output_lines.append(env_vars[k])
        else:
            output_lines.append(line.rstrip("\r\n"))
            added_count += 1

extra_lines = []
with open(env_file, "r", encoding="utf-8", errors="replace") as f:
    for line in f:
        s = line.strip()
        if s and not s.startswith("#") and "=" in line:
            k = line.split("=", 1)[0].strip()
            if k not in dist_keys:
                extra_lines.append(line.rstrip("\r\n"))

if extra_lines:
    output_lines.append("")
    output_lines.append("# --- Custom variables (not in .env.dist) ---")
    output_lines.extend(extra_lines)

with open(out_file, "w", encoding="utf-8") as f:
    f.write("\n".join(output_lines) + "\n")

print(f"{added_count} {len(extra_lines)}")
' "$DIST_FILE" "$ENV_FILE" "$TEMP_ENV")

    ADDED_VARS=$(echo "$SYNC_STATS" | awk '{print $1}')
    EXTRA_VARS=$(echo "$SYNC_STATS" | awk '{print $2}')

    if cmp -s "$TEMP_ENV" "$ENV_FILE"; then
        rm "$TEMP_ENV"
    else
        # Atomic write (audit M2): stage next to .env (same filesystem), then rename.
        ENV_TMP=$(mktemp "${ENV_FILE}.XXXXXX")
        cat "$TEMP_ENV" > "$ENV_TMP"
        mv -f "$ENV_TMP" "$ENV_FILE"
        chmod 600 "$ENV_FILE"
        rm "$TEMP_ENV"
    fi

    if [ "$ADDED_VARS" -gt 0 ]; then
        echo "   ✅ Added $ADDED_VARS new variables from .env.dist."
    fi
    if [ "$EXTRA_VARS" -gt 0 ]; then
        echo "   ℹ️ Preserved $EXTRA_VARS custom variables."
    fi
fi

# Load variables
set -a
source ./.env
set +a

# Host uid/gid sync (audit A3/M7 follow-up): containers that must read the
# generated 600 config files (valkey, prometheus) run as the invoking user's
# uid — keeps them working on hosts where the operator is not uid 1000.
# In-place edit only: values are pure digits, and .env must NEVER be rebuilt
# from scratch here (it holds every secret in the stack).
CURRENT_UID=$(id -u)
CURRENT_GID=$(id -g)
if [ "${HOST_UID:-}" != "$CURRENT_UID" ] || [ "${HOST_GID:-}" != "$CURRENT_GID" ]; then
    python3 -c '
import re, sys
env_file, uid, gid = sys.argv[1], sys.argv[2], sys.argv[3]
with open(env_file, "r+", encoding="utf-8") as f:
    content = f.read()
    for var, val in (("HOST_UID", uid), ("HOST_GID", gid)):
        pat = re.compile(rf"^{re.escape(var)}=.*$", re.M)
        if pat.search(content):
            content = pat.sub(lambda _: f"{var}={val}", content, count=1)
        else:
            if content and not content.endswith("\n"):
                content += "\n"
            content += f"{var}={val}\n"
    f.seek(0)
    f.write(content)
    f.truncate()
' "$ENV_FILE" "$CURRENT_UID" "$CURRENT_GID"
    chmod 600 "$ENV_FILE"
    export HOST_UID="$CURRENT_UID" HOST_GID="$CURRENT_GID"
    echo "   ✅ HOST_UID/HOST_GID set to $CURRENT_UID:$CURRENT_GID (container user matching)."
fi

# =============================================================================
# VALIDATION: Check for Critical Configuration Errors
# =============================================================================

validate_env() {
    local error_count=0

    # 1. Check DOMAIN
    if [ -z "$DOMAIN" ]; then
        echo "   ❌ Error: DOMAIN variable cannot be empty."
        error_count=$((error_count + 1))
    fi

    # 2. Check TRAEFIK_ACME_ENV_TYPE
    if [[ ! "$TRAEFIK_ACME_ENV_TYPE" =~ ^(local|staging|production)$ ]]; then
        echo "   ❌ Error: TRAEFIK_ACME_ENV_TYPE must be 'local', 'staging', or 'production'. Current: '$TRAEFIK_ACME_ENV_TYPE'"
        error_count=$((error_count + 1))
    fi

    # 3. Check ACME Email (only if not local)
    if [ "$TRAEFIK_ACME_ENV_TYPE" != "local" ]; then
        # Check for default or empty email
        if [[ "$TRAEFIK_ACME_EMAIL" == *"email@mydomain.com"* ]] || [[ "$TRAEFIK_ACME_EMAIL" == *"placeholder"* ]] || [ -z "$TRAEFIK_ACME_EMAIL" ]; then
            echo "   ❌ Error: TRAEFIK_ACME_EMAIL is set to default or empty, but environment is '$TRAEFIK_ACME_ENV_TYPE'."
            echo "   -> Please set a valid email in .env for Let's Encrypt notifications."
            error_count=$((error_count + 1))
        fi
    fi

    # 4. Check CrowdSec Local API Key (Deprecated - now auto-generated)
    # CROWDSEC_LAPI_KEY is now generated automatically during the sync phase if missing.

    # 5. Check for trivial default passwords (only for staging/production)
    if [ "$TRAEFIK_ACME_ENV_TYPE" != "local" ]; then
        local trivial_passwords=0

        if [ "$DASHBOARD_ADMIN_PASSWORD" = "password" ] || [ "$DASHBOARD_ADMIN_PASSWORD" = "admin" ]; then
            echo "   ⚠️  Warning: DASHBOARD_ADMIN_PASSWORD is set to a trivial value."
            trivial_passwords=$((trivial_passwords + 1))
        fi
        if [ $trivial_passwords -gt 0 ]; then
            echo ""
            echo "🛑 Trivial passwords detected for a non-local environment. Please update your .env."
            return 1
        fi
    fi

    if [ $error_count -gt 0 ]; then
        echo ""
        echo "🛑 Validation failed with $error_count errors. Please fix your .env file."
        return 1
    fi
    echo "   ✅ Environment configuration valid."
}

# Run validation immediately in the parent shell to properly handle failures (exit codes).
# Use a temporary file to keep the indented output without running in a subshell pipeline.
VAL_OUT=$(mktemp)
if ! validate_env > "$VAL_OUT" 2>&1; then
    sed 's/^/   /' "$VAL_OUT"
    rm -f "$VAL_OUT"
    exit 1
fi
sed 's/^/   /' "$VAL_OUT"
rm -f "$VAL_OUT"

