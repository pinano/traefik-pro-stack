# AGENTS.md — Stack Guide for Assistants and Operators

Welcome. This document explains what this project is, how it works, how to set it up, and how to maintain it without breaking anything. Read it before touching any file.

> **In a hurry?** Jump straight to section [7. TL;DR — Quick Reference](#7-tldr--quick-reference).

---

## 1. What Is This Stack? (In 2 Minutes)

### The Mission

This is a **self-managed, production-ready infrastructure stack** that protects web applications (WordPress, Symfony, Zend, Flask, etc.) with automated defense-in-depth. It is not a test environment: it runs real domains, faces real threats, and must behave reliably under pressure.

Its primary goal: **protect multiple Docker applications (and legacy Apache/PHP services on the host) with a fully automated, configuration-drift-free anti-DDoS and anti-bot system.**

### The 3 Layers of Protection

Imagine an HTTP request arriving at your server. Before it ever touches your application, it passes through 3 lines of defense:

```
Internet → [Layer 1: Traefik + CrowdSec] → [Layer 2: Anubis PoW] → [Layer 3: Your App]
```

1. **Layer 1 — Edge**: Traefik routes traffic, terminates TLS, and applies rate limiting. CrowdSec analyzes logs in real time and blocks malicious IPs. AppSec (WAF) inspects payloads for SQLi, XSS, etc.
2. **Layer 2 — Bot Defense**: Anubis presents a lightweight cryptographic challenge (Proof-of-Work) to unauthenticated browsers. Automated bots cannot solve it; humans barely notice it.
3. **Layer 3 — Backend**: Your application (WordPress, Symfony, etc.) receives only clean, legitimate traffic.

### Who Is It For?

- **People managing multiple domains** on a single server.
- **Teams who need security without being networking experts** — everything is configured via environment variables and a CSV.
- **Environments under automated attack** — scans, brute force, spam bots.

---

## 2. How It Works (Without Diving Into Code)

### The Journey of a Request

1. A visitor types `https://yourdomain.com`.
2. **Traefik** receives the request on port 443, negotiates TLS, and looks up in its dynamic configuration which backend corresponds to that domain.
3. Before routing, it evaluates security rules:
   - Is the User-Agent blacklisted? → 403 immediately.
   - Is the IP banned by CrowdSec? → dropped at the host firewall (nftables) before reaching Traefik.
   - Does the payload look like an attack (WAF)? → 403.
   - Are there too many requests from that IP? → 429 (rate limit).
4. If the domain has **Anubis** enabled, the visitor receives a cryptographic challenge of 1–3 seconds. Upon solving it, they receive a signed cookie.
5. Finally, the request reaches your Docker container (or the host Apache).

### Networks and Isolation

The stack segments traffic by trust level. Each network is a blast-radius boundary:

| Network | Who's on it | What it does |
|---------|------------|-------------|
| **`traefik`** | Traefik, Dashboard, CrowdSec, error-pages, watchdog | Edge plane: only what must be reachable by the public router. |
| **`admin`** | Dozzle, phpMyAdmin, FileBrowser, Backrest, Grafana, CrowdSec Web UI | Privileged panels — removed from the public edge plane. |
| **`observability`** | Prometheus, Loki, Alloy, exporters | Telemetry plane. |
| **`socket-proxy`** | Docker Proxy (read-only) | Isolates the Docker socket. Traefik, CrowdSec, Alloy, and Dozzle talk to Docker only through this filter. |
| **`socket-proxy-dashboard`** | Docker Proxy (Dashboard — read/write subset) | Isolates the Dashboard's Docker socket access. Only the Dashboard can reach this proxy for soft-restart operations. |
| **`anubis`** | Anubis + Redis/Valkey | Isolated. Anubis can talk to Redis, but not to the Internet. |
| **`crowdsec`** | CrowdSec + PostgreSQL | Isolated. The firewall database never touches the public network. |
| **`<project>_app`** | One network per app project | Private per-app network; Traefik joins each one so apps never share a network between themselves. |

Traefik attaches to the per-app networks at runtime via `scripts/ensure-networks.sh` (idempotent live connect) — the edge compose never lists app networks, so adding an app requires no changes to any versioned edge file.

#### Host Port Publications (Databases)

Each app project publishes its MariaDB on the host as `${DB_BIND_IP}:33${PROJECT_ID}`. The default is **`127.0.0.1` (loopback)**: reachable from the host itself (SSH tunnel for tools like Navicat) but unreachable from containers, so a compromised app cannot attack other projects' databases. Do not set `DB_BIND_IP` back to `172.17.0.1` (docker bridge gateway) — any container on the host could then reach every database, bypassing the per-app network isolation.

### Fail-Open: What Happens If Something Breaks?

By design, the stack **never blocks legitimate traffic because of a failure**:
- If CrowdSec (LAPI) goes down → traffic passes.
- If the WAF (AppSec) goes down → traffic passes.
- If Redis/Valkey goes down → traffic passes.

This prioritizes availability over security in abnormal situations. If you need a "fail-closed" mode (block everything on failure), it must be changed explicitly in the Traefik template.

---

## 3. How to Set It Up

### Requirements

- **Linux** (Debian 12/13, Ubuntu LTS, or Proxmox LXC).
- **Docker Engine ≥ 24.0** + Compose v2 plugin.
- **Python 3.8+** with `venv`.
- Ports **80 and 443 free** on the host.
- A domain pointing to the server (for Let's Encrypt).

### Quick Start: Local Development (Single Command)

For local development on your machine, just run:

```bash
make start
```

If `.env` does not exist, `make start` will automatically prompt for the environment (`local`), configure your core domain and dashboard credentials, disable heavy background services (CrowdSec, Grafana, Watchdog, Backrest, etc.), generate local TLS certificates, and boot the stack immediately.

> **Prerequisite (local only)**: local TLS certificates require [`mkcert`](https://github.com/FiloSottile/mkcert) on the host. If it is missing and no local certificates exist yet, startup aborts early with per-OS install instructions; `make init` warns about it at setup time.

### Production / Staging: In 3 Commands

> Deploying to a **new host**? Follow [`docs/REPLICATE-NEW-HOST.md`](docs/REPLICATE-NEW-HOST.md) — the full checklist including the bouncer enablement flow.
> Upgrading an **existing host** (pre-segmentation)? Follow [`docs/UPGRADE-EXISTING-HOST.md`](docs/UPGRADE-EXISTING-HOST.md) — zero-downtime order and per-app network migration.

```bash
# 1. Initialize the environment (creates .venv, installs dependencies, generates .env)
make init

# 2. Edit .env and config/domains.csv with your values
nano .env
nano config/domains.csv

# 3. Start the stack
make start
```

### What to Edit and What NOT to Edit

| ✅ Edit This | ❌ Do Not Touch |
|-----------|----------------|
| `.env` | `traefik-generated.yaml` |
| `config/domains.csv` | `docker-compose-anubis-generated.yaml` |
| `config/crowdsec/whitelist.csv` | `config/crowdsec/s02-enrich/ip-whitelist.yaml` |
| `config/traefik/traefik.yaml.template` | `config/traefik/dynamic-config/*.yaml` |
| `config/crowdsec/acquis-base.yaml` | `config/crowdsec/acquis.yaml` |
| `config/crowdsec/profiles-base.yaml` | `config/crowdsec/profiles.yaml` |
| `config/anubis/botPolicy.yaml` | `config/anubis/botPolicy-generated.yaml` |

**Golden rule**: any file that says "generated" or lives in `dynamic-config/` is regenerated on every `make start`. If you edit it by hand, you will lose your changes.

---

## 4. Technical Architecture

### Components

| Layer | Component | Role |
|------|-----------|-----|
| **Edge Router** | Traefik v3.x | TLS termination, middleware chain, dynamic routing |
| **Error / Fallback Pages** | Nginx (`error-pages`) | Automatic per-domain maintenance page for downed containers & `502–504` errors |
| **IPS** | CrowdSec | Collaborative IP reputation, behavioral detection |
| **WAF** | CrowdSec AppSec | Layer-7 inspection (OWASP, virtual patches) |
| **IPS DB** | PostgreSQL 19 | High-concurrency database for CrowdSec LAPI |
| **Bot Defense** | Anubis | Proof-of-Work challenge via ForwardAuth |
| **Session Cache** | Redis / Valkey | Anubis PoW sessions + CrowdSec ban cache |
| **Logs** | Loki | Container log storage and indexing |
| **Metrics** | Prometheus | Time series from all services |
| **Collection** | Grafana Alloy | Container discovery, shipping logs to Loki and metrics to Prometheus |
| **Visualization** | Grafana | Dashboards + managed alerts |
| **Admin UI** | Dashboard (Flask) | `domains.csv` management + SSO provider |
| **Security UI** | CrowdSec Web UI | Web interface for LAPI alerts and decisions |
| **Docker Isolation** | Docker Socket Proxy | Docker API gateway with minimal privileges (HAProxy) |
| **Monitor** | Watchdog | SSL, DNS, CrowdSec health checks → Telegram. Traefik check also **auto-restarts** the container after `WATCHDOG_TRAEFIK_UNHEALTHY_THRESHOLD` (3) consecutive unhealthy healthchecks — at most once per `WATCHDOG_TRAEFIK_RESTART_COOLDOWN` (1h), escalating to a human-intervention alert if it stays unhealthy after a restart. CrowdSec check also compares the bouncer's **pinned IPs** against the live crowdsec/redis containers: on drift it re-checks after a 30s grace period (the net-watcher auto-heal runs in ~15-20s) and only alerts when the drift persists (stale config after a container recreate that the self-heal did not resolve). Captcha check probes every key set in `captcha_keys.csv` against its provider's siteverify endpoint (dummy token; secrets via stdin) and alerts on revoked secrets — an unresolvable user-facing loop that the bouncer logs at Debug level only. All check scripts deduplicate Telegram alerts: a persistent condition alerts on first sight, re-reminds every `WATCHDOG_ALERT_REPEAT_HOURS` (24h) instead of paging on every cycle, and sends a single recovery notice when it clears |
| **Backups** | Backrest (Restic + Rclone) | Encrypted, deduplicated backups to cloud storage |

### How Configuration Is Generated

```
domains.csv + running containers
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

If you need to add a middleware, router, or service that does not come from `domains.csv`, do it via:
- **Docker labels** on the relevant container, or
- **New logic in `generate-config.py`**.

**Note on redirects**: For redirect-only domains with no backend container, use `redirect` as the service in `domains.csv` — the one canonical marker. Blank service + redirection is still accepted when hand-editing the CSV; `noop`, `none` and `ping` are deprecated aliases: the generator still binds them to `ping@internal` (with a deprecation warning) but the Dashboard rejects them. Either way the router targets `ping@internal`, avoiding missing container warnings in Traefik and Watchdog.

**Do not create static YAML files in `dynamic-config/` by hand** — they will be overwritten or conflict on the next `make start`.

### Compose File Modularity

The stack separates responsibilities across multiple files:

| File | Contents |
|---------|-----------|
| `docker-compose-edge.yaml` | Traefik, Error Pages (`error-pages`) |
| `docker-compose-security.yaml` | CrowdSec, PostgreSQL, Redis, CrowdSec Web UI, Docker Socket Proxy |
| `docker-compose-observability.yaml` | Grafana, Loki, Alloy, Prometheus, Redis Exporter (conditional on `GRAFANA_ENABLED != false`) |
| `docker-compose-dashboard.yaml` | Dashboard (Flask), Dozzle, **Docker Socket Proxy (Dashboard)** |
| `docker-compose-watchdog.yaml` | Watchdog (SSL, DNS, CrowdSec health monitor) — conditional on `WATCHDOG_ENABLED != false` (disabled in `local`) |
| `docker-compose-anubis-base.yaml` | Abstract Anubis template (`anubis-base`) — used only via `extends`, never booted directly |
| `docker-compose-anubis-assets.yaml` | Anubis asset server (`anubis-assets`) — conditional on `.anubis_available` |
| `docker-compose-anubis-generated.yaml` | Auto-generated Anubis instances (per TLD) — conditional on `.anubis_available` |
| `docker-compose-backrest.yaml` | Backrest (Restic + Rclone) — conditional on `BACKREST_ENABLED=true` |
| `docker-compose-phpmyadmin.yaml` | phpMyAdmin — conditional on `PHPMYADMIN_ENABLED=true` |
| `docker-compose-filebrowser.yaml` | Filebrowser — conditional on `FILEBROWSER_ENABLED=true` |
| `docker-compose-apache-logs.yaml` | Apache log integration (auto-included if Apache is detected) |

The active list of compose files is determined by `scripts/compose-files.sh` — the **single source of truth** used by `start.sh`, `stop.sh`, and the `Makefile`. Never hardcode lists of compose files by hand anywhere else.

### Startup Sequence (`start.sh`)

The script starts in 6 sequential phases:

1. **Env sync**: Merges the structure of `.env.dist` with the existing `.env`; backs up `.env` to `.env.bak`. Never destructive.
2. **Credential sync**: Automatically generates `DASHBOARD_SECRET_KEY`, `CROWDSEC_DB_PASSWORD`, `CROWDSEC_WEB_UI_PASSWORD`, `REDIS_PASSWORD`, `ANUBIS_REDIS_PRIVATE_KEY`, `PROMETHEUS_REMOTE_WRITE_TOKEN` if missing. Detects admin password changes and regenerates bcrypt hashes.
3. **Asset prep**: Copies Anubis `.dist` assets if no overrides exist. Generates `traefik-generated.yaml` from its template. Runs `generate-config.py` to produce all dynamic configuration. Before generating, `scripts/init.d/03-security-tier.sh` renders the security tier's bind-mount sources (`valkey-generated.conf`, `config.yaml.local` — after `03-config-generator.sh` rendered `acquis.yaml`/`profiles.yaml`) and then recreates missing/stopped `crowdsec`/`redis` containers (`ensure-security-tier.sh`, bouncer enabled) so the pinned-IP resolution can never hit a chicken-and-egg deadlock. The tier must NEVER boot before those files exist: Docker would create empty root-owned directories at the bind-mount paths (clean-clone bootstrap).
4. **Network + security prep**: Creates Docker networks (`traefik`, `admin`, `observability`, `socket-proxy`, `socket-proxy-dashboard`, `anubis`, `crowdsec`) and attaches Traefik to every `<project>_app` network found on the host (`ensure-networks.sh`, idempotent). Generates the CrowdSec IP whitelist. Probes Apache via TCP.
5. **Security-first boot**: Starts Docker Socket Proxy, CrowdSec, PostgreSQL, and Redis first. Health check loop (60s timeout). Traefik does not start until CrowdSec is healthy. The bouncer key is registered/re-registered on every startup. The CrowdSec hub (parsers, scenarios, collections) is auto-refreshed on every boot — the container restarts only when the hub actually changed, which protects hosts adopting the stack with an old persistent volume from silently running stale parsers (e.g. `traefik-logs` without JSON access-log support).
6. **Full stack start**: All remaining services are launched. `grafana-setup-telegram` is invoked automatically.

**Key invariant**: the script is idempotent — running it multiple times against an already-running stack does minimal work and avoids container recreation.

### CrowdSec Dynamic Configurations

`config/crowdsec/acquis.yaml` is generated from `acquis-base.yaml`. When `CROWDSEC_APPSEC_ENABLED=true`, the AppSec listener block is automatically appended and AppSec collections are injected into `CROWDSEC_COLLECTIONS`.

Similarly, `config/crowdsec/profiles.yaml` is generated from `profiles-base.yaml`. Remediation gradation: WAF/AppSec alerts → 48h ban; non-HTTP repeat offenders (>5 events) → 7-day ban; HTTP scenarios (probing, scanning, crawling, flood) → **CAPTCHA for 4h** (`captcha_remediation`, served by the in-traefik bouncer plugin); everything else → 24h ban. The CAPTCHA remediation profile is only injected when there are active configurations in the CAPTCHA registry (`config/crowdsec/captcha_keys.csv`).

`config/crowdsec/s02-enrich/ip-whitelist.yaml` and Traefik's `clientTrustedIPs` are generated by merging internal network ranges, read-only `CROWDSEC_WHITELIST_IPS` from `.env`, and `config/crowdsec/whitelist.csv` (seeded once from `whitelist.csv.dist`, managed from the Dashboard **IP Whitelist** UI or `make crowdsec-whitelist`).

Do not edit `acquis.yaml` or `profiles.yaml` directly — edit their respective `-base.yaml` files.

#### Sidecar Log Ingestion (SFTP and friends)

The CrowdSec docker datasource ingests containers from **any** project on the host through the read-only socket-proxy — services outside this stack are covered too. Two conventions make a new sidecar work out of the box:

1. **Name the container with `sftp` in it** (e.g. `client-b-sftp`): acquisition matches `container_name_regexp: .*sftp.*`.
2. **Emit logs to stdout** (`LOG_STDOUT=true` on LSIO images): the datasource reads the stdout stream; file-internal logs (the s6-log default) are invisible to it.

Sidecar sshd lines are labeled `type: sshd` so the hub's `sshd-logs` parser handles the raw `sshd -e` format (no RFC3164 header). Verify a new sidecar with `cscli metrics | grep sftp` — lines parsed must equal lines read (private sources stay whitelisted by design).

#### Database Bruteforce Protection (exposed `<project>-db`)

Databases default to loopback-only publications (host-side dumps keep working) and are acquired via acquis-base.yaml Block 3 (`.*-db`, `type: mysql`). When a database is published beyond loopback, this makes it protected end to end:

1. **Parser**: the hub's `crowdsecurity/mysql-logs` only matches the MySQL 8 `[Note]` variant of `Access denied`; MariaDB emits `[Warning]`. The local parser `s01-parse/mariadb-logs.yaml` (`custom/mariadb-logs`) fills the gap and sets the same fields (`log_type=mysql_failed_auth`, `source_ip`, `user`). Note that MariaDB's timestamp (`2026-12-22  1:30:06`, single-digit hour + double space) defeats `%{TIMESTAMP_ISO8601}` (requires a two-digit hour), so the parser captures the timestamp components and rebuilds a normalized `evt.StrTime` with plain `+` concatenation — `Cat()` does not exist in CrowdSec's expression engine and crashes it at parser load (incident 2026-12-23).
2. **Scenario**: `crowdsecurity/mysql-bf` (installed automatically at boot by 06-boot.sh when missing — the collection lives in the persistent data volume).
3. **Ban**: `firewall-bouncer` drops the attacker IP at the host level; docker NAT preserves real source IPs.

#### SIGHUP Reload Can Kill the AppSec Listener (upstream #4545)

Both boot paths that reload CrowdSec configuration via `kill -HUP 1` (`06-boot.sh` after regenerating `config.yaml.local`, `restart-internal.sh` after a `profiles.yaml` captcha change) are exposed to [crowdsecurity/crowdsec#4545](https://github.com/crowdsecurity/crowdsec/issues/4545) (open, v1.8.3 affected): on reload, the new AppSec TCP bind races the old server's port release (proxy keep-alives), fails once, and the runner exits silently — no retry, no crash. The LAPI keeps serving and the container healthcheck (`cscli lapi status`) stays green, so **WAF inspection silently stops** while bans keep working (stream mode + redis cache; the bouncer plugin fails open with `crowdsecAppsecUnreachableBlock: false`). Symptom: `wget http://localhost:7422/` inside the container returns `connection refused` instead of `401 Unauthorized` (incident on host-d 2026-12-23; recovered with `make restart s=crowdsec`).

The behavior is racy: a single HUP usually re-binds within 3–9s (reproduced on host-g), overlapping HUPs widen the failure window, and the death may be permanent. `scripts/appsec-self-heal.sh <container>` runs after every HUP: it polls the listener for ~20s (covers the racy recovery without an unnecessary restart) and, when the listener is dead, restores it with a targeted `docker restart` plus a second poll; it escalates loudly if still down. Do not remove the probe when touching the reload paths, and prefer `docker restart` over SIGHUP when a reload is not required.


Two load-order gotchas learned the hard way:

- A parser file mounted at **two stages** (s01-parse and s02-enrich) is deduplicated by `name` and the s01 instance gets shadowed — hence the dedicated `s01-parse/` dir mounted only at `/etc/crowdsec/parsers/s01-parse/custom`.
- An acquis block missing `source:` makes crowdsec **fatal** at boot (crash loop, edge protection down) — the boot scripts then fail-open, but fix the config first.

Steady state for a quiet database is `read > 0, parsed = 0` (startup lines don't parse; attack lines appear only under attack) — the audit accepts that for the db tier. Verify with `cscli metrics | grep 'docker:/.*-db'`.

#### Git Branch Switches Orphan CrowdSec Bind Mounts

Docker resolves bind-mount sources to an **inode** at container creation. Git operations that delete and recreate directories (`checkout`/`reset --hard` across a tree that moves `config/crowdsec/*` — e.g. the parser dir rename) leave the container mounting the **old, now-unlinked dirs**: it sees them empty, `cscli parsers list` shows no custom parsers, and `make start` does NOT fix it (compose config unchanged → container not recreated). Symptom check: compare `stat -c '%i'` of the host dir vs the same path inside the container — a mismatch confirms it.

Fix (re-resolves every mount, acquis.yaml included):

```bash
. scripts/compose-files.sh && docker compose -p stack --profile crowdsec $COMPOSE_FILES up -d --force-recreate crowdsec
```

Then run `make start`: the recreate also wipes the container layer where
06-boot.sh installed the mysql collection, and without that boot pass every
exposed DB fails the audit (`mysql-bf` reported as missing). The next boot
detects it and logs `Installing crowdsecurity/mysql collection... done!`.

#### App Container Recreates and Edge Rediscovery

Traefik's docker provider resolves each app's IP once (at provider start or on docker events). After recreating an app container, if the edge keeps serving 503s for that domain, force rediscovery with either:

```bash
docker network disconnect <project>_app <container> && docker network connect <project>_app <container>
# or, blunt but sure:
make restart traefik
```

This bites especially when an app *changes networks* (old schema → `<project>_app` migration): the provider processed the container before the edge was attached to the new network and will not re-scan on a live network attach alone.

#### New <project>_app Networks and the Edge (net watcher)

The edge only routes containers on networks it is attached to. `make start`
attaches it to every existing `*_app` network (ensure-networks.sh), but a
project started between two `make start` runs would stay unroutable. The
host-level `traefik-net-watcher` systemd service closes that gap: it listens
to docker events and joins any new `*_app` network the moment it is created
(and re-syncs when the Traefik container is recreated, since its attachments
die with it). Install per host with `sudo ./scripts/net-watcher-install.sh`
(or `make net-watcher-install`); phase 0 of `make start` warns when it is not
active. Logs: `make net-watcher-logs`. The phase-0 pre-flight warns when the
service is not active — or is installed but older than the repo copy (missing
the pinned-IP self-heal) or its env file lacks `REPO_DIR`.

The same daemon self-heals the bouncer's **pinned-IP drift**: when the pinned
crowdsec or redis containers are (re)started — and once at daemon startup, to
cover the boot race where they come up before the watcher's event stream — it
re-runs `scripts/generate-config.py` (as the repo owner, never root, so
Ansible-managed repos don't get root-owned generated files) after a 15s quiet
period (flock + stamp dedupe), refreshing `crowdsecLapiHost` /
`crowdsecAppsecHost` / `redisCacheHost`. The regeneration takes the same
stack mutex as `make start` (read-only flock — skipped while a deployment is
running, since it regenerates its own config). When the generated content actually
changed, the watcher **restarts Traefik** on bouncer-enabled hosts: a hot
reload rebuilds routers, but the plugin's stream ticker keeps polling the old
endpoints (host-d 2026-12-24 — config refreshed at 11:40, plugin still
failing against the dead IP at 11:53; only a restart recovered it). The
watchdog's drift check gives this auto-heal a 30s grace period and only
alerts when the self-heal failed; `make audit` §7 FAILs on persistent drift.

### Security Model

#### Middleware Chain Order

```
Request → [Redirect Regex (Index 0)] → (if match: 301/302 immediate return)
       → [UA Blacklist Router] → (if match: 403)
       → [CrowdSec Bouncer (CROWDSEC_BOUNCER_ENABLED=true; L7 bans + CAPTCHA +
          + AppSec forwarding. ONE instance per captcha key set — per-client
          keys by design; concurrent instances are safe on the compiled edge,
          see the yaegi note)]
       → [Slowloris Buffer]
       → [Security Headers]
       → [Error Pages (502-504)]
       → [Rate Limiter]
       → [Concurrency Limiter]
       → [Retry]
       → [ForwardAuth / Anubis] → (if no valid cookie: PoW challenge)
       → [Compression]
       → Backend
```

The **UA Blacklist** is a separate high-priority router, not part of the middleware chain. Changes to this chain require modifying `generate-config.py`.

**Automatic maintenance & error fallback**:
- Every domain backed by a real service (Docker or `apache-host`) gets a `fallback-{domain}` router (`priority: 1`) pointing to `error-pages` (`http://error-pages:80`). When a backend container is stopped or removed and Traefik unloads `router-{domain}`, `fallback-{domain}` takes over automatically with HTTP `503`, valid TLS, CrowdSec, security headers, and rate limits (Watchdog still detects and alerts on the unloaded primary router).
- On active primary routers, the `error-pages` middleware intercepts `502–504` responses (`502 Bad Gateway`, `503 Service Unavailable`, `504 Gateway Timeout`). It is intentionally omitted from `media-stream-*`, `traefik-dozzle`, and `noop` redirect routers, and lets application `404`/`500` responses pass through untouched.
- Both automatic fallback and manual global maintenance (`make maintenance-on` via `docker-compose-maintenance.yaml`) share `config/maintenance/index.html` and `config/maintenance/default.conf`. `config/maintenance/index.html` is a gitignored user override seeded once from `config/maintenance/index.html.dist` by `scripts/init.d/04-assets.sh` and is never overwritten on startup.

#### Network Isolation

- **`traefik`** (external, bridged): Edge plane — Traefik, Dashboard, CrowdSec, error-pages, watchdog.
- **`admin`** (external, bridged): Privileged panels (Dozzle, phpMyAdmin, FileBrowser, Backrest, Grafana, CrowdSec Web UI). Not internal: phpMyAdmin reaches the published MariaDB ports on the docker bridge gateway (172.17.0.1).
- **`observability`** (external, bridged): Telemetry — Prometheus, Loki, Alloy, exporters.
- **`socket-proxy`** (internal, no egress): Isolated proxy providing read-only access to the Docker Engine API (`tcp://docker-socket-proxy:2375`) for Traefik, CrowdSec, Alloy, and Dozzle.
- **`socket-proxy-dashboard`** (internal, no egress): Dedicated proxy for the Dashboard with limited write permissions (`POST=1`, `DELETE=1`, `EXEC=1`). Only the Dashboard can reach this proxy for soft-restart operations.
- **`anubis`** (internal, no egress): Redis and Anubis only. Anubis can talk to Redis but cannot make outbound connections to the Internet.
- **`crowdsec`** (internal, no egress): CrowdSec and PostgreSQL (`crowdsec-db`) only. Completely isolates the IPS database from web-exposed containers.
- **`<project>_app`** (per project): Private network declared by each app's own compose via the `app` key. Traefik joins every `*_app` network at runtime (see `scripts/ensure-networks.sh`); apps never share a network between themselves.

#### Docker Socket Proxy (Dashboard)

Unlike the global proxy (read-only), the Dashboard needs limited write and inspection operations to perform *soft restarts* (create containers, remove orphans, inspect images, run `docker exec` for SIGHUP, list project volumes for `docker compose up`). A **dedicated proxy** (`docker-socket-proxy-dashboard`) was added inside `docker-compose-dashboard.yaml` with the minimum required permissions (`POST=1`, `DELETE=1`, `EXEC=1`, `IMAGES=1`, `VOLUMES=1`), keeping dangerous operations blocked (`BUILD`, `SWARM`). The Dashboard no longer mounts the host Docker socket directly.

#### Accepted Trade-offs: HSTS preload and TRUSTED_IPS

Two audit WARNs are intentional design decisions, not oversights:

- **HSTS preload is OFF** (`TRAEFIK_HSTS_PRELOAD=false`, default). The `security-headers`
  middleware sends `Strict-Transport-Security: max-age=31536000; includeSubDomains`
  without the `preload` flag. Registering domains at hstspreload.org is effectively
  irreversible (removal takes months, and every future subdomain would need valid
  HTTPS forever). If a host ever wants path B, set the flag to `true` in `.env`,
  regenerate, and submit every domain — the audit then warns about the commitment.
- **`TRAEFIK_TRUSTED_IPS` stays empty** on direct-exposure hosts. The edge terminates
  client TCP directly, so Traefik uses the socket peer IP — the real client IP that
  CrowdSec needs. Trusting a `X-Forwarded-For` source that isn't there would let any
  client spoof it and poison IPS decisions. Only fill it when the host actually sits
  behind a CDN/proxy, using that proxy's IPs.

---

## 5. Safe Change Guidelines

### Golden Rules

1. **Be concise and conversational**. No corporate filler. Speak clearly and get to the point.
2. **Robustness first**. Prioritize security, performance, and robustness over convenience. "Quick and dirty" is wrong here. Edge cases matter. Error handling must be elegant.
3. **No hallucinations**. If you are unsure about a Traefik middleware option, a CrowdSec scenario name, or a Grafana API endpoint — **look it up**.
4. **Executive summaries**. When explaining or proposing changes, start with the **why** and the **what** before diving into the **how**.
5. **Verify before reinventing**.
   - Check the `Makefile` — most daily operations already have a target.
   - Check `scripts/` — most automation is already scripted.
   - Check `generate-config.py` — adding a new Traefik config pattern probably means adding a template there.
6. **Respect modularity**. Do not add services to existing compose files if a dedicated new file makes more sense. Do not add Traefik router/middleware config to compose files for services that already handle it via `generate-config.py`.
7. **Generated files are forbidden**. Do not propose editing these directly — they are overwritten on every startup:
   - `config/traefik/dynamic-config/*`
   - `config/traefik/traefik-generated.yaml`
   - `config/crowdsec/acquis.yaml`
   - `config/crowdsec/profiles.yaml`
   - `docker-compose-anubis-generated.yaml`
   If a change is needed, modify the **template or the generator**.
8. **Security is always on the menu**. If you spot a hardening opportunity while working on something else — mention it. Do not implement it silently, but do flag it.

### Common Mistakes

| Mistake | Correct Approach |
|-------|-----------------|
| Editing `dynamic-config/` directly | Edit `generate-config.py` or use Docker labels |
| Adding global Traefik config to compose labels | Edit `traefik.yaml.template` for static config |
| Adding a `traefik.http.routers.*` label without `entrypoints=` | Always declare `entrypoints=websecure` (or `web`/`traefik`) — routers without explicit `entryPoints` bind to the unreachable loopback `disabled` sink |
| Hardcoding compose file lists by hand | Use / update `compose-files.sh` |
| Suggesting `CROWDSEC_ENABLED=false` as a permanent fix | Disables the firewall entirely. Use `CROWDSEC_BOUNCER_ENABLED=false` instead (removes only the unstable in-traefik plugin; LAPI, UI and log ingestion keep running). |
| Forgetting that `apache-host` requires Apache running | The TCP probe at startup determines inclusion |
| Setting `TRAEFIK_HSTS_MAX_AGE` to a high value without testing HTTPS first | Always test with a low value (300) first |
| Creating secrets manually and adding them to .env | Use `openssl rand -hex 32` and update via `make init` or `start.sh` auto-sync |
| Forgetting to add a domain to the Turnstile widget configuration | CAPTCHA will fail to load on that domain, acting as an unresolvable ban for affected users. |
| "Fixing" the `chmod 777` fallback in `start.sh` for `./data` | It is intentional. Without `sudo`, `chown 472:472` fails. 777 ensures non-root containers (Grafana/Loki) can write. Do not change it to 775. |
| Using `sed` to replace secrets or emails with special characters | Use Python's `str.replace` or literal string substitution in `init.d/` to prevent syntax errors with `#`, `/`, `&`, or quotes |
| Bypassing the stack mutex | `start.sh` and `restart-internal.sh` share the file lock at `/run/lock/stack-restart.lock` (exit 75 when busy) so concurrent `make start` / restarts / dashboard soft-restarts cannot race the compose phases |

### Useful Commands

Use these instead of raw `docker compose` calls:

```bash
make start            # Full startup sequence (generates config, waits for health, etc.)
make stop             # Graceful shutdown
make restart          # Full stop + start
make restart traefik  # Restart a single service
make rebuild          # Rebuild dashboard and watchdog images
make logs traefik     # Tail logs for a service
make shell crowdsec   # Open a shell in a container
make validate         # Validate .env for errors
make audit            # Read-only security & performance audit (see docs/SECURITY-AUDIT-CHECKLIST.md)
make health           # Health diagnostics
make check-updates    # Scan compose files & registries for newer image tags
make canary           # Isolated canary edge: validate traefik/plugin upgrades before prod (see docs/CANARY.md)
make restore-test     # Restore a nightly DB dump into a disposable MariaDB (sudo)
make crowdsec-decisions   # List active bans
make crowdsec-unban 1.2.3.4
make crowdsec-whitelist   # Manage CrowdSec IP whitelist (config/crowdsec/whitelist.csv & live reload)
make crowdsec-db-stats    # Show CrowdSec PostgreSQL DB size, rows, and connections
make crowdsec-db-shell    # Interactive psql terminal in the CrowdSec DB
make certs-info       # Certificate status summary
make upgrade-postgres [VERSION=...]  # PostgreSQL upgrade (no arg: migrates to the compose tag)
make help             # Full list of commands
```

### Upgrading images, releasing, rolling out — the mandatory workflows

**Auxiliary images (everything but the edge)** — never bump a tag and restart production blindly:

```bash
make check-updates              # 1. discover newer tags (compose files vs registries)
# 2. review & commit the bumped compose files
make start                      # 3. recreate only the affected containers
make audit                      # 4. invariants
git push                        # 5. release when stable
```

**The edge (Traefik + bouncer plugin) — two eras:**

- *Official image (yaegi) hosts*: bad Traefik ↔ plugin combinations deadlock
  the whole edge (incidents 2026-12-19/20). Bump the compose tag / plugin
  version, then: `make canary && make canary-test` → `make canary-down` →
  `make restart traefik` only after CANARY PASSED.
- *Compiled edge (`traefik-build/`, no yaegi)*: pins live in
  `traefik-build/versions.conf` (policy: CVE-driven or every 2-3 months).
  Bump → push → wait for the `build-traefik` workflow green (it smoke-gates
  BOTH architectures before publishing anything) → validate the CI artifact
  on the canary (`CANARY_IMAGE=ghcr.io/<owner>/traefik-compiled:<tag>
  make canary`) → swap via `TRAEFIK_IMAGE` in `.env` + `make start` +
  `make audit`. On re-swaps, `docker pull` the tag first (compose never
  re-pulls existing local tags).

**Codebase releases are a separate cycle from image upgrades:**

```bash
make release                    # once the canary host is stable: VERSION + CHANGELOG + tag
git push origin main --tags     # publish (create the GitHub release object from the tag)
make update                     # OTHER hosts adopt a release: fetch + checkout the
                                # highest tag + interactive rebuild — never git pull.
                                # It briefs the release content (new compiled edge
                                # vs auxiliary bumps) and auto-migrates PG majors
make rollback                   # list recent tags and roll back
```

Details, topology and gotchas: [docs/CANARY.md](docs/CANARY.md) (canary and the
compiled-edge swap) and [traefik-build/README.md](traefik-build/README.md).

### Diagnosing `acme.json` (schema gotcha)

In Traefik v3 the store schema is `{"le": {"Account": {...}, "Certificates": [...]}}` —
`Certificates` is a **sibling** of `Account`, not a child. Parsing
`le.Account.Certificates` always yields 0 and leads to the false conclusion
that certificates are missing (they would then look "re-requested on every
boot"). Count them via `le.Certificates`.

Also: a timestamped `acme.json.<timestamp>.bak` is created by the dashboard
certificate-prune feature (`config/dashboard/utils/cert_prune.py`) when
domains are removed — a routine, correct operation, not a sign of corruption.

If HTTPS fails with instant SSL errors but `acme.json` holds valid certs, check
whether the runtime config was actually applied (empty runtime config publishes
no certificates to the TLS manager) — see the CrowdSec bouncer toggle above.

### Upgrading PostgreSQL (CrowdSec DB)

The PostgreSQL data directory (`./data/crowdsec/postgres`) is **incompatible between major versions** — never just bump the image tag on a major jump (the container will crash-loop over the rejected data dir).

- **Same major (e.g. `18.6` → `18.7`)**: update the tag in `docker-compose-security.yaml` and `make restart`. The data dir is compatible within a major; no migration needed.
- **New major (e.g. `18` → `19`)**: update the tag in `docker-compose-security.yaml`, then run `make upgrade-postgres` — with no argument the script reads the target tag from the compose file, compares it against the running server version and performs the full dump/restore migration (it skips with guidance if the change is same-major). One-shot alternative: `make upgrade-postgres VERSION=19.0-alpine3.23` rewrites the tag itself before migrating. The script requires the stack up and `crowdsec-db` healthy.
- **Ordering matters**: after pulling a commit that bumps the postgres tag, run `make upgrade-postgres` **before** `make start`/`make restart` — the old container must still be running for the dump. If the stack was already restarted and `crowdsec-db` is crash-looping, revert the tag, `make start`, then upgrade.

**Rollback**: revert the image tag, move `postgres_backup_<timestamp>` back to `postgres`, `make start`. The old data is never deleted by the script. `scripts/rollback.sh` also detects PostgreSQL version changes and invokes the upgrade script automatically.

Before a major upgrade, confirm nightly dumps are in place (Backrest + `backup-db-dumps.sh`); `make crowdsec-db-stats` shows the current DB size.

---

## 6. Production: Host Hardening

This section documents operational hardening that must be applied **on the host** (outside Docker) for maximum resilience in production (Debian 13.x / Proxmox LXC).

### Kernel Tuning (Debian / Proxmox)

The `sysctls` defined in `docker-compose-edge.yaml` only affect the Traefik container's network namespace. For real line-rate anti-DDoS protection, apply these **on the Linux host** via `/etc/sysctl.d/99-traefik-anti-ddos.conf`:

```ini
# HTTP/3 (QUIC / UDP) socket buffers — prevents packet drops at 10,000+ req/s
net.core.rmem_max = 7500000
net.core.wmem_max = 7500000

# Backlog queues
net.core.netdev_max_backlog = 10000
net.ipv4.tcp_max_syn_backlog = 8192

# TCP optimization
net.ipv4.tcp_tw_reuse = 1
net.ipv4.tcp_fin_timeout = 15
net.ipv4.tcp_keepalive_time = 60

# Conntrack table (critical for Docker + nftables)
net.netfilter.nf_conntrack_max = 262144

# Valkey/Redis
vm.overcommit_memory = 1
```

Reload with: `sysctl --system`

### Host Resources

**File descriptor limits**
Traefik opens one file descriptor per active connection. The Linux default (1024) is exhausted immediately under traffic spikes or DDoS.

```bash
# Check current limit
ulimit -n

# Recommended: configure via systemd (requires daemon-reexec)
echo 'DefaultLimitNOFILE=65536' | sudo tee -a /etc/systemd/system.conf /etc/systemd/user.conf
sudo systemctl daemon-reexec
```

**Swap**
Swap introduces unpredictable latency spikes. Network proxies (Traefik) and in-memory databases (Valkey) should never be paged.

```bash
# Disable swap
sudo swapoff -a
# Comment out swap entries in /etc/fstab to persist across reboots
```

**Docker Live-Restore**
Without live-restore, restarting the Docker daemon (e.g., during an upgrade) kills ALL running containers, including Traefik and CrowdSec.

```bash
# /etc/docker/daemon.json
{
  "live-restore": true
}
# Then: sudo systemctl restart docker
```

**Docker Socket Post-Restore Handler (Live-Restore Socket Refresh)**
With `live-restore: true`, restarting or updating Docker recreates `/var/run/docker.sock` with a new inode. Running containers mounting this socket (e.g. `watchdog`, `docker-socket-proxy`, `docker-socket-proxy-dashboard`) become detached and point to the stale/dead inode, producing continuous Telegram errors (*"Cannot connect to the Docker daemon at unix:///var/run/docker.sock"*). To automatically refresh these containers without interrupting production traffic, configure a systemd drop-in override for `docker.service`:

```bash
sudo mkdir -p /etc/systemd/system/docker.service.d
sudo tee /etc/systemd/system/docker.service.d/restart-socket-proxies.conf > /dev/null <<'EOF'
[Service]
ExecStartPost=-/bin/sh -c 'sleep 2; /usr/bin/docker ps -q --filter "volume=/var/run/docker.sock" | xargs -r /usr/bin/docker restart'
EOF
sudo systemctl daemon-reload
```

### Automated Hardening Verification

`make start` runs a pre-flight check (`scripts/init.d/00-host-hardening-check.sh`) that verifies all of the above on Linux hosts. It warns if anything is missing but **never blocks** stack startup. It is especially useful when onboarding a new LXC or after a host OS upgrade.

Checks performed:
1. Anti-DDoS sysctls (`rmem_max`, `wmem_max`, `netdev_max_backlog`, `tcp_max_syn_backlog`, `nf_conntrack_max`)
2. Installation and status of the CrowdSec Firewall Bouncer service
3. File descriptor limit (`ulimit -n` ≥ 65536)
4. Swap presence (warns if > 0)
5. Docker live-restore configuration
6. Docker socket post-restore drop-in (when live-restore is enabled)
7. `vm.overcommit_memory` value

### CrowdSec Firewall Bouncer (Host-Level Blocking)

The Traefik plugin blocks traffic at Layer 7 (HTTP), which means malicious packets still reach the proxy and consume CPU. For maximum anti-DDoS efficiency, install the **CrowdSec Firewall Bouncer** (`cs-firewall-bouncer`) directly on the Debian host:

```bash
# CrowdSec packages are not in default Debian repos; add their APT repository first.
# For Debian 13 (Trixie), use the Bookworm repository as fallback.
curl -s https://packagecloud.io/install/repositories/crowdsec/crowdsec/script.deb.sh | sudo bash
# If the script fails on Trixie, force the Bookworm codename:
# sudo sed -i 's/trixie/bookworm/g' /etc/apt/sources.list.d/crowdsec.list

sudo apt update
sudo apt install crowdsec-firewall-bouncer-nftables

# Configure to use the same LAPI
CSCLI_API_URL=http://127.0.0.1:8090  # or CrowdSec container IP if LAPI is exposed
```

This drops packets at **netfilter** (nftables/iptables) *before* they ever touch Docker or Traefik. The container-based plugin remains as a fallback.

### Completed Hardening Checklist

| Change | Status | Files |
|--------|--------|-------|
| Dashboard proxy network isolation (`socket-proxy-dashboard`) | ✅ Done | `docker-compose-dashboard.yaml` |
| Atomic `profiles.yaml` write | ✅ Done | `restart-internal.sh` |
| Atomic bouncer key rotation (add-first + fingerprint; rotate only on key change) | ✅ Done | `scripts/init.d/06-boot.sh` |
| Regex sanitization for `BLOCKED_PATHS` / `BAD_USER_AGENTS` | ✅ Done | `generate-config.py` |
| Redis isolated from `traefik` network | ✅ Done | `docker-compose-edge.yaml`, `docker-compose-security.yaml` |
| Healthchecks added (`dozzle`, `watchdog`, `maintenance`, `redis-exporter`) | ✅ Done | compose files |
| Watchdog `init: true` (zombie reaping) | ✅ Done | `docker-compose-dashboard.yaml` |
| Robust CSV parsing (multi-line fields, `csv.Error` handling) | ✅ Done | `generate-config.py` |
| Dashboard isolated from host Docker socket (dedicated proxy) | ✅ Done | `docker-compose-dashboard.yaml`, `utils/system.py` |
| Buffer size limits (50 MB default) | ✅ Done | `generate-config.py`, `.env.dist` |
| WriteTimeout aligned with ReadTimeout | ✅ Done | `traefik.yaml.template` |
| Bearer auth on Prometheus remote_write | ✅ Done | `docker-compose-observability.yaml`, `config/alloy/config.alloy`, `.env.dist` |
| Prometheus server-side remote-write auth (bcrypt web config, generated per boot) | ✅ Done | `config/prometheus/web.yml.template`, `scripts/init.d/04-assets.sh`, `docker-compose-observability.yaml` |
| maxConnsPerHost limit (500) | ✅ Done | `generate-config.py`, `.env.dist` |
| Retry middleware (2 attempts) | ✅ Done | `generate-config.py` |
| no-new-privileges on maintenance and alloy | ✅ Done | compose files |
| Alloy healthcheck | ✅ Done | `docker-compose-observability.yaml` |
| Valkey maxmemory at 80% of cgroup limit (400mb / 512M — eviction beats kernel OOM) | ✅ Done | `config/valkey/valkey.conf` |
| Containers reading 600-generated configs run as the operator uid (HOST_UID/HOST_GID auto-synced every boot) | ✅ Done | `scripts/init.d/01-env-sync.sh`, `docker-compose-security.yaml`, `docker-compose-observability.yaml` |
| Atomic config writes (same-filesystem mktemp + mv) in `init.d/` and `.env` handling | ✅ Done | `scripts/init.d/`, `scripts/initialize-env.sh` |
| Pip bootstrap verified (ensurepip first, SHA-256-pinned get-pip fallback) | ✅ Done | `scripts/bootstrap-pip.sh` |
| Dashboard SSE hardening (secret redaction, GET→POST streams, SECRET_KEY fail-closed) | ✅ Done | `config/dashboard/` |
| DDoS detection alerts (Grafana + Prometheus) | ✅ Done | `rules.yaml`, `rules.yml` |
| TLS cipher suites delegated to Go defaults | ✅ Done | `traefik.yaml.template` |
| Generous rate limit for static assets | ✅ Done | `generate-config.py` |
| Loki compaction interval tuned for slow disks | ✅ Done | `config/loki/config.yaml` |
| Dashboard healthcheck endpoint (`/healthz`) | ✅ Done | `views.py`, `docker-compose-dashboard.yaml` |
| Host hardening pre-flight check | ✅ Done | `scripts/init.d/00-host-hardening-check.sh` |
| Docker socket post-restore drop-in (`docker.service.d`) | ✅ Done | `/etc/systemd/system/docker.service.d/restart-socket-proxies.conf`, `00-host-hardening-check.sh` |
| Recurring security/performance audit (`make audit`) | ✅ Done | `scripts/audit.sh`, `docs/SECURITY-AUDIT-CHECKLIST.md`, `docs/audits/` |
| Dashboard credentials fail-closed (no trivial passwords outside local) | ✅ Done | `config/dashboard/blueprints/auth.py` |
| Anubis per-instance headroom (256M/0.5 CPU) + host-RAM worst-case warning | ✅ Done | `docker-compose-anubis-base.yaml`, `.env.dist`, `generate-config.py` |
| Restart mutex lockfile in `/run/lock` + distinguishable exit code 75 (shared by `start.sh` and `restart-internal.sh`: one stack operation at a time) | ✅ Done | `scripts/start.sh`, `scripts/restart-internal.sh` |
| Boot-time permission policy (exec bits on bind-mounted scripts, secret-file modes, Prometheus data dir owned by `HOST_UID`) | ✅ Done | `scripts/init.d/04-permissions.sh`, `scripts/init.d/04-assets.sh` |
| Auto-generated `@docker` routers isolated from public entryPoints (`asDefault` loopback sink, unmatchable `defaultRule`, `websecure` default TLS) | ✅ Done | `traefik.yaml.template`, `scripts/audit.sh`, `test_traefik_static_hardening.py` |
| Network segmentation: `admin`/`observability`/`<project>_app` planes; panels and telemetry off the edge network; Traefik auto-attach via `ensure-networks.sh` + dashboard apply-flow sync | ✅ Done | `docker-compose-*.yaml`, `scripts/ensure-networks.sh`, `config/dashboard/utils/system.py` |
| `crowdsec` network declared for the edge traefik (compose + `ensure-networks.sh` attach list): pinned LAPI/AppSec IPs were unreachable after any traefik recreation → silent WAF fail-open (incident 2026-12-20) | ✅ Done | `docker-compose-edge.yaml`, `scripts/ensure-networks.sh` |
| Host firewall bouncer reconciliation at boot: a recreated LAPI database orphaned the host bouncer's registration → `API error: access forbidden` every 10s and no nftables enforcement (incident 2026-12-23, host-d/host-e/host-g). Boot re-registers it from the root-owned key file (direct read or `sudo -n`), advisory otherwise | ✅ Done | `scripts/init.d/06-boot.sh` |
| Watchdog: traefik attachment check (crowdsec/anubis networks) + pinned-IP drift alert | ✅ Done | `config/watchdog/check-crowdsec.sh` |
| Recurring restore test (`make restore-test`): restores a nightly dump into a disposable MariaDB and row-verifies it | ✅ Done | `scripts/restore-test.sh`, `docs/SECURITY-AUDIT-CHECKLIST.md` §9 |
| Canary edge (`make canary`): disposable traefik+plugin clone validates upgrades with router/AppSec/CAPTCHA E2E checks from an untrusted source IP | ✅ Done | `scripts/canary.sh`, `docs/CANARY.md` |
| Edge runtime invariants in the audit: port publications, exactly-2 bouncer middlewares, bouncers registered | ✅ Done | `scripts/audit.sh` §7 |
| Edge network purity in the audit: non-stack containers on the shared `traefik` network flagged for `<project>_app` migration (old-schema apps = lateral-movement surface) | ✅ Done | `scripts/audit.sh` §7 |
| CrowdSec acquisition coverage in the audit: every container matching `container_name_regexp` is cross-checked against `cscli metrics`; `*sftp*` sidecars must set `LOG_STDOUT=true` and parse ~all lines read (read>0 parsed=0 = broken acquisition; absent from metrics right after a restart = OK) | ✅ Done | `scripts/audit.sh` §7 |
| Database exposure in the audit: DB engines must be loopback-only (host dumps keep working) and off the edge network; a DB published beyond loopback is allowed only with full CrowdSec protection (acquisition block + mysql-bf enabled), otherwise FAIL | ✅ Done | `scripts/audit.sh` §7 |
| Auto-refresh CrowdSec hub on every boot (stale-parser protection for old data volumes; restart only when the hub changed, fail-open offline) | ✅ Done | `scripts/init.d/06-boot.sh` |
| Shared stack mutex across the host↔container boundary (`/run/lock` mounted into the dashboard: soft-restarts take the same lock as `make start`; exit 75 surfaced as HTTP 409) | ✅ Done | `docker-compose-dashboard.yaml`, `config/dashboard/blueprints/api.py` |
| Security-tier self-heal: `ensure-security-tier.sh` (sourced by `start.sh` + `restart-internal.sh` before config generation) recreates removed/stopped `crowdsec`/`redis` containers when the bouncer is enabled — removes the chicken-and-egg where the pinned-IP fail-loud abort blocked every `make start` after an out-of-band `docker compose down` (host-d 2026-12-22) | ✅ Done | `scripts/ensure-security-tier.sh` |
| Generator fail-loud hardening: FQDN/Anubis-label validation + sanitized-name collision detection in `domains.csv`, RE2-unsupported regex rejection, `BLOCKED_PATHS` interpolated raw (re.escape neutralized them), skipped rows exit 1, UTF-8 + had_errors on writes, guarded int parsing, captcha-key skip warnings, pinned-IP validation, quoted Redis password | ✅ Done | `scripts/generate-config.py` |
| Dashboard write-path hardening: certs prune re-reads acme.json inside the lock (TOCTOU with Traefik renewals), captcha save under the stack mutex, service-name validation matches the generator, ASCII-digit rate columns, `domains.csv.bak` + fsync on the bind-mount fallback, docker socket timeouts, login CSRF + byte-safe credential comparison + masked login logs | ✅ Done | `config/dashboard/` |
| `domains.csv` relocated to `config/`: the dashboard container has `config/` mounted as a directory, so saves use atomic `os.replace()` (the repo-root single-file bind mount forced truncate-and-rewrite). One-time `root → config/` migration on first boot (`start.sh` + `restart-internal.sh`); root-level legacy files keep working | ✅ Done | `scripts/start.sh`, `scripts/restart-internal.sh`, `scripts/generate-config.py`, `config/dashboard/config.py`, `docker-compose-dashboard.yaml` |
| Captcha key health: the watchdog probes every distinct key set in `captcha_keys.csv` against its provider's siteverify endpoint (dummy token; secret via stdin, never argv) — `invalid-input-secret` pages via Telegram naming the affected domains, with dedupe + recovery notice; a revoked secret turns every captcha remediation into an unresolvable loop that the bouncer logs at Debug level only, so nothing else would ever surface it. Mirror probe section in `make audit` | ✅ Done | `config/watchdog/check-captcha.sh`, `config/watchdog/entrypoint.sh`, `docker-compose-watchdog.yaml`, `scripts/audit.sh` |

---

## 7. TL;DR — Quick Reference

### Important Environment Variables

| Variable | Impact if wrong |
|----------|-----------------|
| `DOMAIN` | Breaks all dashboard URLs and watchdog alerts |
| `TRAEFIK_ACME_ENV_TYPE` | Wrong type = staging certs in production (browser warnings) or production certs during testing (rate limit hits) |
| `CROWDSEC_ENABLED` | `false` removes the firewall entirely — only valid for temporary debugging |
| `CROWDSEC_BOUNCER_ENABLED` | `false` removes only the in-traefik bouncer plugin (LAPI, web UI and log ingestion keep running). With `true` the generator collapses all bouncer middlewares into ONE shared instance (`crowdsec-check` / `crowdsec-check-assets`) and pins LAPI/Redis to container IPs resolved at generation time: the plugin runs interpreted by yaegi, and concurrent middleware instantiation or DNS resolution inside the interpreted redis client deadlock the config build (empty config on all domains — incidents 2026-12-19/20, confirmed with goroutine dumps). Regenerating the config after recreating the redis or crowdsec containers refreshes the pinned IPs — the net-watcher daemon does this automatically on their start events (self-heal; the watchdog only alerts if it failed). `httpTimeoutSeconds: 1` caps per-request LAPI/AppSec wait so a CrowdSec outage degrades to fail-open in ~1s instead of freezing the proxy |
| `CROWDSEC_APPSEC_ENABLED` | `false` disables the Layer-7 WAF; AppSec collections are not loaded |
| `TRAEFIK_HSTS_MAX_AGE` | High value + no HTTPS = users blocked from the domain for up to 1 year |
| `TRAEFIK_TIMEOUT_ACTIVE` | Too low = legitimate slow requests time out; too high = opens DoS vector |
| `PROMETHEUS_RETENTION_DAYS` | Very high values + low `PROMETHEUS_MEM_LIMIT` = OOM kills |
| `BACKREST_ENABLED` | `false` disables Backrest entirely — the compose file is not loaded |
| `BACKREST_PROJECTS_DIR` | Must point to the parent directory of all Docker projects on this LXC |

Variables managed automatically by `start.sh` — **never suggest editing them manually**:
- `TRAEFIK_CERT_RESOLVER`
- `DASHBOARD_APP_PATH_HOST`
- `DASHBOARD_SECRET_KEY`
- `CROWDSEC_WEB_UI_PASSWORD`
- `CROWDSEC_DB_PASSWORD`
- `CROWDSEC_LAPI_KEY`
- `REDIS_PASSWORD`
- `ANUBIS_REDIS_PRIVATE_KEY`
- `PROMETHEUS_REMOTE_WRITE_TOKEN`
- `HOST_UID` / `HOST_GID` (operator uid/gid; containers reading 600-generated configs run as this user)
- `STACK_DASHBOARD_TAG` / `STACK_WATCHDOG_TAG` (versioned tag `v<VERSION>-<sha>` of locally built images; set by `make rebuild` for deterministic rollbacks)
- `TRAEFIK_DASHBOARD_AUTH`
- `DOZZLE_DASHBOARD_AUTH`

### Generated Files (DO NOT TOUCH)

- `config/traefik/dynamic-config/*`
- `config/traefik/traefik-generated.yaml`
- `config/crowdsec/acquis.yaml`
- `config/crowdsec/profiles.yaml`
- `docker-compose-anubis-generated.yaml`

### Essential Make Commands

```bash
make start       # Full startup
make stop        # Graceful shutdown
make restart     # Full restart
make validate    # Validate .env
make audit       # Read-only security & performance audit (see docs/SECURITY-AUDIT-CHECKLIST.md)
make health      # Health diagnostics
make canary      # Disposable edge to validate traefik/plugin upgrades (docs/CANARY.md)
make restore-test  # Prove nightly DB dumps actually restore (sudo)
make help        # Full list
```

### Future Architecture Considerations

- **Static IPs for crowdsec/redis** (root-cause fix for pinned-IP drift): assigning `ipv4_address` inside pinned `ipam` subnets for the `crowdsec` and `anubis` networks would make the bouncer's pins stable across container recreations and eliminate the drift entirely — no regenerating daemon needed for that job (it would remain for the `<project>_app` auto-attach). Not done yet because it requires pinning subnets on existing networks (network recreation + brief downtime per host) and coordinated rollout across hosts.
- **Mixed ACME Challenges**: Currently, all domains default to Let's Encrypt `tlsChallenge`. In the future, we may need to implement `httpChallenge` and `dnsChallenge` alongside `tlsChallenge` to handle domains with different configurations.
  - *Note*: This will require adding a new column to `domains.csv` to specify the challenge type per domain, which in turn will require updating the Domain Manager in the Flask Dashboard UI to parse and manage this new field.

---

Happy coding. Keep this stack bulletproof.
