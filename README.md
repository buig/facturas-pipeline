# facturas-pipeline

Automatización del flujo de facturas/recibos de las 3 empresas
(Abanicos Mon Air, Palmitair, Fercal): varias carpetas de origen en el
NAS (CAJON para recibidas, una por empresa para emitidas) → clasificar
(reglas CIF/origen + IA) → imprimir → copiar a la carpeta destino en
el NAS → copiar al QNAP de la asesoría.

## Estructura

- `common/` — código y configuración compartidos por los módulos:
  - `db.py` — esquema y conexión al registro SQLite (con migración
    automática de columnas nuevas).
  - `config/empresas.json` — las 3 empresas: id, nombre, CIF, carpeta
    de destino en el NAS.
  - `config/fuentes.json` — las carpetas de origen a vigilar: CAJON
    (recibidas, empresa por detectar) y las 3 de emitidas (empresa y
    tipo ya fijos por la propia carpeta), con si se borra el original
    o no.
- `cups/` — servidor de impresión dockerizado (CUPS), sin privilegios,
  colas IPP Everywhere hacia las impresoras de red.
- `watcher/` — escanea periódicamente todas las fuentes de
  `fuentes.json`, calcula el hash de cada archivo nuevo (a partir de
  `FECHA_INICIO_PROCESADO`) y lo registra en SQLite.
- `classifier/` — completa lo que falte por fuente (empresa si no es
  fija, y siempre el mes) por reglas, con fallback a la API de
  Anthropic.
- `mover/` — copia el archivo ya clasificado a su carpeta destino en
  el NAS (la crea si no existe); no borra el original.
- `secrets/` — credenciales (gitignored). Copia los `*.example` sin esa
  extensión y rellénalos; nunca se suben al repo.
- `data/` — estado persistente (registro SQLite), gitignored.
- `.env` — variables de configuración (copia de `.env.example`), gitignored.
- `docker-compose.yml` — orquesta todos los servicios del pipeline.

Pendiente de construir:
- `printer/` o similar — conectar la impresión (CUPS ya está listo y
  probado) al resultado de la clasificación.
- `uploader/` — copia al QNAP de la asesoría vía Playwright (aislado:
  un fallo aquí no afecta al resto del pipeline) y, solo entonces,
  borrado del original de CAJON (las emitidas nunca se borran).
- Renombrado de los documentos de facturas recibidas al copiarlos
  (pendiente de confirmar el criterio — ver `mover/mover.py:nombre_destino`).

## El registro SQLite (`data/registry.db`, tabla `files`)

Cada fila progresa por estos estados, y cada módulo solo toca las
filas en el estado que le corresponde (así cualquier fase se puede
reiniciar sin duplicar trabajo ni perder lo ya hecho):

```
nuevo
  -> clasificado_regla | clasificado_ia   (classifier)
  -> copiado_nas                           (mover)
  -> ...                                   (impresión, subida QNAP: pendientes)
```

Estados de error, cada uno con significado distinto:
- `error_temporal` / `error_temporal_copia` — fallo técnico (red, API);
  se reintenta solo en el siguiente ciclo del módulo correspondiente.
- `error_clasificacion` — dato ambiguo, no técnico; requiere revisión
  manual (no se reintenta solo, repetiría el mismo resultado).
- `error_permanente` — el archivo ha desaparecido de su carpeta de
  origen; no se reintenta solo.

## Configuración inicial (en buigserver)

```
cp secrets/.smbcreds.example secrets/.smbcreds
nano secrets/.smbcreds        # credenciales reales del NAS
chmod 600 secrets/.smbcreds

cp .env.example .env
nano .env                     # API key de Anthropic, rutas, fecha de corte, etc.
```

## Lo que NO vive en el repo (configuración del host, no del proyecto)

- El montaje CIFS del NAS (`/etc/fstab`) — usa la ruta de
  `secrets/.smbcreds` de este proyecto como `credentials=`.
- Los paquetes del sistema (`cifs-utils`, `nmap`) instalados en buigserver.
- Que el `cups` nativo de Ubuntu esté parado/enmascarado (puerto 631 libre
  para el contenedor).

## Estado

- [x] Fase 1 — CUPS + 2 colas de impresión funcionando.
- [x] Fase 2 — montaje del NAS y carpeta bandeja (`CAJON`).
- [x] Fase 3 — watcher multi-fuente + registro SQLite anti-duplicados.
- [x] Fase 4 — clasificación (reglas + IA), origen-aware.
- [x] Fase 5 — impresión automática.
- [x] Fase 6 — copia a carpeta destino en el NAS.
- [ ] Fase 7 — subida al QNAP de la asesoría + borrado del original de CAJON.

