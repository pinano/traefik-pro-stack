# Backlog: plugin CrowdSec multi-instancia (claves captcha por cliente)

Estado: pendiente de retomar. Contexto (2026-12-21): el host alderaan con 3 sets
de claves en `captcha_keys.csv` deadlockeó yaegi al instanciar 8 middlewares
concurrentes (7 cargó una vez; 8 no). Con clientes aportando sus propias claves
captcha, el multi-set es requisito de negocio, no preferencia.

## Por qué existe este backlog

El plugin actual (maxlerebourg) soporta N middlewares que solo difieran en
claves captcha, pero cada set extra multiplica el riesgo de deadlock de yaegi
durante la instanciación concurrente en el (re)load de Traefik. Techo empírico
real: ~2-3 sets.

## Vías de escape evaluadas

1. **Fork multi-instancia** (`david-garcia-garcia/crowdsec-bouncer-traefik-plugin`
   v1.9.7, en el catálogo oficial): reescritura con conexiones con nombre y
   compartibles — 1 middleware dueño de LAPI (stream) + N middlewares
   por-cliente que solo aportan su captcha (`bouncerEnabled: true` +
   `captchaEnabled: true` + `lapiInstanceName: shared`). Esquema de config
   distinto al plugin actual (`lapiEnabled/lapiKey/...` vs
   `crowdsecLapiKey/...`). Sigue siendo yaegi: la ventana de deadlock se
   reduce (New() más ligero) pero no está verificado que desaparezca.
2. **yaegi v2** (Traefik ≥3.8, experimental, upstream sin terceros):
   `experimental.defaultRuntimeVersion: v2` en static config. Motor nuevo con
   guardrails. Combinable con el fork en el mismo prototipo.
3. **Traefik con plugins compilados** (`david-garcia-garcia/traefik-with-plugins`):
   la solución definitiva (sin yaegi, sin deadlock) pero descartada por el
   usuario: dependencia de terceros demasiado gorda (binario entero del proxy).

## Plan de migración (fase 1-2 listas para prototipar en oracle)

1. Declarar ambos plugins en el static config (conviven bajo claves distintas
   en `experimental.plugins`).
2. `generate-config.py`: opción `CROWDSEC_PLUGIN_VARIANT=fork` que emite el
   schema nuevo:
   - `crowdsec-lapi-shared`: dueño de la conexión LAPI (stream), con router
     dummy (requisito del fork: todo middleware debe colgar de algún router
     para cargarse).
   - `crowdsec-check{setN}{,-assets}`: por cliente, `bouncerEnabled: true` +
     captcha propio + `lapiInstanceName: shared`.
   - Conservar el naming → el censo del audit (2N+2) no cambia.
3. Prototipo en oracle: CSV sintético de 10-20 sets + tormenta de reloads
   (¿carga? ¿cuántas de 10?) — medir fork solo, yaegi v2 solo, y fork+v2.
4. Veredicto por datos → despliegue por host o revert.

## Red de seguridad actual mientras tanto

`config/watchdog/check-traefik.sh` reinicia automáticamente Traefik tras 3
chequeos unhealthy consecutivos (cooldown 1h, aviso Telegram, escalado a
intervención manual si persiste). Con un host multi-set, contar con que el
deadlock puede repetir en cada reload: reducir a 1 set mientras tanto.
