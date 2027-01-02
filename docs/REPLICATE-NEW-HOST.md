# Runbook — Deploy on a New Host

Step-by-step checklist to replicate this stack on a fresh host. All the
automated parts were validated on 2026-12-20; if you follow the order below,
no step should surprise you.

> Upgrading a host that already runs the previous version? Follow
> [UPGRADE-EXISTING-HOST.md](UPGRADE-EXISTING-HOST.md) instead.

## 0. Requirements

- Docker + `docker compose` plugin, `git`, `python3` (venv), `jq`.
- DNS of the host's domains pointing to the new server.
- Ports 80/443 free.

## 1. Clone and initialize

```bash
git clone <repo> && cd traefik
make start        # or: scripts/initialize-env.sh + start.sh
```

- The first boot generates `.env` from `.env.dist` and auto-creates all
  credentials (LAPI key, Redis password, dashboard secrets) — `init.d/02-*`.
- Edit `.env`:
  - `DOMAIN`, `TZ`, `PROJECT_NAME` (container prefix; anything you like —
    scripts derive container names from it automatically).
  - Leave `CROWDSEC_BOUNCER_ENABLED=false` for the first boot (the default).
- Edit `config/domains.csv` with the host's domains.

## 2. First boot (bouncer off)

```bash
make start        # or: scripts/start.sh
```

Verify all domains answer. CrowdSec runs as a platform (LAPI, Web UI, log
ingestion, host firewall bouncer) — only the in-traefik plugin is off.

## 3. Enable the bouncer plugin

Once the stack is stable:

```bash
# in .env: CROWDSEC_BOUNCER_ENABLED=true
make start        # regenerates config (pinned IPs resolved at generation time) + reloads
```

Verify: the API (`http://127.0.0.1:8080/api/http/middlewares`, sidecar
`--network container:<project>-traefik-1`) must list exactly TWO crowdsec
middlewares: `crowdsec-check@file` and `crowdsec-check-assets@file`.

Optional (CAPTCHA): copy `config/crowdsec/captcha_keys.csv` from the
reference host — it is gitignored. Without it the bouncer still enforces
bans and AppSec; only the CAPTCHA remediation stays dormant.

## 4. Deploy the apps

For each project repo: the compose already declares a `${PROJECT_NAME}_app`
network. `docker compose up -d` per project, then run the traefik stack's
`scripts/ensure-networks.sh` once so the edge joins every `*_app` network
(it discovers them automatically; also run automatically by `start.sh`).

## 5. Golden rules (memorize these three)

1. **Never** create per-domain crowdsec middlewares — exactly ONE shared
   `crowdsec-check` instance per captcha key set. Concurrent instantiation
   deadlocks the yaegi runtime (official image: empty config, 404s
   everywhere); the compiled edge is safe but per-domain instances would
   still be pointless config duplication.
2. **After recreating** the `crowdsec` or `redis` containers, regenerate the
   config (`make start`) so the pinned IPs refresh, then restart traefik.
3. **After recreating** the traefik container, run `ensure-networks.sh` to
   re-attach every `*_app` network.

## 6. Post-deploy checks

- `scripts/health.sh` and `make audit` pass.
- `https://<domain>/.env` → 403 (AppSec live).
- Watchdog healthy and Telegram alerts arriving (send a test alert).
- DB ports listening only on `127.0.0.1:33XXX` (`ss -tln | grep 33`).
