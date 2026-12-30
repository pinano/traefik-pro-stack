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

#### Harness listo: `scripts/debug-traefik-leak-canary.sh`

Automatiza lo anterior de forma aislada (sin tocar puertos de producción):

```bash
# En el host bajo estudio (raíz del repo), tras git pull:
sudo ./scripts/debug-traefik-leak-canary.sh 15
# Artefactos en ./data/leak-canary-<ts>/{timeline.txt, pprof-goroutine-*.txt,
# pprof-heap-*.txt, dynamic/}  → adjuntar el directorio al informe.
docker rm -f traefik-leak-canary   # limpieza
```

- **Fase A (offline, este script)**: recargas dinámicas sin tráfico. Veredicto
  automático: ≥100 goroutines de delta = fuga confirmada; 20-99 = subir recargas.
- **Fase B (ventana de mantenimiento, solo host-a)**: canario con tls-alpn-01
  que posea 80/443 para reproducir la tormenta ACME real (requiere parada de prod).
- **Fase C (tráfico vivo)**: config real + requests concurrentes durante las
  recargas (`ab`/`hey` contra un dominio con escudo).

Lecciones ya incorporadas al script (verificadas en host-g 2026-12-30):
1. Las recargas reales exigen cambiar el **YAML parseado**: editar solo comentarios
   no dispara `traefik_config_reloads_total` (el hash-check salta la aplicación).
   El script alterna un fichero-marcador diminuto con `mv` atómico.
2. pprof vive en la **API**, no en el entrypoint de métricas: hace falta
   `api.insecure: true` + `api.debug: true` (en el canario, `:8080` solo escucha
   en 127.0.0.1).
3. Montar `config/traefik/captcha.html` en el canario: sin él el middleware
   bouncer falla validación y esos routers no construyen cadena (repro sesgado).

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
