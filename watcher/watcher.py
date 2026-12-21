"""Watcher multi-fuente: vigila CAJON (recibidas) y las 3 carpetas de
emitidas (una por empresa), por sondeo periódico propio — nada de
inotify ni de watchdog: son carpetas en red (CIFS) y rutas que cambian
de año, así que cada ciclo se resuelve de cero.

Responsabilidad única en esta fase: detectar archivos nuevos (a partir
de la fecha de corte configurada), calcular su hash y registrarlos en
SQLite si no se habían visto antes, ya con el origen/empresa/tipo que
le correspondan según la fuente. No clasifica más allá de lo que ya
sabemos por la fuente, no imprime, no mueve ni borra nada.
"""

import hashlib
import json
import logging
import os
import time
from datetime import date, datetime
from pathlib import Path

from common.db import get_connection

NAS_ROOT = Path(os.environ.get("NAS_ROOT", "/nas"))
DB_PATH = Path(os.environ.get("REGISTRY_DB_PATH", "/data/registry.db"))
FUENTES_CONFIG_PATH = Path(os.environ.get("FUENTES_CONFIG_PATH", "/app/common/config/fuentes.json"))

STABLE_CHECK_SECONDS = float(os.environ.get("STABLE_CHECK_SECONDS", "2"))
STABLE_CHECKS_REQUIRED = 3
SCAN_POLL_SECONDS = float(os.environ.get("SCAN_POLL_SECONDS", "15"))

FECHA_INICIO_PROCESADO = datetime.strptime(
    os.environ.get("FECHA_INICIO_PROCESADO", "2026-10-01"), "%Y-%m-%d"
).date()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger("watcher")


def load_fuentes() -> list[dict]:
    data = json.loads(FUENTES_CONFIG_PATH.read_text(encoding="utf-8"))
    return data["fuentes"]


def resolve_path(fuente: dict) -> Path:
    template = fuente["path_template"]
    resuelta = template.format(YYYY=date.today().year)
    return NAS_ROOT / resuelta


def wait_until_stable(path: Path) -> bool:
    """Espera a que el tamaño del archivo deje de cambiar, para no leer
    algo que el NAS todavía está terminando de escribir/copiar."""
    last_size = -1
    stable_count = 0
    while stable_count < STABLE_CHECKS_REQUIRED:
        try:
            size = path.stat().st_size
        except FileNotFoundError:
            return False
        if size == last_size:
            stable_count += 1
        else:
            stable_count = 0
            last_size = size
        time.sleep(STABLE_CHECK_SECONDS)
    return True


def file_hash(path: Path) -> str:
    sha256 = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            sha256.update(chunk)
    return sha256.hexdigest()


def handle_file(path: Path, fuente: dict) -> None:
    if path.name.startswith("."):
        return  # archivos temporales/ocultos

    try:
        mtime = date.fromtimestamp(path.stat().st_mtime)
    except FileNotFoundError:
        return
    if mtime < FECHA_INICIO_PROCESADO:
        return  # histórico anterior al corte: no se toca

    if not wait_until_stable(path):
        return  # desapareció antes de terminar de escribirse

    digest = file_hash(path)
    conn = get_connection(DB_PATH)
    try:
        existing = conn.execute(
            "SELECT status FROM files WHERE hash = ?", (digest,)
        ).fetchone()
        if existing:
            log.info(
                "Ignorado (ya procesado, estado=%s): %s [hash=%s]",
                existing["status"], path.name, digest[:12],
            )
            return

        conn.execute(
            "INSERT INTO files "
            "(hash, filename, origen, first_seen_at, fecha_entrada, empresa, tipo, status) "
            "VALUES (?, ?, ?, datetime('now'), ?, ?, ?, 'nuevo')",
            (
                digest,
                path.name,
                fuente["id"],
                mtime.isoformat(),
                fuente.get("empresa_fija"),
                fuente.get("tipo_fijo"),
            ),
        )
        conn.commit()
        log.info(
            "Nuevo documento registrado [%s]: %s [hash=%s]",
            fuente["id"], path.name, digest[:12],
        )
    finally:
        conn.close()


def scan_once(fuentes: list[dict]) -> None:
    for fuente in fuentes:
        path = resolve_path(fuente)
        if not path.exists():
            log.warning("Fuente '%s': la carpeta no existe todavía: %s", fuente["id"], path)
            continue
        for entry in path.iterdir():
            if entry.is_file():
                handle_file(entry, fuente)


def main() -> None:
    fuentes = load_fuentes()
    log.info("Fuentes configuradas: %s", [f["id"] for f in fuentes])
    log.info("Fecha de corte (no se procesa lo anterior): %s", FECHA_INICIO_PROCESADO)
    log.info("Registro SQLite: %s", DB_PATH)

    while True:
        scan_once(fuentes)
        time.sleep(SCAN_POLL_SECONDS)


if __name__ == "__main__":
    main()
