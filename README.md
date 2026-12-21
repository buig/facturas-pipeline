# facturas-pipeline

Automatización del flujo de facturas/recibos de 3 empresas (Abanicos
Mon Air SL, Palmitair SL y Fercal Proyectos Integrales SL): llegan a
distintas carpetas del NAS de la fábrica → se clasifican (reglas + IA)
→ las recibidas se imprimen → se copian a su carpeta destino en el
propio NAS (estructura "TOMARIAL") → se suben al NAS Synology de la
asesoría externa, para que no tenga que ir a buscarlas a mano.

Todo corre en **buigserver** (Ubuntu 22, `~antonio@buigserver:~/sites/facturas-pipeline`),
alcanzable desde fuera como `vifema.ddns.net`, orquestado con
`docker compose`.

## Flujo completo, de principio a fin

```
NAS (CIFS)                         SQLite (data/registry.db, tabla "files")
───────────                        ──────────────────────────────────────
CAJON/                  ──┐
  (recibidas, sin         │
   empresa todavía)       │   watcher          → nuevo
                          │   (hashea y da
FACTURAS PDF/{AÑO}/       │    de alta cada
  FERCAL/EMITIDAS         │    fichero nuevo)
  MON AIR/FACTURAS        │
  PALMITAIR/FACTURAS    ──┘
                              classifier        → clasificado_regla
                              (CIF/fecha por       | clasificado_ia
                               regla; si no,        | error_clasificacion
                               Claude Haiku)

                              mover             → copiado_nas
                              - imprime (CAJON,    (o error_temporal_copia)
                                según proveedor,
                                ver más abajo)
                              - copia a destino
                                TOMARIAL
                              - archiva el
                                original en
                                CAJON/PROCESADOS

                              uploader          → subido_qnap_at
                              (Playwright contra   (o error_upload)
                               el Synology DSM
                               de la asesoría)

                              dashboard (panel web, puerto 8090):
                              historial completo, pendientes de cada
                              tipo, errores para revisar a mano, y la
                              configuración de impresión por proveedor.
```

Cada fase solo toca las filas del estado que le corresponde, así que
cualquiera se puede reiniciar sin duplicar trabajo ni perder lo ya
hecho. Un fallo en una fase no bloquea las demás (p.ej. si el Synology
de la asesoría está caído, se sigue imprimiendo y copiando en el NAS
local con normalidad; el uploader simplemente reintentará solo).

## Servicios (`docker-compose.yml`)

### `cups` — servidor de impresión
Contenedor CUPS aislado (sin `privileged`, sin montar nada del host
salvo sus propios volúmenes de config/spool). Expone el puerto `631`
para administración (añadir colas) y para que `mover` le mande
trabajos de impresión por IPP (`lp -h cups:631 ...`). Las colas se
crean con `cups/add-printer.sh <nombre_cola> <ip_impresora>` usando
IPP Everywhere (sin driver específico; cualquier impresora de red de
los últimos ~10 años lo soporta). Su `cupsd.conf` solo acepta
conexiones desde `localhost`, la LAN de la oficina, la tailnet y la
subred docker interna (`172.28.0.0/16`, fija a propósito en
`docker-compose.yml` para poder autorizarla aquí).

### `watcher` — detección de archivos nuevos
Vigila por sondeo periódico (nada de `inotify`: son carpetas en red
CIFS, no siempre fiables para eventos del filesystem) las 4 carpetas
de `common/config/fuentes.json` — CAJON (recibidas) y una por empresa
para emitidas. Por cada archivo nuevo desde `FECHA_INICIO_PROCESADO`
(para no tocar el histórico ya existente), espera a que su tamaño sea
estable, calcula su hash y lo da de alta en SQLite con el
origen/tipo/empresa que ya se sepan por la propia carpeta. No
clasifica, no imprime, no copia ni borra nada.

### `classifier` — clasificación (reglas + IA)
Completa lo que falte por fila: para CAJON, la empresa (por CIF
encontrado en el texto, usando `common/config/empresas.json`) y el mes
de la factura; para emitidas, solo el mes (la empresa ya viene fija de
la propia carpeta). Primero reglas (CIF exacto, fecha por regex);
si no hay una respuesta clara, usa la API de Anthropic (texto o imagen
si está escaneada) con `claude-haiku-5-5` por defecto. No mueve, copia,
borra ni imprime nada.

### `mover` — impresión, copia y archivado
Una vez clasificada la fila:
- **Imprime** (solo recibidas de CAJON, según `fuentes.json`:
  `"imprimir": true`) **en paralelo e independiente de la
  clasificación** — no hace falta esperar a que la IA identifique la
  factura para sacarla en papel. Precisamente por eso, para decidir si
  imprimir solo las primeras páginas de un proveedor concreto (ver
  pestaña **Proveedores** del panel, más abajo) no puede usar el campo
  `proveedor` que rellena el `classifier` — todavía no existe en ese
  momento — así que lee el texto de las 2 primeras páginas del PDF y lo
  compara contra la configuración guardada en SQLite (nombre, CIF o
  nombres alternativos). Si no reconoce a nadie con seguridad, imprime
  completa (comportamiento por defecto). La impresión es a doble cara
  por defecto (`PRINTER_SIDES`, ver tabla de variables).
- **Copia** el archivo a su carpeta destino en el NAS, estructura
  `FACTURAS RECIBIDAS PDF + emitidas (TOMARIAL)/<EMPRESA>/<AÑO>/<MM>-<MES>/<MM>-<EMITIDAS|RECIBIDAS>/`
  (la crea si no existe). Las recibidas con fecha de factura y
  proveedor conocidos se renombran al copiarlas a
  `YYMMDD-PROVEEDOR-F-nombre_original.ext`; si falta alguno de los dos
  datos, se conserva el nombre original y queda marcado para revisión
  en la pestaña **Renombrar** del panel.
- **Archiva** el original (solo CAJON) en una subcarpeta `PROCESADOS`
  dentro de su propia carpeta, una vez copiado con éxito. Si algo
  falla, el original se queda donde estaba para poder ver por qué. Las
  emitidas nunca se tocan (su carpeta es la fuente real, no una
  bandeja de entrada).

### `uploader` — subida a la asesoría
Playwright headless contra el File Station del Synology DSM de la
asesoría (`ASESORIA_QNAP_*`; el nombre "QNAP" es heredado del proyecto
— el sistema real es un Synology, no un QNAP). Por cada fila ya
copiada al NAS local y pendiente de subir: abre un navegador y una
sesión nuevos desde cero (login, File Station, navegación/creación de
carpetas, subida, cierre), uno completo por fichero — así cualquier
ventana que quede mal (minimizada, un visor de PDF tapando File
Station, un menú abierto...) no contamina el siguiente archivo. La
carpeta de empresa en el Synology se traduce con
`common/config/empresas_synology.json` (sus nombres de carpeta no
tienen por qué coincidir con los del NAS local). Aislado del resto del
pipeline: si falla, no afecta a impresión ni copia, solo queda
pendiente de reintentar.

### `dashboard` — panel web (solo lectura, salvo Proveedores)
FastAPI + Jinja2, pensado solo para LAN/tailnet (puerto `8090` por
defecto, publicado en todas las interfaces pero **nunca** dado de alta
en el proxy público ni reenviado por el router). Pestañas:
- **Tramitadas** — totales por empresa, desglose por mes, e historial
  completo (hasta 1000 filas) de todo lo copiado al NAS, con su estado
  de subida a la asesoría.
- **Pendientes de subir** / **Pendientes de copiar** / **Renombrar** —
  colas de trabajo pendiente de cada fase.
- **Revisión manual** — filas con `error_clasificacion` o
  `error_permanente`: no se reintentan solas, hay que mirarlas.
- **Proveedores** — alta/edición/baja de la configuración de impresión
  por proveedor (ver más abajo). Es la **única** parte del panel que
  escribe en la base de datos; todo lo demás es estrictamente de solo
  lectura.

## Impresión parcial por proveedor (pestaña "Proveedores")

Pensado para proveedores cuyas facturas tienen muchas páginas de las
que solo interesan las primeras (ejemplo real: Orange → imprimir solo
las 2 primeras). Se gestiona en SQLite, no en un JSON, porque a
diferencia de `empresas.json` (3 empresas propias, fijas, se tocan a
mano en el servidor) los proveedores se dan de alta sobre la marcha
según van llegando facturas nuevas, y conviene poder hacerlo desde el
panel sin tocar el servidor.

Tabla `proveedores_impresion` (ver `common/proveedores.py`):

| Campo | Significado |
|---|---|
| `nombre` | Nombre del proveedor (único). |
| `cif` | Opcional, para afinar la detección. |
| `nombres_alternativos` | Opcional, lista de nombres comerciales adicionales que también lo identifican en el texto de la factura. |
| `modo_impresion` | `completa` (por defecto) o `primeras_paginas`. |
| `paginas` | Solo si `modo_impresion = primeras_paginas`: cuántas páginas, siempre desde la primera. |

Si un proveedor no está configurado, o el texto de la factura no
permite reconocerlo con seguridad (no aparece ninguno, o aparece más
de uno), se imprime completa. Nunca se arriesga a imprimir de menos
por una detección ambigua.

## El registro SQLite (`data/registry.db`)

### Tabla `files`
Cada fila progresa por estos estados:

```
nuevo
  -> clasificado_regla | clasificado_ia          (classifier)
  -> copiado_nas                                  (mover)
  -> (en paralelo: printed_at, subido_qnap_at)     (mover / uploader)
```

Estados de error, cada uno con significado distinto:
- `error_temporal` / `error_temporal_copia` — fallo técnico (red, API);
  se reintenta solo en el siguiente ciclo del módulo correspondiente.
- `error_clasificacion` — dato ambiguo, no técnico; requiere revisión
  manual en la pestaña **Revisión manual** (no se reintenta solo,
  repetiría el mismo resultado).
- `error_permanente` — el archivo ha desaparecido de su carpeta de
  origen; no se reintenta solo.

Además: `printed_at`, `copiado_nas_at`, `subido_qnap_at` (cada una
`NULL` hasta que ocurre; `error_upload` para el motivo si la subida
falla) y `revision_nombre` (motivo por el que no se pudo renombrar al
copiar, si aplica).

### Tabla `proveedores_impresion`
Ver sección anterior.

## Estructura del repo

```
common/
  db.py                     — esquema SQLite + conexión (con migración de columnas nuevas)
  proveedores.py            — CRUD y detección por texto de proveedores_impresion
  config/
    empresas.json           — las 3 empresas: id, nombre, CIF, nombres alternativos, carpeta NAS
    empresas_synology.json  — traduce la carpeta de empresa del NAS local al nombre exacto en el Synology de la asesoría
    fuentes.json            — las 4 carpetas de origen a vigilar (CAJON + 3 de emitidas)
cups/                       — Dockerfile + config CUPS + scripts de alta de impresoras
watcher/                    — ver "watcher" arriba
classifier/                 — ver "classifier" arriba
mover/                      — ver "mover" arriba
uploader/                   — ver "uploader" arriba
dashboard/                  — ver "dashboard" arriba (app.py + templates/index.html)
secrets/                    — credenciales (gitignored); copia los *.example sin esa extensión
data/                       — estado persistente (registry.db), gitignored
uploader-debug/             — capturas de depuración del uploader, gitignored
.env                        — configuración real (copia de .env.example), gitignored
docker-compose.yml          — orquesta todos los servicios
```

## Variables de entorno (`.env`, copiado de `.env.example`)

| Variable | Usada por | Por defecto | Qué es |
|---|---|---|---|
| `ANTHROPIC_API_KEY` | classifier | — (obligatoria) | API key para el fallback de clasificación por IA. |
| `ANTHROPIC_MODEL` | classifier | `claude-haiku-5-5` | Modelo a usar; cambiarlo aquí no requiere reconstruir la imagen. |
| `NAS_MOUNT_PATH` | watcher, classifier, mover, uploader | — (obligatoria) | Ruta del host donde está montado el recurso CIFS del NAS. Las rutas concretas (CAJON, destino, etc.) están en `fuentes.json`/`mover.py`, no aquí. |
| `FECHA_INICIO_PROCESADO` | watcher | `2026-10-01` | No se procesa nada anterior a esta fecha (evita tocar el histórico ya existente en las carpetas de emitidas). |
| `ASESORIA_QNAP_URL` / `ASESORIA_QNAP_USER` / `ASESORIA_QNAP_PASS` | uploader | — (obligatorias si se usa el uploader) | Credenciales y URL de QuickConnect del Synology DSM de la asesoría. El nombre "QNAP" es heredado; es un Synology. |
| `UPLOAD_SCOPE_PREFIX` | uploader | vacío | Acota las subidas a un prefijo de `destino_path` concreto, para probar sin relanzar todo el pipeline. Vacío = sin restricción. |
| `UPLOAD_SYNOLOGY_YEAR_LEVEL` | uploader | `false` | Si el Synology sí tiene un nivel de carpeta "año" (a día de hoy no lo tiene). |
| `UPLOAD_POLL_INTERVAL` | uploader | `120` | Segundos entre ciclos de subida. |
| `UPLOAD_HEADLESS` | uploader | `true` | `false` solo tiene sentido depurando con un servidor X disponible; normalmente se deja en `true` y se usan las capturas de `uploader-debug/`. |
| `DASHBOARD_PORT` | dashboard | `8090` | Puerto del panel en el host. Publicado en LAN/tailnet, nunca en el proxy público. |
| `PRINTER_QUEUE_NAME` | mover | vacío | Nombre **exacto** de la cola CUPS creada con `cups/add-printer.sh`. Si se deja vacío, el mover avisa en el log y no imprime nada (no bloquea el resto del pipeline). |
| `PRINTER_SIDES` | mover | `two-sided-long-edge` | Doble cara, volteo por el lado largo (hojas verticales). Alternativas: `two-sided-short-edge` (volteo por el lado corto) u `one-sided`/vacío (una sola cara). Requiere que el PPD de la impresora en CUPS admita la opción `sides`. |

Variables internas con valor por defecto en el código, no expuestas
hoy en `.env.example` ni en `docker-compose.yml` (para tocarlas hay
que añadirlas al bloque `environment:` del servicio correspondiente):
`CLASSIFIER_POLL_SECONDS` (10), `MIN_TEXT_LENGTH` (80),
`MOVER_POLL_SECONDS` (10), `STABLE_CHECK_SECONDS` (2),
`SCAN_POLL_SECONDS` (15), `EMPRESAS_CONFIG_PATH` /
`FUENTES_CONFIG_PATH` (rutas dentro del contenedor a los JSON de
`common/config/`), `CUPS_HOST`/`CUPS_PORT` (`cups`/`631`, el nombre de
servicio docker), `UPLOAD_DEBUG_DIR` (`/app/debug`).

## Configuración inicial (en buigserver)

```bash
cp secrets/.smbcreds.example secrets/.smbcreds
nano secrets/.smbcreds        # credenciales reales del NAS
chmod 600 secrets/.smbcreds

cp .env.example .env
nano .env                     # API key de Anthropic, rutas, credenciales de la asesoría, etc.

docker compose up -d --build
```

Para reconstruir un solo servicio tras un cambio (lo habitual):
```bash
docker compose up -d --build <servicio>   # p.ej.: dashboard, mover, classifier...
```

Crear/dar de alta una impresora (una vez, o cuando cambie la IP):
```bash
./cups/add-printer.sh <nombre_cola> <ip_impresora>
```
El `<nombre_cola>` usado aquí es el que luego va en `PRINTER_QUEUE_NAME`.

## Lo que NO vive en el repo (configuración del host, no del proyecto)

- El montaje CIFS del NAS (`/etc/fstab`) — usa la ruta de
  `secrets/.smbcreds` de este proyecto como `credentials=`.
- Los paquetes del sistema (`cifs-utils`, `nmap`) instalados en buigserver.
- Que el `cups` nativo de Ubuntu esté parado/enmascarado (puerto 631
  libre para el contenedor).

## Estado

- [x] Fase 1 — CUPS + colas de impresión funcionando.
- [x] Fase 2 — montaje del NAS y carpeta bandeja (`CAJON`).
- [x] Fase 3 — watcher multi-fuente + registro SQLite anti-duplicados.
- [x] Fase 4 — clasificación (reglas + IA), origen-aware.
- [x] Fase 5 — impresión automática (doble cara; primeras páginas configurable por proveedor).
- [x] Fase 6 — copia a carpeta destino en el NAS, con renombrado de recibidas.
- [x] Fase 7 — subida al Synology de la asesoría + archivado del original de CAJON.
- [x] Fase 8 — panel web (historial, pendientes, errores, configuración de proveedores).

