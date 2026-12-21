"""Acceso compartido al registro SQLite. Usado por watcher, classifier
y mover para no repetir el esquema ni la lógica de migración en cada
servicio.
"""

import sqlite3
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS files (
    hash TEXT PRIMARY KEY,
    filename TEXT NOT NULL,
    origen TEXT,
    first_seen_at TEXT NOT NULL,
    empresa TEXT,
    tipo TEXT,
    mes TEXT,
    fecha_entrada TEXT,
    fecha_factura TEXT,
    proveedor TEXT,
    revision_nombre TEXT,
    destino_path TEXT,
    printed_at TEXT,
    copiado_nas_at TEXT,
    subido_qnap_at TEXT,
    error_upload TEXT,
    status TEXT NOT NULL DEFAULT 'nuevo',
    error_msg TEXT
);

-- Configuración de impresión por proveedor (ver common/proveedores.py).
-- A diferencia de empresas.json (fijo, se edita a mano en el servidor),
-- esta tabla la gestiona el propio usuario desde la pestaña
-- "Proveedores" del panel web, según le van llegando facturas nuevas.
CREATE TABLE IF NOT EXISTS proveedores_impresion (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    nombre TEXT NOT NULL UNIQUE,
    cif TEXT,
    -- Lista JSON de cadenas adicionales (nombres comerciales, etc.) que
    -- también identifican al proveedor en el texto de la factura.
    nombres_alternativos TEXT NOT NULL DEFAULT '[]',
    modo_impresion TEXT NOT NULL DEFAULT 'completa'
        CHECK (modo_impresion IN ('completa', 'primeras_paginas')),
    -- Solo tiene sentido (y solo se rellena) cuando modo_impresion es
    -- 'primeras_paginas': número de páginas a imprimir, siempre desde
    -- la primera.
    paginas INTEGER,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);
"""

# Columnas añadidas después de la primera versión del esquema: si la
# base de datos ya existe de antes, se añaden con ALTER TABLE en vez
# de perderse o fallar. (hash, filename, first_seen_at y status están
# desde el principio y no necesitan migración.)
_MIGRABLE_COLUMNS = {
    "origen": "TEXT",
    "empresa": "TEXT",
    "tipo": "TEXT",
    "mes": "TEXT",
    # Fecha (fecha del archivo, no de la factura) en la que el watcher
    # detectó el documento por primera vez. Para recibidas decide si
    # entra en el margen de los 9 días o se contabiliza en el mes en
    # que realmente llegó (ver classifier.py).
    "fecha_entrada": "TEXT",
    # Fecha completa (YYYY-MM-DD) de la factura y nombre del proveedor:
    # solo se rellenan para recibidas, y solo sirven para el renombrado
    # en el mover ("mes" ya basta para la carpeta destino).
    "fecha_factura": "TEXT",
    "proveedor": "TEXT",
    # Si no se pudo renombrar (falta fecha completa o proveedor), aquí
    # queda la nota para revisión manual; el fichero se copia igual con
    # su nombre original, no se bloquea.
    "revision_nombre": "TEXT",
    # Ruta final exacta (relativa a NAS_ROOT) donde el mover dejó la
    # copia: el uploader la sube tal cual, sin recalcular carpeta_destino
    # ni nombre_destino otra vez.
    "destino_path": "TEXT",
    "printed_at": "TEXT",
    "copiado_nas_at": "TEXT",
    "subido_qnap_at": "TEXT",
    # Error del uploader (subida al Synology de la asesoría). Columna
    # propia, distinta de error_msg (usada por classifier/mover), para
    # no pisar ni confundir el motivo de fallo de cada etapa.
    "error_upload": "TEXT",
    "error_msg": "TEXT",
}


def _migrate(conn: sqlite3.Connection) -> None:
    existing = {row[1] for row in conn.execute("PRAGMA table_info(files)")}
    for column, col_type in _MIGRABLE_COLUMNS.items():
        if column not in existing:
            conn.execute(f"ALTER TABLE files ADD COLUMN {column} {col_type}")


def get_connection(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    # executescript (no execute): SCHEMA ya tiene más de una sentencia
    # CREATE TABLE desde que se añadió proveedores_impresion.
    conn.executescript(SCHEMA)
    _migrate(conn)
    conn.commit()
    return conn
