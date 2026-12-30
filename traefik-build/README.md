# Traefik compiled with the CrowdSec bouncer plugin embedded (experiment)

> **Status (2026-12-21): this is no longer an experiment in practice — both
> production hosts run this image** (`TRAEFIK_IMAGE=ghcr.io/pinano/traefik-compiled:v3.8.3`).
> The official image (yaegi) remains the supported fallback and rollback path,
> which is why the upgrade workflow keeps two eras (see AGENTS.md).

## Why

On hosts using the official image, the CrowdSec bouncer runs inside Traefik via
**yaegi** (an embedded Go interpreter). That runtime class has a
pathology proven in this stack:
**concurrent plugin instantiation can hang the whole proxy** (7 middlewares
load, the 8th deadlocks — host-d 2026-12-21; incident 2026-12-20 confirmed
with goroutine dumps). That is where two defensive patches came from: the
generator's IP pinning and the watchdog's drift check.

Compiling the plugin **into the binary** removes yaegi entirely:

- no yaegi frame-locks → the whole deadlock class disappears;
- the plugin uses plain Go DNS → IP pinning and its alerts lose their reason to
  exist (later, the generator could go back to container names);
- faster startup and a self-built image instead of the official binary + a git
  module download on every boot.

## What is in here

| File | Role |
|---|---|
| `versions.conf` | Build pins: traefik `v3.8.3` (= production) + plugin `v1.8.5` (= `traefik.yaml.template`) |
| `dockerfile` | Multi-stage: clones traefik, applies the hook, builds webui + binary |
| `embedded-plugins/builder.patch` | 5-line hook in `Builder.Build()` — checks the embedded registry **before** any yaegi machinery |
| `embedded-plugins/embedded-registry.go` | Minimal registry: `crowdsec` only (the key the generated stack config uses) |
| `embedded-plugins/crowdsec-bouncer/` | Vendored plugin source — upstream `maxlerebourg` v1.8.5, **pristine** (the patch below is applied at build time) |
| `embedded-plugins/crowdsec-bouncer-state.patch` | Shared client state per middleware: one set of HTTP clients + redis handle + captcha client per captcha key set, instead of one full copy per router attachment (~2700 → ~8 on a 680-domain edge) |
| `build.sh` | `docker build` wrapper → `local/traefik-compiled:<version>` |
| `smoke-test/` | Isolated test: plugin registered **without** `experimental.plugins` in the static config |

## Trust analysis (where each piece comes from)

Based on the **public, auditable** patches of
`david-garcia-garcia/traefik-with-plugins`, reduced to the minimum:

- `builder.patch` is **byte-for-byte identical** to theirs: 5 lines calling
  `BuildEmbeddedPlugin` when the plugin name is in the registry.
- `embedded-registry.go` is our own minimal version of their registry (theirs
  ships 6 plugins + env remapping; ours is `crowdsec` only).
- The dockerfile is theirs without: plugins-local, the bouncer fork, the vendor
  dance, or hub-removal. Just upstream traefik + 1 public module.

Nothing hidden: every line of compiled Go is either in this directory or in the
two upstream repos cited above. Since the plugin source is vendored here, the
"two upstream repos" clause is even stronger: the exact Go that runs in
production is in this tree, and the delta against upstream is a single
reviewable patch file.

### Plugin source patch (shared client state) — why and how to maintain

Traefik instantiates the plugin once per router attachment and per-router
middlewares are not closed on dynamic reloads (upstream traefik #11119
family). On a 680-domain edge every reload rebuilt ~2700 full instances —
each with its own LAPI/Redis HTTP clients and TLS transports — leaking
~150-175 MiB per reload until the OOM kill (incident 2026-12-30: 35+ OOM
kills in 50 minutes).

`crowdsec-bouncer-state.patch` makes instances of the same middleware name
share one `sharedClientState` (keyed by name + sha256 of the resolved
config): one captcha key set = one state; a config change (pinned-IP
refresh) rebuilds it. The stream/metrics tickers were already package-level
singletons upstream — the patch extends the same idea to the clients.

To bump the plugin version: replace `embedded-plugins/crowdsec-bouncer/`
with the new upstream tag, re-apply the same changes (or regenerate the
patch with `diff -ruN` against the pristine copy), run the plugin suite
(`go vet ./... && go test ./...` inside `golang:<GO_VERSION>-alpine`), and
bump `PLUGIN_CROWDSEC_VERSION` in `versions.conf` **together with**
`traefik.yaml.template`.

## Portability (macOS / Debian / Ubuntu / Arch · arm64 / x86_64)

- The dockerfile **hardcodes no architecture**: it uses `ARG TARGETARCH`, which
  BuildKit sets to the platform running the build (or the one passed via
  `--platform linux/amd64|linux/arm64` for cross-building; with
  `CGO_ENABLED=0` the Go cross-compile is free). Same dockerfile on an M-series
  Mac mini, an x86 VPS, or an Ampere ARM.
- `build.sh` and `smoke-test/run.sh` are **bash 3.2 compatible** (operator
  script rule) and only need `docker` + `curl` + `python3`.
- Base images with verified arm64/amd64 variants: `golang:1.27-alpine`,
  `alpine:3.25`.

## Build ritual (on host-g)

```bash
cd ~/docker/traefik/traefik-build
./build.sh                # → local/traefik-compiled:v3.8.3 (+ :latest)
```

5-15 min the first time (clones traefik, downloads Go modules, builds the
webui). Subsequent runs reuse the docker cache.

## Centralized publishing (CI → ghcr.io) — recommended model

`.github/workflows/build-traefik.yml` builds **linux/amd64 + linux/arm64** with
GitHub Actions and publishes to `ghcr.io/<owner>/traefik-compiled` when
`traefik-build/**` changes on main or feat/compiled-traefik (or manually:
*workflow_dispatch*). Actions are pinned by commit SHA.

- **Built once** in CI; each host just downloads its architecture. Each
  architecture builds on its **native runner** (x86 for amd64, `ubuntu-24.04-arm`
  for arm64 — free for public repos): no QEMU emulation anywhere, both legs in
  parallel, and the Go builder cross-compiles on top of that (`CGO_ENABLED=0`).
- **Nothing ships untested**: each architecture job pushes its image **by
  digest only** (untagged). The linux/amd64 leg is pulled back and run through
  the smoke test (`smoke-test/run.sh` ASSERTS: version pin, routers enabled,
  403 enforcement, native registration, no yaegi activity). The `merge` job —
  which unites both manifests under the published tags (`version`, `latest`,
  `sha-<commit>`) — only runs if the smoke test passed. A red smoke test
  publishes nothing.
- **Trust**: your CI, your audited source, your registry — not a third-party
  artifact.
- **Tag hygiene**: a `concurrency` group prevents two runs racing on the same
  tags; every push also publishes an immutable `sha-<commit>` tag and the job
  summary records the multi-arch digest (the `BuildDate` stamp makes rebuilds
  of the same version differ, so the digest is the bit-precise reference).
- **Version sync enforced**: CI fails if `PLUGIN_CROWDSEC_VERSION` in
  `versions.conf` is not referenced in `traefik.yaml.template` — the compiled
  runtime and the yaegi runtime must always embed/load the same plugin.
- **Hosts** (after the first publish; the package is born private and linked to
  the repo):
  ```bash
  docker login ghcr.io            # once per host (GitHub token)
  docker pull ghcr.io/pinano/traefik-compiled:v3.8.3
  # then point the edge image at that tag (phase 2) + make start
  ```
- If you prefer no login: make the package **public** on GitHub (no secrets
  inside: upstream traefik + public plugin).

## Smoke test (disposable container, does not touch the edge)

```bash
cd smoke-test
./run.sh local/traefik-compiled:v3.8.3 8099
```

The script ASSERTS its success criteria and exits non-zero on any failure (it
is CI-gating: the workflow runs it before pushing anything):

- `traefik version` answers with a Version line;
- every router in the API comes up `enabled`;
- a request through the bouncer is **enforced** (403, live mode fail-closed
  with the LAPI unreachable);
- the logs show `Building natively-compiled plugin (yaegi not involved)`;
- no real yaegi activity in the logs.

The LAPI is intentionally unreachable; bouncer errors about the LAPI are
expected — what we verify is native middleware registration and enforcement.
The API port is bound to **loopback only** (unauthenticated by design; the test
may run on the edge host itself).

## Phase 2 — edge swap (implemented; requires the NEW CI image)

1. **Static config**: when `TRAEFIK_IMAGE` contains `traefik-compiled`,
   `scripts/init.d/04-assets.sh` generates the static config WITHOUT the
   `experimental.plugins` block (if present, traefik would yaegi-download the
   same module needlessly at boot).
2. **Image**: `docker-compose-edge.yaml` uses `image: ${TRAEFIK_IMAGE:-traefik:v3.8.3}`.
   Set in `.env`:
   ```bash
   TRAEFIK_IMAGE=ghcr.io/pinano/traefik-compiled:v3.8.3
   make start
   ```
3. **Canary first** (mandatory workflow): the canary image defaults to prod's
   running image, but accepts an override — it also omits `experimental.plugins`
   from the canary static config when the override is a compiled one:
   ```bash
   CANARY_IMAGE=ghcr.io/pinano/traefik-compiled:v3.8.3 ./scripts/canary.sh up
   ./scripts/canary.sh test    # 200 + AppSec 403 + captcha E2E + API state
   ./scripts/canary.sh down
   ```
4. **Rollback** (always possible): `TRAEFIK_IMAGE=traefik:v3.8.3` + `make start`
   (~8s). The dynamic config does not change in either case (same plugin key).

### Gotcha learned 2026-12-21: image vintage matters

The first swap attempt used the GHCR image built by the **old** pipeline
(binary at `/traefik`, not in PATH): the edge came up (ENTRYPOINT runs the
binary directly) but the compose healthcheck (`CMD traefik healthcheck`)
failed always → watchdog restart loop. Rollback was immediate; the swap must
only use an image built by the NEW pipeline (binary at `/usr/local/bin/`,
smoke-gated). Rule: **push the branch, wait for CI green, THEN swap.**

### Gotcha learned 2026-12-21 (2): compose does not re-pull an existing tag

Even after CI green, `make start` reused the LOCAL image under the same tag —
the pre-fix vintage from the first swap attempt — and the edge came up
unhealthy again: `docker compose up -d` never re-downloads an image that
already exists locally. Refresh the tag explicitly before a re-swap on a host
that pulled it before:

```bash
docker pull ghcr.io/pinano/traefik-compiled:v3.8.3   # refresh the tag
make start                                            # then recreate the edge
```

## Maintenance

- **Upgrading traefik**: bump `TRAEFIK_VERSION` in `versions.conf` and rebuild.
  If the hook stops applying (context moved in `builder.go`), regenerate the
  patch from the new version's `pkg/plugins/builder.go`.
- **Upgrading the plugin**: bump `PLUGIN_CROWDSEC_VERSION` here **and**
  `experimental.plugins.crowdsec.version` in `traefik.yaml.template` — they must
  always move in parallel (same plugin on both runtimes).
- The build is reproducible modulo `BuildDate`; the pins cover the rest.
