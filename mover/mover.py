"""Copia los documentos ya clasificados a su carpeta destino en el NAS:

  FACTURAS RECIBIDAS PDF + emitidas (TOMARIAL)/<EMPRESA>/<YYYY>/<MM>-<MES>/<MM>-<EMITIDAS|RECIBIDAS>/

Crea la carpeta destino si no existe (el origen nunca se crea, solo se
copia a partir de él).

Además, para las fuentes marcadas en fuentes.json:
  - "borrar_original": true (solo CAJON) -> una vez copiado bien al NAS,
    el original se archiva en una subcarpeta PROCESADOS dentro de su
    propia carpeta de origen (no se borra). Si falla la clasificación o
    la copia, el original se queda en la raíz de la carpeta para poder
    ver por qué. Las emitidas nunca se tocan (su origen es la fuente real).
  - "imprimir": true (solo CAJON) -> se manda a imprimir vía CUPS, en
    paralelo e independiente de la copia/clasificación (no hace falta
    que el documento esté ya clasificado para imprimirlo).
"""

import json
import logging
import os
import re
import shutil
import subprocess
import time
from datetime import datetime
from pathlib import Path

import pdfplumber

from common.db import get_connection
from common.proveedores import detectar_por_texto

NAS_ROOT = Path(os.environ.get("NAS_ROOT", "/nas"))
DB_PATH = Path(os.environ.get("REGISTRY_DB_PATH", "/data/registry.db"))
EMPRESAS_CONFIG_PATH = Path(
    os.environ.get("EMPRESAS_CONFIG_PATH", "/app/common/config/empresas.json")
)
FUENTES_CONFIG_PATH = Path(
    os.environ.get("FUENTES_CONFIG_PATH", "/app/common/config/fuentes.json")
)
POLL_SECONDS = float(os.environ.get("MOVER_POLL_SECONDS", "10"))

# Impresión vía CUPS (servicio "cups" en la misma red docker facturas-net).
CUPS_HOST = os.environ.get("CUPS_HOST", "cups")
CUPS_PORT = os.environ.get("CUPS_PORT", "631")
PRINTER_QUEUE_NAME = os.environ.get("PRINTER_QUEUE_NAME", "").strip()
# Doble cara: "two-sided-long-edge" (lo normal para hojas en vertical,
# tipo libro), "two-sided-short-edge" (volteo en el lado corto, tipo
# bloc) o "one-sided"/"" para desactivarlo. Requiere que la impresora y
# su PPD en CUPS admitan la opción "sides"; si no la admite, lp suele
# ignorarla o devolver error, por eso es configurable y no forzado.
PRINTER_SIDES = os.environ.get("PRINTER_SIDES", "two-sided-long-edge").strip()
# Páginas que se leen de cada PDF solo para intentar reconocer al
# proveedor (no hace falta todo el documento: el nombre/CIF del emisor
# siempre sale en la cabecera de la primera página o, como mucho, la
# segunda).
PAGINAS_DETECCION_PROVEEDOR = 2

DESTINO_BASE = "MALETIN/PDF/FACTURAS RECIBIDAS PDF + emitidas (TOMARIAL)"

MESES = {
    1: "ENERO", 2: "FEBRERO", 3: "MARZO", 4: "ABRIL",
    5: "MAYO", 6: "JUNIO", 7: "JULIO", 8: "AGOSTO",
    9: "SEPTIEMBRE", 10: "OCTUBRE", 11: "NOVIEMBRE", 12: "DICIEMBRE",
}

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger("mover")


def load_empresas() -> dict[str, dict]:
    data = json.loads(EMPRESAS_CONFIG_PATH.read_text(encoding="utf-8"))
    return {e["id"]: e for e in data["empresas"]}


def load_fuentes() -> dict[str, dict]:
    data = json.loads(FUENTES_CONFIG_PATH.read_text(encoding="utf-8"))
    return {f["id"]: f for f in data["fuentes"]}


def locate_source(filename: str, origen: str, fuentes: dict[str, dict]) -> Path | None:
    """Busca el original en su carpeta de origen y, si ya se archivó
    (ver archivar_original), también en su subcarpeta PROCESADOS -
    necesario para que la impresión pueda reintentarse aunque el
    archivado ya se haya hecho (son dos pasos independientes)."""
    fuente = fuentes.get(origen)
    if fuente is None:
        return None
    anio_actual = int(time.strftime("%Y"))
    for year in (anio_actual, anio_actual - 1):
        base = NAS_ROOT / fuente["path_template"].format(YYYY=year)
        candidate = base / filename
        if candidate.exists():
            return candidate
        candidate_procesado = base / "PROCESADOS" / filename
        if candidate_procesado.exists():
            return candidate_procesado
    return None


def carpeta_destino(empresa_id: str, mes: str, tipo: str, empresas: dict[str, dict]) -> Path:
    empresa = empresas[empresa_id]
    anio, mes_num = mes.split("-")
    mes_num_int = int(mes_num)
    nombre_mes = MESES[mes_num_int]
    tipo_nas = "EMITIDAS" if tipo == "emitida" else "RECIBIDAS"
    return (
        NAS_ROOT / DESTINO_BASE / empresa["carpeta_nas"] / anio
        / f"{mes_num}-{nombre_mes}" / f"{mes_num}-{tipo_nas}"
    )


# Formas societarias que, si son el último "token" del nombre del
# proveedor, se pegan sin guion bajo al token anterior (p.ej. "Aban SL"
# -> "AbanSL") en vez de quedar separadas como el resto de palabras.
SUFIJOS_SOCIETARIOS = {
    "sl", "slu", "sa", "sau", "sc", "scp", "sccl", "coop",
    "gmbh", "ag", "ltd", "ltda", "llc", "inc", "corp", "co", "plc", "bv", "nv",
}

# Caracteres no válidos en nombres de fichero en Windows/CIFS (el NAS lo
# sirve también a equipos Windows de la oficina y de la asesoría).
CARACTERES_INVALIDOS_RE = re.compile(r'[\\/:*?"<>|]')


def sanitizar_proveedor(nombre: str) -> str:
    """'Comercial de Lonas y Toldos Aban SL' -> 'Comercial_de_Lonas_y_Toldos_AbanSL'.

    Palabras separadas por guion bajo, tal y como aparecen en la
    factura (sin forzar mayúsculas ni quitar acentos), salvo la forma
    societaria final (SL, S.L., SA, GmbH...), que se pega a la palabra
    anterior sin separador y sin los puntos.
    """
    limpio = CARACTERES_INVALIDOS_RE.sub("", nombre).strip()
    tokens = [t.strip(".,;:") for t in limpio.split()]
    tokens = [t for t in tokens if t]
    if not tokens:
        return "PROVEEDOR"
    ultimo_normalizado = tokens[-1].replace(".", "").lower()
    if len(tokens) > 1 and ultimo_normalizado in SUFIJOS_SOCIETARIOS:
        sufijo = tokens.pop().replace(".", "")
        tokens[-1] = tokens[-1] + sufijo
    return "_".join(tokens)


def nombre_destino(row) -> str:
    """YYMMDD-NOM_PROV-F-NOM_FICH_ORIG.ext para recibidas con fecha
    completa y proveedor conocidos; si falta alguno de los dos (ya
    queda anotado en revision_nombre por el clasificador), o es una
    emitida, se conserva el nombre original."""
    original = row["filename"]
    if row["tipo"] != "recibida":
        return original

    fecha_factura = row["fecha_factura"]
    proveedor = row["proveedor"]
    if not fecha_factura or not proveedor:
        return original

    try:
        fecha = datetime.strptime(fecha_factura, "%Y-%m-%d")
    except ValueError:
        return original

    yymmdd = fecha.strftime("%y%m%d")
    stem = Path(original).stem
    ext = Path(original).suffix
    return f"{yymmdd}-{sanitizar_proveedor(proveedor)}-F-{stem}{ext}"


def archivar_original(source: Path, fuente: dict) -> None:
    """Mueve el original a una subcarpeta PROCESADOS dentro de su propia
    carpeta de origen, solo para fuentes con "borrar_original": true
    (hoy en día, solo CAJON). No borra nada: lo que no se archiva aquí
    (fallo de clasificación/copia) se queda donde estaba, visible."""
    if not fuente or not fuente.get("borrar_original"):
        return
    try:
        procesados_dir = source.parent / "PROCESADOS"
        procesados_dir.mkdir(parents=True, exist_ok=True)
        destino = procesados_dir / source.name
        shutil.move(str(source), str(destino))
        log.info("Original archivado: %s -> %s", source, destino)
    except Exception as exc:  # noqa: BLE001 - no es fatal para el pipeline, solo se registra
        log.error("No se pudo archivar el original %s en PROCESADOS: %s", source, exc)


def extraer_texto_deteccion_proveedor(ruta: Path) -> str:
    """Texto de las primeras páginas, solo para intentar reconocer al
    proveedor emisor (ver PAGINAS_DETECCION_PROVEEDOR). Si falla, no es
    grave: simplemente no se reconoce a nadie y se imprime completa."""
    try:
        with pdfplumber.open(ruta) as pdf:
            paginas = pdf.pages[:PAGINAS_DETECCION_PROVEEDOR]
            return "\n".join(p.extract_text() or "" for p in paginas)
    except Exception as exc:  # noqa: BLE001
        log.warning(
            "No se pudo leer texto de %s para detectar proveedor (se imprimirá "
            "completa): %s",
            ruta.name,
            exc,
        )
        return ""


def imprimir_fichero(ruta: Path, paginas: int | None = None) -> None:
    comando = ["lp", "-h", f"{CUPS_HOST}:{CUPS_PORT}", "-d", PRINTER_QUEUE_NAME]
    if PRINTER_SIDES and PRINTER_SIDES != "one-sided":
        comando += ["-o", f"sides={PRINTER_SIDES}"]
    if paginas:
        # Rango de páginas soportado de forma nativa por CUPS para PDF:
        # imprime solo la 1-N en vez de todo el documento. Siempre desde
        # la primera página, nunca un rango intermedio.
        comando += ["-o", f"page-ranges=1-{paginas}"]
    comando.append(str(ruta))
    resultado = subprocess.run(
        comando,
        capture_output=True,
        text=True,
        timeout=60,
    )
    if resultado.returncode != 0:
        raise RuntimeError(
            f"'lp' devolvió código {resultado.returncode}: "
            f"{resultado.stderr.strip() or resultado.stdout.strip()}"
        )


def procesar_impresion(conn, fuentes: dict[str, dict]) -> None:
    """Imprime lo pendiente de las fuentes marcadas con "imprimir": true
    (hoy, solo CAJON). Independiente de la clasificación/copia: no hace
    falta esperar a que el documento esté clasificado para imprimirlo.

    Precisamente por eso -se imprime ANTES de que el classifier rellene
    "proveedor" vía IA- aquí no podemos usar ese campo para decidir
    cuántas páginas imprimir: hace falta reconocer al proveedor
    nosotros mismos, por texto, contra la configuración de
    common/proveedores.py (gestionada desde el panel web). Si no se
    reconoce con seguridad a ningún proveedor configurado, o el
    proveedor no tiene límite de páginas, se imprime completa (el
    comportamiento de siempre, sin cambios)."""
    origenes_imprimibles = [fid for fid, f in fuentes.items() if f.get("imprimir")]
    if not origenes_imprimibles:
        return
    if not PRINTER_QUEUE_NAME:
        log.warning(
            "Hay fuentes marcadas para imprimir pero falta PRINTER_QUEUE_NAME en el "
            "entorno; no se imprime nada."
        )
        return

    placeholders = ",".join("?" for _ in origenes_imprimibles)
    pendientes = conn.execute(
        f"SELECT * FROM files WHERE printed_at IS NULL AND origen IN ({placeholders})",
        origenes_imprimibles,
    ).fetchall()

    for row in pendientes:
        source = locate_source(row["filename"], row["origen"], fuentes)
        if source is None:
            continue  # todavía no accesible o ya archivado; se reintenta más tarde

        texto = extraer_texto_deteccion_proveedor(source)
        proveedor_cfg = detectar_por_texto(conn, texto) if texto else None
        paginas = None
        if proveedor_cfg is not None and proveedor_cfg["modo_impresion"] == "primeras_paginas":
            paginas = proveedor_cfg["paginas"]
            log.info(
                "Proveedor reconocido en %s: %s -> imprimiendo solo %s página(s)",
                row["filename"], proveedor_cfg["nombre"], paginas,
            )

        try:
            imprimir_fichero(source, paginas=paginas)
        except Exception as exc:  # noqa: BLE001
            log.error("Fallo imprimiendo %s: %s", row["filename"], exc)
            continue

        conn.execute(
            "UPDATE files SET printed_at = datetime('now') WHERE hash = ?",
            (row["hash"],),
        )
        conn.commit()
        log.info("Impreso: %s", row["filename"])


def process_row(conn, row, empresas: dict[str, dict], fuentes: dict[str, dict]) -> None:
    fuente = fuentes.get(row["origen"])
    source = locate_source(row["filename"], row["origen"], fuentes)
    if source is None:
        conn.execute(
            "UPDATE files SET status = 'error_permanente', error_msg = ? WHERE hash = ?",
            (f"Archivo no encontrado para copiar (origen={row['origen']}): {row['filename']}", row["hash"]),
        )
        conn.commit()
        log.error("Archivo no encontrado para copiar: %s (origen=%s)", row["filename"], row["origen"])
        return

    try:
        destino_dir = carpeta_destino(row["empresa"], row["mes"], row["tipo"], empresas)
        destino_dir.mkdir(parents=True, exist_ok=True)
        destino_path = destino_dir / nombre_destino(row)
        shutil.copy2(source, destino_path)
    except Exception as exc:  # noqa: BLE001
        # Estado propio de esta etapa ("_copia"), distinto del
        # 'error_temporal' del clasificador: si compartieran nombre, el
        # mover intentaría copiar filas que el clasificador aún no ha
        # terminado de rellenar (mes/empresa todavía a None).
        conn.execute(
            "UPDATE files SET status = 'error_temporal_copia', error_msg = ? WHERE hash = ?",
            (f"Fallo copiando al NAS: {exc}", row["hash"]),
        )
        conn.commit()
        log.error("Fallo copiando %s al NAS: %s", row["filename"], exc)
        return

    conn.execute(
        "UPDATE files SET status = 'copiado_nas', copiado_nas_at = datetime('now'), "
        "destino_path = ?, error_msg = NULL WHERE hash = ?",
        (str(destino_path.relative_to(NAS_ROOT)), row["hash"]),
    )
    conn.commit()
    log.info("Copiado a NAS: %s -> %s", row["filename"], destino_path)

    archivar_original(source, fuente)


def main() -> None:
    empresas = load_empresas()
    fuentes = load_fuentes()
    log.info("Mover en marcha (copia a carpeta destino en el NAS).")

    while True:
        conn = get_connection(DB_PATH)
        try:
            pendientes = conn.execute(
                "SELECT * FROM files "
                "WHERE status IN ('clasificado_regla', 'clasificado_ia', 'error_temporal_copia') "
                "AND copiado_nas_at IS NULL"
            ).fetchall()
            for row in pendientes:
                process_row(conn, row, empresas, fuentes)
            procesar_impresion(conn, fuentes)
        finally:
            conn.close()
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
