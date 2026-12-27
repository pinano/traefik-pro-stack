#!/bin/bash
# =============================================================================
# appsec-self-heal.sh - Verify the AppSec listener after a CrowdSec reload
# =============================================================================
# Upstream bug crowdsecurity/crowdsec#4545: a SIGHUP reload can kill the
# AppSec listener permanently (the new TCP bind races the old server's port
# release and the runner exits silently). The LAPI keeps running and the
# container healthcheck (`cscli lapi status`) stays green, so nothing notices
# — except that WAF inspection silently stops (the bouncer plugin fails
# open: crowdsecAppsecUnreachableBlock=false).
#
# This helper polls the AppSec port after a SIGHUP and, when the listener
# died, restores it with a targeted container restart — the only known
# recovery (same as observed on host-d, 2026-12-23).
#
# Usage: appsec-self-heal.sh <container_id>
# Exit:  0 = AppSec verified listening, 1 = still down (loud warnings shown)
# =============================================================================

CS_ID="${1:-}"

if [ -z "$CS_ID" ]; then
    echo "   ⚠️  appsec-self-heal: no container id given, skipping probe."
    exit 0
fi

# Same probe idiom as scripts/health.sh: an unauthenticated request to the
# AppSec liveness probe: authenticate with the dedicated healthcheck key via
# the X-Crowdsec-Appsec-Api-Key header and send the full protocol header set
# (Ip/Host/Uri/Verb) — without them AppSec answers 500 and logs an error on
# every probe. ANY HTTP response proves the listener is serving — only a
# connection failure means down.
appsec_up() {
    local OUT RC
    # The key is piped via stdin (read inside the container) so it never
    # appears in the process argv (ps) of the docker client.
    OUT=$(printf '%s\n' "${WATCHDOG_APPSEC_API_KEY:-}" | docker exec -i "$CS_ID" sh -c 'read -r AK; wget -qO- -S -U "watchdog-probe/1.0" --header "X-Crowdsec-Appsec-Api-Key: $AK" --header "X-Crowdsec-Appsec-Ip: 127.0.0.1" --header "X-Crowdsec-Appsec-Host: localhost" --header "X-Crowdsec-Appsec-Uri: /" --header "X-Crowdsec-Appsec-Verb: GET" http://localhost:7422/ 2>&1')
    RC=$?
    if [ "$RC" -eq 0 ]; then
        return 0
    fi
    echo "$OUT" | grep -q "HTTP/1\."
}

# 1) Grace window: a healthy reload re-binds the listener in 3-9 seconds.
i=0
while [ $i -lt 10 ]; do
    if appsec_up; then
        echo "   ✅ AppSec listener verified after reload."
        exit 0
    fi
    sleep 2
    i=$((i + 1))
done

# 2) Self-heal: the reload raced the port release and the listener died
#    (crowdsecurity/crowdsec#4545). Only a full restart restores it.
echo "   🔧 AppSec listener down after reload (upstream #4545) — restarting CrowdSec..."
docker restart "$CS_ID" >/dev/null 2>&1 || true

i=0
while [ $i -lt 15 ]; do
    if appsec_up; then
        echo "   ✅ AppSec listener restored after container restart."
        exit 0
    fi
    sleep 2
    i=$((i + 1))
done

# 3) Still down: escalate loudly (the watchdog AppSec probe will also flag it).
echo "   🚨 AppSec is STILL DOWN after restart — WAF inspection is disabled (fail-open)."
echo "      Check 'docker logs $CS_ID' and 'cscli appsec' metrics; file against crowdsecurity/crowdsec#4545 if persistent."
exit 1
