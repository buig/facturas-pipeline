"""Clasificador de facturas/recibos.

El origen (CAJON o una de las 3 carpetas de emitidas) ya fija, desde
el watcher, el tipo (emitida/recibida) y, para emitidas, la propia
empresa. Este módulo solo necesita rellenar lo que falte:
- Para CAJON (recibidas): la empresa (por CIF) y el mes.
- Para emitidas: solo el mes.

Reglas primero (CIF en el texto, fecha por regex); fallback a la API
de Anthropic (texto o imagen si es escaneado) cuando las reglas no dan
una respuesta clara. No mueve, copia, borra ni imprime nada.
"""

import base64
import json
import logging
import os
import re
import time
from datetime import date
from pathlib import Path

import fitz  # PyMuPDF
import pdfplumber
from anthropic import Anthropic
from dateutil import parser as date_parser

from common.db import get_connection

NAS_ROOT = Path(os.environ.get("NAS_ROOT", "/nas"))
DB_PATH = Path(os.environ.get("REGISTRY_DB_PATH", "/data/registry.db"))
EMPRESAS_CONFIG_PATH = Path(
    os.environ.get("EMPRESAS_CONFIG_PATH", "/app/common/config/empresas.json")
)
FUENTES_CONFIG_PATH = Path(
    os.environ.get("FUENTES_CONFIG_PATH", "/app/common/config/fuentes.json")
)
POLL_SECONDS = float(os.environ.get("CLASSIFIER_POLL_SECONDS", "10"))
MIN_TEXT_LENGTH = int(os.environ.get("MIN_TEXT_LENGTH", "80"))
ANTHROPIC_MODEL = os.environ.get("ANTHROPIC_MODEL", "claude-haiku-5-5")

DATE_RE = re.compile(
    r"\b(\d{1,2}[/\-.]\d{1,2}[/\-.]\d{2,4}|\d{4}[/\-.]\d{1,2}[/\-.]\d{1,2})\b"
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger("classifier")


def load_empresas() -> list[dict]:
    data = json.loads(EMPRESAS_CONFIG_PATH.read_text(encoding="utf-8"))
    return data["empresas"]


def load_fuentes() -> dict[str, dict]:
    data = json.loads(FUENTES_CONFIG_PATH.read_text(encoding="utf-8"))
    return {f["id"]: f for f in data["fuentes"]}


def locate_file(filename: str, origen: str, fuentes: dict[str, dict]) -> Path | None:
    fuente = fuentes.get(origen)
    if fuente is None:
        return None
    # Normalmente el archivo sigue en la carpeta del año actual; si la
    # clasificación se retrasara justo al cambiar de año, se prueba
    # también con el año anterior antes de rendirse.
    for year in (date.today().year, date.today().year - 1):
        candidate = NAS_ROOT / fuente["path_template"].format(YYYY=year) / filename
        if candidate.exists():
            return candidate
    return None


def extract_text(pdf_path: Path) -> str:
    try:
        with pdfplumber.open(pdf_path) as pdf:
            return "\n".join(page.extract_text() or "" for page in pdf.pages)
    except Exception as exc:  # noqa: BLE001
        log.warning("No se pudo extraer texto de %s: %s", pdf_path.name, exc)
        return ""


def render_first_page_png(pdf_path: Path, dpi: int = 200) -> bytes:
    doc = fitz.open(pdf_path)
    page = doc.load_page(0)
    zoom = dpi / 72
    pix = page.get_pixmap(matrix=fitz.Matrix(zoom, zoom))
    return pix.tobytes("png")


def guess_fecha(text: str) -> date | None:
    """Fecha completa de la factura (para el mes de destino Y para el
    renombrado de recibidas, que necesita día exacto: YYMMDD)."""
    candidates = DATE_RE.findall(text[:1500])  # la fecha de factura suele ir arriba
    for raw in candidates:
        try:
            dt = date_parser.parse(raw, dayfirst=True, fuzzy=True)
        except (ValueError, OverflowError):
            continue
        return dt.date()
    return None


DIA_LIMITE_MES_ANTERIOR = 9  # ver mes_destino_recibida()


def _indice_mes(d: date) -> int:
    return d.year * 12 + d.month


def mes_destino_recibida(fecha_factura: date, fecha_entrada: date | None) -> str:
    """Solo para recibidas: contabilizamos del mes anterior hasta el día
    9 del mes siguiente. Si una factura del mes anterior (p.ej. 29 de
    noviembre) entra en CAJON dentro de los primeros 9 días del mes
    siguiente, va al mes de la factura (noviembre). Si entra más tarde
    -el día 10 de diciembre o después, o en meses posteriores-, va al
    mes en el que realmente ha llegado (diciembre), no al de la
    factura."""
    if fecha_entrada is None:
        return fecha_factura.strftime("%Y-%m")

    idx_factura = _indice_mes(fecha_factura)
    idx_entrada = _indice_mes(fecha_entrada)

    if idx_entrada == idx_factura:
        return fecha_factura.strftime("%Y-%m")
    if idx_entrada == idx_factura + 1 and fecha_entrada.day <= DIA_LIMITE_MES_ANTERIOR:
        return fecha_factura.strftime("%Y-%m")
    # Fuera de margen (mes siguiente pasado el día 9, o aún más tarde):
    # se contabiliza en el mes en que realmente ha entrado en CAJON.
    return fecha_entrada.strftime("%Y-%m")


def guess_empresa(text: str, empresas: list[dict]) -> str | None:
    """Solo para filas de CAJON, donde el tipo ya es 'recibida' pero la
    empresa aún no se conoce: busca cuál de los CIF conocidos aparece
    en el texto. Si aparece más de una (p.ej. factura entre dos
    empresas propias) o ninguna, se deja para que decida la IA."""
    encontradas = {
        empresa["id"]
        for empresa in empresas
        if re.search(re.escape(empresa["cif"]), text, re.IGNORECASE)
    }
    if len(encontradas) == 1:
        return next(iter(encontradas))
    return None


def classify_with_ia(
    client: Anthropic,
    text: str,
    image_png: bytes | None,
    empresas: list[dict],
    necesita_empresa: bool,
    necesita_proveedor: bool,
    tipo_conocido: str,
) -> dict | None:
    empresas_listado = "\n".join(
        f"- id={e['id']}, nombre=\"{e['nombre']}\""
        + (f" (también conocida como \"{e['nombres_alternativos'][0]}\")" if e.get("nombres_alternativos") else "")
        + f", CIF={e['cif']}"
        for e in empresas
    )

    campos = ['"fecha": "<fecha de la factura en formato YYYY-MM-DD, o null si no se encuentra>"']
    contexto_empresa = ""
    if necesita_empresa:
        campos.insert(
            0,
            '"empresa_id": "<uno de los id de abajo, o null si no se puede determinar>"',
        )
        contexto_empresa = (
            "Ya sabemos que es una factura RECIBIDA: una de estas empresas es "
            "quien la recibe/compra (aparece como cliente/destinatario). "
            "Identifica cuál de ellas es, por su nombre o CIF:\n"
            f"{empresas_listado}\n\n"
        )

    contexto_proveedor = ""
    if necesita_proveedor:
        campos.append(
            '"proveedor_nombre": "<nombre completo de quien EMITE la factura '
            '(el proveedor/vendedor), tal y como aparece en el documento, '
            'incluyendo su forma societaria (SL, SA...) si la tiene, o null '
            'si no se encuentra>"'
        )
        contexto_proveedor = (
            "Esta es una factura RECIBIDA: identifica también el nombre "
            "completo de quien EMITE/envía la factura (el proveedor), nunca "
            "el de quien la recibe.\n\n"
        )

    instrucciones = (
        "Eres un asistente que extrae datos de facturas y recibos.\n"
        f"{contexto_empresa}{contexto_proveedor}"
        "Analiza el documento adjunto y responde EXCLUSIVAMENTE con un "
        "JSON con esta forma exacta, sin texto adicional:\n"
        "{" + ", ".join(campos) + "}\n"
        "Si tienes dudas razonables, usa null en el campo correspondiente "
        "en vez de adivinar."
    )

    content = []
    if image_png is not None:
        content.append({
            "type": "image",
            "source": {
                "type": "base64",
                "media_type": "image/png",
                "data": base64.b64encode(image_png).decode("ascii"),
            },
        })
    if text.strip():
        content.append({"type": "text", "text": f"Texto extraído del documento:\n\n{text[:6000]}"})
    if not content:
        return None

    response = client.messages.create(
        model=ANTHROPIC_MODEL,
        max_tokens=800,
        system=instrucciones,
        messages=[{"role": "user", "content": content}],
        # anthropic==0.40.0 es anterior al parámetro "thinking" del SDK (no
        # existe en sus tipos), pero el modelo configurado (claude-haiku-5-5)
        # devuelve un bloque de razonamiento "thinking" aunque no se pida.
        # Con max_tokens bajo (300), ese razonamiento podía agotar el
        # presupuesto antes de llegar al JSON (stop_reason='max_tokens',
        # bloques=['thinking']), incluso con PDFs con contenido normal.
        # Lo desactivamos vía extra_body (sí soportado en esta versión del
        # SDK) para esta tarea de extracción simple que no necesita
        # razonamiento, y dejamos además más margen de tokens por si acaso.
        extra_body={"thinking": {"type": "disabled"}},
    )
    # No asumimos que el primer bloque es texto: según el modelo, puede
    # venir antes un bloque de razonamiento (p.ej. "thinking") sin texto
    # utilizable. Buscamos explícitamente el primer bloque de tipo "text".
    raw = next(
        (block.text for block in response.content if getattr(block, "type", None) == "text"),
        None,
    )
    if not raw or not raw.strip():
        tipos = [getattr(block, "type", None) for block in response.content]
        raise RuntimeError(
            f"Respuesta de Anthropic sin bloque de texto utilizable "
            f"(stop_reason={response.stop_reason!r}, bloques={tipos!r})"
        )
    return json.loads(raw.strip())


def process_row(conn, row, empresas: list[dict], fuentes: dict[str, dict], client: Anthropic) -> None:
    filename = row["filename"]
    path = locate_file(filename, row["origen"], fuentes)

    if path is None:
        conn.execute(
            "UPDATE files SET status = 'error_permanente', error_msg = ? WHERE hash = ?",
            (f"Archivo no encontrado para origen={row['origen']}: {filename}", row["hash"]),
        )
        conn.commit()
        log.error("Archivo no encontrado para %s (origen=%s), marcado como error permanente", filename, row["origen"])
        return

    empresa_id = row["empresa"]
    tipo = row["tipo"]  # siempre ya viene fijado por el watcher
    fecha = None
    proveedor = None
    necesita_empresa = empresa_id is None
    # El nombre del proveedor solo existe/interesa en recibidas, y no hay
    # lista cerrada de proveedores como sí la hay de empresas propias: no
    # hay regla posible, así que siempre hace falta la IA para rellenarlo.
    necesita_proveedor = tipo == "recibida"

    text = extract_text(path)
    if len(text.strip()) >= MIN_TEXT_LENGTH:
        if necesita_empresa:
            empresa_id = guess_empresa(text, empresas) or empresa_id
        fecha = guess_fecha(text)

    metodo = "regla"
    if (necesita_empresa and not empresa_id) or not fecha or necesita_proveedor:
        metodo = "ia"
        image_png = None
        if len(text.strip()) < MIN_TEXT_LENGTH:
            try:
                image_png = render_first_page_png(path)
            except Exception as exc:  # noqa: BLE001
                log.warning("No se pudo renderizar %s como imagen: %s", filename, exc)

        try:
            resultado = classify_with_ia(
                client, text, image_png, empresas,
                necesita_empresa=(necesita_empresa and not empresa_id),
                necesita_proveedor=necesita_proveedor,
                tipo_conocido=tipo,
            )
        except Exception as exc:  # noqa: BLE001
            # Fallo técnico (red, rate limit, JSON inválido...): temporal,
            # se reintenta solo en el próximo ciclo.
            conn.execute(
                "UPDATE files SET status = 'error_temporal', error_msg = ? WHERE hash = ?",
                (f"Fallo llamando a la API de Anthropic: {exc}", row["hash"]),
            )
            conn.commit()
            log.error("Fallo llamando a la API de Anthropic para %s: %s", filename, exc)
            return

        if resultado:
            if necesita_empresa and not empresa_id:
                empresa_id = resultado.get("empresa_id")
            if not fecha:
                fecha_raw = resultado.get("fecha")
                if fecha_raw:
                    try:
                        fecha = date_parser.parse(fecha_raw).date()
                    except (ValueError, OverflowError):
                        pass
            if necesita_proveedor:
                proveedor = resultado.get("proveedor_nombre") or None

    mes = None
    if fecha:
        if tipo == "recibida":
            fecha_entrada = None
            fecha_entrada_raw = row["fecha_entrada"]
            if fecha_entrada_raw:
                try:
                    fecha_entrada = date_parser.parse(fecha_entrada_raw).date()
                except (ValueError, OverflowError):
                    pass
            mes = mes_destino_recibida(fecha, fecha_entrada)
        else:
            mes = fecha.strftime("%Y-%m")

    valid_ids = {e["id"] for e in empresas}
    if empresa_id not in valid_ids or tipo not in ("emitida", "recibida") or not mes:
        # Dato ambiguo, no fallo técnico: no se reintenta solo (repetir
        # la misma pregunta daría el mismo resultado). Requiere revisión
        # manual (completar empresa/mes a mano en el registro).
        conn.execute(
            "UPDATE files SET status = 'error_clasificacion', error_msg = ? WHERE hash = ?",
            (f"Clasificación incompleta (metodo={metodo}, empresa={empresa_id}, tipo={tipo}, mes={mes})", row["hash"]),
        )
        conn.commit()
        log.warning("No se pudo clasificar con confianza (revisión manual): %s", filename)
        return

    # El renombrado (solo recibidas) necesita fecha EXACTA (día incluido)
    # y proveedor; si falta alguno de los dos no bloqueamos la copia (el
    # mes/empresa ya son válidos), solo dejamos aviso para revisar el
    # nombre a mano más tarde y el mover usará el nombre original.
    revision_nombre = None
    if tipo == "recibida" and (not fecha or not proveedor):
        revision_nombre = (
            f"No se pudo generar el nombre definitivo (fecha={fecha}, proveedor={proveedor}); "
            "se copiará con el nombre original."
        )

    conn.execute(
        "UPDATE files SET empresa = ?, tipo = ?, mes = ?, fecha_factura = ?, proveedor = ?, "
        "revision_nombre = ?, status = ?, error_msg = NULL WHERE hash = ?",
        (
            empresa_id, tipo, mes,
            fecha.isoformat() if fecha else None,
            proveedor, revision_nombre,
            f"clasificado_{metodo}", row["hash"],
        ),
    )
    conn.commit()
    log.info(
        "Clasificado (%s) [%s]: %s -> empresa=%s tipo=%s mes=%s",
        metodo, row["origen"], filename, empresa_id, tipo, mes,
    )


def main() -> None:
    empresas = load_empresas()
    fuentes = load_fuentes()
    client = Anthropic()  # usa ANTHROPIC_API_KEY del entorno

    log.info("Clasificador en marcha. Empresas configuradas: %s", [e["id"] for e in empresas])

    while True:
        conn = get_connection(DB_PATH)
        try:
            # Solo se reintentan automáticamente los pendientes nuevos y
            # los fallos técnicos temporales. 'error_clasificacion' (dato
            # ambiguo) y 'error_permanente' (archivo desaparecido)
            # requieren intervención manual, no reintento automático.
            pendientes = conn.execute(
                "SELECT * FROM files WHERE status IN ('nuevo', 'error_temporal')"
            ).fetchall()
            for row in pendientes:
                process_row(conn, row, empresas, fuentes, client)
        finally:
            conn.close()
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
