# Backlog: multi-instance CrowdSec plugin (per-client captcha keys)

Status: to be picked up. Context (2026-12-21): the alderaan host with 3 key sets
in `captcha_keys.csv` deadlocked yaegi while instantiating 8 concurrent
middlewares (7 loaded once; 8 did not). With clients supplying their own captcha
keys, multi-set is a business requirement, not a preference.

## Why this backlog exists

The current plugin (maxlerebourg) supports N middlewares differing only in
captcha keys, but each extra set multiplies the yaegi deadlock risk during
concurrent instantiation on Traefik (re)load. Real empirical ceiling: ~2-3 sets.

## Evaluated escape paths

1. **Multi-instance fork** (`david-garcia-garcia/crowdsec-bouncer-traefik-plugin`
   v1.9.7, in the official catalog): rewrite with named, shareable connections —
   1 middleware owning LAPI (stream) + N per-client middlewares that only supply
   their captcha (`bouncerEnabled: true` + `captchaEnabled: true` +
   `lapiInstanceName: shared`). Config schema differs from the current plugin
   (`lapiEnabled/lapiKey/...` vs `crowdsecLapiKey/...`). Still yaegi: the
   deadlock window shrinks (lighter New()) but its disappearance is unverified.
2. **yaegi v2** (Traefik ≥3.8, experimental, upstream without third parties):
   `experimental.defaultRuntimeVersion: v2` in static config. New engine with
   guardrails. Combinable with the fork in the same prototype.
3. **Traefik with compiled plugins** (`david-garcia-garcia/traefik-with-plugins`):
   the definitive solution (no yaegi, no deadlock) but rejected by the user:
   too large a third-party dependency (the proxy's entire binary).

## Migration plan (phases 1-2 ready to prototype on oracle)

1. Declare both plugins in the static config (they coexist under distinct keys
   in `experimental.plugins`).
2. `generate-config.py`: a `CROWDSEC_PLUGIN_VARIANT=fork` option emitting the
   new schema:
   - `crowdsec-lapi-shared`: owner of the LAPI connection (stream), with a
     dummy router (fork requirement: every middleware must hang off some router
     to be loaded).
   - `crowdsec-check{setN}{,-assets}`: per client, `bouncerEnabled: true` +
     own captcha + `lapiInstanceName: shared`.
   - Keep the naming → the audit census (2N+2) does not change.
3. Prototype on oracle: synthetic CSV with 10-20 sets + a reload storm (does it
   load? how many out of 10?) — measure fork only, yaegi v2 only, and fork+v2.
4. Data-driven verdict → per-host deployment or revert.

## Current safety net meanwhile

`config/watchdog/check-traefik.sh` automatically restarts Traefik after 3
consecutive unhealthy checks (1h cooldown, Telegram alert, escalation to manual
intervention if it persists). On a multi-set host, assume the deadlock can recur
on every reload: reduce to 1 set meanwhile.

## Note (2026-12-21): compiled-Traefik experiment

The `feat/compiled-traefik` branch prototyped path 3 in-house (own build, not
the third-party image): Traefik v3.8.3 compiled with the upstream bouncer
plugin embedded natively (see `traefik-build/README.md`). Smoke test passed
(native registration + enforcement, zero yaegi activity). If it is adopted,
this backlog's paths 1-2 become unnecessary: the generator's existing multi-set
mode (2N+2 middlewares) runs without any interpreter, removing the startup
deadlock risk entirely.
