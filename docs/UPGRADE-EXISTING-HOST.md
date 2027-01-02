# Runbook — Upgrade an Existing Host (pre-segmentation → current)

Step-by-step checklist to deploy the current stack on a host still running
the previous version (apps on the shared `traefik` network, no per-app
networks, DBs bound to the Docker bridge). Validated 2026-12-20 on the
reference host: **domains do not go down at any point if you follow the
order below** — the edge is upgraded first, then apps are migrated one by
one, each independently verifiable and rollbackable.

For brand-new hosts use [REPLICATE-NEW-HOST.md](REPLICATE-NEW-HOST.md) instead.

## 0. Why nothing breaks (read this first)

- The current edge keeps Traefik attached to the shared `traefik` network, so
  **apps migrated or not keep answering** during and after the upgrade.
- Each app is later moved to its own `${PROJECT_NAME}_app` network with a
  single compose edit — and only that app's domain depends on that step.
- Every step is verifiable (`make audit`, a `curl` per domain) before moving
  to the next.

## 1. Pre-flight (10 minutes)

```bash
cd traefik
git stash list                    # keep a clean working tree
git pull                          # (or fetch + merge --ff-only)
cp .env .env.pre-upgrade          # manual backup of the old env
sudo make net-watcher-install     # one-time: auto-attach edge to new *_app nets
```

- Snapshot the host (LXC snapshot or equivalent) — the rollback path assumes
  you can restore it.
- Note the old release: `git log --oneline -1` before pulling.
- If the last `make start` showed "🟡 Traefik net watcher not active", the
  install above is pending. Phase 0 reminds you on every boot either way.

## 2. Upgrade the edge (apps untouched)

```bash
make start
```

- `start.sh` syncs `.env` with the new `.env.dist` (non-destructive), regenerates
  all configs, and recreates containers whose compose definition changed —
  including traefik, which now joins the `crowdsec` network by default.
- First boot keeps `CROWDSEC_BOUNCER_ENABLED=false` if it was off. Verify the
  domains answer, then flip it to `true` and `make start` again — same flow
  as a new host ([REPLICATE-NEW-HOST.md](REPLICATE-NEW-HOST.md) §3).
- If `crowdsec` or `redis` containers were recreated by the upgrade, their
  IPs changed: `make start` once more so the pinned IPs refresh, then
  `make restart traefik`.

Copy the gitignored assets the new version expects:

```bash
# CAPTCHA remediation (optional — bans/AppSec work without it):
#   copy config/crowdsec/captcha_keys.csv from the reference host
# IP whitelist: keep your existing config/crowdsec/whitelist.csv
```

Verify before continuing:

```bash
make audit                 # 23 PASS / 0 FAIL expected
curl -sk -o /dev/null -w '%{http_code}\n' https://<domain>     # 200
curl -sk -o /dev/null -w '%{http_code}\n' https://<domain>/.env # 403 (AppSec live)
```

## 3. Migrate the apps, one by one

For each app project (independent, low-risk, any order):

**1. Compose edit** — declare the deterministic app network and attach every
service to it (the web service *must*; bot/cron/db should):

```yaml
services:
  web:
    networks:
      - app
    labels:
      - "traefik.docker.network=${PROJECT_NAME}_app"   # deterministic discovery

networks:
  app:
    driver: bridge
    name: ${PROJECT_NAME}_app
```

**2. Recreate and register the network:**

```bash
docker compose up -d          # recreates only services whose config changed
cd ../traefik && bash scripts/ensure-networks.sh   # edge joins <project>_app
```

**3. Verify** the domain answers 200 before moving to the next app.

> **Navicat / DB tunnels**: migrated apps publish MariaDB on
> `127.0.0.1:33<PROJECT_ID>` instead of `172.17.0.1:33<PROJECT_ID>`. Point
> SSH tunnels at `127.0.0.1` (this is the hardening change — DBs become
> unreachable from other containers by design).

## 4. Post-migration checks

- `make audit` → 0 FAIL; `make health` clean.
- `ss -tln | grep 33` → every DB port bound to `127.0.0.1` only.
- Watchdog alerts arriving on Telegram (send a test).
- Optional: `make canary && make canary-test && make canary-down` after any
  future traefik/plugin version change (see [CANARY.md](CANARY.md)).

## 5. Rollback

- Edge only: restore the snapshot, or `git checkout <old-tag> && make start`.
  Apps migrated to their `_app` network keep running but their domains need
  the old edge to reach them — re-add `networks: [traefik]` to a migrated
  app (or restore its compose) before rolling the edge back.
- Per app: `git checkout` its compose + `docker compose up -d` restores the
  previous network layout in seconds; nothing else depends on it.

## 6. Local development hosts

The same upgrade applies to local dev hosts where CrowdSec and the heavy
services are disabled (`CROWDSEC_ENABLED=false`,
`CROWDSEC_BOUNCER_ENABLED=false`, `CROWDSEC_APPSEC_ENABLED=false`,
`BACKREST_ENABLED=false`, `GRAFANA_ENABLED=false`, `WATCHDOG_ENABLED=false`,
`PHPMYADMIN_ENABLED=false`, …). Differences:

- Skip the bouncer-enablement step entirely: the generated config contains
  no crowdsec middlewares and the audit skips the bouncer invariant
  automatically (verified). The `crowdsec`/`anubis` networks are still
  created and attached — harmless, just empty.
- The per-app network migration (§3) is identical — it does not depend on
  CrowdSec. Do it the same way.
- `make canary` is production-only: it needs the live LAPI/AppSec/Redis and
  aborts cleanly with "is the bouncer enabled?" when the bouncer is off.
- `DB_BIND_IP=127.0.0.1` also applies locally: tunnels point at the host's
  loopback.

## 7. One-time cleanup: parser dir rename (only if `parsers/` exists)

Commit ec9b4ac renamed the CrowdSec parser dirs to mirror the container
stage names they feed:

```
config/crowdsec/parsers/     -> config/crowdsec/s02-enrich/
config/crowdsec/parsers-s01/ -> config/crowdsec/s01-parse/
```

`parsers/ip-whitelist.yaml` is generated (gitignored), so `git pull` never
deletes the old directory — an existing host keeps a stale `parsers/` after
updating. It is unmounted and harmless, but delete it to avoid confusion:

```bash
rm -rf config/crowdsec/parsers/        # only if the dir still exists
make start                             # regenerates s02-enrich/ip-whitelist.yaml
docker exec stack-crowdsec-1 cscli parsers list | grep -E 'custom'
# expect: custom/ip-whitelist (s02) and custom/mariadb-logs (s01), both enabled
```

Fresh hosts cloning the repo never have this directory — nothing to do.

## 8. If custom parsers vanish after a branch switch: recreate crowdsec

Bind mounts pin the **inode** of the mounted directory at container creation.
A `git checkout` / `reset --hard` that deletes and recreates
`config/crowdsec/*` dirs (this rename included) leaves the container mounting
the old, empty dirs — and `make start` will not recreate the container.

```bash
docker exec stack-crowdsec-1 cscli parsers list | grep custom   # empty? read on
. scripts/compose-files.sh && docker compose -p stack --profile crowdsec $COMPOSE_FILES up -d --force-recreate crowdsec
docker exec stack-crowdsec-1 cscli parsers list | grep custom   # both parsers back
```

The recreate also wipes the container layer holding the mysql collection the
boot script installs — finish with `make start` (you will see
`Installing crowdsecurity/mysql collection... done!`) before `make audit`,
or every exposed DB reports FAIL with mysql-bf missing.
