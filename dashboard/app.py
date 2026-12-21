"""Panel sobre registry.db: historial de tramitadas, pendientes de cada
tipo, errores que necesitan revisión manual, y alta/edición/baja de la
configuración de impresión por proveedor (pestaña "Proveedores").

Excepto por esa tabla de proveedores (proveedores_impresion), el panel
nunca escribe nada en la base de datos ni en el NAS: el resto de rutas
siguen siendo de solo lectura. Pensado para acceso solo dentro de la
LAN/tailnet (nunca se registra en el proxy público).
"""

import json
import os
import sqlite3
from collections import defaultdict
from pathlib import Path
from posixpath import basename as posix_basename
from typing import Optional

from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from common import proveedores as proveedores_db

DB_PATH = Path(os.environ.get("REGISTRY_DB_PATH", "/data/registry.db"))
EMPRESAS_CONFIG_PATH = Path(
    os.environ.get("EMPRESAS_CONFIG_PATH", "/app/common/config/empresas.json")
)

ESTADOS_PENDIENTES = (
    "nuevo",
    "clasificado_regla",
    "clasificado_ia",
    "error_temporal",
    "error_temporal_copia",
)
ESTADOS_ERROR_MANUAL = ("error_clasificacion", "error_permanente")

# Cuántas filas como máximo se muestran en el historial completo de
# tramitadas: es de solo lectura y de un volumen de facturas modesto,
# pero sin límite una tabla de meses/años acabaría siendo enorme.
LIMITE_HISTORIAL = 1000

app = FastAPI(title="Panel facturas-pipeline")
templates = Jinja2Templates(directory="templates")


def load_empresas() -> list[dict]:
    if not EMPRESAS_CONFIG_PATH.exists():
        return []
    data = json.loads(EMPRESAS_CONFIG_PATH.read_text(encoding="utf-8"))
    return data.get("empresas", [])


def get_connection() -> sqlite3.Connection:
    # Abrimos en modo solo lectura explícito para todo lo relacionado
    # con "files": las rutas de historial/pendientes/errores nunca deben
    # poder modificar ese registro, pase lo que pase en el código.
    conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def get_write_connection() -> sqlite3.Connection:
    # Única excepción a la regla de "panel de solo lectura": el alta,
    # edición y baja de proveedores (tabla proveedores_impresion) sí
    # necesita escribir. No se usa para nada de "files" ni del resto
    # del pipeline. Requiere que el volumen de /data esté montado en
    # modo lectura/escritura para el contenedor del dashboard.
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def construir_resumen_mensual(filas_resumen, empresas_por_id: dict[str, str]):
    """A partir de (empresa, mes, tipo, n) construye:
    - `por_mes`: una fila por (empresa, mes), con recibidas/emitidas/total,
      ordenada por mes descendente (el más reciente arriba) y empresa.
    - `totales_empresa`: una fila por empresa con los totales acumulados
      de todos los meses, en el orden de empresas.json.
    """
    acumulado: dict[tuple[str, str], dict[str, int]] = defaultdict(
        lambda: {"recibida": 0, "emitida": 0}
    )
    totales: dict[str, dict[str, int]] = defaultdict(
        lambda: {"recibida": 0, "emitida": 0}
    )

    for fila in filas_resumen:
        empresa_id = fila["empresa"] or "—"
        mes = fila["mes"] or "—"
        tipo = fila["tipo"] if fila["tipo"] in ("recibida", "emitida") else "recibida"
        n = fila["n"]
        acumulado[(empresa_id, mes)][tipo] += n
        totales[empresa_id][tipo] += n

    por_mes = []
    for (empresa_id, mes), conteos in acumulado.items():
        por_mes.append(
            {
                "empresa_id": empresa_id,
                "empresa": empresas_por_id.get(empresa_id, empresa_id),
                "mes": mes,
                "recibidas": conteos["recibida"],
                "emitidas": conteos["emitida"],
                "total": conteos["recibida"] + conteos["emitida"],
            }
        )
    # sort() es estable: ordenando primero por empresa (ascendente) y
    # LUEGO por mes (descendente) se obtiene mes descendente como orden
    # principal -el más reciente arriba- y, dentro del mismo mes,
    # empresa en orden alfabético.
    por_mes.sort(key=lambda r: r["empresa"])
    por_mes.sort(key=lambda r: r["mes"], reverse=True)

    totales_empresa = []
    for empresa_id, nombre in empresas_por_id.items():
        conteos = totales.get(empresa_id, {"recibida": 0, "emitida": 0})
        totales_empresa.append(
            {
                "empresa": nombre,
                "recibidas": conteos["recibida"],
                "emitidas": conteos["emitida"],
                "total": conteos["recibida"] + conteos["emitida"],
            }
        )
    # Cualquier empresa_id que no esté en empresas.json (datos sueltos,
    # configuración antigua...) se añade igualmente al final para no
    # perder ningún conteo silenciosamente.
    for empresa_id, conteos in totales.items():
        if empresa_id in empresas_por_id:
            continue
        totales_empresa.append(
            {
                "empresa": empresa_id,
                "recibidas": conteos["recibida"],
                "emitidas": conteos["emitida"],
                "total": conteos["recibida"] + conteos["emitida"],
            }
        )

    return por_mes, totales_empresa


@app.get("/", response_class=HTMLResponse)
def index(request: Request):
    empresas_lista = load_empresas()
    empresas_por_id = {e["id"]: e["nombre"] for e in empresas_lista}
    conn = get_connection()
    try:
        historial = conn.execute(
            f"""
            SELECT * FROM files
            WHERE copiado_nas_at IS NOT NULL
            ORDER BY copiado_nas_at DESC
            LIMIT {LIMITE_HISTORIAL}
            """
        ).fetchall()

        resumen_filas = conn.execute(
            """
            SELECT empresa, mes, tipo, COUNT(*) AS n
            FROM files
            WHERE copiado_nas_at IS NOT NULL
            GROUP BY empresa, mes, tipo
            """
        ).fetchall()

        pendientes = conn.execute(
            f"""
            SELECT * FROM files
            WHERE status IN ({','.join('?' * len(ESTADOS_PENDIENTES))})
              AND copiado_nas_at IS NULL
            ORDER BY first_seen_at ASC
            """,
            ESTADOS_PENDIENTES,
        ).fetchall()

        errores_manual = conn.execute(
            f"""
            SELECT * FROM files
            WHERE status IN ({','.join('?' * len(ESTADOS_ERROR_MANUAL))})
            ORDER BY first_seen_at DESC
            """,
            ESTADOS_ERROR_MANUAL,
        ).fetchall()

        pendientes_subida_asesoria = conn.execute(
            """
            SELECT * FROM files
            WHERE copiado_nas_at IS NOT NULL
              AND destino_path IS NOT NULL
              AND subido_qnap_at IS NULL
            ORDER BY copiado_nas_at ASC
            """
        ).fetchall()

        pendientes_renombrar = conn.execute(
            """
            SELECT * FROM files
            WHERE revision_nombre IS NOT NULL
            ORDER BY first_seen_at DESC
            """
        ).fetchall()

        proveedores = proveedores_db.listar(conn)
    finally:
        conn.close()

    resumen_por_mes, resumen_totales = construir_resumen_mensual(
        resumen_filas, empresas_por_id
    )

    def empresa_nombre(empresa_id):
        return empresas_por_id.get(empresa_id, empresa_id or "—")

    def nombre_nuevo(f) -> str:
        """Nombre final del fichero (tal y como quedó en el NAS/Synology),
        extraído de destino_path. Si todavía no se ha copiado/renombrado,
        no hay nombre nuevo que mostrar."""
        destino_path = f["destino_path"]
        if not destino_path:
            return "—"
        nombre = posix_basename(destino_path)
        return nombre or "—"

    def estado_asesoria(f) -> str:
        """Resume de un vistazo si ya está subido al Synology de la
        asesoría, pendiente, o si falló la subida."""
        if f["subido_qnap_at"]:
            return f"Sí ({f['subido_qnap_at']})"
        if f["error_upload"]:
            return f"Error: {f['error_upload']}"
        if f["destino_path"]:
            return "Pendiente"
        return "—"

    return templates.TemplateResponse(
        request,
        "index.html",
        {
            "historial": historial,
            "resumen_por_mes": resumen_por_mes,
            "resumen_totales": resumen_totales,
            "pendientes": pendientes,
            "pendientes_subida_asesoria": pendientes_subida_asesoria,
            "errores_manual": errores_manual,
            "pendientes_renombrar": pendientes_renombrar,
            "proveedores": proveedores,
            "limite_historial": LIMITE_HISTORIAL,
            "empresa_nombre": empresa_nombre,
            "nombre_nuevo": nombre_nuevo,
            "estado_asesoria": estado_asesoria,
            "nombres_alternativos_str": lambda p: ", ".join(
                proveedores_db.nombres_alternativos_lista(p)
            ),
        },
    )


def _pagina_error_proveedor(mensaje: str) -> HTMLResponse:
    """Página mínima de error para el alta/edición de proveedores (p.ej.
    nombre duplicado): sin estilos propios, solo para no devolver un 500
    en crudo y poder volver atrás."""
    return HTMLResponse(
        f"<p>No se pudo guardar: {mensaje}</p><p><a href=\"/\">&larr; Volver al panel</a></p>",
        status_code=400,
    )


@app.post("/proveedores")
def crear_proveedor(
    nombre: str = Form(...),
    cif: str = Form(""),
    nombres_alternativos: str = Form(""),
    modo_impresion: str = Form("completa"),
    paginas: Optional[int] = Form(None),
):
    conn = get_write_connection()
    try:
        try:
            proveedores_db.crear(conn, nombre, cif, nombres_alternativos, modo_impresion, paginas)
            conn.commit()
        except sqlite3.IntegrityError:
            return _pagina_error_proveedor(f"ya existe un proveedor llamado «{nombre}».")
    finally:
        conn.close()
    return RedirectResponse("/", status_code=303)


@app.post("/proveedores/{proveedor_id}/editar")
def editar_proveedor(
    proveedor_id: int,
    nombre: str = Form(...),
    cif: str = Form(""),
    nombres_alternativos: str = Form(""),
    modo_impresion: str = Form("completa"),
    paginas: Optional[int] = Form(None),
):
    conn = get_write_connection()
    try:
        try:
            proveedores_db.actualizar(
                conn, proveedor_id, nombre, cif, nombres_alternativos, modo_impresion, paginas
            )
            conn.commit()
        except sqlite3.IntegrityError:
            return _pagina_error_proveedor(f"ya existe otro proveedor llamado «{nombre}».")
    finally:
        conn.close()
    return RedirectResponse("/", status_code=303)


@app.post("/proveedores/{proveedor_id}/eliminar")
def eliminar_proveedor(proveedor_id: int):
    conn = get_write_connection()
    try:
        proveedores_db.eliminar(conn, proveedor_id)
        conn.commit()
    finally:
        conn.close()
    return RedirectResponse("/", status_code=303)


@app.get("/healthz")
def healthz():
    return {"status": "ok"}
