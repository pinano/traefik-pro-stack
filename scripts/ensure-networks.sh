#!/bin/bash
# =============================================================================
# Ensure Docker Networks Exist + Attach Traefik to App Networks
# =============================================================================
# 1. Creates every global network required by the stack (idempotent).
# 2. Removes legacy (pre-segmentation) networks once they are empty.
# 3. Attaches the Traefik container to every *_app network found on this host.
#
# Network naming convention:
#   traefik        edge plane (traefik + crowdsec/anubis/dashboard/error-pages)
#   admin          privileged panels (dozzle, phpmyadmin, grafana, ...)
#   observability  telemetry (prometheus, loki, alloy, exporters)
#   anubis         anubis + its redis
#   crowdsec       crowdsec + its postgres db
#   <project>_app  private per-project network (created by each project's
#                  compose via the `app` key; Traefik joins it here)
#
# Called by start.sh, update.sh, make rebuild and restart-internal.sh.
# Safe to run at any time: fully idempotent.
# =============================================================================
set -u

# --- 1. Global networks ------------------------------------------------------
create() {  # create <name> [internal]
    local net="$1" internal="${2:-}"
    if ! docker network inspect "$net" >/dev/null 2>&1; then
        if [ "$internal" = "internal" ]; then
            docker network create --internal "$net" >/dev/null
        else
            docker network create "$net" >/dev/null
        fi
        echo "   ✅ Created $net network."
    fi
}

# Edge plane must NOT be internal: the dashboard SSO and the ACME flow need
# outbound access. Admin is not internal either: phpmyadmin reaches the
# published MariaDB ports on the docker bridge gateway (172.17.0.1).
create traefik
create admin
create observability
create socket-proxy        internal
create socket-proxy-dashboard internal
create anubis              internal
create crowdsec            internal

# --- 2. Legacy networks (pre-segmentation) -----------------------------------
# Removed automatically once nothing is attached to them anymore.
for net in anubis-backend crowdsec-backend; do
    if docker network inspect "$net" >/dev/null 2>&1; then
        used=$(docker network inspect "$net" --format '{{len .Containers}}')
        if [ "$used" = "0" ]; then
            docker network rm "$net" >/dev/null 2>&1 && echo "   🧹 Removed legacy network $net."
        fi
    fi
done

# --- 3. Attach Traefik to missing networks ------------------------------------
# Find the PRODUCTION edge container. Prefer compose labels (exact project +
# service): a naive `name=traefik` filter also matches the canary edge
# (canary-traefik) and stray compose-default recreations (traefik-traefik-N),
# and docker ps lists newest-first — the wrong pick would silently receive
# the app-network attachments while the real edge stayed broken.
# PROJECT_NAME comes from the environment (start.sh / restart-internal.sh
# source .env before calling) or is read from .env directly.
if [ -z "${PROJECT_NAME:-}" ] && [ -f "$(dirname "$0")/../.env" ]; then
    PROJECT_NAME=$(sed -n 's/^PROJECT_NAME=//p' "$(dirname "$0")/../.env" | head -1 | tr -d '"' | tr -d "'" | tr -d '[:space:]')
fi
traefik_id=""
if [ -n "${PROJECT_NAME:-}" ]; then
    traefik_id=$(docker ps --filter "label=com.docker.compose.project=$PROJECT_NAME" \
                        --filter "label=com.docker.compose.service=traefik" \
                        --format '{{.ID}}' | head -1)
fi
if [ -z "$traefik_id" ]; then
    # Fallback: name match, excluding canary/test edges and compose-default
    # orphans (traefik-traefik-N). awk instead of a shell loop: a one-line
    # `case` inside $( ) breaks macOS's /bin/bash 3.2 (parse error on `;;`).
    traefik_id=$(docker ps --filter 'name=traefik' --format '{{.ID}} {{.Names}}' \
        | awk '$2 !~ /^(canary-|traefik-traefik-)/ {print $1; exit}')
fi
if [ -z "$traefik_id" ]; then
    exit 0
fi

# Attach to: the global networks declared in docker-compose-edge.yaml plus
# every <project>_app network on this host. Live `connect` (no recreate) is
# enough: Traefik discovers backends on newly attached networks. This also
# self-heals a Traefik container that was started before a new global
# network existed.
attached=$(docker inspect "$traefik_id" --format '{{range $k,$v := .NetworkSettings.Networks}}{{$k}} {{end}}')
for net in traefik socket-proxy anubis crowdsec admin observability \
           $(docker network ls --format '{{.Name}}' | grep -E '_app$'); do
    case " $attached " in
        *" $net "*)
            ;;  # already attached
        *)
            if docker network connect "$net" "$traefik_id" >/dev/null 2>&1; then
                echo "   🔌 Attached Traefik to $net"
            else
                echo "   ⚠️  Could not attach Traefik to $net"
            fi
            ;;
    esac
done
