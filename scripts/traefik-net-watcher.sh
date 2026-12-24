#!/bin/bash
# =============================================================================
# traefik-net-watcher.sh — host-level docker-event reactor for the edge
# =============================================================================
# Runs as a host-level systemd service (traefik-net-watcher.service). Two jobs:
#
# 1. Auto-attach the Traefik edge to every <project>_app network so a brand-new
#    (or freshly migrated) project is routable the moment it starts:
#      a. On startup: attaches Traefik to every existing *_app network.
#      b. Watches docker events: a network named *_app being CREATED is joined
#         immediately (live connect — the docker provider discovers backends on
#         newly attached networks).
#      c. Watches for the Traefik container being (re)started: its attachments
#         die with the container, so the full sync runs again.
#
# 2. Auto-heal the bouncer's pinned-IP drift: the crowdsec middleware pins
#    LAPI/AppSec/Redis container IPs at config-generation time. Recreating
#    those containers (host reboot, out-of-band compose operations) assigns
#    new IPs and the plugin silently fail-opens until the config is
#    regenerated. On their (re)start events the watcher re-runs the config
#    generator — Traefik watches the dynamic-config directory, so the hot
#    reload picks the fresh pins up with no edge restart (drift incident on
#    alderaan, 2026-12-23).
#
# Pair of scripts/ensure-networks.sh, which does the same job batch-style at
# every make start — this daemon covers the time in between.
# =============================================================================
set -u

LOG() { echo "$(date '+%Y-%m-%d %H:%M:%S') $*"; }

# Installer-baked values (PROJECT_NAME, REPO_DIR) must live in the MAIN shell:
# sourcing them inside a function's subshell would leave regen_config without
# a REPO_DIR.
if [ -f /etc/traefik-net-watcher.env ]; then
    . /etc/traefik-net-watcher.env
fi

# --- Resolve the real edge container (not the canary / stray orphans) --------
resolve_traefik() {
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

# --- Pinned-IP refresh ---------------------------------------------------------
# Regenerating the dynamic config re-resolves the bouncer's pinned IPs from the
# live containers; Traefik hot-reloads it (providers.file watch: true). Debounced
# with a lock + quiet period so a burst of start events yields one regeneration,
# and deduplicated with a stamp so overlapping jobs skip if one just ran.
REGEN_LOCK=/var/lock/traefik-net-watcher-regen.lock
REGEN_STAMP=/var/lock/traefik-net-watcher-regen.stamp

regen_config() {
    (
        exec 9>"$REGEN_LOCK"
        flock -w 60 9 || exit 0
        sleep 15                                  # quiet period: absorb bursts
        now=$(date +%s)
        stamp=$(cat "$REGEN_STAMP" 2>/dev/null || echo 0)
        [ $((now - stamp)) -lt 10 ] && exit 0     # a previous job just ran
        if [ -n "${REPO_DIR:-}" ] && cd "$REPO_DIR" && python3 scripts/generate-config.py >/dev/null 2>&1; then
            echo "$now" > "$REGEN_STAMP"
            LOG "🔁 dynamic config regenerated — bouncer pinned IPs refreshed"
        else
            LOG "⚠️ dynamic config regeneration failed — the watchdog will alert if drift persists"
        fi
    ) 9>"$REGEN_LOCK" &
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
                *crowdsec-*|*redis-*)
                    case "$name" in
                        # Databases, web UI, exporters and canary edges carry
                        # no pinned-IP impact (only the crowdsec agent and the
                        # redis/valkey instance are pinned into the plugin).
                        *-db*|*web-ui*|*exporter*|canary-*) ;;
                        *)
                            LOG "🔎 $name (re)started — scheduling pinned-IP refresh"
                            regen_config
                            ;;
                    esac
                    ;;
            esac
            ;;
    esac
done
