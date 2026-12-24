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
#    regenerated. On their (re)start events — and once at daemon startup, to
#    cover the boot race where the containers come up before this stream —
#    the watcher re-runs the config generator; when the generated content
#    actually changes it restarts Traefik, because the plugin's stream
#    ticker keeps the old endpoints across a hot reload (alderaan,
#    2026-12-23/24).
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
# live containers. Non-blocking flock on the regen lock: while one job runs
# (quiet period + regen) further events are absorbed by it. Coordinated with
# start.sh / restart-internal.sh through the SAME stack mutex — a regeneration
# must never race a deployment nor restart traefik under its feet.
REGEN_LOCK=/var/lock/traefik-net-watcher-regen.lock
REGEN_STAMP=/var/lock/traefik-net-watcher-regen.stamp
DYN_CONFIG=config/traefik/dynamic-config/routers-generated.yaml

# generate-config.py must run as the repo owner: on hosts where the repo is
# operated by a non-root user (Ansible-managed LXCs), a root-run would leave
# root-owned generated files behind (atomic temp+rename re-owns the inode),
# breaking the next operator-run make start.
run_generator() {
    local owner
    owner=$(stat -c %U "$REPO_DIR" 2>/dev/null || echo root)
    if [ "$owner" = "root" ]; then
        python3 scripts/generate-config.py
    elif command -v runuser >/dev/null 2>&1; then
        runuser -u "$owner" -- python3 scripts/generate-config.py
    else
        su -s /bin/sh -c 'python3 scripts/generate-config.py' "$owner"
    fi
}

regen_config() {
    local trigger_ts
    trigger_ts=$(date +%s)
    (
        exec 9>"$REGEN_LOCK"
        flock -n 9 || exit 0                 # a running job absorbs this burst
        sleep 15                             # quiet period: absorb event bursts
        stamp=$(cat "$REGEN_STAMP" 2>/dev/null || echo 0)
        [ "${stamp:-0}" -ge "$trigger_ts" ] && exit 0   # a completed regen already covers this event

        # Never race a deployment: start.sh / restart-internal.sh hold this
        # mutex (same file, /run/lock — world-writable on Linux, where the
        # watcher exists) for their whole run and regenerate their own config
        # — skip if busy. The fd is opened READ-ONLY: flock does not need
        # write access, and the watcher must never create or re-own the
        # operator's lockfile. No file means no deployment can be holding it
        # (start.sh creates it before locking); proceed unlocked.
        STACK_LOCK="${STACK_RESTART_LOCK_DIR:-/run/lock}/stack-restart.lock"
        if [ -e "$STACK_LOCK" ]; then
            exec 8<"$STACK_LOCK"
            if ! flock -n 8; then
                LOG "🔒 stack operation in progress (make start/restart) — skipping regen, the deployment regenerates its own config"
                exit 0
            fi
        fi

        if [ -z "${REPO_DIR:-}" ] || ! cd "$REPO_DIR"; then
            LOG "⚠️ REPO_DIR not set — cannot regenerate the dynamic config"
            exit 0
        fi
        before=$(md5sum "$DYN_CONFIG" 2>/dev/null | cut -d' ' -f1)
        if out=$(run_generator 2>&1); then
            echo "$(date +%s)" > "$REGEN_STAMP"
        else
            LOG "⚠️ dynamic config regeneration failed — the watchdog will alert if drift persists"
            LOG "⚠️ generator output: $(printf '%s' "$out" | tail -n 2 | tr '\n' ' ')"
            exit 0
        fi
        after=$(md5sum "$DYN_CONFIG" 2>/dev/null | cut -d' ' -f1)
        if [ "$before" = "$after" ]; then
            LOG "🔁 dynamic config regenerated — no changes"
            exit 0
        fi
        LOG "🔁 dynamic config regenerated — pinned IPs (or domains) changed"
        # A content change right after a crowdsec/redis recreation means the
        # pinned IPs moved. Traefik hot-reloads the file (watch: true) and
        # rebuilds routers, but the bouncer plugin's stream ticker keeps
        # polling the OLD endpoints (alderaan 2026-12-24: config refreshed at
        # 11:40, plugin still failing against the dead IP at 11:53; only a
        # traefik restart recovered it). Restart the edge on bouncer-enabled
        # hosts — a plain reload is not enough for the plugin.
        if grep -q '^CROWDSEC_BOUNCER_ENABLE=true' .env 2>/dev/null; then
            traefik_ct=$(resolve_traefik)
            if [ -n "$traefik_ct" ]; then
                LOG "🔁 restarting traefik to re-instantiate the bouncer plugin"
                docker restart "$traefik_ct" >/dev/null 2>&1 || \
                    LOG "⚠️ traefik restart failed — the watchdog will alert if the plugin is stuck"
            fi
        fi
    ) &
}

# --- Main ---------------------------------------------------------------------
# Initial batch: cover networks created while the watcher was down.
full_sync

# Only THIS stack's pinned containers when PROJECT_NAME is known — a client
# project's <app>-redis-1 must not trigger our regeneration. The unscoped
# pattern is the fallback for installs without PROJECT_NAME.
if [ -n "${PROJECT_NAME:-}" ]; then
    PINNED_RE="^${PROJECT_NAME}-(crowdsec|redis)-"
else
    PINNED_RE="(crowdsec|redis)-"
fi
PINNED_SKIP_RE="-(db|web-ui|exporter)|^canary-"

# Cover the boot race: at LXC/docker start, crowdsec and redis come up via
# restart:unless-stopped possibly BEFORE this daemon opens its docker events
# stream — those start events are lost. Regenerate once at startup: the
# generator dedupes writes, so a healthy host pays nothing, and a host that
# booted with drifted pins heals immediately (traefik restart included when
# the pins actually changed).
regen_config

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
                *)
                    if [[ "$name" =~ $PINNED_RE ]] && ! [[ "$name" =~ $PINNED_SKIP_RE ]]; then
                        LOG "🔎 $name (re)started — scheduling pinned-IP refresh"
                        regen_config
                    fi
                    ;;
            esac
            ;;
    esac
done
