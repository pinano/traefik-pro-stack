#!/bin/bash
# =============================================================================
# traefik-net-watcher.sh — auto-attach the Traefik edge to <project>_app nets
# =============================================================================
# Runs as a host-level systemd service (traefik-net-watcher.service). Keeps the
# edge joined to every per-project network on this host without any manual
# step, so a brand-new (or freshly migrated) project is routable the moment it
# starts:
#
#   1. On startup: attaches Traefik to every existing *_app network.
#   2. Watches docker events: a network named *_app being CREATED is joined
#      immediately (live connect — the docker provider discovers backends on
#      newly attached networks).
#   3. Watches for the Traefik container being (re)started: its attachments
#      die with the container, so the full sync runs again.
#
# Pair of scripts/ensure-networks.sh, which does the same job batch-style at
# every make start — this daemon covers the time in between.
# =============================================================================
set -u

LOG() { echo "$(date '+%Y-%m-%d %H:%M:%S') $*"; }

# --- Resolve the real edge container (not the canary / stray orphans) --------
resolve_traefik() {
    if [ -z "${PROJECT_NAME:-}" ] && [ -f /etc/traefik-net-watcher.env ]; then
        # installer bakes PROJECT_NAME=... here from the repo's .env
        . /etc/traefik-net-watcher.env
    fi
    if [ -n "${PROJECT_NAME:-}" ]; then
        TRAEFIK_ID=$(docker ps --filter "label=com.docker.compose.project=$PROJECT_NAME" \
                           --filter "label=com.docker.compose.service=traefik" \
                           --format '{{.ID}}' | head -1)
    fi
    if [ -z "${TRAEFIK_ID:-}" ]; then
        # Fallback: name match, excluding canary/test edges and compose-default
        # orphans (traefik-traefik-N). Same heuristic as ensure-networks.sh.
        TRAEFIK_ID=$(docker ps --filter 'name=traefik' --format '{{.ID}} {{.Names}}' \
            | awk '$2 !~ /^(canary-|traefik-traefik-)/ {print $1; exit}')
    fi
    echo "$TRAEFIK_ID"
}

# --- Attach helpers -----------------------------------------------------------
sync_one() {  # sync_one <network-name>
    net="$1"
    traefik=$(resolve_traefik)
    [ -n "$traefik" ] || { LOG "⚠️  Traefik container not found; skipping $net"; return; }
    attached=$(docker inspect "$traefik" \
        --format '{{range $k,$v := .NetworkSettings.Networks}}{{$k}} {{end}}' 2>/dev/null)
    case " $attached " in
        *" $net "*) return ;;  # already attached
    esac
    if docker network connect "$net" "$traefik" >/dev/null 2>&1; then
        LOG "🔌 attached Traefik to $net"
    else
        LOG "⚠️  could not attach Traefik to $net"
    fi
}

full_sync() {
    docker network ls --format '{{.Name}}' | grep -E '_app$' | while read -r net; do
        sync_one "$net"
    done
}

# --- Main ---------------------------------------------------------------------
# Initial batch: cover networks created while the watcher was down.
full_sync

# Live: react to network creations and edge (re)starts.
docker events \
    --filter 'type=network' \
    --filter 'type=container' \
    --format '{{.Action}} {{.Actor.Attributes.name}}' | while read -r action name; do
    case "$action" in
        create)
            case "$name" in
                *_app) sync_one "$name" ;;
            esac
            ;;
        start)
            case "$name" in
                *traefik*)
                    LOG "🔎 Traefik container started ($name) — full re-sync"
                    full_sync
                    ;;
            esac
            ;;
    esac
done
