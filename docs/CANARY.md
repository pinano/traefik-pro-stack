# Canary Edge — Safe Traefik / Plugin Upgrades (`make canary`)

> **One-liner:** `make canary && make canary-test && make canary-down` boots a
> disposable clone of the production edge (same Traefik image, same live
> CrowdSec middleware) and proves the whole remediation chain still works
> **before** you touch production.

---

## 1. Why this exists

The CrowdSec bouncer runs **interpreted by yaegi** inside Traefik (official
image). Bad version combinations (Traefik ↔ plugin) can deadlock the whole
edge during config build — every domain returns 404 with an empty config.
This happened twice on 2026-12-19/20 (incidents documented in `AGENTS.md`
§7, `CROWDSEC_BOUNCER_ENABLE`). The trigger is subtle (concurrent middleware
instantiation, DNS resolution inside the interpreted redis client), so it
cannot be caught by reading release notes: it must be executed.

> Hosts running the **natively-compiled edge** (`traefik-build/`, no yaegi)
> have this deadlock class structurally removed — but the canary is still
> mandatory there: it validates every **new compiled image** against the live
> middleware config before any production swap (§2.2).

The canary executes the exact production combination on a private network and
validates the full remediation chain end-to-end:

| Check | What it proves |
|---|---|
| Router + bouncer + LAPI + Redis → `200` | The plugin loads under yaegi, the stream/LAPI and redis connections work, the middleware instantiates |
| AppSec probe `GET /.env` → `403` | The WAF (AppSec on `:7422`) evaluates requests from untrusted IPs and blocks config-disclosure probes |
| **CAPTCHA E2E** | A real captcha decision (added via `cscli`) reaches the bouncer through the LAPI stream and the Turnstile *Security Check* page is served |
| API state | `crowdsec-check@file` exists in the runtime config without instantiation errors |

---

## 2. Usage

```bash
make canary        # = ./scripts/canary.sh up    build & start the canary edge
make canary-test   # = ./scripts/canary.sh test  run the 4 checks
make canary-down   # = ./scripts/canary.sh down  remove everything
```

Typical upgrade flows — two paths depending on WHAT you are upgrading:

### 2.1 Auxiliary images (official-image bump in a compose file)

```bash
make check-updates                    # 1. discover newer image tags
# 2. bump the traefik image tag in docker-compose-edge.yaml (or the plugin
#    version pinned in the traefik static template / plugins config)
make canary && make canary-test       # 3. prove the combination is safe
make canary-down                      # 4. clean up
make restart traefik                  # 5. only now deploy to production
```

### 2.2 The natively-compiled edge (`traefik-build/`)

The compiled edge does **not** bump through compose tags: its pins live in
`traefik-build/versions.conf` (Traefik + bouncer plugin versions; policy:
CVE-driven or every 2-3 months) and the `build-traefik` workflow builds it
for both architectures, smoke-gates each one, and publishes to
`ghcr.io/<owner>/traefik-compiled` **only when every gate is green**.

```bash
# 1. bump the pins in traefik-build/versions.conf, commit, push
# 2. wait for the build-traefik workflow green (both legs + smoke + merge)
# 3. validate the CI artifact on the canary BEFORE the swap:
CANARY_IMAGE=ghcr.io/pinano/traefik-compiled:v3.8.3 make canary
make canary-test                      # 200 + AppSec 403 + captcha E2E + API state
make canary-down
# 4. swap (~8-21s) — in .env: TRAEFIK_IMAGE=ghcr.io/pinano/traefik-compiled:v3.8.3
make start
make audit                            # edge invariants + full stack audit
```

Compiled-edge gotchas (details: `traefik-build/README.md`):

- The canary static config **omits `experimental.plugins`** for compiled
  images (the bouncer is embedded; declaring it would yaegi-download the same
  module at boot). `canary.sh` handles this via the `CANARY_IMAGE` override —
  any image whose name contains `traefik-compiled` gets the compiled variant.
- `docker compose up` **never re-pulls an existing local tag**: on a re-swap,
  `docker pull ghcr.io/<owner>/traefik-compiled:v3.8.3` first, or you will
  boot a stale vintage under the same tag (healthy check fails).
- Record the multi-arch digest printed by the merge job's step summary: it
  identifies the exact bits a tag resolves to (BuildDate differs per build).

`make check-updates` (`scripts/check-image-updates.py`) scans the compose
files and queries the registries for newer tags matching each image's flavor
— it is the discovery half of this workflow; the canary is the verification
half. The canary always runs the **image tag currently running in production**
and the **middleware/plugin definition currently generated in production**,
so `up` → `test` is a no-op regression test on an unchanged system, and only
becomes a *test of the upgrade* after you bump a tag locally and regenerate.

Output on success:

```
✅ Router + bouncer + LAPI + Redis: 200 (untrusted source IP evaluated)
✅ AppSec probe: 403 on /.env (WAF rules evaluated for the untrusted IP)
✅ CAPTCHA E2E: Security Check page served for the captcha decision
✅ API state: crowdsec-check@file instantiated without errors
🏁 CANARY PASSED — the traefik/plugin combination is safe to deploy.
```

Any failing check exits non-zero, dumps the last Traefik logs, and — most
importantly — **production was never touched**.

---

## 3. What the canary actually runs

```
                    ┌── canary-net (172.20.0.0/16) ─────────────────┐
                    │   canary-traefik  ──▶  canary-whoami          │
 host :8081 :8082 ─▶│        │  │                                   │
 (published)        └────────┼─┴───────────────────────────────────┘
                             │  └─ anubis      ▶ prod Redis/Valkey (pinned IP)
                             └─ crowdsec      ▶ prod LAPI :8080 + AppSec :7422 (pinned IP)
 host curl (127.0.0.1:8081)  ❌ useless probe: source = gateway IP (trusted)
 canary-ext 203.0.113.0/24   ✅ probe container pinned to 203.0.113.7 (untrusted)
```

1. **Extraction** — `up` reads the *live* generated production config
   (`config/traefik/dynamic-config/routers-generated.yaml`) and copies the
   `crowdsec-check` middleware **byte-for-byte** (pinned IPs, Turnstile keys,
   timeouts included), plus the plugin version from the static config.
2. **Runtime** — a disposable `canary-traefik` container runs the **same
   image tag as the running production container** with that middleware and a
   `whoami` backend. It joins the production `crowdsec` and `anubis` networks
   (read-only LAPI/AppSec/Redis access with the production bouncer key — same
   as a second edge instance).
3. **Untrusted source** — the test probes run inside a container pinned to
   `203.0.113.7` (TEST-NET-3) on the dedicated `canary-ext` network. This is
   essential, see §4.
4. **CAPTCHA E2E** — `cscli decisions add -i 203.0.113.7 -t captcha` injects
   a real decision into the shared LAPI stream; ~20 s later (stream refresh =
   `updateIntervalSeconds: 15`) the probe must receive the Security Check
   page. The decision is removed immediately afterwards.
5. **Cleanup** — `down` removes the two canary networks and all three
   containers. Leftover root-owned dirs in `/tmp/traefik-canary` (created by
   previous bind-mounts) are handled with a `sudo rm -rf` fallback.

---

## 4. Gotchas (learned the hard way — do not "simplify" these)

- **Probes must come from an untrusted IP.** The bouncer resolves the client
  from the TCP peer; the plugin **ignores client-supplied
  `X-Forwarded-For`** (correct: XFF is spoofable). A curl from the host has
  the Docker gateway as peer (`172.x.0.1`), which falls inside
  `clientTrustedIPs` → the bouncer lists it as trusted (`isTrusted:true`) and
  skips *every* check, returning silent 200s that prove nothing. Hence the
  dedicated `canary-ext` network (203.0.113.0/24) and the pinned probe IP.
- **The canary router must be restricted to `entryPoints: [web]`**, otherwise
  it also swallows requests to the API entrypoint (`PathPrefix` matches
  everything) and the API check fails.
- **The API is not auto-exposed** when `api.insecure` is `false` (the
  default): the canary defines an explicit `canary-api` router →
  `api@internal` on the API entrypoint.
- **Plugin nesting**: the static config must nest the plugin under its name —
  `experimental.plugins.crowdsec: {moduleName, version}` — a bare
  `{moduleName, version}` map makes the plugin loader fail ("malformed module
  name") and plugins are disabled.
- **`log.level: WARN`** (not `WARNING` — Go's slog rejects the long form and
  falls back to ERROR).
- **Bind-mounts need absolute paths** in `docker run -v`
  (`"$PWD/config/...`), and the captcha page must be mounted at
  `/captcha.html` (the middleware serves it for captcha decisions).
- **Leftover mount dirs**: after an aborted run, `/tmp/traefik-canary/*` may
  be root-owned (created by the container); `up` falls back to
  `sudo rm -rf` before rewriting configs.
- **The shared Redis cache**: the canary bouncer shares the production
  Redis/Valkey DB (as a second edge instance would). This is what makes the
  captcha E2E realistic, and the only keys it touches are for TEST-NET-3 IPs
  that can never affect real clients. It also means the canary's captcha E2E
  only passes when the production LAPI stream is healthy — which is itself a
  useful invariant.
- **Never give the canary a per-domain middleware or a hostname
  (`redis:6379` / `crowdsec:8080`)** in the plugin config: both reproduce the
  yaegi deadlock you are trying to prevent.

---

## 5. Requirements & limitations

- Requires the production stack running (`make start` first): the canary
  extracts the live config and needs the prod LAPI/AppSec/Redis.
- Root-free except the `sudo rm -rf` fallback on dirty `/tmp` state.
- The canary listens on loopback `:8081` (edge) and `:8082` (API) — safe
  behind the host firewall, no TLS (the remediation chain under test is
  HTTP-level; TLS is terminated before it in prod).
- It does **not** test: TLS/ACME, Anubis PoW, error-pages fallback,
  rate-limiting — components without a yaegi deadlock class. The production
  audit (`make audit`) covers their invariants.
