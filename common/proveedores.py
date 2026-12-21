"""Configuración de impresión por proveedor, guardada en SQLite (tabla
proveedores_impresion de common/db.py) en vez de en un JSON como
empresas.json: a diferencia de las empresas propias (fijas, pocas, se
editan a mano en el servidor), los proveedores los da de alta el
propio usuario desde el panel web según le van llegando facturas, así
que conviene que sean editables sin redeploy ni acceso al servidor.

Por defecto ("completa") una factura se imprime entera, igual que
hasta ahora. Si para un proveedor se indica "primeras_paginas" con un
número de páginas, el mover solo manda a imprimir esas páginas (desde
la primera) en vez del documento completo.

Usado por:
- mover.py: solo lectura (detectar_por_texto), para decidir cuántas
  páginas imprimir de cada factura de CAJON ANTES de que el classifier
  la identifique (el watcher/mover imprime en cuanto llega, sin
  esperar a la clasificación por IA -ver mover.py-, así que aquí no
  podemos usar el nombre de proveedor que rellena el classifier:
  tenemos que reconocerlo nosotros mismos en el texto del PDF).
- dashboard/app.py: lectura y escritura, para el alta/edición/baja
  desde la pestaña "Proveedores" del panel.
"""

import json
import sqlite3

MODOS_VALIDOS = ("completa", "primeras_paginas")


def listar(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM proveedores_impresion ORDER BY nombre COLLATE NOCASE"
    ).fetchall()


def obtener(conn: sqlite3.Connection, proveedor_id: int) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM proveedores_impresion WHERE id = ?", (proveedor_id,)
    ).fetchone()


def nombres_alternativos_lista(row: sqlite3.Row) -> list[str]:
    try:
        valores = json.loads(row["nombres_alternativos"] or "[]")
    except (TypeError, ValueError, json.JSONDecodeError):
        return []
    return [v for v in valores if isinstance(v, str)]


def _normalizar_alternativos(nombres_alternativos) -> str:
    """Admite tanto una lista ya hecha como una cadena separada por
    comas (lo que llega directamente del campo de texto del formulario
    del panel)."""
    if isinstance(nombres_alternativos, str):
        nombres_alternativos = [
            n.strip() for n in nombres_alternativos.split(",") if n.strip()
        ]
    return json.dumps(list(nombres_alternativos or []), ensure_ascii=False)


def _normalizar_modo(modo_impresion: str) -> str:
    return modo_impresion if modo_impresion in MODOS_VALIDOS else "completa"


def _normalizar_paginas(modo_impresion: str, paginas) -> int | None:
    if modo_impresion != "primeras_paginas":
        return None
    try:
        paginas = int(paginas)
    except (TypeError, ValueError):
        return 1
    return paginas if paginas > 0 else 1


def crear(
    conn: sqlite3.Connection,
    nombre: str,
    cif: str | None,
    nombres_alternativos,
    modo_impresion: str,
    paginas,
) -> None:
    modo_impresion = _normalizar_modo(modo_impresion)
    conn.execute(
        """
        INSERT INTO proveedores_impresion
            (nombre, cif, nombres_alternativos, modo_impresion, paginas, updated_at)
        VALUES (?, ?, ?, ?, ?, datetime('now'))
        """,
        (
            nombre.strip(),
            (cif or "").strip() or None,
            _normalizar_alternativos(nombres_alternativos),
            modo_impresion,
            _normalizar_paginas(modo_impresion, paginas),
        ),
    )


def actualizar(
    conn: sqlite3.Connection,
    proveedor_id: int,
    nombre: str,
    cif: str | None,
    nombres_alternativos,
    modo_impresion: str,
    paginas,
) -> None:
    modo_impresion = _normalizar_modo(modo_impresion)
    conn.execute(
        """
        UPDATE proveedores_impresion
        SET nombre = ?, cif = ?, nombres_alternativos = ?, modo_impresion = ?,
            paginas = ?, updated_at = datetime('now')
        WHERE id = ?
        """,
        (
            nombre.strip(),
            (cif or "").strip() or None,
            _normalizar_alternativos(nombres_alternativos),
            modo_impresion,
            _normalizar_paginas(modo_impresion, paginas),
            proveedor_id,
        ),
    )


def eliminar(conn: sqlite3.Connection, proveedor_id: int) -> None:
    conn.execute("DELETE FROM proveedores_impresion WHERE id = ?", (proveedor_id,))


def detectar_por_texto(conn: sqlite3.Connection, texto: str) -> sqlite3.Row | None:
    """Busca, entre los proveedores configurados, cuál aparece en el
    texto de la factura (su nombre, su CIF, o alguno de sus nombres
    alternativos, como subcadena sin distinguir mayúsculas/minúsculas).

    Si no aparece ninguno, o aparece más de uno (ambiguo), no se
    arriesga a imprimir de menos: devuelve None y el llamador debe
    imprimir la factura completa (comportamiento por defecto), igual
    que guess_empresa() en el classifier cuando el CIF no es único."""
    texto_low = (texto or "").lower()
    if not texto_low.strip():
        return None

    encontrados = []
    for row in listar(conn):
        candidatos = [row["nombre"], row["cif"], *nombres_alternativos_lista(row)]
        for candidato in candidatos:
            candidato = (candidato or "").strip()
            if candidato and candidato.lower() in texto_low:
                encontrados.append(row)
                break

    if len(encontrados) == 1:
        return encontrados[0]
    return None
