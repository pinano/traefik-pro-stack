#!/bin/bash

# =============================================================================
# ensure-security-tier.sh - Self-heal the crowdsec/redis containers
# =============================================================================
# The config generator pins the LIVE IPs of the crowdsec and redis containers
# into the bouncer middleware and fails loudly when they are unresolvable.
# Those containers are normally created by the security-first boot phase —
# AFTER config generation — so if they were removed out-of-band (docker
# compose down, docker system prune, manual docker rm), every 'make start'
# keeps failing with a chicken-and-egg error: config generation aborts before
# the phase that would recreate the containers ever runs.
#
# This helper closes the gap: when the bouncer is enabled and the containers
# are missing or stopped, it creates/starts them BEFORE config generation.
#
# Idempotent: with the stack up it is a silent no-op. If the containers still
# cannot be started, generation itself fails loudly with manual instructions —
# this script only makes the common case self-healing.
#
# Sourced by: start.sh and restart-internal.sh, before generate-config.py.
# Bash 3.2 compatible (operator script rule).
# =============================================================================

ensure_security_tier() {
    # The decision reads .env ONLY (not the exported environment): start.sh
    # sources this helper before its init.d phases have exported .env, and
    # reading .env directly keeps test sandboxes (which pass a reduced env)
    # hermetic. This mirrors what 'make start' would regenerate from anyway.
    local crowdsec_enable=""
    local bouncer_enable=""
    local project=""

    if [ -f "./.env" ]; then
        crowdsec_enable=$(grep -E '^CROWDSEC_ENABLED=' ./.env 2>/dev/null | tail -1 | cut -d= -f2- | tr -d '"') || true
        bouncer_enable=$(grep -E '^CROWDSEC_BOUNCER_ENABLED=' ./.env 2>/dev/null | tail -1 | cut -d= -f2- | tr -d '"') || true
        project=$(grep -E '^PROJECT_NAME=' ./.env 2>/dev/null | tail -1 | cut -d= -f2- | tr -d '"') || true
    fi

    # No in-traefik bouncer → the generator needs no pinned IPs. The boot
    # phases create the security tier on their own. Absent key = compose
    # default (enabled): only an explicit false skips the self-heal.
    if [ "${crowdsec_enable:-true}" != "true" ] || [ "$bouncer_enable" = "false" ]; then
        return 0
    fi

    project="${project:-stack}"

    # Missing or stopped? (stopped containers have no network IPs either)
    local need_start=0
    local container state
    for container in "${project}-crowdsec-1" "${project}-redis-1"; do
        state=$(docker inspect -f '{{.State.Running}}' "$container" 2>/dev/null || echo "missing")
        if [ "$state" != "true" ]; then
            need_start=1
        fi
    done
    [ "$need_start" = "1" ] || return 0

    echo "   🔧 Security-tier containers (crowdsec/redis) missing or stopped — creating them before config generation..."

    # compose-files.sh is the single source of truth for the file list.
    # Targeting the services on the CLI auto-activates their profiles and
    # starts their dependencies (crowdsec-db, docker-socket-proxy).
    if ! source ./scripts/compose-files.sh; then
        echo "   ⚠️ Could not build the compose file list; config generation will fail with guidance."
        return 0
    fi

    # The recreated crowdsec must match what acquis.yaml on disk requires:
    # if it carries an AppSec listener block, the appsec collections must be
    # in the container env or CrowdSec crash-loops at startup. This context
    # (dashboard self-heal) may never have run 03-config-generator.sh, so the
    # value comes from the file on disk, not from the local flags.
    if [ -f ./scripts/lib-crowdsec-collections.sh ]; then
        CROWDSEC_COLLECTIONS=$(crowdsec_collections_for_acquis \
            "$(grep -E '^CROWDSEC_COLLECTIONS=' ./.env 2>/dev/null | head -n 1 | cut -d= -f2- | tr -d '\"' | xargs)" \
            ./config/crowdsec/acquis.yaml)
        export CROWDSEC_COLLECTIONS
    fi

    if docker compose -p "$project" $COMPOSE_FILES --profile crowdsec up -d crowdsec redis; then
        echo "   ✅ Security tier started (self-heal)."
    else
        echo "   ⚠️ Could not auto-start the security tier; config generation will fail with manual instructions."
    fi
    return 0
}

ensure_security_tier
