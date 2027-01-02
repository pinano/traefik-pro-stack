#!/bin/bash
# =============================================================================
# SECURITY & PERFORMANCE AUDIT (read-only)
# Usage: make audit          (or ./scripts/audit.sh)
# Exit codes: 0 = no FAIL findings, 1 = at least one FAIL.
# WARN findings require manual review (see docs/SECURITY-AUDIT-CHECKLIST.md).
# This script never modifies the system: safe to run in production.
# =============================================================================
set -u

RED=31; YELLOW=33; GREEN=32
PASS=0; WARN=0; FAIL=0

ok()   { echo -e "🟢 [\033[1;${GREEN}mPASS\033[0m] $1"; PASS=$((PASS+1)); }
warn() { echo -e "🟡 [\033[1;${YELLOW}mWARN\033[0m] $1"; WARN=$((WARN+1)); }
bad()  { echo -e "🔴 [\033[1;${RED}mFAIL\033[0m] $1"; FAIL=$((FAIL+1)); }
info() { echo -e "🔵 [INFO] $1"; }

section() { echo ""; echo "═══════════════ $1 ═══════════════"; }

# Load .env without executing it (safer than source: only KEY=VALUE lines)
if [ -f .env ]; then
    while IFS='=' read -r key val; do
        case "$key" in ''|\#*|'export ') ;; # skip comments/blank
        *) val="${val#\"}"; val="${val%\"}"; export "$key=$val";;
        esac
    done < <(grep -v '^$' .env)
fi

# -----------------------------------------------------------------------------
section "1. FILE PERMISSIONS & SECRETS HYGIENE"
# -----------------------------------------------------------------------------
check_perms() {
    local file=$1 expected=$2 critical=${3:-true}
    if [ -f "$file" ]; then
        local perms
        perms=$(stat -c '%a' "$file" 2>/dev/null || stat -f '%A' "$file" 2>/dev/null)
        if [ "$perms" -le "$expected" ] 2>/dev/null; then
            ok "$file: $perms (≤ $expected)"
        elif [ "$critical" = "true" ]; then
            bad "$file: $perms (expected ≤ $expected) — contains secrets, run: chmod $expected '$file'"
        else
            warn "$file: $perms (recommended ≤ $expected)"
        fi
    else
        info "$file not found (skipped)"
    fi
}

check_perms ".env" 600
check_perms "config/traefik/acme.json" 600
check_perms "config/crowdsec/captcha_keys.csv" 600
# Generated files that embed secrets (Redis password, LAPI key, DB password)
check_perms "config/valkey/valkey-generated.conf" 600 false
check_perms "config/crowdsec/config.yaml.local" 600 false
check_perms "config/traefik/dynamic-config/routers-generated.yaml" 644 false
# Databases with session data / password hashes
check_perms "config/crowdsec-web-ui/crowdsec.db" 600 false
check_perms "data/filebrowser/filebrowser.db" 600 false

# Scripts bind-mounted into the watchdog container and exec'd by its cron:
# a lost exec bit silently disables SSL/DNS/CrowdSec monitoring.
WATCHDOG_NOT_EXEC=""
for f in config/watchdog/*.sh; do
    [ -x "$f" ] || WATCHDOG_NOT_EXEC="$WATCHDOG_NOT_EXEC $f"
done
if [ -n "$WATCHDOG_NOT_EXEC" ]; then
    bad "watchdog scripts missing exec bit:$WATCHDOG_NOT_EXEC — their checks silently never run. Fix: chmod +x$WATCHDOG_NOT_EXEC"
else
    ok "watchdog scripts executable"
fi

if grep -qE '^(REDIS_PASSWORD|CROWDSEC_LAPI_KEY|DASHBOARD_SECRET_KEY)=.{8,}' config/traefik/dynamic-config/routers-generated.yaml 2>/dev/null; then
    warn "routers-generated.yaml embeds live secrets (LAPI/Redis). Acceptable at 644 only on single-admin hosts; Traefik reads it as root."
fi

# -----------------------------------------------------------------------------
section "2. ENVIRONMENT CONFIGURATION"
# -----------------------------------------------------------------------------
if [ "${DASHBOARD_ADMIN_PASSWORD:-}" = "password" ]; then
    bad "Dashboard admin uses default credentials (admin/password). Change before production."
fi
if grep -q "REPLACE_ME" .env 2>/dev/null; then
    warn "Watchdog Telegram token/chat-id still contain REPLACE_ME (alerts silently dropped)."
fi
case "${TRAEFIK_ACME_ENV_TYPE:-}" in
    production) ok "ACME environment: production" ;;
    local)      info "ACME environment: local (dev mode)" ;;
    staging)    if [[ "${DOMAIN:-}" == *.localhost ]]; then info "ACME staging + .localhost domain (dev)"; else warn "ACME staging with real domain ${DOMAIN:-?} — browsers will show cert warnings."; fi ;;
    *)          warn "TRAEFIK_ACME_ENV_TYPE not set" ;;
esac
if [ "${TRAEFIK_HSTS_MAX_AGE:-0}" -ge 31536000 ] 2>/dev/null; then
    if [ "${TRAEFIK_HSTS_PRELOAD:-false}" = "true" ]; then
        warn "HSTS is 1 year with preload. Ensure EVERY domain/subdomain in domains.csv is permanently HTTPS-only before this is used in production."
    else
        ok "HSTS is 1 year without preload (preload intentionally disabled: hstspreload.org registration is effectively irreversible)."
    fi
fi
if [ -z "${TRAEFIK_TRUSTED_IPS:-}" ] && [ "${TRAEFIK_ACME_ENV_TYPE:-}" = "production" ]; then
    warn "TRAEFIK_TRUSTED_IPS empty in production: if this host sits behind a CDN/proxy, CrowdSec sees the CDN's IP, not the client's."
fi
# A5: Anubis per-instance memory ceiling (limits are ceilings, not reservations)
ANUBIS_MEM_LIMIT_UPPER=$(printf '%s' "${ANUBIS_MEM_LIMIT:-}" | tr '[:lower:]' '[:upper:]')
case "$ANUBIS_MEM_LIMIT_UPPER" in
    32M|64M|96M|128M) warn "ANUBIS_MEM_LIMIT=${ANUBIS_MEM_LIMIT} per instance is too low: Anubis OOMs under a PoW flood and traffic fails open. Recommended ≥ 256M." ;;
    "")               info "ANUBIS_MEM_LIMIT unset — compose default (256M) applies" ;;
    *)                ok "Anubis memory limit: ${ANUBIS_MEM_LIMIT} per instance" ;;
esac
# M6: crowdsec-web-ui authentication. Fleet default is SSO-only (owner
# decision 2026-12-29): the /crowdsec router carries the dashboard SSO chain,
# so the UI's own login is off by default. The .env knob re-enables it
# (defense in depth) where wanted — both are a valid posture.
WEBUI_AUTH=$(grep -E '^CROWDSEC_WEB_UI_AUTH_ENABLED=' .env 2>/dev/null | tail -1 | cut -d= -f2- | tr -d '"' | tr '[:upper:]' '[:lower:]')
case "$WEBUI_AUTH" in
    ""|false) ok "crowdsec-web-ui behind the dashboard SSO only (no own login)" ;;
    true)     ok "crowdsec-web-ui has its own auth enabled (defense in depth)" ;;
    auto)     warn "crowdsec-web-ui runs with CROWDSEC_WEB_UI_AUTH_ENABLED=auto — on migrated databases the UI's own login stays off until the one-time administrator wizard runs (behind the dashboard SSO)." ;;
    *)        warn "CROWDSEC_WEB_UI_AUTH_ENABLED='$WEBUI_AUTH' is not true/false/auto — check .env (audit M6)." ;;
esac
# M7: Prometheus must enforce remote-write auth server-side
if [ -f config/prometheus/web-generated.yml ] && grep -q '\$2[aby]\$' config/prometheus/web-generated.yml 2>/dev/null; then
    ok "Prometheus remote-write auth enforced server-side (bcrypt web config present)"
else
    warn "config/prometheus/web-generated.yml missing or without bcrypt hash — any container on the 'traefik' network can poison metrics (audit M7). Run 'make start'."
fi

# -----------------------------------------------------------------------------
section "3. TRAEFIK EDGE POLICY"
# -----------------------------------------------------------------------------
if grep -qi "crowdsec-bouncer-traefik-plugin" config/traefik/traefik.yaml.template; then
    ok "CrowdSec bouncer plugin declared in static config"
else
    bad "CrowdSec bouncer plugin missing from traefik.yaml.template"
fi
if grep -q "minVersion: VersionTLS12" config/traefik/traefik.yaml.template; then
    ok "TLS minimum version 1.2 enforced"
fi
if grep -q "asDefault: true" config/traefik/traefik.yaml.template && grep -q "defaultRule:" config/traefik/traefik.yaml.template; then
    ok "Auto-generated @docker routers isolated from public entryPoints (asDefault sink + defaultRule)"
else
    bad "Auto-generated @docker routers are NOT isolated in traefik.yaml.template (critical auth/TLS bypass risk)"
fi
# Informational: Anubis PoW is intentionally not enforced on static-asset
# URLs (cookie-based flow). CrowdSec bans ARE enforced there since 2026-11-21.
if grep -q "static-assets-" config/traefik/dynamic-config/routers-generated.yaml 2>/dev/null; then
    info "REMINDER: static-assets routers enforce CrowdSec bans (crowdsec-check-assets, no AppSec). Anubis PoW is intentionally not applied to asset URLs; /static/* and /assets/* path ALLOWs in botPolicy.yaml remain a documented, rate-limited exception."
fi
# Anubis good-bots UA trust (multi-line YAML check: action on the line after user_agent_regex)
if grep -A1 "user_agent_regex" config/anubis/botPolicy.yaml 2>/dev/null | grep -qE "action:\s*ALLOW"; then
    warn "Anubis policy has an ALLOW rule tied to user_agent_regex — trivially spoofable PoW bypass. See botPolicy.yaml security comment."
fi

# -----------------------------------------------------------------------------
section "4. DOCKER HARDENING (requires running daemon)"
# -----------------------------------------------------------------------------
# Socket-proxy permission policy (static check on the compose files, catches
# drift before deploy). The global proxy must stay read-only; the dashboard
# proxy needs its write grants for the soft-restart but must never gain
# build/swarm-level powers. Compose keeps the LAST occurrence of a duplicated
# env key, so the check reads values the same way.
proxy_grants() {  # $1=compose file, $2=service -> prints "KEY=value" lines
    awk -v svc="$2" '
        $0 ~ "^  " svc ":[[:space:]]*$" {inblock=1; next}
        inblock && /^ {0,2}[a-zA-Z_-]+:/ {inblock=0; next}
        inblock && /^[[:space:]]*- [A-Z_]+=/ {gsub(/^[[:space:]]*- /, ""); print}
    ' "$1"
}
check_proxy_grants() {  # $1=file, $2=service, $3=label, rest: KEY:expected pairs
    local file=$1 svc=$2 label=$3; shift 3
    if [ ! -f "$file" ]; then info "$label: $file not found (skipped)"; return; fi
    local grants spec key expected actual drift=""
    grants=$(proxy_grants "$file" "$svc")
    for spec in "$@"; do
        key=${spec%%:*}; expected=${spec##*:}
        actual=$(printf '%s\n' "$grants" | grep -E "^${key}=" | tail -1 | cut -d= -f2)
        actual=${actual:-0}
        [ "$actual" = "$expected" ] || drift="$drift ${key}=${actual}(want ${expected})"
    done
    if [ -n "$drift" ]; then
        bad "$label permission drift:$drift — review $file"
    else
        ok "$label permission set matches policy"
    fi
}
check_proxy_grants "docker-compose-security.yaml" "docker-socket-proxy" "Global socket-proxy" \
    POST:0 DELETE:0 EXEC:0 BUILD:0 COMMIT:0 VOLUMES:0 SWARM:0
check_proxy_grants "docker-compose-dashboard.yaml" "docker-socket-proxy-dashboard" "Dashboard socket-proxy" \
    POST:1 DELETE:1 EXEC:1 IMAGES:1 VOLUMES:1 BUILD:0 COMMIT:0 SWARM:0 SECRETS:0 CONFIGS:0

if command -v docker >/dev/null 2>&1 && docker info >/dev/null 2>&1; then
    # Exclude ephemeral OpenCode/T3 GitHub MCP servers: session tooling spawned
    # outside the stack with no tag, recreated on every session — not a
    # deployable image, so a floating-tag warning is meaningless for it.
    # Bare 12-hex image IDs are digest/ID-pinned containers (deterministic),
    # not floating refs. Moving tags beyond :latest (nightly, edge...) count too.
    latest=$(docker ps --format '{{.Image}}' | grep -v 'github-mcp-server' | grep -vE '^[0-9a-f]{12}$' | grep -E ':(latest|nightly|main|dev|stable|edge)$|^[a-z0-9_/.-]+$' | head -5)
    if [ -n "$latest" ]; then warn "Containers using floating/:latest tags:\n$latest"; else ok "No floating image tags"; fi

    # Exclude the audit's own ephemeral curl container (name: audit-curl) and
    # OpenCode/T3's per-session GitHub MCP servers (random names by design):
    # both are transient tooling outside the stack, not deployable services.
    nolimit=$(docker ps -q | xargs -r docker inspect --format '{{.Name}} {{.Config.Image}} {{.HostConfig.Memory}}' | awk '$3==0{print $1, $2}' | grep -vE 'audit-curl|github-mcp-server' | head -10)
    if [ -n "$nolimit" ]; then warn "Containers without memory limit: $nolimit"; else ok "All running containers have memory limits"; fi

    # Resolve the STACK's global socket-proxy via labels (the bare-named
    # 'docker-socket-proxy' belongs to docker-controller-bot and legitimately
    # has POST enabled — its job is managing containers).
    stack_proxy=$(docker ps -aq --filter "label=com.docker.compose.project=${PROJECT_NAME:-stack}" --filter "label=com.docker.compose.service=docker-socket-proxy" 2>/dev/null | head -n 1)
    post=$(docker inspect "$stack_proxy" --format '{{range .Config.Env}}{{println .}}{{end}}' 2>/dev/null | grep -E '^POST=' | head -1)
    if [ "$post" = "POST=0" ] || [ -z "$post" ]; then ok "Global docker-socket-proxy is read-only"; else bad "docker-socket-proxy has POST enabled"; fi
else
    info "Docker daemon not reachable — docker hardening checks skipped"
fi

# -----------------------------------------------------------------------------
section "5. CROWDSEC STATE (requires running daemon)"
# -----------------------------------------------------------------------------
# Match the CrowdSec container regardless of compose project naming
# (stack-crowdsec-1, traefik-crowdsec-1, ...), excluding its db/web-ui.
cs_container=$(docker ps --format '{{.Names}}' 2>/dev/null | grep 'crowdsec' | grep -Ev 'db|web-ui|exporter' | head -1)
if [ -n "$cs_container" ]; then
    decisions=$(docker exec "$cs_container" cscli decisions list -o raw 2>/dev/null | tail -n +2 | wc -l)
    info "Active CrowdSec decisions: $decisions"
    wl=$(docker exec "$cs_container" cscli parser list -o raw 2>/dev/null | grep -ci whitelist || true)
    info "Custom whitelist parsers loaded: $wl (verify they only contain private ranges + your admin IPs)"
else
    info "CrowdSec container not running — state checks skipped"
fi

# -----------------------------------------------------------------------------
section "6. PERFORMANCE SANITY"
# -----------------------------------------------------------------------------
ret="${PROMETHEUS_RETENTION_DAYS:-15}"; mem="${PROMETHEUS_MEM_LIMIT:-1G}"
if [ "$ret" -gt 30 ] 2>/dev/null && [ "$mem" = "1G" ]; then
    warn "PROMETHEUS_RETENTION_DAYS=$ret with ${mem} memory limit risks OOM. Rule of thumb: ~1.5GB per 15 days."
else
    ok "Prometheus retention (${ret}d / ${mem}) looks balanced"
fi
vm=$(grep -E '^maxmemory' config/valkey/valkey.conf 2>/dev/null | head -1)
vm_mb=$(echo "$vm" | grep -oE '[0-9]+' | head -1)
if [ -n "$vm_mb" ] && [ "$vm_mb" -le 410 ] 2>/dev/null; then
    ok "Valkey ${vm} leaves headroom under the 512M cgroup ceiling (kernel OOM avoided)"
else
    warn "Valkey ${vm:-no maxmemory set} is too close to the 512M cgroup limit — the kernel will OOM-kill instead of evicting (audit M8 recommends ≤ 400mb)."
fi
if [ "${TRAEFIK_LOG_LEVEL:-INFO}" = "DEBUG" ]; then warn "TRAEFIK_LOG_LEVEL=DEBUG in production hurts latency and fills disks."; fi
info "Access log buffer: ${TRAEFIK_ACCESS_LOG_BUFFER:-1000} lines (1000 recommended for production)"

# -----------------------------------------------------------------------------
section "7. EDGE RUNTIME INVARIANTS (requires running daemon)"
# -----------------------------------------------------------------------------
if command -v docker >/dev/null 2>&1 && docker info >/dev/null 2>&1; then
    # --- Port publications: only the edge may bind non-loopback addresses.
    # Anything on 0.0.0.0 / 172.17.0.1 (docker bridge gateway) is reachable
    # from every container and bypasses per-app network isolation
    # (discovered 2026-12-20: MariaDB ports published on the bridge).
    offenders=$(docker ps --format '{{.Names}}\t{{.Ports}}' 2>/dev/null \
        | grep -E '(0\.0\.0\.0|172\.1[67]\.|::)' \
        | grep -v 'traefik' \
        | grep -Ev "^(${AUDIT_PORT_PUBLISH_ALLOWLIST:-minecraft})" || true)
    if [ -n "$offenders" ]; then
        bad "Non-loopback port publications outside the edge:\n$offenders"
    else
        ok "Only the edge (traefik) publishes non-loopback ports"
    fi

    # --- Edge network purity: the shared `traefik` network is stack-only.
    # An app still on the pre-segmentation schema (attached to the edge
    # network) gives a compromised container lateral reach to every other
    # app and to the admin panels. Each app belongs in its own
    # <project>_app network (docs/UPGRADE-EXISTING-HOST.md).
    edge_ct=$(docker ps -aq --filter "label=com.docker.compose.service=traefik" 2>/dev/null | head -n 1)
    if [ -n "$edge_ct" ]; then
        edge_project=$(docker inspect "$edge_ct" --format '{{index .Config.Labels "com.docker.compose.project"}}' 2>/dev/null)
        foreign=""
        for ct in $(docker network inspect traefik --format '{{range .Containers}}{{.Name}}
{{end}}' 2>/dev/null); do
            case "$ct" in canary-*) continue ;; esac
            proj=$(docker inspect "$ct" --format '{{index .Config.Labels "com.docker.compose.project"}}' 2>/dev/null)
            [ "$proj" = "$edge_project" ] || foreign="$foreign
$ct"
        done
        if [ -n "$foreign" ]; then
            warn "Old-schema apps still attached to the shared edge network (migrate each to its own <project>_app network — docs/UPGRADE-EXISTING-HOST.md):$foreign"
        else
            ok "Edge network is stack-only — every app lives in its own <project>_app network"
        fi
    else
        info "Traefik container not found — skipping edge network purity check"
    fi

    # --- CrowdSec acquisition coverage: a container CrowdSec cannot treat is
    # an exposed service running without bruteforce/log protection. The
    # docker acquisition (config/crowdsec/acquis-base.yaml) selects containers
    # by name regexp; three tiers are audited:
    #   * sidecars named *sftp* (convention: AGENTS.md "Sidecar Log Ingestion
    #     (SFTP and friends)"): must set LOG_STDOUT=true (LSIO images log to
    #     an internal s6-log otherwise) and parse ~all lines read (sshd).
    #   * databases named *-db / *-mariadb: once CrowdSec watches the log
    #     (read>0) the check passes — startup lines stay unparsed and attack
    #     lines appear only under attack, so parsed=0 is a normal steady state.
    #   * any other acquisition target (e.g. the edge itself, whose access
    #     log legitimately mixes parsed and non-access lines): must parse
    #     something as soon as lines are read.
    cs_metrics_ct=$(docker ps --format '{{.Names}}' 2>/dev/null | grep 'crowdsec' | grep -Ev 'db|web-ui|exporter' | head -1)
    acq_regexp=$(sed -n '/container_name_regexp:/,/^[^ -]/p' config/crowdsec/acquis-base.yaml 2>/dev/null | grep -oE '"[^"]*"' | tr -d '"' | paste -sd'|' -)
    [ -n "$acq_regexp" ] || acq_regexp='.*sftp.*'
    acq_cts=$(docker ps --format '{{.Names}}' 2>/dev/null | grep -E "$acq_regexp" || true)
    if [ -n "$acq_cts" ]; then
        cs_metrics=""
        if [ -n "$cs_metrics_ct" ]; then
            cs_metrics=$(docker exec "$cs_metrics_ct" cscli metrics 2>/dev/null)
        fi
        if [ -z "$cs_metrics" ]; then
            info "CrowdSec metrics unavailable — parser health not cross-checked (env checks still apply)"
        fi
        acq_healthy=""
        acq_wait=""
        acq_bad=0
        for ct in $acq_cts; do
            case "$ct" in
            *sftp*)
                if docker inspect "$ct" --format '{{range .Config.Env}}{{println .}}{{end}}' 2>/dev/null | grep -q '^LOG_STDOUT=true$'; then
                    env_state="true"
                else
                    env_state="missing"
                    acq_bad=1
                    warn "$ct: LOG_STDOUT=true missing — sshd logs stay in the container's internal s6-log, invisible to CrowdSec (see AGENTS.md 'Sidecar Log Ingestion (SFTP and friends)')"
                fi
                ;;
            *) env_state="n/a (not an sftp sidecar)" ;;
            esac
            if [ -n "$cs_metrics" ]; then
                # Metrics table: | docker:/<name> | read | parsed | unparsed | poured | whitelisted |
                # Values may be humanized (3.68k); '-' means 0. Absence of the
                # row is normal right after a crowdsec restart (metrics reset)
                # or with no connections yet.
                row=$(printf '%s\n' "$cs_metrics" | awk -F'|' -v src="docker:/$ct" '
                    function num(x) { gsub(/ /, "", x); if (x ~ /k$/) return x * 1000; if (x ~ /M$/) return x * 1000000; return x + 0 }
                    { s = $2; gsub(/ /, "", s); if (s == src) { print num($3) "/" num($4); exit } }')
                read_lines=${row%%/*}
                parsed_lines=${row##*/}
                if [ -z "$row" ]; then
                    acq_wait="$acq_wait
  $ct"
                    info "$ct: absent from CrowdSec metrics — normal right after a (re)start or with no connections yet; if it persists while the service produces logs, check the docker acquisition (container_name_regexp, docker-socket-proxy)"
                elif [ "$read_lines" -eq 0 ]; then
                    acq_wait="$acq_wait
  $ct"
                    info "$ct: 0 log lines read yet (LOG_STDOUT=$env_state) — parser health verifiable once traffic flows"
                elif [ "$parsed_lines" -eq 0 ] && case "$ct" in *-db*|*-mariadb*) false ;; *) true ;; esac; then
                    acq_bad=1
                    warn "$ct: CrowdSec read $read_lines log lines and parsed none — acquisition label/type mismatch or unexpected format (sftp sidecars need type: sshd; see AGENTS.md 'Sidecar Log Ingestion (SFTP and friends)')"
                elif [ "$parsed_lines" -lt "$read_lines" ] && case "$ct" in *sftp*) true ;; *) false ;; esac; then
                    acq_bad=1
                    warn "$ct: CrowdSec parsed $parsed_lines of $read_lines sshd lines — some lines unparsed (format must match crowdsecurity/sshd-logs)"
                else
                    acq_healthy="$acq_healthy
  $ct ($read_lines read / $parsed_lines parsed)"
                fi
            fi
        done
        if [ "$acq_bad" -eq 1 ]; then
            :
        elif [ -n "$acq_wait" ]; then
            ok "CrowdSec acquisition coverage: env/format checks passed; parser health pending traffic for:$acq_wait"
        else
            ok "CrowdSec acquisition coverage verified (env + parser):$acq_healthy"
        fi
    else
        ok "No containers match the CrowdSec acquisition regexps — nothing to verify"
    fi

    # --- Database exposure: databases belong on loopback (host-side dumps
    # and admin tooling keep working). A database published beyond loopback
    # is acceptable only when CrowdSec ingestion covers it (the
    # container_name_regexp acquis block,
    # type: mysql) AND the mysql-bf scenario is enabled — same model as the
    # exposed SFTP sidecars. Otherwise it is an unprotected service on the
    # host LAN/gateway, bypassing the edge.
    mysql_bf="disabled"
    if [ -n "$cs_metrics_ct" ] && docker exec "$cs_metrics_ct" cscli scenarios list -o raw 2>/dev/null | grep -q '^crowdsecurity/mysql-bf,enabled'; then
        mysql_bf="enabled"
    fi
    db_list=""
    db_exposed=""
    db_bad=0
    for ct in $(docker ps --format '{{.Names}}' 2>/dev/null); do
        img=$(docker inspect "$ct" --format '{{.Config.Image}}' 2>/dev/null)
        case "$img" in
            *mariadb*|*mysql*|*postgres*|*pgsql*|*mongo*|*redis*|*valkey*|*mssql*|*couchdb*|*influx*)
                case "$img" in *exporter*) continue ;; esac
                ;;
            *) continue ;;
        esac
        db_list="$db_list
  $ct ($img)"
        bad_pub=$(docker port "$ct" 2>/dev/null | grep -vE -- '-> (127\.0\.0\.1|\[::1\]):' || true)
        if [ -n "$bad_pub" ]; then
            if [ "$mysql_bf" != "enabled" ] || ! printf '%s' "$ct" | grep -qE "$acq_regexp"; then
                db_bad=1
                bad "$ct ($img) publishes ports beyond loopback without full CrowdSec protection (need the container_name_regexp acquisition block + mysql-bf scenario enabled):\n$bad_pub"
            else
                db_exposed="$db_exposed
  $ct ($img): $(echo "$bad_pub" | tr '\n' ' ')"
            fi
        fi
        case "$(docker inspect "$ct" --format '{{range $k,$v := .NetworkSettings.Networks}}{{$k}} {{end}}' 2>/dev/null)" in
            *traefik*)
                db_bad=1
                bad "$ct ($img) is attached to the shared edge network 'traefik' — databases belong in app-internal networks only (docs/UPGRADE-EXISTING-HOST.md)"
                ;;
        esac
    done
    if [ -z "$db_list" ]; then
        ok "No database containers running — nothing to verify"
    elif [ -n "$db_exposed" ]; then
        warn "Exposed database(s) — confirm intentional; CrowdSec protection (mysql-bf: $mysql_bf) is active:$db_exposed"
    elif [ "$db_bad" -eq 0 ]; then
        ok "Database containers verified (loopback-only, off the edge network):$db_list"
    fi

    # --- Bouncer middleware invariant. Expected census depends on the captcha
    # key sets in captcha_keys.csv (root_domain,provider,site,secret):
    #   * 0 or 1 distinct set → 2 middlewares (unsuffixed pair; single-set mode
    #     collapses every suffix to the plain names).
    #   * N > 1 sets → 2N suffixed middlewares plus the unsuffixed ban-only
    #     pair used by domains without captcha (2N+2).
    # Running only: a stopped/leftover traefik container would silently break
    # the API query below (docker ps -aq would happily select it).
    TRAEFIK_CT=$(docker ps -q --filter "label=com.docker.compose.service=traefik" 2>/dev/null | head -n 1)
    if [ -n "$TRAEFIK_CT" ] && [ -f .env ] && grep -q '^CROWDSEC_BOUNCER_ENABLED=true' .env; then
        captcha_sets=$(awk -F, '{ line=$0; sub(/^[ \t]+/, "", line); if (line !~ /^#/ && NF>=4 && $1 != "") print $2","$3","$4 }' config/crowdsec/captcha_keys.csv 2>/dev/null | sort -u | wc -l)
        expected=2
        if [ "$captcha_sets" -gt 1 ]; then expected=$((2 * captcha_sets + 2)); fi
        # The runtime API of a large edge is a multi-MB JSON document AND it is
        # paginated (defaultPerPage=100, alphabetical — upstream pkg/api), so an
        # unparametered fetch returns only the first page: crowdsec-check may
        # not even be on it. A fetch cut short by --max-time under load used to
        # surface as a false "invariant broken" FAIL (2026-12-30). Ask for the
        # whole list in one page, require a COMPLETE body (JSON array ends with
        # ']') and retry once before giving up.
        api=""
        for attempt in 1 2; do
            api=$(docker run --rm --name "audit-curl-$$-$attempt" --label DCB-Notifications=none --network "container:$TRAEFIK_CT" curlimages/curl:latest -s --max-time 30 "http://127.0.0.1:8080/api/http/middlewares?per_page=10000" 2>/dev/null)
            case "$api" in
                *\]) break ;;
                *) api="" ;;
            esac
        done
        if [ -z "$api" ]; then
            ct_name=$(docker inspect --format '{{.Name}}' "$TRAEFIK_CT" 2>/dev/null | tr -d '/')
            bad "Bouncer middleware invariant unverifiable — Traefik API response empty/incomplete via container ${ct_name:-$TRAEFIK_CT} after 2 attempts (timeout on a large edge? curl image pull failed? API entrypoint disabled?)"
        else
            cs=$(echo "$api" | grep -o '"name":"crowdsec-check[^"]*"' | sort -u)
            cs_count=$(echo "$cs" | wc -l)
            if [ "$cs_count" -eq "$expected" ] \
                && echo "$cs" | grep -q 'crowdsec-check@file' \
                && echo "$cs" | grep -q 'crowdsec-check-assets@file'; then
                ok "Bouncer middlewares: $cs_count/expected $expected (crowdsec-check + crowdsec-check-assets present)"
            else
                bad "Bouncer middleware invariant broken — expected $expected (captcha key sets: $captcha_sets), got: ${cs:-none}"
            fi
        fi
    elif [ -n "$TRAEFIK_CT" ]; then
        warn "CROWDSEC_BOUNCER_ENABLED != true — skipping bouncer middleware invariant"
    fi

    # --- Captcha key health (siteverify probe). The bouncer plugin reads only
    # the boolean "success" of the provider response and logs failures at Debug
    # level: a revoked secret turns every captcha remediation into an
    # unresolvable user-facing loop with zero production-log footprint.
    # siteverify's error-codes tell the cases apart (dummy token probe):
    # invalid-input-response / timeout-or-duplicate -> secret alive;
    # invalid-input-secret / missing-input-secret -> secret DEAD; anything
    # else (5xx, 429, HTML) is unverifiable. Secrets travel via stdin and
    # stay out of awk -v arguments alike — nothing secret in argv.
    if [ -f config/crowdsec/captcha_keys.csv ] && command -v curl >/dev/null 2>&1; then
        while IFS="$(printf '\t')" read -r cprov csecret cdomains; do
            [ -n "$cprov" ] || continue
            case "$cprov" in
                turnstile) curl_url=https://challenges.cloudflare.com/turnstile/v0/siteverify ;;
                hcaptcha)  curl_url=https://api.hcaptcha.com/siteverify ;;
                recaptcha) curl_url=https://www.google.com/recaptcha/api/siteverify ;;
            esac
            cresp=$(printf 'secret=%s&response=audit-dummy-probe' "$csecret" | curl -s --max-time 15 --data-binary @- "$curl_url" 2>/dev/null || true)
            case "$cresp" in
                *invalid-input-secret*|*missing-input-secret*) bad "Captcha key set DEAD (provider: $cprov, domains: $cdomains) — captcha remediation there is an unresolvable loop for users; update the secret in config/crowdsec/captcha_keys.csv" ;;
                *invalid-input-response*|*invalid-or-already-seen-response*|*timeout-or-duplicate*) ok "Captcha key set alive (provider: $cprov, domains: $cdomains)" ;;
                *) warn "Captcha key set unverifiable (provider: $cprov, domains: $cdomains) — unexpected siteverify response (unreachable, 5xx, rate limit?)" ;;
            esac
        done <<EOF
$(awk -F, '
    # Strip the CRLF carriage return on the RECORD itself: sub() on a copy of
    # the line would leave $4 carrying the \r and poison the probe secret.
    { sub(/\r$/, "") }
    {
        dom = $1; prov = tolower($2); sec = $4
        gsub(/^[ \t]+|[ \t]+$/, "", dom); gsub(/^[ \t]+|[ \t]+$/, "", prov); gsub(/^[ \t]+|[ \t]+$/, "", sec)
    }
    $0 !~ /^[ \t]*#/ && dom != "" && (prov == "turnstile" || prov == "recaptcha" || prov == "hcaptcha") && sec != "" {
        key = prov SUBSEP sec
        if (!(key in seen)) { order[++n] = key; seen[key] = 1 }
        domains[key] = domains[key] (domains[key] ? ", " : "") dom
    }
    END {
        for (i = 1; i <= n; i++) {
            split(order[i], parts, SUBSEP)
            print parts[1] "\t" parts[2] "\t" domains[order[i]]
        }
    }
' config/crowdsec/captcha_keys.csv)
EOF
    fi

    # --- CrowdSec bouncers registered (presence check; watchdog checks staleness)
    cs_container=$(docker ps --format '{{.Names}}' 2>/dev/null | grep 'crowdsec' | grep -Ev 'db|web-ui|exporter' | head -1)
    if [ -n "$cs_container" ]; then
        missing=""
        for b in traefik-bouncer firewall-bouncer; do
            docker exec "$cs_container" cscli bouncers list -o raw 2>/dev/null | grep -q "^$b" || missing="$missing $b"
        done
        if [ -z "$missing" ]; then
            ok "CrowdSec bouncers registered: traefik-bouncer, firewall-bouncer"
        else
            bad "CrowdSec bouncers missing:$missing"
        fi
    fi

    # --- Bouncer pinned IPs vs live containers (drift = silent L7 fail-open:
    # the plugin keeps talking to recreated-away container IPs while the
    # healthcheck stays green. The watchdog alerts on it; the audit must
    # FAIL on it too — incident 2026-12-23, drift unnoticed by the audit).
    if [ -f .env ] && grep -q '^CROWDSEC_BOUNCER_ENABLED=true' .env \
        && [ -f config/traefik/dynamic-config/routers-generated.yaml ]; then
        crowdsec_ct=$(docker ps -q --filter "label=com.docker.compose.service=crowdsec" 2>/dev/null | head -n 1)
        redis_ct=$(docker ps -q --filter "label=com.docker.compose.service=redis" 2>/dev/null | head -n 1)
        drift=""
        pinned_summary=""
        for pair in "crowdsecLapiHost|$crowdsec_ct" "crowdsecAppsecHost|$crowdsec_ct" "redisCacheHost|$redis_ct"; do
            key=${pair%%|*}
            ct=${pair#*|}
            [ -z "$ct" ] && continue
            pinned=$(grep -m1 "$key:" config/traefik/dynamic-config/routers-generated.yaml 2>/dev/null | awk '{print $2}' | cut -d: -f1)
            [ -z "$pinned" ] && continue
            pinned_summary="$pinned_summary ${key#crowdsec}=$pinned"
            live_ips=$(docker inspect "$ct" --format '{{range .NetworkSettings.Networks}}{{.IPAddress}},{{end}}' 2>/dev/null)
            # Docker 29.x renders a missing IPAddress as the literal 'invalid
            # IP' — dropping those tokens avoids a false drift while the
            # container is starting; with no valid IP left there is nothing
            # meaningful to compare against.
            live_ips=$(echo "$live_ips" | sed 's/invalid IP,\?//g')
            if [ -z "$live_ips" ]; then
                info "Bouncer pinned-IP check: $ct has no IP yet (starting?) — skipped"
                continue
            fi
            case ",$live_ips" in
                *",$pinned,"*) : ;;
                *) drift="$drift $key=$pinned" ;;
            esac
        done
        if [ -n "$drift" ]; then
            bad "Config drift: bouncer pinned IPs not held by live containers:$drift — regenerate (make start) and reload the edge"
        else
            ok "Bouncer pinned IPs match live containers:$pinned_summary"
        fi
    fi
else
    info "Docker daemon not reachable — edge runtime invariants skipped"
fi

# -----------------------------------------------------------------------------
echo ""
echo "═══════════════ AUDIT SUMMARY ═══════════════"
echo -e "🟢 PASS: $PASS   🟡 WARN: $WARN   🔴 FAIL: $FAIL"
[ "$FAIL" -eq 0 ] || exit 1
exit 0
