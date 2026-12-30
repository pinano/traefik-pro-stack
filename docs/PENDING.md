# Tareas pendientes

## [P0] Fuga de memoria/goroutines en recargas dinámicas de Traefik (host de producción)

**Incidente 2026-12-30**: 72 certs ACME caducaron a la vez (35 multi-SAN de 30 SANs,
`TRAEFIK_TLS_BATCH_SIZE=30`) → ~540 recargas dinámicas en minutos → fuga de
~2.700 goroutines + ~175 MiB por recarga → OOM crash-loop (35+ kills en 50 min,
incluso con cgroup de 16G). Ventana crítica siguiente: **2027-01-21**
(el siguiente lote multi-SAN entra en ventana de renovación).

**Confirmado upstream** (familia #11119/#13235/#13618/#13704/#13584): los middlewares
per-router no se cierran en recargas; v3.8.3 es la última 3.8.x — sin parche.

**No reproducible en sintético** (host canario, harness desechable):
ni rateLimit × 1000, ni cadena completa × 1000, ni imagen compilada con plugin —
la fuga requiere el entorno real del host afectado (tráfico vivo durante recargas y/o escala real).

### Pendiente
- [ ] Canary en el host afectado con `routers-generated.yaml` real: `api.debug: true`, 3-5
  recargas dinámicas, capturar `debug/pprof/goroutine?debug=1` y `/heap` para
  identificar la función exacta que fuga.

#### Estado del estudio (2026-12-30)

- **Fase A (offline) NEGATIVA** con la config real a escala completa
  (54.129 líneas, ~2717 adjuntos de plugin por recarga verificados en logs):
  15 y 30 recargas sin tráfico → goroutines planas (35-39), RSS en meseta
  (~350-390 MB, sin crecimiento). Artefactos en el host afectado:
  `data/leak-canary-20261230-220647` y `...-220755`. Conclusión: la recarga en
  frío a escala NO fuga — el multiplicador de middlewares por sí solo no
  reproduce el OOM.
- **Fase C (tráfico) NEGATIVA**: 30 recargas × ~95 reqs concurrentes
  (3.034 peticiones, 4 workers) → goroutines planas (41-57, picos transitorios
  bajo la carrera, reposo ~41), RSS en meseta (~350-390 MB). Artefacto:
  `data/leak-canary-20261230-221602`. Matiz: el dominio elegido fue el primer
  Host del fichero (`example.org`, 302 → probable router de redirección,
  cadena corta) y la LAPI del canario estaba muerta (fail-open).
- **Fase C2 (live)**: modo `live` del harness — tráfico concurrente sobre un
  dominio con cadena completa (selección por `crowdsec-check` adjunto) y el
  canario unido a las redes reales del stack (`traefik`, `crowdsec`, `anubis`):
  LAPI, Redis, AppSec, Anubis y error-pages vivos. Sin publicar más que
  loopback; la clave bouncer solo consulta decisiones. Validado en el host canario.
  Pendiente de ejecución.
- **Fase C2 (live) NEGATIVA**: 30 recargas con ~96 reqs concurrentes
  cada una (3.096 peticiones) a través de la cadena completa y LÓGICA VIVA —
  LAPI, Redis, AppSec y Anubis reales (redes del stack adjuntas al canario),
  cero errores del plugin, dominio con `crowdsec-check` adjunto (el 302 es el
  reto PoW de Anubis real). Goroutines planas (40-51, reposo ~41), RSS en
  meseta (~350-390 MB), 2.717-5.434 builds de plugin por recarga. Artefacto:
  `data/leak-canary-20261230-222343`.
- **Fase B (tormenta ACME real) — decisión del operador**. Las Fases A/C/C2
  descartan recarga en frío, recarga bajo tráfico y recarga bajo tráfico con
  servicios vivos. Quedan: (a) el evento ACME real (renovaciones tls-alpn-01
  con su Present/CleanUp por SAN y cientos de recargas en minutos), (b) HTTP/3
  (no replicable en el canario), (c) el envejecimiento largo (la fuga quizá
  necesita cientos de recargas acumuladas, no 30).
  **Plan recomendado (sin ventana)**: instrumentar producción con un knob
  opt-in `TRAEFIK_DEBUG_PPROF` (api.debug + api.insecure en el template
  estático; el :8080 interno nunca se publica fuera del host) y muestrear
  goroutines/RSS/pprof cada minuto desde un script durante la tormenta real
  del **2027-01-21**. Con `TRAEFIK_MEM_LIMIT=16G` y el watchdog pagando cada
  hora, la ventana se atraviesa con datos en lugar de a ciegas.
  **Alternativa**: ventana manual de mantenimiento donde el canary posea
  80/443 + copia de acme.json y se fuerce la renovación completa del lote.
- Hipótesis restantes para el ingrediente que falta: el propio evento ACME
  (Present/CleanUp por SAN + cientos de recargas encadenadas), HTTP/3 (no
  replicable en el canario) o la acumulación a muy largo plazo (>30 recargas).
  La Fase B instrumentada discrimina las tres.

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
- **Fase B (ventana de mantenimiento)**: canario con tls-alpn-01
  que posea 80/443 para reproducir la tormenta ACME real (requiere parada de prod).
- **Fase C (tráfico vivo)**: config real + requests concurrentes durante las
  recargas (`ab`/`hey` contra un dominio con escudo).

Lecciones ya incorporadas al script (verificadas en el host canario 2026-12-30):
1. Las recargas reales exigen cambiar el **YAML parseado**: editar solo comentarios
   no dispara `traefik_config_reloads_total` (el hash-check salta la aplicación).
   El script alterna un fichero-marcador diminuto con `mv` atómico.
2. pprof vive en la **API**, no en el entrypoint de métricas: hace falta
   `api.insecure: true` + `api.debug: true` (en el canario, `:8080` solo escucha
   en 127.0.0.1).
3. Montar `config/traefik/captcha.html` en el canario: sin él el middleware
   bouncer falla validación y esos routers no construyen cadena (repro sesgado).

- [x] **IMPLEMENTADO (2026-12-30): compartir el estado del bouncer por middleware**
  en el edge compilado (`4a7c257`) — NO el enfoque entrypoint descartado antes:
  el multi-key captcha (claves por cliente) impide una cadena entrypoint por
  Host, y el rate limit por-router no es el que fuga. El patch vendoriza el
  plugin upstream (v1.8.5, pristine) y comparte UN estado de clientes
  (LAPI/Redis/captcha) por nombre de middleware + hash de config resuelta:
  ~2726 instancias completas → ~8 estados compartidos (uno por juego de claves
  + ban-only + variantes assets). Semántica de config intacta. Upstreamable a
  maxlerebourg. **VALIDADO (2026-12-30): canary live en el edge grande** — 5
  recargas con LAPI/Redis/AppSec/Anubis vivos y config real: goroutines planas
  (36→53), RSS sin deriva (251-296 MB), 532 peticiones, audit 29 PASS / 0 FAIL,
  4094 routers enabled. Release sellada: `v2026.12.30.1`. Queda: flota vía
  `make update` + confirmación definitiva con la tormenta real del
  **2027-01-21**.
  Ficheros: `traefik-build/embedded-plugins/crowdsec-bouncer{,-state.patch}`,
  `traefik-build/dockerfile`.
- [ ] Evaluar `httpChallenge` vs `tlsChallenge` en canary (¿evita las 2 recargas
  por SAN?). Cuidado con dominios tras CDN que rompan http-01.
- [ ] Seguir issues upstream (#11119, #13618, #13704) por si sale release parcheada
  → bump de `TRAEFIK_IMAGE` en `traefik-build`.
