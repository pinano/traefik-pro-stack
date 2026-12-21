# Traefik compilado con el plugin CrowdSec embebido (experimento)

## Por qué

Hoy el bouncer CrowdSec se ejecuta dentro de Traefik vía **yaegi** (intérprete
de Go embebido). Esa clase de runtime tiene una patología demostrada en este
stack: la **instanciación concurrente de plugins interpretados puede colgar
Traefik entero** (7 middlewares cargan, el 8º hace deadlock — alderaan
2026-12-21; incidente del 2026-12-20 con goroutine dumps). De ahí salieron dos
parches defensivos: el pinning de IPs del generador y el drift-check del
watchdog.

Compilar el plugin **dentro del binario** elimina yaegi por completo:

- sin frame-locks de yaegi → la clase entera de deadlock desaparece;
- el plugin usa DNS/Go normal → el pinning de IPs y sus alertas dejan de tener
  razón de ser (futuro: el generador podría volver a usar nombres);
- arranque más rápido y una imagen propia de ~100 MB en vez del binario oficial
  + descarga de módulo git en cada arranque.

## Qué hay aquí

| Fichero | Papel |
|---|---|
| `versions.conf` | Pins de build: traefik `v3.8.3` (= producción) + plugin `v1.8.5` (= `traefik.yaml.template`) |
| `dockerfile` | Multi-stage: clona traefik, aplica el hook, compila webui + binario |
| `embedded-plugins/builder.patch` | Hook de 5 líneas en `Builder.Build()` — comprueba el registro embebido **antes** que ninguna maquinaria yaegi |
| `embedded-plugins/embedded-registry.go` | Registro minimal: solo `crowdsec` (la clave que usa nuestra config generada) |
| `build.sh` | Wrapper de `docker build` → `local/traefik-compiled:<versión>` |
| `smoke-test/` | Prueba aislada: plugin registrado **sin** `experimental.plugins` en el static config |

## Análisis de confianza (de dónde sale cada pieza)

Basado en los parches **públicos y auditables** de
`david-garcia-garcia/traefik-with-plugins`, reducidos a lo mínimo:

- `builder.patch` es **idéntico byte a byte** al suyo: 5 líneas que llaman a
  `BuildEmbeddedPlugin` si el nombre del plugin está en el registro.
- `embedded-registry.go` es versión propia minimal de su registro (el suyo
  trae 6 plugins + remapeo por env; el nuestro solo `crowdsec`).
- El dockerfile es el suyo sin: plugins-local, fork del bouncer, vendor dance
  ni hub-removal. Solo traefik upstream + 1 módulo público.

Nada oculto: cada línea de Go compilada está en este directorio o en los dos
repos upstream citados.

## Ritual de build (en oracle)

```bash
cd ~/docker/traefik/traefik-build
./build.sh                # → local/traefik-compiled:v3.8.3 (+ :latest)
```

5-15 min la primera vez (clona traefik, descarga módulos Go, compila la webui).
Las siguientes reusará la caché de docker.

## Smoke test (contenedor desechable, no toca el edge)

```bash
cd smoke-test
./run.sh local/traefik-compiled:v3.8.3 8090
```

Éxito = `traefik version` reporta 3.8.3, los logs enseñan
`Building natively-compiled plugin (yaegi not involved)`, el router `smoke@file`
aparece `enabled` en la API y **cero menciones de yaegi**. El LAPI es
intencionalmente inalcanzable: los errores del bouncer hacia el LAPI son
esperados; lo que se prueba es el registro nativo del middleware.

## Fase 2 — swap en el edge (NO ejecutar sin ir-ahead explícito)

1. **Flag del generador** (pendiente de implementar): cuando la imagen es la
   compilada, omitir el bloque `experimental.plugins` del static config
   (si estuviera presente, traefik intentaría descargar el módulo por yaegi y
   fallaría al no necesitarlo). Manual para el experimento.
2. Swap: en `docker-compose-edge.yaml`, `image: local/traefik-compiled:v3.8.3`
   (o tag en `.env`) → `make start` → verificar edge + `make audit`.
3. **Rollback** (siempre posible): devolver `image: traefik:v3.8.3` + restaurar
   el bloque `experimental.plugins` → `make start`. La config dinámica generada
   no cambia en ningún caso (mismo plugin, misma clave `crowdsec`).

## Portabilidad (macOS / Debian / Ubuntu / Arch · arm64 / x86_64)

- El dockerfile **no hardcodea arquitectura**: usa `ARG TARGETARCH`, que BuildKit
  fija a la plataforma que ejecuta el build (o la que se pase con
  `--platform linux/amd64|linux/arm64` para cruzar; con `CGO_ENABLED=0` el
  cross-compile de Go es gratuito). Mismo dockerfile en un Mac mini M-series,
  un VPS x86 o un Ampere ARM.
- `build.sh` y `smoke-test/run.sh` son **bash 3.2 compatible** (regla del stack
  para scripts de operador) y solo dependen de `docker` + `curl` + `python3`.
- Imágenes base con variantes arm64/amd64 verificadas: `golang:1.27-alpine`,
  `alpine:3.25`.

## Mantenimiento

- **Actualizar traefik**: subir `TRAEFIK_VERSION` en `versions.conf` y rebuild.
  Si el hook del patch deja de aplicar (contexto movido en `builder.go`),
  regenerar el patch desde el `pkg/plugins/builder.go` de la nueva versión.
- **Actualizar el plugin**: subir `PLUGIN_CROWDSEC_VERSION` aquí **y**
  `experimental.plugins.crowdsec.version` en `traefik.yaml.template` — deben
  ir siempre en paralelo (mismo plugin en ambos runtimes).
- El build es reproducible modulo `BuildDate`; los pins hacen el resto.
