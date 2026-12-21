"""Servicio uploader: sube al Synology DSM (File Station) de la asesoría
las copias que el `mover` ya ha dejado en el NAS local.

Flujo por cada fila elegible de `files` (copiado_nas_at IS NOT NULL AND
subido_qnap_at IS NULL, sin error_upload pendiente de corregir a mano):

  1. Lee destino_path (ruta relativa a NAS_ROOT que dejó el mover).
  2. La traduce a una ruta de carpetas en el Synology:
       <empresa_synology>/<MM-MES>/FACTURAS <RECIBIDAS|EMITIDAS>
     usando common/config/empresas_synology.json para el nombre de
     empresa (el resto de tramos se reutilizan tal cual).
  3. Abre sesión en DSM, abre File Station, navega/crea esa ruta de
     carpetas y sube el fichero real (leído de NAS_ROOT/destino_path).
  4. Si todo va bien: subido_qnap_at = ahora, error_upload = NULL.
     Si falla: error_upload = motivo (se reintenta en el próximo ciclo).

Variables de entorno relevantes:
  ASESORIA_QNAP_URL / ASESORIA_QNAP_USER / ASESORIA_QNAP_PASS
      Pese al nombre (heredado del proyecto), es un Synology DSM, no un
      QNAP. ASESORIA_QNAP_URL es la URL de QuickConnect de login, p.ej.
      https://xxxxx.quickconnect.to/#/signin/password
  NAS_ROOT
      Raíz local (montada) donde el mover deja sus copias; destino_path
      es relativo a esta carpeta.
  UPLOAD_SCOPE_PREFIX
      Si no está vacío, solo se procesan filas cuyo destino_path empiece
      por este prefijo. Pensado para pruebas acotadas a una sola carpeta
      sin tener que relanzar todo el pipeline, p.ej.:
      "MON AIR/2026/12-DICIEMBRE/12-RECIBIDAS"
  UPLOAD_SYNOLOGY_YEAR_LEVEL
      "true"/"false" (por defecto "false"). Según lo que describiste, en
      el Synology NO hay nivel de año (carpeta empresa -> MM-MES
      directamente). Si resulta que sí lo hay, pon esto a "true" y se
      insertará el tramo de año tal cual viene en destino_path.
  UPLOAD_POLL_INTERVAL
      Segundos entre ciclos (por defecto 120).
  UPLOAD_HEADLESS
      "true" (por defecto) o "false" para depurar viendo el navegador
      (solo tiene sentido si hay un servidor X disponible; normalmente
      se deja en true y se usan las capturas de depuración).
  UPLOAD_DEBUG_DIR
      Carpeta donde se guardan capturas de pantalla en cada paso y en
      cada error, para poder diagnosticar sin acceso directo a tu LAN.
      Por defecto /app/debug (móntala como volumen en docker-compose).

IMPORTANTE: los selectores de Playwright para el login y para File
Station son un primer intento razonable sobre DSM 7.x, pero no se han
podido probar contra tu Synology real desde aquí. Si fallan, revisa las
capturas en UPLOAD_DEBUG_DIR y el log: dime en qué paso se queda y qué
muestra la captura, y lo ajustamos.
"""

import json
import logging
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from playwright.sync_api import Page, TimeoutError as PlaywrightTimeoutError, sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from common.db import get_connection  # noqa: E402

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [uploader] %(levelname)s %(message)s",
)
log = logging.getLogger("uploader")

DB_PATH = Path(os.environ.get("REGISTRY_DB_PATH", "/data/registry.db"))
NAS_ROOT = Path(os.environ.get("NAS_ROOT", "/nas"))

SYNOLOGY_URL = os.environ.get("ASESORIA_QNAP_URL", "").strip()
SYNOLOGY_USER = os.environ.get("ASESORIA_QNAP_USER", "").strip()
SYNOLOGY_PASS = os.environ.get("ASESORIA_QNAP_PASS", "").strip()

UPLOAD_SCOPE_PREFIX = os.environ.get("UPLOAD_SCOPE_PREFIX", "").strip()
UPLOAD_SYNOLOGY_YEAR_LEVEL = os.environ.get("UPLOAD_SYNOLOGY_YEAR_LEVEL", "false").lower() == "true"
UPLOAD_POLL_INTERVAL = int(os.environ.get("UPLOAD_POLL_INTERVAL", "120"))
UPLOAD_HEADLESS = os.environ.get("UPLOAD_HEADLESS", "true").lower() != "false"
UPLOAD_DEBUG_DIR = Path(os.environ.get("UPLOAD_DEBUG_DIR", "/app/debug"))

EMPRESAS_MAP_PATH = Path(__file__).resolve().parent.parent / "common" / "config" / "empresas_synology.json"


def cargar_mapa_empresas() -> dict:
    with open(EMPRESAS_MAP_PATH, "r", encoding="utf-8") as f:
        datos = json.load(f)
    return {k: v for k, v in datos.items() if not k.startswith("_")}


EMPRESAS_MAP = cargar_mapa_empresas()


class RutaNoTraducible(Exception):
    """destino_path no tiene el formato esperado y no se puede mapear."""


def ruta_synology(destino_path: str) -> list[str]:
    """Traduce destino_path (relativo a NAS_ROOT, el que guarda mover.py)
    a la lista de carpetas a navegar/crear dentro de File Station.

    destino_path real, tal y como lo deja mover.py (con TODO el prefijo
    de carpetas hasta la de tipo), p.ej.:
        "MALETIN/PDF/FACTURAS RECIBIDAS PDF + emitidas (TOMARIAL)/"
        "MON AIR/2026/12-DICIEMBRE/12-RECIBIDAS/fichero.pdf"

    Los 4 directorios justo antes del fichero son siempre
    EMPRESA/AÑO/MM-MES/MM-TIPO, sea cual sea el prefijo por delante -
    por eso se cogen contando desde el final, no desde el principio.

    Salida (sin nivel de año, por defecto):
        ["ABANICOS MONAIR SL", "12-DICIEMBRE", "FACTURAS RECIBIDAS"]
    """
    partes = destino_path.strip("/").split("/")
    if len(partes) < 5:  # 4 carpetas (empresa/año/mes/tipo) + el fichero
        raise RutaNoTraducible(f"destino_path con formato inesperado: {destino_path!r}")

    empresa_local, anyo, mes_folder, tipo_folder = partes[-5], partes[-4], partes[-3], partes[-2]

    empresa_synology = EMPRESAS_MAP.get(empresa_local)
    if not empresa_synology:
        raise RutaNoTraducible(
            f"No hay mapeo en empresas_synology.json para la empresa '{empresa_local}' "
            f"(destino_path={destino_path!r})"
        )

    tipo_folder_upper = tipo_folder.upper()
    if "RECIBIDAS" in tipo_folder_upper:
        tipo_synology = "FACTURAS RECIBIDAS"
    elif "EMITIDAS" in tipo_folder_upper:
        tipo_synology = "FACTURAS EMITIDAS"
    else:
        raise RutaNoTraducible(
            f"No se reconoce el tipo en la carpeta '{tipo_folder}' (destino_path={destino_path!r})"
        )

    ruta = [empresa_synology]
    if UPLOAD_SYNOLOGY_YEAR_LEVEL:
        ruta.append(anyo)
    ruta.append(mes_folder)
    ruta.append(tipo_synology)
    return ruta


def guardar_captura(page: Page, nombre: str) -> None:
    try:
        UPLOAD_DEBUG_DIR.mkdir(parents=True, exist_ok=True)
        ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        destino = UPLOAD_DEBUG_DIR / f"{ts}_{nombre}.png"
        page.screenshot(path=str(destino), full_page=True)
        log.info("Captura guardada: %s", destino)
    except Exception:  # pragma: no cover - la captura es solo ayuda de depuración
        log.exception("No se pudo guardar la captura '%s'", nombre)


def login_synology(page: Page) -> None:
    """Login de QuickConnect/DSM en DOS pasos, confirmado en vivo:
    primero solo pide el usuario (el campo de contraseña ya está en el
    DOM pero con el atributo HTML "hidden", no solo oculto por CSS), y
    únicamente tras enviar el usuario se revela y se puede rellenar el
    de contraseña. Intentar rellenar los dos de golpe (como hacía antes
    esta función) falla con un timeout porque Playwright nunca rellena
    un campo que no es visible."""
    log.info("Abriendo %s", SYNOLOGY_URL)
    page.goto(SYNOLOGY_URL, wait_until="networkidle", timeout=60_000)
    guardar_captura(page, "01_login_pagina")

    # DSM / QuickConnect renderiza el formulario de login dentro de un
    # <iframe> en algunas versiones y directamente en la página en otras.
    candidatos_usuario = [
        'input[name="username"]',
        'input#username',
        'input[placeholder*="usuario" i]',
        'input[placeholder*="account" i]',
        'input[autocomplete="username"]',
    ]
    candidatos_pass = [
        'input[name="passwd"]',
        'input[name="password"]',
        'input#passwd',
        'input[type="password"]',
    ]

    frames = [page] + list(page.frames)

    campo_usuario = None
    frame_login = page
    for frame in frames:
        for sel in candidatos_usuario:
            loc = frame.locator(sel)
            if loc.count() > 0:
                campo_usuario = loc.first
                frame_login = frame
                break
        if campo_usuario:
            break

    if not campo_usuario:
        guardar_captura(page, "01b_campo_usuario_no_encontrado")
        raise RuntimeError(
            "No se encontró el campo de usuario en la pantalla de login. "
            "Revisa la captura '01b_campo_usuario_no_encontrado'."
        )

    campo_usuario.fill(SYNOLOGY_USER)
    guardar_captura(page, "02a_usuario_rellenado")

    # Paso 1 -> paso 2: no hay botón de texto fiable (es una flecha sin
    # texto en la captura que vimos), así que se envía con Enter, que es
    # el comportamiento por defecto de un <form> HTML.
    campo_usuario.press("Enter")
    page.wait_for_timeout(1_000)
    guardar_captura(page, "02b_tras_enviar_usuario")

    campo_pass = None
    for sel in candidatos_pass:
        loc = frame_login.locator(sel)
        if loc.count() > 0:
            campo_pass = loc.first
            break

    if not campo_pass:
        guardar_captura(page, "02c_campo_password_no_encontrado")
        raise RuntimeError(
            "No se encontró el campo de contraseña tras enviar el usuario. "
            "Revisa la captura '02c_campo_password_no_encontrado'."
        )

    try:
        campo_pass.wait_for(state="visible", timeout=15_000)
    except PlaywrightTimeoutError:
        guardar_captura(page, "02d_campo_password_sigue_oculto")
        raise RuntimeError(
            "El campo de contraseña sigue oculto 15s después de enviar el usuario "
            "(¿usuario incorrecto, o la página tarda más en reaccionar?). "
            "Revisa la captura '02d_campo_password_sigue_oculto'."
        )

    campo_pass.fill(SYNOLOGY_PASS)
    guardar_captura(page, "03a_password_rellenado")

    boton_entrar = None
    for sel in [
        'button:has-text("Iniciar sesión")',
        'button:has-text("Sign in")',
        'button[type="submit"]',
        "#login-btn",
    ]:
        loc = frame_login.locator(sel)
        if loc.count() > 0:
            boton_entrar = loc.first
            break

    if boton_entrar:
        boton_entrar.click()
    else:
        campo_pass.press("Enter")

    # OJO: "networkidle" NO sirve para saber si el login ha terminado.
    # DSM es una SPA que mantiene conexiones/polling de fondo, así que
    # Playwright puede dar la red por "quieta" mientras la pantalla sigue
    # mostrando el spinner de "iniciando sesión" (esto es justo lo que
    # pasó en producción: la captura "04_escritorio" salió idéntica a la
    # de "enviar contraseña", con el spinner en vez de la flecha - nunca
    # llegó a cargar el escritorio real). Por eso aquí se espera
    # activamente a que aparezca algo del escritorio, en vez de fiarse de
    # networkidle.
    page.wait_for_load_state("networkidle", timeout=60_000)
    guardar_captura(page, "03b_login_tras_enviar")
    esperar_escritorio(page)


def esperar_escritorio(page: Page, timeout_ms: int = 45_000) -> None:
    """Espera activamente a que el escritorio de DSM esté realmente
    cargado tras enviar el login (ver comentario en login_synology sobre
    por qué no basta con networkidle). Comprueba cada segundo si aparece
    alguno de los marcadores del escritorio real; si no aparece ninguno
    dentro del timeout, lanza un error claro con captura para depurar
    (puede ser un segundo factor de autenticación pendiente, credenciales
    incorrectas, o que la carga simplemente tarde más de lo esperado)."""
    marcadores_escritorio = [
        'div[launchapp="SYNO.SDS.FileStation3.Instance"]',
        'text="File Station"',
        '[title="File Station"]',
    ]
    inicio = time.monotonic()
    while (time.monotonic() - inicio) * 1000 < timeout_ms:
        for sel in marcadores_escritorio:
            if page.locator(sel).count() > 0:
                return  # el escritorio ya tiene al menos un icono conocido
        page.wait_for_timeout(1_000)

    guardar_captura(page, "03c_escritorio_no_cargo")
    raise RuntimeError(
        f"Tras enviar el login no apareció el escritorio de DSM en {timeout_ms/1000:.0f}s "
        "(ningún icono conocido visible todavía). Puede ser que DSM esté pidiendo un "
        "segundo factor de autenticación, que las credenciales sean incorrectas, o que "
        "la carga tarde más de lo esperado. Revisa la captura '03c_escritorio_no_cargo'."
    )


def abrir_file_station(page: Page) -> Page:
    """Abre la app File Station desde el escritorio de DSM y devuelve la
    página/frame donde queda su interfaz. En DSM, las apps suelen abrirse
    como una "ventana" dentro de la misma página (no una pestaña nueva),
    así que normalmente se puede seguir usando `page` directamente; si
    DSM la abre en una pestaña nueva, la detectamos y la devolvemos.
    """
    guardar_captura(page, "04_escritorio")

    candidatos_icono = [
        'text="File Station"',
        '[title="File Station"]',
        'div[launchapp="SYNO.SDS.FileStation3.Instance"]',
    ]

    icono = None
    for sel in candidatos_icono:
        loc = page.locator(sel)
        if loc.count() > 0:
            icono = loc.first
            break

    if not icono:
        guardar_captura(page, "04b_icono_file_station_no_encontrado")
        raise RuntimeError(
            "No se encontró el icono de File Station en el escritorio. "
            "Revisa la captura '04b_icono_file_station_no_encontrado'."
        )

    # IMPORTANTE: expect_page() vuelve a comprobar si llegó el evento "page"
    # también al SALIR del "with" (no solo al leer ".value" dentro), así que
    # si no se abre pestaña nueva lanza el TimeoutError dos veces - una al
    # leer ".value" y otra al cerrar el "with". Para no perder la segunda hay
    # que meter el "with" ENTERO dentro del try/except, no solo la lectura de
    # ".value".
    nueva = None
    try:
        with page.context.expect_page(timeout=5_000) as nueva_pagina_info:
            icono.dblclick(force=True)
        nueva = nueva_pagina_info.value
    except PlaywrightTimeoutError:
        nueva = None

    if nueva is not None:
        nueva.wait_for_load_state("networkidle", timeout=30_000)
        _asegurar_ventana_en_pantalla(nueva)
        guardar_captura(nueva, "05_file_station_abierto")
        return nueva

    # No se abrió pestaña nueva: File Station quedó dentro de la misma página.
    page.wait_for_timeout(2_000)
    _asegurar_ventana_en_pantalla(page)
    guardar_captura(page, "05_file_station_abierto")
    return page


def _cerrar_menu_abierto_si_lo_hay(fs_page: Page) -> None:
    """Cierra cualquier menú/desplegable de ExtJS que haya quedado
    abierto (p. ej. el menú de "Upload" tras un fallo anterior).

    IMPORTANTE: aquí se comprueba primero si hay de verdad un menú
    visible (`.x-menu`) antes de mandar Escape. Una versión anterior
    mandaba Escape a ciegas al principio de cada fichero "por si acaso"
    -pensado solo para cerrar un menú colgado-, pero si en ese momento
    NO había ningún menú abierto, ese Escape lo capturaba el propio
    escritorio de DSM y MINIMIZABA la ventana entera de File Station
    (confirmado viendo la captura real de producción: solo quedaba el
    escritorio con el icono de File Station y el tooltip "File Station
    - [Running]", la ventana había desaparecido). Eso es justo lo que
    causaba el fallo total e inmediato de ir_a_la_raiz. Por eso ahora
    solo se manda Escape si hay un menú realmente visible."""
    try:
        if fs_page.locator(".x-menu:visible").count() > 0:
            fs_page.keyboard.press("Escape")
    except Exception:
        pass


def _cerrar_ventanas_ajenas_a_file_station(fs_page: Page) -> None:
    """Cierra cualquier ventana de DSM que NO sea File Station (p. ej.
    "Universal Viewer").

    Confirmado con una captura real de producción: tras subir un PDF,
    DSM abre automáticamente un visor ("Universal Viewer") mostrando
    el propio fichero recién subido, encima de File Station. Esa
    ventana sigue ahí para el fichero SIGUIENTE, tapando por completo
    la miga de pan y las filas del listado -que siguen existiendo
    debajo, solo que ocultas-, lo que hace fallar ir_a_la_raiz aunque
    la navegación en sí haya ido bien.

    Se cierra mediante JavaScript (el icono de cerrar de la ventana,
    `.x-tool-close`) en vez de con un clic de Playwright, precisamente
    para no depender de que ese icono esté "accionable" (visible, no
    tapado) desde el punto de vista de Playwright -que es la clase de
    problema que esta función existe para evitar."""
    try:
        fs_page.evaluate(
            """
            () => {
              const ventanas = Array.from(document.querySelectorAll('.x-window'));
              const cerradas = [];
              for (const win of ventanas) {
                const cabecera = win.querySelector(
                  '.x-window-header-text, .x-window-tl .x-window-header-text'
                );
                const titulo = cabecera ? cabecera.textContent.trim() : '';
                if (!titulo || titulo === 'File Station') continue;
                const boton_cerrar = win.querySelector('.x-tool-close');
                if (boton_cerrar) {
                  boton_cerrar.click();
                  cerradas.push(titulo);
                }
              }
              return cerradas;
            }
            """
        )
    except Exception:
        pass


def _restaurar_ventana_si_minimizada(fs_page: Page) -> None:
    """Si la ventana de File Station quedó minimizada (ya no hay
    ninguna visible en el DOM), la restaura haciendo doble clic de
    nuevo sobre su icono en el escritorio -el mismo gesto que la abre
    la primera vez, y en DSM también sirve para traer de vuelta una
    ventana minimizada-. Comprobado en la captura real de un fallo de
    producción: la ventana había desaparecido por completo, dejando
    solo el escritorio con el icono de File Station.

    Nota: el icono del escritorio está en la MISMA página que la
    ventana de File Station (no en una pestaña ni un iframe aparte,
    confirmado en vivo), así que vale con `fs_page` para las dos
    cosas."""
    try:
        hay_visible = (
            fs_page.locator(".x-window.syno-sds-fs-win:visible").count() > 0
        )
    except Exception:
        hay_visible = True  # ante la duda, no tocar nada
    if hay_visible:
        return
    try:
        icono = fs_page.locator(
            'div[launchapp="SYNO.SDS.FileStation3.Instance"]'
        ).first
        if icono.count() == 0:
            icono = fs_page.locator('text="File Station"').first
        icono.dblclick(force=True)
        fs_page.wait_for_timeout(1_500)
    except Exception:
        pass


def _asegurar_ventana_en_pantalla(fs_page: Page) -> None:
    """Corrige la posición de la ventana de File Station si quedó fuera
    de la zona visible del viewport (coordenadas negativas, o que se
    salen por la derecha/abajo).

    Confirmado en vivo (inspeccionando el DOM real con JavaScript): DSM
    recuerda la posición de la ventana por cuenta de usuario entre
    sesiones, y puede dejarla centrada a partir de un tamaño de
    pantalla/ventana distinto al de la sesión automatizada -por ejemplo
    tras navegar manualmente con otra resolución-. Cuando eso pasa, la
    ventana entera (incluida la miga de pan y las filas de las 3
    empresas) puede quedar renderizada, por ejemplo, con `left: -289px`:
    sigue existiendo en el DOM y pasa el chequeo de visibilidad CSS de
    Playwright (no tiene display:none ni visibility:hidden), pero sus
    coordenadas reales caen fuera del viewport, así que NINGÚN clic
    -ni siquiera con force=True- llega a tocar nada real. Esto explica
    un fallo total e inmediato de ir_a_la_raiz en todos los ficheros,
    indistinguible a simple vista de que la miga de pan/las filas no
    existan. Por eso se fuerza aquí la posición a un valor seguro
    dentro del viewport, en vez de confiar en la posición recordada."""
    try:
        fs_page.evaluate(
            """
            () => {
              const ventanas = Array.from(
                document.querySelectorAll('.x-window.syno-sds-fs-win')
              );
              // Puede haber alguna ventana vieja sin cerrar de fondo
              // además de la activa: se corrigen todas, no solo la
              // activa, para no dejar ninguna fuera de pantalla.
              const vw = window.innerWidth || 1024;
              const vh = window.innerHeight || 768;
              const resultados = [];
              for (const win of ventanas) {
                const rect = win.getBoundingClientRect();
                let left = rect.left;
                let top = rect.top;
                if (left < 0 || left + rect.width > vw) {
                  left = Math.max(10, Math.min(10, vw - rect.width));
                }
                if (top < 0 || top + rect.height > vh) {
                  top = Math.max(10, Math.min(10, vh - rect.height));
                }
                win.style.left = left + 'px';
                win.style.top = top + 'px';
                resultados.push({left, top, w: rect.width, h: rect.height});
              }
              return resultados;
            }
            """
        )
    except Exception:
        # Best-effort: si esto falla no debe tumbar la subida entera,
        # simplemente no se corrige la posición y seguirá el resto de
        # comprobaciones (esperas/selectores) como red de seguridad.
        pass


def ventana_activa(fs_page: Page):
    """Locator acotado a la ventana de File Station actualmente en primer
    plano. DSM puede acumular varias ventanas/diálogos superpuestos (cada
    doble clic en una carpeta puede dejar una ventana "de fondo" sin
    cerrar), y buscar botones en TODA la página sin acotar a la ventana
    activa a veces resuelve un elemento de una ventana de fondo -que la
    ventana activa tapa por encima-, lo que provoca el error de Playwright
    "... subtree intercepts pointer events" al intentar pulsarlo. Por eso
    toda interacción dentro de File Station se busca primero dentro de
    esta ventana activa, y solo si no hay ninguna se cae a toda la página."""
    activa = fs_page.locator(".x-window.active-win")
    if activa.count() > 0:
        return activa.last
    return fs_page


# NOTA sobre force=True en los clics de este fichero: aun resolviendo el
# elemento CORRECTO (confirmado en producción: el selector por rol ya
# apunta a la fila real, no a la miga de pan ni al árbol), DSM puede
# dejar una ventana "vieja" marcada igual que la activa justo ENCIMA,
# tapando el punto exacto del clic ("... subtree intercepts pointer
# events"). Es un problema de solapamiento visual, no de haber elegido
# mal el elemento, así que la solución de Playwright es click(force=True)
# / dblclick(force=True): dispara el evento en las coordenadas del
# elemento sin esperar a que esté "accionable" (sin nada tapándolo).


def _primer_visible(loc):
    """Devuelve el locator (acotado a un único elemento con .nth) del
    primer elemento VISIBLE que resuelve `loc`, o None si no hay ninguno.

    ExtJS (la librería que usa DSM) deja en el DOM nodos de ayuda ocultos
    con el mismo texto/selector que el elemento real: plantillas,
    entradas de menú clonadas, o iconos "fantasma" de una ventana
    anterior que no se llegó a cerrar del todo. Si no se filtra por
    visibilidad y simplemente se coge `.first` (orden del DOM), a veces
    se resuelve uno de esos nodos ocultos -y Playwright se queda
    esperando hasta el timeout a que se vuelva visible, cosa que nunca
    pasa porque no es el elemento real-. Por eso aquí se recorren todas
    las coincidencias y se devuelve la primera que ya es visible ahora
    mismo."""
    try:
        total = loc.count()
    except Exception:
        return None
    for i in range(total):
        candidato = loc.nth(i)
        try:
            if candidato.is_visible():
                return candidato
        except Exception:
            continue
    return None


def _buscar_en_ventana_activa(fs_page: Page, selectores: list[str]):
    """Prueba cada selector primero acotado a la ventana activa, y entre
    las coincidencias solo considera elementos ya visibles ahora mismo
    (ver _primer_visible); si no hay ninguno, prueba en toda la página
    como último recurso. Devuelve un locator de un único elemento (o
    None), listo para usar directamente (sin .first/.last)."""
    win = ventana_activa(fs_page)
    for sel in selectores:
        candidato = _primer_visible(win.locator(sel))
        if candidato is not None:
            return candidato
    if win is not fs_page:
        for sel in selectores:
            candidato = _primer_visible(fs_page.locator(sel))
            if candidato is not None:
                return candidato
    return None


def _esperar(fs_page: Page, predicado, timeout_ms: int = 15_000, paso_ms: int = 500) -> bool:
    """Reintenta `predicado()` (una función sin argumentos que devuelve
    True/False) cada `paso_ms` hasta que sea True o se agote el timeout.
    Para cuando File Station tarda un momento en terminar de cargar un
    listado (spinner "Loading...") y una comprobación única, justo en el
    instante equivocado, daría un falso negativo."""
    fin = time.monotonic() + timeout_ms / 1000
    while True:
        if predicado():
            return True
        if time.monotonic() >= fin:
            return False
        fs_page.wait_for_timeout(paso_ms)


def _esperar_locator(fs_page: Page, selectores: list[str], timeout_ms: int = 15_000, paso_ms: int = 500):
    """Como _buscar_en_ventana_activa, pero reintentando hasta timeout_ms
    en vez de comprobar una sola vez (ver _esperar)."""
    fin = time.monotonic() + timeout_ms / 1000
    while True:
        candidato = _buscar_en_ventana_activa(fs_page, selectores)
        if candidato is not None:
            return candidato
        if time.monotonic() >= fin:
            return None
        fs_page.wait_for_timeout(paso_ms)


RAIZ_COMPARTIDO = "Compartido Clientes"
NOMBRES_EMPRESA_RAIZ = list(EMPRESAS_MAP.values())


def _selectores_fila(nombre: str) -> list[str]:
    """Selectores para la fila REAL de un fichero/carpeta en el listado
    de contenido de File Station, nunca para la miga de pan ni el árbol
    de la izquierda (ver ir_a_la_raiz para por qué importa).

    DSM tiene dos vistas de listado y cambia de una a otra según lo que
    se haya usado la última vez en esa sesión/perfil -confirmado en vivo,
    es justo lo que pasó aquí entre una ejecución y la siguiente-:
      - Vista de iconos: cada fila es un rol de accesibilidad "option"
        dentro de un "listbox".
      - Vista de Detalles (columnas Name/Size/Modified...): cada fila es
        una "row" con "gridcell" por columna; el nombre va dentro del
        gridcell de la columna "Name".
    Por eso se prueban los dos roles, más una clase CSS de respaldo."""
    return [
        f'role=option[name="{nombre}"]',
        f'role=gridcell[name="{nombre}"]',
        f'.webfm-file-type-icon:has-text("{nombre}")',
    ]


def _en_raiz_compartido(fs_page: Page) -> bool:
    """¿Hay ahora mismo alguna de las 3 carpetas de empresa como FILA del
    listado de contenido (no como breadcrumb ni como nodo del árbol
    izquierdo)? Esa es la señal real de estar en "Compartido Clientes"
    (la carpeta que contiene directamente las 3 empresas)."""
    selectores = [sel for nombre in NOMBRES_EMPRESA_RAIZ for sel in _selectores_fila(nombre)]
    return _buscar_en_ventana_activa(fs_page, selectores) is not None


def ir_a_la_raiz(fs_page: Page) -> None:
    """Va a la carpeta "Compartido Clientes" (la que contiene
    directamente las 3 carpetas de empresa), pulsando ese segmento de la
    miga de pan (breadcrumb) de File Station.

    Esta es la causa REAL, confirmada navegando en vivo, de que todo
    acabara subiéndose a la carpeta de la primera empresa procesada: el
    nombre de cada empresa aparece en TRES sitios a la vez -el árbol de
    carpetas de la izquierda (siempre visible, cambie o no de carpeta),
    la propia miga de pan cuando ya estás dentro de esa empresa, y la
    fila real del listado solo cuando estás en "Compartido Clientes"-.
    La versión anterior buscaba el texto de la empresa en TODA la
    ventana para decidir "a qué carpeta hacer doble clic", y eso podía
    resolver la miga de pan -que al pulsarla no navega a ningún sitio
    nuevo, porque ya es la carpeta actual- en vez de la fila real del
    listado. Resultado: el código se quedaba sin moverse de la empresa
    anterior, sin dar ningún error, y "creaba" el mes/tipo siguiente
    anidado ahí dentro.

    Por eso aquí se distingue por ROL de accesibilidad -"option" para
    filas del listado, "button" para la miga de pan-, nunca por texto
    suelto, y se pulsa SIEMPRE la miga de pan de "Compartido Clientes"
    al principio de cada fichero, en vez de intentar "adivinar" si hace
    falta subir o no."""
    # Red de seguridad barata (no bloquea si falla): si el fichero
    # ANTERIOR falló justo tras abrir el menú desplegable de "Upload"
    # (por ejemplo al no encontrar "Upload - Skip" a tiempo), ese menú
    # se queda flotando ABIERTO encima de todo lo demás. Un clic
    # posterior sobre la miga de pan puede entonces, en vez de navegar,
    # limitarse a cerrar ese menú (el menú "roba" el clic al estar por
    # encima), dejando el código creyendo que pulsó la miga de pan sin
    # haber navegado a ningún sitio.
    _cerrar_menu_abierto_si_lo_hay(fs_page)

    # Por si DSM volvió a recordar/mover la ventana fuera del viewport
    # entre ficheros (ver _asegurar_ventana_en_pantalla), se corrige
    # también aquí, al principio de cada fichero, no solo al abrir File
    # Station.
    _asegurar_ventana_en_pantalla(fs_page)

    def _en_raiz_con_reintento_de_posicion() -> bool:
        # _asegurar_ventana_en_pantalla ya se llamó una vez arriba, pero
        # si en ese instante File Station todavía no había terminado de
        # abrirse/cargar (p. ej. justo tras el login, con la sesión más
        # lenta de lo normal), esa única corrección no sirve de nada:
        # la ventana real aparece DESPUÉS, y entonces no la corrige
        # nadie durante el resto de la espera. Por eso se repite en
        # cada vuelta del sondeo, no solo al principio. Por el mismo
        # motivo se comprueba y restaura aquí también si la ventana
        # apareciera minimizada, o si un visor (Universal Viewer) se
        # quedara tapándolo todo.
        _cerrar_ventanas_ajenas_a_file_station(fs_page)
        _restaurar_ventana_si_minimizada(fs_page)
        _asegurar_ventana_en_pantalla(fs_page)
        return _en_raiz_compartido(fs_page)

    # Espera activa, no una comprobación única: justo después de abrir
    # File Station (o de navegar) el listado puede tardar un momento en
    # terminar de cargar (spinner "Loading..."), y comprobar una sola vez
    # al instante puede no ver ni las filas de empresa ni el botón de la
    # miga de pan todavía -aunque unos pocos segundos después sí estén-.
    if _esperar(fs_page, _en_raiz_con_reintento_de_posicion, timeout_ms=15_000):
        return  # ya se ven las 3 carpetas de empresa como filas del listado

    boton_raiz = _esperar_locator(
        fs_page, [f'role=button[name="{RAIZ_COMPARTIDO}"]'], timeout_ms=15_000
    )
    if not boton_raiz:
        guardar_captura(fs_page, "00_no_se_encontro_breadcrumb_raiz")
        raise RuntimeError(
            f"No se encontró el segmento de miga de pan '{RAIZ_COMPARTIDO}' para "
            "volver a la carpeta raíz (ni tampoco se veían ya las 3 carpetas de "
            "empresa). Revisa la captura '00_no_se_encontro_breadcrumb_raiz' por "
            "si el nombre de la carpeta compartida es otro (o ha cambiado) en tu "
            "Synology, o si el listado tardó más de 15s en cargar."
        )
    boton_raiz.click(force=True)

    if not _esperar(fs_page, _en_raiz_con_reintento_de_posicion, timeout_ms=15_000):
        guardar_captura(fs_page, "00b_no_llego_a_la_raiz")
        raise RuntimeError(
            "Tras pulsar la miga de pan de 'Compartido Clientes' no se ven las 3 "
            "carpetas de empresa como filas del listado en 15s. Revisa la "
            "captura '00b_no_llego_a_la_raiz'."
        )


def navegar_o_crear_carpeta(fs_page: Page, carpetas: list[str]) -> None:
    """Navega dentro de File Station por la ruta de carpetas indicada,
    creando cada una si no existe todavía."""
    for nombre_carpeta in carpetas:
        guardar_captura(fs_page, f"06_antes_de_{nombre_carpeta.replace(' ', '_')}")

        # role=option (fila real del listado de contenido) primero, SIEMPRE
        # antes que selectores de texto suelto: el nombre de la carpeta
        # también aparece en la miga de pan (si ya estás dentro de ella) y
        # en el árbol de la izquierda (siempre visible), y confundir esos
        # con la fila real es justo lo que causó el bug de "todo acaba en
        # la primera empresa" (ver ir_a_la_raiz más arriba).
        candidatos_carpeta = _selectores_fila(nombre_carpeta)
        encontrada = _esperar_locator(fs_page, candidatos_carpeta, timeout_ms=10_000)

        if encontrada:
            encontrada.dblclick(force=True)
            fs_page.wait_for_timeout(1_500)
            continue

        log.info("Carpeta '%s' no existe, se crea", nombre_carpeta)
        boton_crear = _buscar_en_ventana_activa(
            fs_page,
            [
                'button:has-text("Crear carpeta")',
                'button:has-text("Create folder")',
                '[title="Create folder"]',
            ],
        )

        if not boton_crear:
            guardar_captura(fs_page, "06b_boton_crear_carpeta_no_encontrado")
            raise RuntimeError(
                f"No se encontró el botón de crear carpeta para crear '{nombre_carpeta}'. "
                "Revisa la captura '06b_boton_crear_carpeta_no_encontrado'."
            )

        boton_crear.click(force=True)
        fs_page.wait_for_timeout(500)
        guardar_captura(fs_page, "06c_dialogo_crear_carpeta")

        # Diálogo "Create folder": un <input> de texto + botones Cancel/OK
        # (confirmado en vivo; no hay que pulsar Enter, hay que rellenar
        # el input visible y pulsar OK). El propio diálogo es ahora la
        # ventana activa, así que se vuelve a acotar.
        campo_nombre = _buscar_en_ventana_activa(fs_page, ['input[type="text"]:visible'])
        if not campo_nombre:
            guardar_captura(fs_page, "06d_campo_nombre_carpeta_no_encontrado")
            raise RuntimeError(
                f"No se encontró el campo de nombre al crear la carpeta '{nombre_carpeta}'. "
                "Revisa la captura '06d_campo_nombre_carpeta_no_encontrado'."
            )
        campo_nombre.fill(nombre_carpeta)

        boton_ok = _buscar_en_ventana_activa(
            fs_page, ['button:has-text("OK")', 'button:has-text("Aceptar")']
        )
        if boton_ok:
            boton_ok.click(force=True)
        else:
            fs_page.keyboard.press("Enter")
        fs_page.wait_for_timeout(1_500)

        # Tras crear, hace falta entrar en ella (puede quedar seleccionada
        # pero no abierta).
        recien_creada = _esperar_locator(fs_page, candidatos_carpeta, timeout_ms=10_000)
        if recien_creada:
            recien_creada.dblclick(force=True)
        fs_page.wait_for_timeout(1_500)


def subir_fichero(fs_page: Page, ruta_local: Path) -> None:
    guardar_captura(fs_page, "07_antes_de_subir")

    # "Upload" es un botón desplegable (confirmado en vivo), no sube
    # directo: hay que abrirlo y elegir una opción del menú ("Upload -
    # Skip" / "Upload - Overwrite"). Usamos Skip para no machacar un
    # fichero si por lo que sea ya estuviera subido con el mismo nombre.
    boton_subir = _esperar_locator(
        fs_page,
        [
            'button:has-text("Upload"):visible',
            'button:has-text("Subir"):visible',
            '[title="Upload"]:visible',
        ],
        timeout_ms=10_000,
    )

    if not boton_subir:
        guardar_captura(fs_page, "07b_boton_subir_no_encontrado")
        raise RuntimeError(
            "No se encontró el botón de subir fichero en File Station. "
            "Revisa la captura '07b_boton_subir_no_encontrado'."
        )

    boton_subir.click(force=True)
    guardar_captura(fs_page, "07c_menu_upload_abierto")

    # Espera activa, no un único intento tras una pausa fija: el menú
    # desplegable de "Upload" puede tardar más de los 500ms que se
    # esperaban antes en terminar de abrirse/animarse (sobre todo bajo
    # carga), y un solo intento demasiado pronto fallaba aunque la
    # opción apareciera un instante después.
    opcion_subir = _esperar_locator(
        fs_page, ['text="Upload - Skip"', 'text="Subir - Omitir"'], timeout_ms=10_000
    )

    if not opcion_subir:
        guardar_captura(fs_page, "07d_opcion_upload_skip_no_encontrada")
        # El menú puede haber quedado abierto: lo cerramos para no
        # contaminar la navegación del siguiente fichero (ver el
        # comentario sobre _cerrar_menu_abierto_si_lo_hay al principio
        # de ir_a_la_raiz).
        _cerrar_menu_abierto_si_lo_hay(fs_page)
        raise RuntimeError(
            "No se encontró la opción 'Upload - Skip' en el menú de subida. "
            "Revisa la captura '07d_opcion_upload_skip_no_encontrada'."
        )

    # Mismo cuidado que en abrir_file_station: si el "with" no ve el evento
    # "filechooser" a tiempo, también relanza el TimeoutError al SALIR del
    # "with" (no solo al leer ".value"), así que hay que envolver el "with"
    # entero, no solo la lectura de ".value".
    input_fichero = fs_page.locator('input[type="file"]').first
    fc = None
    try:
        with fs_page.expect_event("filechooser", timeout=5_000) as fc_info:
            opcion_subir.click(force=True)
        fc = fc_info.value
    except PlaywrightTimeoutError:
        fc = None

    if fc is not None:
        fc.set_files(str(ruta_local))
    else:
        # No apareció un file chooser nativo: probamos el input oculto
        # directamente (patrón habitual en File Station).
        input_fichero.set_input_files(str(ruta_local))

    # Espera a que desaparezca cualquier indicador de progreso de subida.
    fs_page.wait_for_timeout(2_000)
    try:
        fs_page.locator('text="Subiendo"').wait_for(state="hidden", timeout=120_000)
    except PlaywrightTimeoutError:
        pass
    try:
        fs_page.locator('text="Uploading"').wait_for(state="hidden", timeout=120_000)
    except PlaywrightTimeoutError:
        pass

    # DSM puede abrir automáticamente un visor ("Universal Viewer") con
    # el propio PDF recién subido: se cierra aquí mismo, nada más
    # terminar la subida, para no arrastrarlo al fichero siguiente.
    _cerrar_ventanas_ajenas_a_file_station(fs_page)

    guardar_captura(fs_page, "08_tras_subir")


def procesar_fila(fs_page: Page, row) -> None:
    destino_path = row["destino_path"]
    carpetas = ruta_synology(destino_path)
    ruta_local = NAS_ROOT / destino_path

    if not ruta_local.is_file():
        raise RuntimeError(f"El fichero no existe en NAS_ROOT: {ruta_local}")

    log.info("Subiendo %s -> Synology: %s", destino_path, "/".join(carpetas))
    ir_a_la_raiz(fs_page)
    navegar_o_crear_carpeta(fs_page, carpetas)
    subir_fichero(fs_page, ruta_local)


def procesar_pendientes(conn) -> int:
    query = (
        "SELECT * FROM files WHERE copiado_nas_at IS NOT NULL AND subido_qnap_at IS NULL "
        "AND destino_path IS NOT NULL"
    )
    params: tuple = ()
    if UPLOAD_SCOPE_PREFIX:
        # "Contiene", no "empieza por": destino_path real lleva delante
        # todo el prefijo de mover.py (MALETIN/PDF/FACTURAS RECIBIDAS PDF
        # + emitidas (TOMARIAL)/...), así que anclar al principio nunca
        # coincidiría con el ejemplo corto (EMPRESA/AÑO/MES/TIPO).
        query += " AND destino_path LIKE ?"
        params = (f"%{UPLOAD_SCOPE_PREFIX}%",)

    filas = conn.execute(query, params).fetchall()
    if not filas:
        return 0

    log.info("%d fichero(s) pendientes de subir al Synology", len(filas))

    # Un navegador (y una sesión de DSM) COMPLETAMENTE NUEVOS para cada
    # fichero, en vez de reutilizar uno solo para toda la tanda.
    #
    # Reutilizar una única sesión larga es lo que ha causado, uno tras
    # otro, todos los fallos de hoy: ventanas de File Station que se
    # acumulan sin cerrarse, que quedan fuera de pantalla o minimizadas,
    # menús que se quedan abiertos de un fichero al siguiente, un visor
    # de PDF que tapa la ventana tras subir... Cada uno de esos bugs
    # viene de arrastrar estado de un fichero a otro dentro de la misma
    # ventana/sesión. Abriendo y cerrando el navegador entero fichero a
    # fichero, cada subida empieza desde cero (login, File Station
    # recién abierto, en la carpeta raíz), así que ninguno de esos
    # problemas puede arrastrarse al siguiente: es más lento (hay que
    # volver a iniciar sesión cada vez), pero mucho más robusto.
    subidos = 0
    for row in filas:
        fs_page = None
        try:
            with sync_playwright() as p:
                browser = p.chromium.launch(headless=UPLOAD_HEADLESS)
                try:
                    page = browser.new_page()
                    login_synology(page)
                    fs_page = abrir_file_station(page)
                    procesar_fila(fs_page, row)
                finally:
                    browser.close()

            conn.execute(
                "UPDATE files SET subido_qnap_at = datetime('now'), error_upload = NULL "
                "WHERE hash = ?",
                (row["hash"],),
            )
            conn.commit()
            subidos += 1
            log.info("OK: %s", row["filename"])
        except Exception as exc:  # noqa: BLE001 - se registra y se sigue con el resto
            log.exception("Fallo al subir %s", row["filename"])
            if fs_page is not None:
                # fs_page ya no es usable tras cerrar el navegador en el
                # "finally" de arriba, pero si la excepción vino de
                # dentro del "with" (antes de cerrarlo), la captura
                # todavía puede hacerse.
                try:
                    guardar_captura(fs_page, f"error_{row['hash'][:8]}")
                except Exception:
                    pass
            conn.execute(
                "UPDATE files SET error_upload = ? WHERE hash = ?",
                (str(exc)[:500], row["hash"]),
            )
            conn.commit()

    return subidos


def main() -> None:
    if not SYNOLOGY_URL or not SYNOLOGY_USER or not SYNOLOGY_PASS:
        log.error(
            "Faltan ASESORIA_QNAP_URL/USER/PASS en el entorno. El uploader no puede arrancar."
        )
        sys.exit(1)

    log.info(
        "uploader arrancado (scope=%r, year_level=%s, poll=%ss)",
        UPLOAD_SCOPE_PREFIX or "(sin restricción)",
        UPLOAD_SYNOLOGY_YEAR_LEVEL,
        UPLOAD_POLL_INTERVAL,
    )

    conn = get_connection(DB_PATH)
    while True:
        try:
            procesar_pendientes(conn)
        except Exception:
            log.exception("Fallo en el ciclo de subida, se reintenta en el siguiente")
        time.sleep(UPLOAD_POLL_INTERVAL)


if __name__ == "__main__":
    main()
