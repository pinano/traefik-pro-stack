#!/bin/bash
# =============================================================================
# net-watcher-install.sh — install the host-level Traefik event reactor
# =============================================================================
# Installs (or upgrades) the traefik-net-watcher systemd service, which:
#   - keeps the Traefik edge joined to every <project>_app network on this
#     host (new or freshly migrated projects are routable with zero manual
#     steps), and
#   - regenerates the dynamic config when the pinned crowdsec/redis
#     containers are recreated, so the bouncer's pinned IPs never go stale
#     (self-heals the drift the watchdog would otherwise alert on).
#
#   sudo ./scripts/net-watcher-install.sh     # install / upgrade
#   systemctl status traefik-net-watcher      # check
#   journalctl -u traefik-net-watcher -f      # follow
#
# Reads PROJECT_NAME from the repo's .env to pin the edge container; falls
# back to name-based detection if absent. Safe to re-run: idempotent.
# =============================================================================
set -eu

if [ "$(id -u)" -ne 0 ]; then
    echo "❌ run as root: sudo $0" >&2
    exit 1
fi

REPO_DIR="$(cd "$(dirname "$0")/.." && pwd)"
DAEMON_SRC="$REPO_DIR/scripts/traefik-net-watcher.sh"
DAEMON_DST="/usr/local/bin/traefik-net-watcher"
UNIT_DST="/etc/systemd/system/traefik-net-watcher.service"
ENV_DST="/etc/traefik-net-watcher.env"

PROJECT_NAME=$(sed -n 's/^PROJECT_NAME=//p' "$REPO_DIR/.env" 2>/dev/null | head -1 | tr -d '"' | tr -d "'" | tr -d '[:space:]')
echo "📦 Installing traefik-net-watcher (PROJECT_NAME=${PROJECT_NAME:-unset})..."

install -m 0755 "$DAEMON_SRC" "$DAEMON_DST"

cat > "$ENV_DST" <<EOF
# Baked by net-watcher-install.sh from the repo's .env — used by the daemon
# to find the edge container via compose labels and to re-run the config
# generator when the pinned crowdsec/redis containers are recreated.
# Name-based fallback applies if PROJECT_NAME is unset.
PROJECT_NAME=${PROJECT_NAME:-}
REPO_DIR=$REPO_DIR
EOF
chmod 0644 "$ENV_DST"

cat > "$UNIT_DST" <<'EOF'
[Unit]
Description=Traefik edge reactor: <project>_app auto-attach + pinned-IP refresh
Documentation=file:///usr/local/bin/traefik-net-watcher
After=docker.service network-online.target
Wants=docker.service

[Service]
Type=simple
ExecStart=/usr/local/bin/traefik-net-watcher
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF
chmod 0644 "$UNIT_DST"

systemctl daemon-reload
systemctl enable traefik-net-watcher.service
# restart (not enable --now): on upgrades an already-running service must pick
# up the new daemon code — enable --now is a no-op when it is already active.
systemctl restart traefik-net-watcher.service

sleep 2
if systemctl is-active --quiet traefik-net-watcher; then
    echo "✅ traefik-net-watcher active — new <project>_app networks are joined automatically."
    echo "   logs: journalctl -u traefik-net-watcher -f"
else
    echo "⚠️  service did not reach active state — check: journalctl -u traefik-net-watcher -n 20" >&2
    exit 1
fi
