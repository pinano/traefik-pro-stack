<div align="center">

<img src="config/dashboard/static/favicon.webp" alt="Traefik Pro Stack Mission Badge" width="220">

# Traefik Pro Stack

**Your web. Locked down, lit up, production-ready.**

*Traefik + CrowdSec + Anubis + Grafana · Full-stack anti-DDoS & anti-bot infrastructure for multi-domain Docker environments.*

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Traefik](https://img.shields.io/badge/Traefik-v3.x-informational?logo=traefikproxy)](https://doc.traefik.io/traefik/)
[![CrowdSec](https://img.shields.io/badge/CrowdSec-enabled-success?logo=crowdsec)](https://crowdsec.net)
[![Anubis](https://img.shields.io/badge/Anubis-Bot_Defense-8a2be2)](https://anubis.techaro.lol/docs/)
[![Grafana](https://img.shields.io/badge/Grafana-Observability-orange?logo=grafana)](https://grafana.com)
[![Prometheus](https://img.shields.io/badge/Prometheus-Metrics-e6522c?logo=prometheus)](https://prometheus.io)
[![Redis](https://img.shields.io/badge/Redis-Cache-dc382d?logo=redis)](https://redis.io)
[![Docker](https://img.shields.io/badge/Docker-Compose-blue?logo=docker)](https://docs.docker.com/compose/)

</div>

---

## Table of Contents

1. [What Is This?](#what-is-this)
2. [The 3 Layers of Protection](#the-3-layers-of-protection)
3. [Requirements](#requirements)
4. [Quick Start (3 Steps)](#quick-start-3-steps)
5. [What to Edit & What to Leave Alone](#what-to-edit--what-to-leave-alone)
6. [How It Works Inside](#how-it-works-inside)
7. [Advanced Configuration](#advanced-configuration)
8. [Day-to-Day Operation](#day-to-day-operation)
9. [Production Hardening](#production-hardening)
10. [TL;DR — Complete Reference](#tldr--complete-reference)
11. [License](#license)

### Documentation Map

| Document | For whom / when |
| :--- | :--- |
| [`README.md`](README.md) | Start here: what the stack is, setup, operation reference. |
| [`AGENTS.md`](AGENTS.md) | Deep architecture + change guidelines for assistants and operators. **Read before touching any file.** |
| [`docs/REPLICATE-NEW-HOST.md`](docs/REPLICATE-NEW-HOST.md) | Deploying the stack on a fresh host. |
| [`docs/UPGRADE-EXISTING-HOST.md`](docs/UPGRADE-EXISTING-HOST.md) | Zero-downtime upgrade of a pre-segmentation host. |
| [`docs/CANARY.md`](docs/CANARY.md) | Validating traefik/bouncer plugin upgrades on a disposable edge. |
| [`docs/SECURITY-AUDIT-CHECKLIST.md`](docs/SECURITY-AUDIT-CHECKLIST.md) | Quarterly security/performance audit methodology. |
| [`docs/LXC_DEBIAN_SETUP.md`](docs/LXC_DEBIAN_SETUP.md) | Host OS preparation (Debian/Proxmox LXC). |
| [`CHANGELOG.md`](CHANGELOG.md) | Release history (CalVer). |

---

## What Is This?

This is a **self-hosted, production-grade edge gateway** designed to protect multiple Docker web applications (and legacy host services) with zero manual configuration drift. Instead of maintaining static proxy configs by hand, you manage routing through a single CSV file and environment variables. The stack handles the rest: TLS certificates, DDoS mitigation, bot filtering, Web Application Firewall, observability, backups, and alerting.

**Core capabilities at a glance:**

- **Automatic TLS** with Let's Encrypt (or local self-signed certs for dev).
- **Intrusion Prevention + WAF** via CrowdSec (blocks bad IPs and inspects payloads for SQLi/XSS).
- **Bot Defense** via Anubis (cryptographic Proof-of-Work challenges that block scrapers but are invisible to humans).
- **Single Sign-On** admin dashboard that also protects Grafana, Dozzle, and CrowdSec UI.
- **Full observability** (logs, metrics, dashboards) via Grafana, Prometheus, and Loki.
- **Automated backups** to cloud storage (optional) via Backrest (Restic + Rclone).
- **Health watchdog** that alerts via Telegram when certificates, DNS, or services drift.

**Who is this for?** Anyone running multiple web apps (WordPress, Symfony, Zend, Flask, etc.) on a single server who wants security and resilience without becoming a full-time network engineer.

---

## The 3 Layers of Protection

When a visitor types `https://yourdomain.com`, the request passes through three defensive lines before touching your app:

```
Internet
    │
    ▼
┌─────────────────────────────────────┐
│  Layer 1 — Edge (Traefik + CrowdSec)│
│  TLS, rate limits, IP bans, WAF     │
└─────────────────────────────────────┘
    │
    ▼
┌─────────────────────────────────────┐
│  Layer 2 — Bot Defense (Anubis)     │
│  Proof-of-Work challenge for bots   │
└─────────────────────────────────────┘
    │
    ▼
┌─────────────────────────────────────┐
│  Layer 3 — Your Application         │
│  WordPress, Symfony, Flask, etc.    │
└─────────────────────────────────────┘
```

**Fail-open by design:** If CrowdSec, the WAF, or Redis goes down, traffic is allowed through. The stack prioritizes availability over security during failures. You can switch to fail-closed in `traefik.yaml.template` if your threat model requires it.

---

## Requirements

- **Linux** host (Debian 12+, Ubuntu LTS, or Proxmox LXC).
- **Docker Engine ≥ 24.0** + Docker Compose v2 plugin.
- **Python 3.8+** with `venv` and `pip`.
- **Ports 80 and 443** free on the host.
- A **domain name** pointing to your server (for Let's Encrypt).

---

## Local Development (Single Command)

If you are developing locally on your machine, simply run:

```bash
make start
```

> **Prerequisite (local only)**: local TLS certificates are generated with [`mkcert`](https://github.com/FiloSottile/mkcert), which must be installed on the host. If it is missing and no local certificates exist yet, `make start` aborts with install instructions before booting anything: `sudo apt install mkcert libnss3-tools` (Debian/Ubuntu) · `sudo dnf install mkcert` (Fedora) · `sudo pacman -S mkcert` (Arch) · `brew install mkcert` (macOS). Run `mkcert -install` once afterwards to trust the local CA.

If `.env` does not exist, `make start` automatically triggers the setup wizard:
1. Select **`local`** environment (press Enter).
2. Set your core domain (`localhost` by default) and dashboard admin credentials.
3. The wizard automatically configures a streamlined environment:
   - **Heavy services disabled**: CrowdSec, Grafana/Loki/Prometheus, Watchdog, Backrest, phpMyAdmin, and Filebrowser are turned off.
   - **Local SSL**: Generates self-signed / mkcert certificates for `*.localhost`.
   - **Instant boot**: Boots only the lightweight edge proxy, dashboard, and redis.
4. Access your dashboard immediately at: `https://dashboard.localhost/`

---

## Production / Staging Setup (3 Steps)

### Step 1: Initialize

```bash
make init
```

This creates a Python virtual environment, installs dependencies, and launches an interactive wizard that generates your `.env` file from the template. Choose `staging` or `production`.

### Step 2: Configure

Edit `.env` and set at least these:

```bash
nano .env
```

- `DOMAIN` — your root domain (e.g., `company.com`).
- `TRAEFIK_ACME_EMAIL` — valid email for Let's Encrypt alerts.
- `TRAEFIK_ACME_ENV_TYPE` — keep `staging` until everything works, then switch to `production`.

Edit `config/domains.csv` to define your routing:

```bash
nano config/domains.csv
```

```csv
# domain, redirection, service_name, anubis_subdomain, rate, burst, concurrency
company.com, , landing-web, , , ,
www.company.com, company.com, redirect, , , ,
crm.company.com, , crm-app, auth, 40, 80, 20
old-brand.com, https://company.com, redirect, , , ,
```

For redirect-only domains without a backend container, use `redirect`. This binds the router to Traefik's internal `ping@internal` service, avoiding missing-container warnings. (`noop`, `none` and `ping` still work in hand-edited CSVs for backward compatibility but are deprecated — the Dashboard rejects them.)

### Step 3: Launch

```bash
make start
```

The startup runs in 6 phases:

1. **Env sync** — merges new variables from `.env.dist` without overwriting your settings.
2. **Credential sync** — auto-generates secrets (dashboard key, Redis password, CrowdSec API key, etc.).
3. **Asset prep** — compiles templates, generates dynamic Traefik configs, and prepares Anubis assets.
4. **Network prep** — creates Docker networks and probes for host Apache.
5. **Security boot** — starts CrowdSec, PostgreSQL, and Redis first; waits until healthy before starting Traefik.
6. **Full deployment** — launches all remaining services and auto-configures Grafana Telegram alerts.

Check health:

```bash
make health
```

---

## What to Edit & What to Leave Alone

| ✅ Safe to edit | ❌ Never edit directly |
| ---------------- | ---------------------- |
| `.env` | `traefik-generated.yaml` |
| `config/domains.csv` | `docker-compose-anubis-generated.yaml` |
| `config/traefik/traefik.yaml.template` | `config/traefik/dynamic-config/*.yaml` |
| `config/crowdsec/acquis-base.yaml` | `config/crowdsec/acquis.yaml` |
| `config/crowdsec/profiles-base.yaml` | `config/crowdsec/profiles.yaml` |
| `config/anubis/botPolicy.yaml` | `config/anubis/botPolicy-generated.yaml` |

> **Golden rule:** Any file with "generated" in its name or inside `dynamic-config/` is overwritten on every `make start`. Change the **template or generator** instead.

---

## How It Works Inside

### Networks

Docker networks segment the stack by trust level. The edge compose
(`docker-compose-edge.yaml`) only references the **global** networks below, so
it stays identical across hosts — adding an app never requires editing it.

| Network | Internal | Who's on it |
| --------- | --------- | ------------- |
| `traefik` | no | Edge plane: Traefik, Dashboard (SSO), CrowdSec, error-pages, watchdog |
| `admin` | no | Privileged panels: Dozzle, phpMyAdmin, FileBrowser, Backrest, Grafana, CrowdSec Web UI |
| `observability` | no | Telemetry: Prometheus, Loki, Alloy, postgres-exporter, redis-exporter |
| `socket-proxy` | yes | Read-only Docker API proxy (Traefik, CrowdSec, Alloy) |
| `socket-proxy-dashboard` | yes | Read/Write Docker API proxy (Dashboard soft-restart) |
| `anubis` | yes | Anubis + Redis/Valkey |
| `crowdsec` | yes | CrowdSec + PostgreSQL |
| `<project>_app` | no | One private network per app project (created by the app's own compose) |

**Per-app networks (`<project>_app`).** Every app project declares its own
private network named `app` in its `docker-compose.yml`; Docker names it
`<project>_app` after the app's own compose project name (e.g. `client-a_app`).
Apps never share a
network between themselves — the only thing they have in common is that
Traefik joins each of their networks. Traefik attaches to them via a live
`docker network connect` performed by `scripts/ensure-networks.sh`
(idempotent, no downtime), which runs on every start/update/restart cycle.

**Adding an app** requires no changes to any versioned edge file:

1. Deploy the app with the convention: key `app` in its compose `networks`
   (and a `traefik.enable=true` label, as usual).
2. Register the domain in the Dashboard (domain manager) and hit *Apply* —
   the apply flow regenerates the config **and** wires Traefik into the new
   `<project>_app` network automatically.

Legacy names `anubis-backend` / `crowdsec-backend` were renamed to `anubis` /
`crowdsec`; `ensure-networks.sh` removes the old networks once they are empty.

### Configuration Generation

```
config/domains.csv + running containers
      │
      ▼
generate-config.py
      │
      ▼
config/traefik/dynamic-config/*.yaml
      │
      ▼ (hot reload)
   Traefik
```

If you need a custom middleware or router that isn't driven by `config/domains.csv`, add it as a **Docker label** on the container or as a new template in `generate-config.py`.

### Startup Sequence

The startup is **idempotent** — running it multiple times does minimal work and never recreates healthy containers unnecessarily.

### Middleware Chain (Security Order)

```
Request → [Redirect Regex] → (301/302 if matched)
       → [UA Blacklist Router] → (403 if matched)
       → [CrowdSec Bouncer] → (403 / CAPTCHA if banned)
       → [Buffering] → [Security Headers] → [Error Pages (502-504)]
       → [Rate Limiter] → [Concurrency Limiter] → [Retry]
       → [ForwardAuth / Anubis] → (PoW challenge)
       → [Compression] → Backend
```

The UA Blacklist is a separate high-priority router, not part of the middleware chain. To change this order, modify `generate-config.py`.

**No unauthenticated `@docker` bypasses:** Service-only containers with `traefik.enable=true` (both internal admin tools and external app containers routed via `config/domains.csv`) have their Traefik auto-generated routers isolated to an unreachable loopback-only `disabled` entrypoint (`asDefault: true`) with an unmatchable `defaultRule`, and `websecure` enforces TLS by default. All public traffic is forced through the generated routers and middleware chain above.

### Automatic Maintenance & Fallback Pages

The stack runs an always-on lightweight Nginx container (`error-pages` in `docker-compose-edge.yaml`) serving `config/maintenance/index.html` via `config/maintenance/default.conf` (with `Retry-After: 300`, `Cache-Control: no-store, no-cache, must-revalidate`, and a loopback-only healthcheck at `127.0.0.1:8080/healthz`).

- **When it activates automatically**:
  - **Stopped, removed, or unstarted Docker container**: when a backend container disappears, Traefik unloads its primary `router-*` and the per-domain `fallback-*` router (`priority: 1`) automatically takes over, returning HTTP `503 Service Unavailable` with the domain's valid TLS certificate, CrowdSec checks, security headers, and rate limits instead of Traefik's bare `404 page not found`.
  - **Unreachable or timed-out backend (`502`, `503`, `504`)**: on active routers for real backends, the `error-pages` middleware intercepts `502 Bad Gateway`, `503 Service Unavailable`, and `504 Gateway Timeout` responses (including legacy Apache backends) while preserving the original `5xx` status code. *(Note: an application's own `503`, such as WordPress `.maintenance`, is also rendered through this template.)*
- **What passes through untouched**: application `404` and `500` responses, auth/security status codes (`401`, `403`, `429`), redirect-only routers, `media-stream-*` routers, and Dozzle SSE streams.
- **Customizing the maintenance page**: `config/maintenance/index.html.dist` is the tracked default template. On startup, if `config/maintenance/index.html` does not exist, it is seeded automatically from `.dist` and **never overwritten** afterwards (`config/maintenance/index.html` is gitignored). Edit `config/maintenance/index.html` at any time — Nginx serves it via directory mount with immediate hot-reload; delete it to revert to `.dist`.
- **Global maintenance mode**: `make maintenance-on` / `make maintenance-off` (`docker-compose-maintenance.yaml`, `priority: 999999`) reuses the same `config/maintenance/index.html` template to put all public domains into maintenance at once while keeping the Dashboard accessible.

### Docker Socket Isolation

Services that need Docker metadata connect through a **read-only proxy** (`docker-socket-proxy`) instead of mounting `/var/run/docker.sock` directly. The Dashboard uses a **dedicated proxy** (`docker-socket-proxy-dashboard`) on its own isolated network (`socket-proxy-dashboard`) with minimal write permissions (exec, create, delete) needed for soft restarts, while keeping dangerous operations (build, images, volumes, swarm) blocked.

---

## Advanced Configuration

### Environment Variables

Key variables that affect operation:

| Variable | Default | What it controls |
| ---------- | --------- | ------------------ |
| `DOMAIN` | `mydomain.com` | Root domain for dashboard and alerts |
| `TRAEFIK_ACME_ENV_TYPE` | `staging` | `staging` (test certs), `production` (real certs), `local` (self-signed) |
| `TRAEFIK_ACME_EMAIL` | — | Let's Encrypt notification email |
| `CROWDSEC_ENABLED` | `true` | Master switch for the firewall |
| `CROWDSEC_BOUNCER_ENABLED` | `false` | In-traefik bouncer plugin. `false` = enforce only via host firewall bouncer + LAPI/UI. Set `true` only after the first boot is stable: the generator pins LAPI/Redis to container IPs resolved at generation time — regenerate config after recreating crowdsec/redis |
| `CROWDSEC_APPSEC_ENABLED` | `true` | Layer-7 WAF (payload inspection) |
| `ANUBIS_DIFFICULTY` | `3` | PoW difficulty: 1-2 (instant), 3-4 (recommended), 5 (aggressive) |
| `TRAEFIK_GLOBAL_RATE_AVG` | `60` | Requests/second per IP |
| `TRAEFIK_GLOBAL_RATE_BURST` | `120` | Burst bucket per IP |
| `TRAEFIK_GLOBAL_CONCURRENCY` | `25` | Max concurrent connections per IP |
| `TRAEFIK_TIMEOUT_ACTIVE` | `60` | Request timeout (seconds) |
| `TRAEFIK_TIMEOUT_IDLE` | `90` | Keep-alive timeout (seconds) |
| `TRAEFIK_HSTS_MAX_AGE` | `31536000` | HSTS header lifetime (seconds). **Test with 300 first!** |
| `TRAEFIK_MAX_REQUEST_BODY_BYTES` | `52428800` | Max body size (50 MB) |
| `TRAEFIK_MAX_RESPONSE_BODY_BYTES` | `52428800` | Max response size (50 MB) |
| `TRAEFIK_MAX_CONNS_PER_HOST` | `500` | Hard limit of connections to a single backend |
| `PROMETHEUS_RETENTION_DAYS` | `15` | Metrics history on disk |
| `PROMETHEUS_MEM_LIMIT` | `1G` | Prometheus RAM cap |
| `BACKREST_ENABLED` | `true` | Toggle cloud backups |

Secrets (`DASHBOARD_SECRET_KEY`, `REDIS_PASSWORD`, `CROWDSEC_LAPI_KEY`, `PROMETHEUS_REMOTE_WRITE_TOKEN`, etc.) are **auto-generated on first start** — do not create them manually.

### CrowdSec AppSec WAF

When `CROWDSEC_APPSEC_ENABLED=true`, the Traefik bouncer forwards request bodies to CrowdSec's AppSec listener on port `7422`. The Coraza engine inspects them against OWASP CRS rulesets. Matches result in immediate `403` + IP ban. The WAF is **fail-open**: if AppSec crashes, traffic continues.

### Custom Rate-Limit Flood Scenario

The `traefik-flood-429` scenario bridges a gap: Traefik's rate limiter returns `429`, but doesn't ban the IP. CrowdSec monitors logs for `429` responses. If an IP accumulates 50+ `429`s faster than 1 per second, it triggers a 24-hour ban.

Toggle with `CROWDSEC_RATE_LIMIT_BAN_ENABLE=true/false`.

### CAPTCHA Remediation

HTTP behavioral alerts (scanning, brute force) can trigger CAPTCHA challenges instead of bans. Register provider keys (Turnstile, hCaptcha, reCAPTCHA) in `config/crowdsec/captcha_keys.csv`. The Dashboard UI validates formats and tests keys online before saving.

> ⚠️ **Important:** Every domain using CAPTCHA must be added to your provider's widget configuration (e.g., Cloudflare Turnstile site settings). Otherwise the CAPTCHA fails to load and users are permanently blocked.

---

## Day-to-Day Operation

```bash
make start            # Full boot sequence
make stop             # Graceful shutdown
make restart          # Full stop + start
make restart traefik  # Restart single service
make logs traefik     # Follow logs
make shell crowdsec   # Open shell in container
make validate         # Check .env for errors
make health           # Run diagnostics
make crowdsec-decisions      # List active bans
make crowdsec-unban 1.2.3.4  # Unban an IP
make crowdsec-whitelist      # Manage IP whitelist (config/crowdsec/whitelist.csv)
make crowdsec-db-stats       # Database size & connections
make crowdsec-db-shell       # Interactive psql
make certs-info            # Certificate status
make check-updates         # Check for image updates
make upgrade-postgres      # Upgrade PostgreSQL (no arg: migrates to the tag in the compose file)
make help                  # Full command list
```

### Upgrading images (mandatory workflow)

**The edge (Traefik + bouncer plugin) — never restart production blindly.** Two
edge-image eras exist:

- *Official image (yaegi)*: a bad Traefik ↔ plugin combination deadlocks the
  whole edge. Bump the compose tag / plugin version, then:
  `make canary && make canary-test` → `make canary-down` → `make restart traefik`
  only after CANARY PASSED.
- *Compiled edge (`traefik-build/`, no yaegi)*: version pins live in
  `traefik-build/versions.conf` (policy: CVE-driven or every 2-3 months).
  Bump → push → wait for the `build-traefik` workflow green (it smoke-gates both
  architectures before publishing) → validate the CI artifact on the canary
  (`CANARY_IMAGE=ghcr.io/<owner>/traefik-compiled:<tag> make canary`) → swap via
  `TRAEFIK_IMAGE` in `.env` + `make start` + `make audit`.

**Auxiliary images (everything but the edge):**

```bash
make check-updates              # 1. discover newer image tags
# 2. bump the tag in the compose file
make canary && make canary-test # 3. prove risky combos on the canary edge
make canary-down                # 4. clean up
make restart traefik            # 5. deploy to production only after canary passed
```

**Codebase releases are a separate cycle**: `make release` (VERSION + CHANGELOG
+ tag) → `git push origin main --tags` → other hosts adopt with `make update`
(fetch + checkout the highest tag + interactive rebuild — never `git pull`).

See [docs/CANARY.md](docs/CANARY.md) and
[traefik-build/README.md](traefik-build/README.md). Deploying the whole stack on
a **new host**: [docs/REPLICATE-NEW-HOST.md](docs/REPLICATE-NEW-HOST.md).
Upgrading an **existing pre-segmentation host**:
[docs/UPGRADE-EXISTING-HOST.md](docs/UPGRADE-EXISTING-HOST.md).

### Troubleshooting

**Certificates not issuing?**

- Verify DNS A records point to the server.
- Check `TRAEFIK_ACME_ENV_TYPE` is not `local` if you need real certs.
- Ensure ports 80 and 443 are open to the internet.

**Dashboard soft restart not working?**

- Verify `docker-socket-proxy-dashboard` is healthy.
- Check Dashboard logs: `make logs dashboard`.

**CrowdSec blocking legitimate traffic?**

- Add IPs from the Dashboard (**IP Whitelist** card) or via `make crowdsec-whitelist add <ip|cidr>`, stored in `config/crowdsec/whitelist.csv` (legacy read-only `CROWDSEC_WHITELIST_IPS` in `.env` is also honored).
- Disable `CROWDSEC_RATE_LIMIT_BAN_ENABLE` if AJAX-heavy apps trigger false positives.

**High memory usage?**

- Reduce `PROMETHEUS_RETENTION_DAYS` or increase `PROMETHEUS_MEM_LIMIT`.
- Check Valkey memory: `make shell redis` then `redis-cli INFO memory`.

---

## Production Hardening

On Debian / Proxmox hosts, apply these **outside Docker** for maximum resilience.

### Kernel Tuning (`sysctl`)

Create `/etc/sysctl.d/99-traefik-anti-ddos.conf`:

```ini
net.core.rmem_max = 7500000
net.core.wmem_max = 7500000
net.core.netdev_max_backlog = 10000
net.ipv4.tcp_max_syn_backlog = 8192
net.ipv4.tcp_tw_reuse = 1
net.ipv4.tcp_fin_timeout = 15
net.ipv4.tcp_keepalive_time = 60
net.netfilter.nf_conntrack_max = 262144
vm.overcommit_memory = 1
```

Reload: `sysctl --system`

### Host Resources

**File descriptors:** The default 1024 limit is exhausted under traffic spikes.

```bash
echo 'DefaultLimitNOFILE=65536' | sudo tee -a /etc/systemd/system.conf /etc/systemd/user.conf
sudo systemctl daemon-reexec
```

**Swap:** Causes unpredictable latency for proxies and in-memory DBs.

```bash
sudo swapoff -a
# Comment out swap entries in /etc/fstab
```

**Docker Live-Restore:** Survives daemon restarts without killing containers.

```json
// /etc/docker/daemon.json
{ "live-restore": true }
```

**Docker Socket Post-Restore Handler:** When `live-restore: true` is enabled, restarting or upgrading Docker recreates `/var/run/docker.sock` with a new inode. Running containers mounting the socket (Watchdog, socket proxies) hold a stale descriptor and produce connection errors. A systemd drop-in override automatically refreshes these socket-dependent containers without interrupting web traffic:

```bash
sudo mkdir -p /etc/systemd/system/docker.service.d
sudo tee /etc/systemd/system/docker.service.d/restart-socket-proxies.conf > /dev/null <<'EOF'
[Service]
ExecStartPost=-/bin/sh -c 'sleep 2; /usr/bin/docker ps -q --filter "volume=/var/run/docker.sock" | xargs -r /usr/bin/docker restart'
EOF
sudo systemctl daemon-reload
```

### CrowdSec Firewall Bouncer (Host-Level)

The Traefik plugin blocks at Layer 7 (HTTP) — malicious packets still reach the proxy. For maximum DDoS efficiency, install the host-level bouncer. It drops packets at **netfilter** *before* they touch Docker.

CrowdSec packages are not in the default Debian repositories. Add their APT repository first (use `bookworm` for Debian 13 Trixie):

```bash
# Add CrowdSec repository
curl -s https://packagecloud.io/install/repositories/crowdsec/crowdsec/script.deb.sh | sudo bash

# If the script fails on Debian 13 (Trixie), force the Bookworm codename:
# sudo sed -i 's/trixie/bookworm/g' /etc/apt/sources.list.d/crowdsec.list

sudo apt update
sudo apt install crowdsec-firewall-bouncer-nftables
```

After installation, configure the bouncer to connect to the CrowdSec LAPI running inside Docker. The LAPI is exposed on `127.0.0.1:8090` for this purpose:

```bash
# 1. Find your CrowdSec container name (it follows the pattern <PROJECT_NAME>-crowdsec-1)
CROWDSEC_CONTAINER=$(docker ps --filter "label=com.docker.compose.service=crowdsec" --format '{{.Names}}' | head -n1)

# 2. Generate a bouncer API key inside the CrowdSec container
API_KEY=$(docker exec "$CROWDSEC_CONTAINER" cscli bouncers add firewall-bouncer -o raw)

# 3. Update the bouncer configuration
sudo tee /etc/crowdsec/bouncers/crowdsec-firewall-bouncer.yaml > /dev/null <<EOF
mode: nftables
pid_dir: /var/run/
update_frequency: 10s
daemonize: true
log_mode: file
log_dir: /var/log/
log_level: info
api_url: http://127.0.0.1:8090
api_key: ${API_KEY}
EOF

# 4. Enable and start the service
sudo systemctl enable crowdsec-firewall-bouncer
sudo systemctl start crowdsec-firewall-bouncer
```

### Automated Hardening Check

`make start` runs a pre-flight check on Linux hosts that verifies sysctls, the firewall bouncer, file descriptor limits, swap, Docker live-restore, Docker socket post-restore drop-in, and `vm.overcommit_memory`. It warns if anything is missing but **never blocks** startup.

---

## TL;DR — Complete Reference

### Full Environment Variable Table

| Variable | Scope | Default | Description |
| :--- | :--- | :--- | :--- |
| `DOMAIN` | General | `mydomain.com` | Primary root domain. |
| `TZ` | General | `Europe/Madrid` | Server timezone. |
| `PROJECT_NAME` | General | `stack` | Compose project prefix. |
| `ANUBIS_DIFFICULTY` | Anubis | `3` | PoW difficulty (1-5). |
| `ANUBIS_CPU_LIMIT` | Anubis | `0.5` | CPU limit per Anubis instance. |
| `ANUBIS_MEM_LIMIT` | Anubis | `256M` | Memory limit per Anubis instance (≥ 256M recommended in production). |
| `CROWDSEC_ENABLED` | CrowdSec | `true` | Master firewall switch. |
| `CROWDSEC_BOUNCER_ENABLED` | CrowdSec | `false` | Traefik bouncer plugin toggle. `false` keeps LAPI/UI/firewall-bouncer running without the in-traefik plugin (default; enable after first stable boot). |
| `CROWDSEC_UPDATE_INTERVAL` | CrowdSec | `15` | LAPI decision refresh interval (seconds). |
| `CROWDSEC_ENROLLMENT_KEY` | CrowdSec | — | CrowdSec Console enrollment key. |
| `CROWDSEC_APPSEC_ENABLED` | CrowdSec | `true` | WAF payload inspector toggle. |
| `CROWDSEC_COLLECTIONS` | CrowdSec | — | Space-separated hub collections. |
| `CROWDSEC_WHITELIST_IPS` | CrowdSec | — | Comma-separated IPs/CIDRs (read-only `.env` fallback; prefer Dashboard / `whitelist.csv`). |
| `CROWDSEC_CAPTCHA_GRACE_PERIOD` | CrowdSec | `3600` | Seconds after CAPTCHA solve before re-challenge. |
| `CROWDSEC_RATE_LIMIT_BAN_ENABLE` | CrowdSec | `true` | Toggle `traefik-flood-429` ban scenario. |
| `TRAEFIK_LISTEN_IP` | Traefik | `0.0.0.0` | Bind address for ports 80/443. |
| `TRAEFIK_GLOBAL_RATE_AVG` | Traefik | `60` | Rate limit average (req/s per IP). |
| `TRAEFIK_GLOBAL_RATE_BURST` | Traefik | `120` | Rate limit burst bucket. |
| `TRAEFIK_GLOBAL_CONCURRENCY` | Traefik | `25` | Max concurrent requests per IP. |
| `TRAEFIK_TIMEOUT_ACTIVE` | Traefik | `60` | Active read/write timeout (seconds). |
| `TRAEFIK_TIMEOUT_IDLE` | Traefik | `90` | Idle connection timeout (seconds). |
| `TRAEFIK_MAX_REQUEST_BODY_BYTES` | Traefik | `52428800` | Max request body buffer (bytes). |
| `TRAEFIK_MAX_RESPONSE_BODY_BYTES` | Traefik | `52428800` | Max response body buffer (bytes). |
| `TRAEFIK_MAX_CONNS_PER_HOST` | Traefik | `500` | Max connections to a single backend. |
| `TRAEFIK_BLOCKED_PATHS` | Traefik | — | Comma-separated exact paths or regex patterns to block globally (matched via `PathRegexp`). |
| `TRAEFIK_BAD_USER_AGENTS` | Traefik | — | Comma-separated UA regex patterns to drop. |
| `TRAEFIK_TRUSTED_IPS` | Traefik | — | Trusted reverse proxy/CDN IPs/CIDRs. |
| `TRAEFIK_ACCESS_LOG_BUFFER` | Traefik | `1000` | In-memory log buffer size. |
| `TRAEFIK_LOG_LEVEL` | Traefik | `INFO` | Traefik log verbosity. |
| `TRAEFIK_HSTS_MAX_AGE` | Traefik | `31536000` | HSTS lifetime (seconds). **Test low first!** |
| `TRAEFIK_FRAME_ANCESTORS` | Traefik | — | Allowed iframe parent domains. |
| `TRAEFIK_ACME_EMAIL` | Traefik | — | Let's Encrypt contact email. |
| `TRAEFIK_ACME_ENV_TYPE` | Traefik | `staging` | `production`, `staging`, or `local`. |
| `TRAEFIK_TLS_BATCH_SIZE` | Traefik | `30` | Max domains per ACME request. |
| `WATCHDOG_TELEGRAM_BOT_TOKEN` | Watchdog | — | Telegram bot token for alerts. |
| `WATCHDOG_ENABLED` | Watchdog | `true` | Master switch for the watchdog container (`false` in local dev). |
| `WATCHDOG_TELEGRAM_RECIPIENT_ID` | Watchdog | — | Telegram chat/group ID. |
| `WATCHDOG_CERT_DAYS_WARNING` | Watchdog | `10` | Cert expiry warning threshold (days). |
| `WATCHDOG_DNS_CHECK_INTERVAL` | Watchdog | `21600` | DNS check interval (seconds). |
| `WATCHDOG_CROWDSEC_CHECK_INTERVAL` | Watchdog | `300` | CrowdSec health check interval. |
| `WATCHDOG_SYSTEM_CHECK_INTERVAL` | Watchdog | `300` | Host resource check interval. |
| `WATCHDOG_TRAEFIK_CHECK_INTERVAL` | Watchdog | `300` | Traefik config-drift check interval. |
| `WATCHDOG_TRAEFIK_UNHEALTHY_THRESHOLD` | Watchdog | `3` | Consecutive unhealthy healthchecks before the watchdog auto-restarts Traefik. |
| `WATCHDOG_TRAEFIK_RESTART_COOLDOWN` | Watchdog | `3600` | Minimum seconds between watchdog Traefik auto-restarts. |
| `WATCHDOG_ALERT_REPEAT_HOURS` | Watchdog | `24` | Alert dedup window: a persistent condition alerts once and re-reminds at this interval; a single recovery notice is sent when it clears. |
| `PROMETHEUS_RETENTION_DAYS` | Telemetry | `15` | Metrics retention. |
| `PROMETHEUS_MEM_LIMIT` | Telemetry | `1G` | Prometheus RAM limit. |
| `PROMETHEUS_REMOTE_WRITE_TOKEN` | Telemetry | (auto) | Bearer token for Alloy → Prometheus auth. |
| `GRAFANA_AUTH_PROXY_WHITELIST` | Telemetry | — | IPs/CIDRs allowed for Auth Proxy. |
| `DASHBOARD_SUBDOMAIN` | Dashboard | `dashboard` | Admin UI subdomain. |
| `DASHBOARD_ANUBIS_SUBDOMAIN` | Dashboard | — | PoW-protect the login page (optional). |
| `DASHBOARD_ADMIN_USER` | Dashboard | `admin` | SSO username. |
| `DASHBOARD_ADMIN_PASSWORD` | Dashboard | `password` | SSO password. **Change before production!** |
| `BACKREST_ENABLED` | Backups | `true` | Toggle Backrest service. |
| `BACKREST_PROJECTS_DIR` | Backups | `/opt/docker` | Parent directory of Docker projects. |
| `BACKREST_DB_DUMPS_DIR` | Backups | `/var/backups/incoming` | Incoming SQL dump directory. |

### System-Managed Variables (Auto-Generated)

Never edit these manually in `.env`:

- `TRAEFIK_CERT_RESOLVER`
- `DASHBOARD_APP_PATH_HOST`
- `DASHBOARD_SECRET_KEY`
- `CROWDSEC_WEB_UI_PASSWORD`
- `CROWDSEC_DB_PASSWORD`
- `CROWDSEC_LAPI_KEY`
- `REDIS_PASSWORD`
- `ANUBIS_REDIS_PRIVATE_KEY`
- `PROMETHEUS_REMOTE_WRITE_TOKEN`
- `TRAEFIK_DASHBOARD_AUTH`
- `DOZZLE_DASHBOARD_AUTH`

### Generated Files (Do Not Edit)

- `config/traefik/dynamic-config/*`
- `config/traefik/traefik-generated.yaml`
- `config/crowdsec/acquis.yaml`
- `config/crowdsec/profiles.yaml`
- `docker-compose-anubis-generated.yaml`

### Repository Layout

```
.
├── .env.dist                          # Environment template
├── .env                               # Local config (git-ignored)
├── Makefile                           # Command wrapper
├── VERSION                            # CalVer release tag
│
├── scripts/
│   ├── init.d/                        # Startup phases (00-06)
│   ├── generate-config.py             # Dynamic config compiler
│   ├── start.sh                       # Orchestrator
│   ├── restart-internal.sh            # Dashboard soft-restart trigger
│   ├── compose-files.sh               # Active compose file list builder
│   └── ...
│
├── config/
│   ├── domains.csv.dist               # Domain inventory sample template
│   ├── domains.csv                    # Active domains (git-ignored)
│   ├── traefik/                       # Static templates + generated configs
│   ├── crowdsec/                      # Base templates + generated configs
│   ├── anubis/                        # Bot policy + challenge assets
│   ├── dashboard/                     # Flask SSO admin UI
│   ├── grafana/                       # Dashboards & provisioning
│   ├── loki/                          # Log storage config
│   ├── prometheus/                    # Scrape configs & alert rules
│   ├── valkey/                        # Cache config templates
│   ├── alloy/                         # Collector pipeline config
│   ├── maintenance/                   # Maintenance / fallback HTML & Nginx config
│   └── watchdog/                      # Health monitor scripts
│
├── docker-compose-edge.yaml           # Traefik + Error Pages (per-domain 503 fallback)
├── docker-compose-security.yaml       # CrowdSec, PostgreSQL, Redis, Socket Proxy
├── docker-compose-observability.yaml  # Grafana, Loki, Alloy, Prometheus, Redis Exporter
├── docker-compose-dashboard.yaml      # Dashboard, Dozzle, Dashboard Socket Proxy
├── docker-compose-watchdog.yaml       # Watchdog (SSL, DNS, CrowdSec monitor)
├── docker-compose-anubis-base.yaml    # Anubis base template
├── docker-compose-anubis-assets.yaml  # Anubis asset server
├── docker-compose-anubis-generated.yaml # Anubis instances (auto-generated)
├── docker-compose-backrest.yaml       # Backups (optional)
├── docker-compose-phpmyadmin.yaml     # phpMyAdmin (optional)
├── docker-compose-filebrowser.yaml    # Filebrowser (optional)
├── docker-compose-apache-logs.yaml    # Host Apache log shipping
└── docker-compose-maintenance.yaml    # Global 503 fallback
```

### Port Allocations

| Service | Internal Port | External Port | Network | Notes |
| :--- | :--- | :--- | :--- | :--- |
| `traefik` | `80`, `443` | `80`, `443` (TCP/UDP) | `traefik` / Host | Public HTTP/HTTPS/HTTP-3 boundary |
| `traefik-api` | `8080` | None | `traefik` | Internal API & dashboard |
| `dashboard` | `5000` | None | `traefik` | Flask admin + SSO auth-check |
| `crowdsec-lapi` | `8080` | `127.0.0.1:8090` | `traefik` | CrowdSec Local API (host-accessible for firewall bouncer) |
| `crowdsec-appsec` | `7422` | None | `traefik` | Inline WAF listener |
| `crowdsec-db` | `5432` | None | `crowdsec` (internal) | PostgreSQL backend |
| `docker-socket-proxy` | `2375` | None | `socket-proxy` | Read-only Docker API gateway |
| `docker-socket-proxy-dashboard` | `2375` | None | `socket-proxy-dashboard` | Dashboard orchestration proxy |
| `redis` | `6379` | None | `anubis` (internal) | Valkey (DB 0: CrowdSec ban cache, DB 1: Anubis PoW sessions, DB 2: Dashboard rate limiter) |
| `grafana` | `3000` | None | `admin` + `observability` | Dashboards & alerting |
| `prometheus` | `9090` | None | `observability` | Metrics TSDB |
| `loki` | `3100` | None | `observability` | Log aggregation |
| `alloy` | `12345` | None | `observability` + `socket-proxy` | Log & metric collector |
| `dozzle` | `8080` | None | `admin` + `socket-proxy` | Container log viewer |
| `backrest` | `9898` | None | `admin` | Backup Web UI (optional) |
| `phpmyadmin` | `80` | None | `admin` | Database management UI (optional) |
| `filebrowser` | `80` | None | `admin` | Web file manager (optional) |
| `apache-host` | `8080` | `8080` | Host | Legacy Apache on host |

### Architecture Diagrams

#### Component Connectivity

```mermaid
flowchart TD
    subgraph Host_Network ["Host Machine"]
        DockerSock["/var/run/docker.sock"]
        ApacheHost["Legacy Apache (Port 8080)"]
        DockerLogs["/var/lib/docker/containers/*"]
    end

    subgraph socket_proxy_network ["Network: socket-proxy (read-only Docker API)"]
        SocketProxy["docker-socket-proxy :2375"]
    end

    subgraph socket_proxy_dashboard_network ["Network: socket-proxy-dashboard"]
        SocketProxyDash["docker-socket-proxy-dashboard"]
    end

    subgraph traefik_network ["Network: traefik (edge plane)"]
        Traefik["Traefik v3.x (80 & 443)"]
        Dashboard["Flask Dashboard (5000)"]
        CrowdSec["CrowdSec LAPI (8080)"]
        AppSec["AppSec WAF (7422)"]
        Watchdog["Watchdog"]
    end

    subgraph admin_network ["Network: admin (privileged panels)"]
        Grafana["Grafana (3000)"]
        Dozzle["Dozzle (8080)"]
        Backrest["Backrest (9898)"]
        CrowdSecUI["CrowdSec Web UI"]
    end

    subgraph observability_network ["Network: observability"]
        Alloy["Grafana Alloy"]
        Loki["Loki (3100)"]
        Prometheus["Prometheus (9090)"]
    end

    subgraph anubis_network ["Network: anubis"]
        Anubis1["Anubis Instance 1"]
        Anubis2["Anubis Instance 2"]
        RedisBans["Valkey DB 0 (6379)"]
        RedisSessions["Valkey DB 1"]
    end

    subgraph app_networks ["Networks: <project>_app (one per app)"]
        App1["App Container"]
    end

    Internet["Internet Clients"] -->|80 / 443| Traefik
    Traefik <-->|Query bans| CrowdSec
    Traefik <-->|Forward payloads| AppSec
    CrowdSec <-->|Read/Write| RedisBans
    Traefik <-->|ForwardAuth /auth-check| Dashboard
    Traefik <-->|ForwardAuth PoW check| Anubis1
    Anubis1 <-->|Session tokens| RedisSessions
    Traefik -->|Proxy| Dashboard
    Traefik -->|Proxy| Grafana
    Traefik -->|Proxy| ApacheHost
    Traefik -->|Proxy| App1
    DockerSock -->|Read-Only| SocketProxy
    DockerSock -->|Dashboard Ops| SocketProxyDash
    SocketProxy -->|API| Traefik
    SocketProxy -->|API| Alloy
    SocketProxy -->|API| CrowdSec
    SocketProxy -->|API| Dozzle
    SocketProxyDash -->|API| Dashboard
    DockerLogs -->|Read-Only| Alloy
    Alloy -->|Metrics| Prometheus
    Alloy -->|Logs| Loki
    Prometheus -->|Data| Grafana
    Loki -->|Data| Grafana
    Watchdog -->|Alerts| Telegram["Telegram API"]
    Grafana -->|Alerts| Telegram
```

#### Config Generation Pipeline

```mermaid
flowchart LR
    dist["config/domains.csv"] --> generator["generate-config.py"]
    env[".env"] --> generator
    captchas["captcha_keys.csv"] --> generator
    generator -->|Compose| compose["docker-compose-anubis-generated.yaml"]
    generator -->|Routing| routers["routers-generated.yaml"]
    generator -->|Policy| policy["botPolicy-generated.yaml"]
    routers -->|Hot reload| Traefik
```

### Completed Hardening Checklist

| Hardening Item | Status |
| :--- | :--- |
| Dashboard isolated from host Docker socket (dedicated proxy) | ✅ |
| Buffering size limits (50 MB default) | ✅ |
| WriteTimeout aligned with ReadTimeout | ✅ |
| Prometheus remote_write Bearer auth | ✅ |
| maxConnsPerHost limit (500) | ✅ |
| Retry middleware (2 attempts) | ✅ |
| no-new-privileges on maintenance & alloy | ✅ |
| Alloy healthcheck | ✅ |
| Valkey maxmemory bumped to 512 MB | ✅ |
| DDoS detection alerts (Grafana + Prometheus) | ✅ |
| TLS cipher suites delegated to Go defaults | ✅ |
| Static assets rate limit (generous bucket) | ✅ |
| Loki compaction tuned for slow disk | ✅ |
| Dashboard healthcheck endpoint (`/healthz`) | ✅ |
| Host hardening pre-flight check | ✅ |
| Docker socket post-restore drop-in (docker.service.d) | ✅ |

---

## License

MIT
