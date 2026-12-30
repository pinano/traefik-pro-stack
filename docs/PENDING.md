# Tareas pendientes

## [P0] Fuga de memoria/goroutines en recargas dinámicas de Traefik (host-a)

**Incidente 2026-12-30**: 72 certs ACME caducaron a la vez (35 multi-SAN de 30 SANs,
`TRAEFIK_TLS_BATCH_SIZE=30`) → ~540 recargas dinámicas en minutos → fuga de
~2.700 goroutines + ~175 MiB por recarga → OOM crash-loop (35+ kills en 50 min,
incluso con cgroup de 16G). Ventana crítica siguiente: **2027-01-21**
(el siguiente lote multi-SAN entra en ventana de renovación).

**Confirmado upstream** (familia #11119/#13235/#13618/#13704/#13584): los middlewares
per-router no se cierran en recargas; v3.8.3 es la última 3.8.x — sin parche.

**No reproducible en sintético** (host-g, harness `/tmp/opencode/traefik-leak/`):
ni rateLimit × 1000, ni cadena completa × 1000, ni imagen compilada con plugin —
la fuga requiere el entorno real de host-a (tráfico vivo durante recargas y/o escala real).

### Pendiente
- [ ] Canary en host-a con `routers-generated.yaml` real: `api.debug: true`, 3-5
  recargas dinámicas, capturar `debug/pprof/goroutine?debug=1` y `/heap` para
  identificar la función exacta que fuga.
- [ ] Diseñar/implementar la reducción de multiplicación routers×middlewares en
  `generate-config.py`: mover `global-ratelimit` + `crowdsec-check` a nivel de
  entrypoint (2726 instancias → ~2). Matiz de semántica a decidir: el tier de
  assets (100/200) se subsume en el global (60/120); el escudo pasa a ser global
  real por IP (hoy un atacante multiplica 60 rps × 680 dominios).
- [ ] Evaluar `httpChallenge` vs `tlsChallenge` en canary (¿evita las 2 recargas
  por SAN?). Cuidado con dominios tras CDN que rompan http-01.
- [ ] Revisar `traefik-build/embedded-plugins/embedded.go`: evitar emitir
  "Building natively-compiled plugin" 2726 veces por recarga.
- [ ] Seguir issues upstream (#11119, #13618, #13704) por si sale release parcheada
  → bump de `TRAEFIK_IMAGE` en `traefik-build`.
