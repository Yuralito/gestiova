import math
import os
import sqlite3
import hashlib
import hmac
import secrets
import re
import tempfile
import json
import threading
import uuid
import zipfile
from datetime import date, datetime, timedelta
from urllib.parse import quote

import flet as ft

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey


# ==========================================
# BASE DE DATOS
# ==========================================

_data_dir = os.getenv("FLET_APP_STORAGE_DATA")
if _data_dir:
    _db_path = os.path.join(_data_dir, "gestiova.db")
else:
    _db_path = "gestiova.db"

db = sqlite3.connect(_db_path, check_same_thread=False)
db.execute("PRAGMA foreign_keys = ON")
_db_lock = threading.Lock()

db.execute("""
CREATE TABLE IF NOT EXISTS productos (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    nombre TEXT NOT NULL,
    precio REAL NOT NULL DEFAULT 0,
    costo REAL NOT NULL DEFAULT 0,
    existencias REAL NOT NULL DEFAULT 0,
    activo INTEGER NOT NULL DEFAULT 1,
    orden INTEGER NOT NULL DEFAULT 0
)
""")

db.execute("""
CREATE TABLE IF NOT EXISTS tiendas (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    nombre TEXT NOT NULL UNIQUE,
    activo INTEGER NOT NULL DEFAULT 1,
    fecha_creacion TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
)
""")

db.execute("""
CREATE TABLE IF NOT EXISTS existencias_tienda (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tienda_id INTEGER NOT NULL,
    producto_id INTEGER NOT NULL,
    existencias REAL NOT NULL DEFAULT 0,
    FOREIGN KEY (tienda_id) REFERENCES tiendas(id),
    FOREIGN KEY (producto_id) REFERENCES productos(id),
    UNIQUE (tienda_id, producto_id)
)
""")

db.execute("""
CREATE TABLE IF NOT EXISTS cierres (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tienda_id INTEGER NOT NULL,
    fecha TEXT NOT NULL,
    turno TEXT NOT NULL DEFAULT 'mañana' CHECK (turno IN ('mañana', 'tarde')),
    estado TEXT NOT NULL DEFAULT 'finalizado',
    fecha_creacion TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (tienda_id) REFERENCES tiendas(id),
    UNIQUE (tienda_id, fecha, turno)
)
""")

db.execute("""
CREATE TABLE IF NOT EXISTS detalle_cierre (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    cierre_id INTEGER NOT NULL,
    producto_id INTEGER,
    nombre_producto TEXT NOT NULL,
    precio REAL NOT NULL DEFAULT 0,
    costo REAL NOT NULL DEFAULT 0,
    inicio REAL NOT NULL DEFAULT 0,
    entrada REAL NOT NULL DEFAULT 0,
    baja REAL NOT NULL DEFAULT 0,
    existencias REAL NOT NULL DEFAULT 0,
    vendidos REAL NOT NULL DEFAULT 0,
    baja_vencido REAL NOT NULL DEFAULT 0,
    baja_danado REAL NOT NULL DEFAULT 0,
    baja_perdido REAL NOT NULL DEFAULT 0,
    FOREIGN KEY (cierre_id) REFERENCES cierres(id),
    FOREIGN KEY (producto_id) REFERENCES productos(id) ON DELETE SET NULL,
    UNIQUE (cierre_id, producto_id)
)
""")

db.execute("""
CREATE TABLE IF NOT EXISTS configuracion (
    clave TEXT PRIMARY KEY,
    valor TEXT NOT NULL
)
""")

db.execute("""
CREATE TABLE IF NOT EXISTS gastos (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    concepto TEXT NOT NULL,
    importe REAL NOT NULL DEFAULT 0,
    moneda TEXT NOT NULL DEFAULT 'CUP' CHECK (moneda IN ('CUP', 'USD', 'EUR')),
    fecha TEXT NOT NULL,
    categoria TEXT NOT NULL DEFAULT 'Otros',
    observaciones TEXT NOT NULL DEFAULT '',
    fecha_creacion TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
)
""")

# ------------------------------------------
# MIGRACIÓN: DOS CIERRES POR DÍA
# ------------------------------------------
columnas_cierres = {
    fila[1] for fila in db.execute("PRAGMA table_info(cierres)").fetchall()
}
sql_cierres = db.execute("""
    SELECT sql FROM sqlite_master
    WHERE type = 'table' AND name = 'cierres'
""").fetchone()[0] or ""
sql_normalizado = " ".join(sql_cierres.lower().split())

necesita_migracion = (
    "turno" not in columnas_cierres
    or "unique (tienda_id, fecha)" in sql_normalizado
)

if necesita_migracion:
    db.commit()
    db.execute("PRAGMA foreign_keys = OFF")
    try:
        db.execute("BEGIN")
        db.execute("""
            CREATE TABLE cierres_nuevo (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tienda_id INTEGER NOT NULL,
                fecha TEXT NOT NULL,
                turno TEXT NOT NULL DEFAULT 'mañana'
                    CHECK (turno IN ('mañana', 'tarde')),
                estado TEXT NOT NULL DEFAULT 'finalizado',
                fecha_creacion TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (tienda_id) REFERENCES tiendas(id),
                UNIQUE (tienda_id, fecha, turno)
            )
        """)
        expresion_turno = "turno" if "turno" in columnas_cierres else "'mañana'"
        db.execute(f"""
            INSERT INTO cierres_nuevo
                (id, tienda_id, fecha, turno, estado, fecha_creacion)
            SELECT id, tienda_id, fecha, {expresion_turno}, estado, fecha_creacion
            FROM cierres
        """)

        db.execute("""
            CREATE TABLE detalle_cierre_nuevo (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                cierre_id INTEGER NOT NULL,
                producto_id INTEGER,
                nombre_producto TEXT NOT NULL,
                precio REAL NOT NULL DEFAULT 0,
                costo REAL NOT NULL DEFAULT 0,
                inicio REAL NOT NULL DEFAULT 0,
                entrada REAL NOT NULL DEFAULT 0,
                baja REAL NOT NULL DEFAULT 0,
                existencias REAL NOT NULL DEFAULT 0,
                vendidos REAL NOT NULL DEFAULT 0,
                baja_vencido REAL NOT NULL DEFAULT 0,
                baja_danado REAL NOT NULL DEFAULT 0,
                baja_perdido REAL NOT NULL DEFAULT 0,
                FOREIGN KEY (cierre_id) REFERENCES cierres_nuevo(id),
                FOREIGN KEY (producto_id) REFERENCES productos(id) ON DELETE SET NULL,
                UNIQUE (cierre_id, producto_id)
            )
        """)
        db.execute("""
            INSERT INTO detalle_cierre_nuevo (
                id, cierre_id, producto_id, nombre_producto, precio, costo,
                inicio, entrada, baja, existencias, vendidos,
                baja_vencido, baja_danado, baja_perdido
            )
            SELECT
                id, cierre_id, producto_id, nombre_producto, precio, costo,
                inicio, entrada, baja, existencias, vendidos,
                baja_vencido, baja_danado, baja_perdido
            FROM detalle_cierre
        """)

        db.execute("DROP TABLE detalle_cierre")
        db.execute("DROP TABLE cierres")
        db.execute("ALTER TABLE cierres_nuevo RENAME TO cierres")
        db.execute("ALTER TABLE detalle_cierre_nuevo RENAME TO detalle_cierre")
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.execute("PRAGMA foreign_keys = ON")

# ------------------------------------------
# MIGRACIÓN: UMBRAL DE BAJAS POR PRODUCTO
# ------------------------------------------
columnas_productos = {
    fila[1] for fila in db.execute("PRAGMA table_info(productos)").fetchall()
}
if "umbral_bajas" not in columnas_productos:
    db.execute("""
        ALTER TABLE productos
        ADD COLUMN umbral_bajas REAL NOT NULL DEFAULT 5
    """)
    db.commit()

db.execute("""
INSERT OR IGNORE INTO tiendas (nombre)
VALUES ('Tienda principal')
""")

tienda_principal = db.execute("""
SELECT id FROM tiendas WHERE nombre = 'Tienda principal'
""").fetchone()[0]

migracion = db.execute("""
SELECT valor FROM configuracion
WHERE clave = 'existencias_migradas'
""").fetchone()

if migracion is None:
    db.execute("""
    INSERT OR IGNORE INTO existencias_tienda
        (tienda_id, producto_id, existencias)
    SELECT ?, id, existencias FROM productos
    """, (tienda_principal,))

    db.execute("""
    INSERT INTO configuracion (clave, valor)
    VALUES ('existencias_migradas', '1')
    """)

db.execute("CREATE INDEX IF NOT EXISTS idx_cierres_tienda_fecha ON cierres (tienda_id, fecha)")
db.execute("CREATE INDEX IF NOT EXISTS idx_detalle_cierre_cierre ON detalle_cierre (cierre_id)")
db.execute("CREATE INDEX IF NOT EXISTS idx_existencias_producto ON existencias_tienda (producto_id)")
db.execute("CREATE INDEX IF NOT EXISTS idx_gastos_fecha ON gastos (fecha)")
db.execute("CREATE INDEX IF NOT EXISTS idx_detalle_cierre_producto ON detalle_cierre (producto_id)")

db.commit()


# ==========================================
# LICENCIAS (Ed25519, sin servidor)
# ==========================================

CLAVE_PUBLICA_HEX = "A7E87E29E054175700457ACE1D0D801C606F76E71CA45F913451334E764F10BE"

DIAS_PRUEBA = 5

CONTACTO_NOMBRE = "Yuro"
CONTACTO_TELEFONO = "54298956"
TARJETA_PAGO = "9227959874070449"
PRECIO_LICENCIA = "2500 CUP"
WHATSAPP_NUMERO = "5354298956"


def obtener_codigo_dispositivo() -> str:
    guardado = obtener_configuracion("device_id")
    if guardado:
        return guardado
    nuevo = uuid.uuid4().hex[:12].upper()
    guardar_configuracion("device_id", nuevo)
    return nuevo


def _clave_hmac_fecha() -> bytes:
    # Clave derivada del código de dispositivo. Si alguien edita la fecha
    # en la BD sin conocer el device_id, el HMAC no coincide.
    return hashlib.sha256(("GESTIOVA_FECHA|" + obtener_codigo_dispositivo()).encode()).digest()


def firmar_fecha(fecha_iso: str) -> str:
    firma = hmac.new(_clave_hmac_fecha(), fecha_iso.encode(), hashlib.sha256).hexdigest()[:32]
    return f"{fecha_iso}|{firma}"


def verificar_fecha_firmada(valor: str):
    try:
        partes = valor.split("|")
        if len(partes) != 2:
            return None
        fecha_iso, firma = partes
        esperada = hmac.new(_clave_hmac_fecha(), fecha_iso.encode(), hashlib.sha256).hexdigest()[:32]
        if not hmac.compare_digest(firma, esperada):
            return None
        return date.fromisoformat(fecha_iso)
    except Exception:
        return None


def obtener_fecha_maxima_vista():
    guardado = obtener_configuracion("fecha_maxima_vista")
    if not guardado:
        return None
    return verificar_fecha_firmada(guardado)


def actualizar_fecha_maxima_vista():
    hoy = date.today()
    anterior = obtener_fecha_maxima_vista()
    if anterior is None or hoy > anterior:
        guardar_configuracion("fecha_maxima_vista", firmar_fecha(hoy.isoformat()))


def reloj_atrasado() -> bool:
    maxima = obtener_fecha_maxima_vista()
    if maxima is None:
        return False
    return date.today() < maxima


def verificar_codigo_activacion(codigo: str, codigo_dispositivo: str):
    try:
        partes = codigo.strip().split("|")
        if len(partes) != 3:
            return False, "Formato de código inválido.", None
        cod_disp, expira_str, firma_hex = partes
        if cod_disp.upper() != codigo_dispositivo.upper():
            return False, "Este código no corresponde a este dispositivo.", None
        try:
            expira = date.fromisoformat(expira_str)
        except ValueError:
            return False, "Fecha de expiración inválida.", None
        try:
            pub = Ed25519PublicKey.from_public_bytes(bytes.fromhex(CLAVE_PUBLICA_HEX))
            pub.verify(bytes.fromhex(firma_hex), f"{cod_disp}|{expira_str}".encode())
        except Exception:
            return False, "El código no es válido (firma incorrecta).", None
        if expira < date.today():
            return False, f"La licencia expiró el {expira_str}.", expira
        return True, "Código válido.", expira
    except Exception:
        return False, "Código inválido.", None


def licencia_activa():
    codigo = obtener_configuracion("licencia_codigo")
    if not codigo:
        return False, "Sin licencia activa.", 0, None
    codigo_dispositivo = obtener_codigo_dispositivo()
    valido, mensaje, expira = verificar_codigo_activacion(codigo, codigo_dispositivo)
    if not valido:
        return False, mensaje, 0, None
    dias = (expira - date.today()).days
    return True, f"Licencia activa hasta {expira.isoformat()}.", dias, expira


def prueba_activa():
    inicio_str = obtener_configuracion("prueba_inicio")
    if not inicio_str:
        return False, "Prueba no iniciada.", 0
    try:
        inicio = datetime.fromisoformat(inicio_str)
        ahora = datetime.now()
        fin = inicio + timedelta(days=DIAS_PRUEBA)
        if ahora >= fin:
            return False, "Período de prueba expirado.", 0
        restante = fin - ahora
        horas = restante.total_seconds() / 3600
        return True, f"Prueba activa. Quedan {horas:.1f} horas.", horas
    except ValueError:
        return False, "Prueba con formato inválido.", 0


def acceso_permitido():
    if reloj_atrasado():
        return False, "Se detectó un cambio en la fecha del dispositivo. Corrige la fecha para continuar.", "reloj", 0
    activa, msg_lic, dias, expira = licencia_activa()
    if activa:
        return True, msg_lic, "licencia", dias
    prueba, msg_prueba, horas = prueba_activa()
    if prueba:
        return True, msg_prueba, "prueba", horas
    return False, "Licencia expirada o período de prueba finalizado.", "bloqueado", 0


def construir_url_whatsapp(codigo_dispositivo: str) -> str:
    mensaje = (
        "Hola, estoy solicitando código de activación, "
        "te enviaré la captura de la transferencia"
    )
    return f"https://wa.me/{WHATSAPP_NUMERO}?text={quote(mensaje)}"


# ==========================================
# GENERADOR EXCEL (.xlsx) SIN LIBRERÍAS EXTERNAS
# ==========================================

def _col_letra(indice: int) -> str:
    letras = ""
    while indice >= 0:
        letras = chr(65 + (indice % 26)) + letras
        indice = indice // 26 - 1
    return letras


def _escapar_xml(texto: str) -> str:
    return (
        str(texto)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
        .replace("'", "&apos;")
    )


def generar_xlsx_inventario(ruta_salida: str, filas: list):
    encabezados = [
        "No.",
        "Productos",
        "Inicio",
        "Entrada",
        "Baja",
        "Venta",
        "Precios",
        "Importe",
        "Final",
    ]

    def fila_a_xml(fila_idx, valores):
        celdas = []
        for col_idx, valor in enumerate(valores):
            ref = f"{_col_letra(col_idx)}{fila_idx}"
            if isinstance(valor, (int, float)) and not isinstance(valor, bool):
                celdas.append(f'<c r="{ref}"><v>{valor}</v></c>')
            else:
                texto = _escapar_xml(valor)
                celdas.append(f'<c r="{ref}" t="inlineStr"><is><t>{texto}</t></is></c>')
        return f'<row r="{fila_idx}">{"".join(celdas)}</row>'

    filas_xml = [fila_a_xml(1, encabezados)]
    for i, fila in enumerate(filas, start=2):
        filas_xml.append(fila_a_xml(i, list(fila)))

    hoja_xml = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
<sheetData>{"".join(filas_xml)}</sheetData>
</worksheet>"""

    workbook_xml = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"
 xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">
<sheets><sheet name="Inventario" sheetId="1" r:id="rId1"/></sheets>
</workbook>"""

    workbook_rels = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>
</Relationships>"""

    root_rels = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>
</Relationships>"""

    content_types = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
<Default Extension="xml" ContentType="application/xml"/>
<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>
<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>
</Types>"""

    with zipfile.ZipFile(ruta_salida, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types)
        zf.writestr("_rels/.rels", root_rels)
        zf.writestr("xl/workbook.xml", workbook_xml)
        zf.writestr("xl/_rels/workbook.xml.rels", workbook_rels)
        zf.writestr("xl/worksheets/sheet1.xml", hoja_xml)


# ==========================================
# SEGURIDAD Y PIN
# ==========================================

MAX_INTENTOS_PIN = 5
MINUTOS_BLOQUEO_PIN = 5


def guardar_configuracion(clave, valor):
    with _db_lock:
        with db:
            db.execute("""
                INSERT INTO configuracion (clave, valor)
                VALUES (?, ?)
                ON CONFLICT(clave)
                DO UPDATE SET valor = excluded.valor
            """, (clave, valor))


def obtener_configuracion(clave):
    resultado = db.execute("""
        SELECT valor
        FROM configuracion
        WHERE clave = ?
    """, (clave,)).fetchone()
    return resultado[0] if resultado else None


def generar_hash_pin(pin):
    salt = secrets.token_bytes(16)
    hash_pin = hashlib.pbkdf2_hmac("sha256", pin.encode("utf-8"), salt, 310000)
    return salt.hex(), hash_pin.hex()


def verificar_pin(pin, salt_hex, hash_guardado):
    try:
        salt = bytes.fromhex(salt_hex)
        hash_calculado = hashlib.pbkdf2_hmac("sha256", pin.encode("utf-8"), salt, 310000).hex()
        return hmac.compare_digest(hash_calculado, hash_guardado)
    except (ValueError, TypeError):
        return False


def guardar_pin(rol, pin):
    salt, hash_pin = generar_hash_pin(pin)
    guardar_configuracion(f"pin_{rol}_salt", salt)
    guardar_configuracion(f"pin_{rol}_hash", hash_pin)


def comprobar_pin(rol, pin):
    salt = obtener_configuracion(f"pin_{rol}_salt")
    hash_guardado = obtener_configuracion(f"pin_{rol}_hash")
    if not salt or not hash_guardado:
        return False
    return verificar_pin(pin, salt, hash_guardado)


def pines_configurados():
    return (
        obtener_configuracion("pin_propietario_hash") is not None
        and obtener_configuracion("pin_administrador_hash") is not None
    )


def pin_bloqueado(rol) -> bool:
    hasta = obtener_configuracion(f"pin_{rol}_bloqueo_hasta")
    if not hasta:
        return False
    try:
        return datetime.now() < datetime.fromisoformat(hasta)
    except ValueError:
        return False


def minutos_restantes_bloqueo(rol) -> int:
    hasta = obtener_configuracion(f"pin_{rol}_bloqueo_hasta")
    if not hasta:
        return 0
    try:
        restante = datetime.fromisoformat(hasta) - datetime.now()
        return max(0, int(math.ceil(restante.total_seconds() / 60)))
    except ValueError:
        return 0


def registrar_intento_fallido_pin(rol):
    intentos = int(obtener_configuracion(f"pin_{rol}_intentos") or "0") + 1
    guardar_configuracion(f"pin_{rol}_intentos", str(intentos))
    if intentos >= MAX_INTENTOS_PIN:
        hasta = (datetime.now() + timedelta(minutes=MINUTOS_BLOQUEO_PIN)).isoformat()
        guardar_configuracion(f"pin_{rol}_bloqueo_hasta", hasta)
        guardar_configuracion(f"pin_{rol}_intentos", "0")


def limpiar_intentos_pin(rol):
    guardar_configuracion(f"pin_{rol}_intentos", "0")
    guardar_configuracion(f"pin_{rol}_bloqueo_hasta", "")


# ==========================================
# APLICACIÓN
# ==========================================

def main(page: ft.Page):
    page.title = "Gestiova"
    page.theme_mode = ft.ThemeMode.LIGHT
    page.bgcolor = "#EDEFF3"
    page.padding = 0

    page.theme = ft.Theme(
        color_scheme=ft.ColorScheme(
            primary="#1F3A5F",
            secondary="#B8935A",
            surface="#F7F8FA",
            on_surface="#1F3A5F",
        ),
        visual_density=ft.VisualDensity.COMFORTABLE,
    )

    AZUL = "#1F3A5F"
    DORADO = "#B8935A"
    GRIS = "#6B7787"
    ROJO = "#B85C5C"
    VERDE = "#2E7D5B"
    FONDO_TARJETA = "#F7F8FA"
    BORDE = "#DDE2E9"

    contenido = ft.Container(expand=True)

    selector_archivo = ft.FilePicker()
    page.services.append(selector_archivo)

    url_launcher = ft.UrlLauncher()
    page.services.append(url_launcher)

    try:
        share_service = ft.Share()
        page.services.append(share_service)
    except Exception:
        share_service = None

    CATEGORIAS_GASTO = [
        "Electricidad",
        "Transporte",
        "Salarios",
        "Alquiler",
        "Reparaciones",
        "Otros",
    ]

    if obtener_configuracion("prueba_inicio") is None:
        guardar_configuracion("prueba_inicio", datetime.now().isoformat())

    codigo_dispositivo = obtener_codigo_dispositivo()
    actualizar_fecha_maxima_vista()

    # ======================================
    # CONTROL DE ACCESO
    # ======================================

    rol_actual = {"valor": None}

    def es_propietario():
        return rol_actual["valor"] == "propietario"

    def mostrar_acceso():
        page.navigation_bar = None
        actualizar_fecha_maxima_vista()
        permitido, motivo, tipo, info = acceso_permitido()
        if not permitido:
            if tipo == "reloj":
                mostrar_pantalla_reloj()
            else:
                mostrar_pantalla_bloqueo()
            return
        if not pines_configurados():
            mostrar_configuracion_inicial()
        else:
            mostrar_login()
        page.update()

    def activar_licencia(codigo):
        valido, mensaje, expira = verificar_codigo_activacion(codigo, codigo_dispositivo)
        if not valido:
            return False, mensaje, None
        guardar_configuracion("licencia_codigo", codigo.strip())
        return True, f"Licencia activada hasta {expira.isoformat()}.", expira

    async def abrir_whatsapp():
        url = construir_url_whatsapp(codigo_dispositivo)
        try:
            await url_launcher.launch_url(url)
        except Exception:
            try:
                await page.launch_url(url)
            except Exception:
                pass

    def mostrar_pantalla_reloj():
        titulo = ft.Text("Fecha del dispositivo incorrecta", size=28, weight=ft.FontWeight.BOLD, color=AZUL, text_align=ft.TextAlign.CENTER)
        mensaje = ft.Text(
            "Gestiova detectó que la fecha del dispositivo fue atrasada. "
            "Corrige la fecha y la hora en los ajustes del sistema y vuelve a abrir la aplicación.",
            size=15, color=GRIS, text_align=ft.TextAlign.CENTER,
        )
        boton = ft.Button(content="Volver a comprobar", icon=ft.Icons.REFRESH, on_click=lambda e: mostrar_acceso())
        contenido.content = ft.Column(
            controls=[
                ft.Container(
                    content=ft.Column(
                        controls=[
                            ft.Icon(ft.Icons.WARNING_AMBER_ROUNDED, size=55, color=DORADO),
                            titulo,
                            mensaje,
                            boton,
                        ],
                        spacing=15,
                        horizontal_alignment=ft.CrossAxisAlignment.CENTER,
                    ),
                    padding=30,
                    bgcolor=FONDO_TARJETA,
                    border_radius=22,
                    margin=20,
                )
            ],
            alignment=ft.MainAxisAlignment.CENTER,
            expand=True,
        )
        page.update()

    def mostrar_pantalla_bloqueo():
        titulo = ft.Text("Gestiova", size=34, weight=ft.FontWeight.BOLD, color=AZUL)
        subtitulo = ft.Text(
            "Tu período de prueba ha finalizado o tu licencia ha expirado.",
            size=15, color=GRIS, text_align=ft.TextAlign.CENTER,
        )
        instrucciones = ft.Text(
            f"Para activar o renovar tu licencia:\n\n"
            f"1. Transfiere {PRECIO_LICENCIA} a la tarjeta:\n"
            f"   {TARJETA_PAGO}\n"
            f"2. Haz una captura de la transferencia.\n"
            f"3. Pulsa «Solicitar Activación» y envía la captura por WhatsApp.\n\n"
            f"Contacto: {CONTACTO_NOMBRE} · {CONTACTO_TELEFONO}",
            size=14, color=AZUL, text_align=ft.TextAlign.CENTER,
        )
        codigo_texto = ft.Text(
            codigo_dispositivo,
            size=23, weight=ft.FontWeight.BOLD, color=DORADO,
            text_align=ft.TextAlign.CENTER,
        )
        aviso_copiado = ft.Text("", size=12, color=VERDE, text_align=ft.TextAlign.CENTER)

        def copiar_codigo(e):
            aviso_copiado.value = "Código copiado al portapapeles."
            page.update()

        boton_copiar = ft.TextButton(
            "Copiar código",
            icon=ft.Icons.COPY,
            action=ft.CopyToClipboard(codigo_dispositivo),
            on_click=copiar_codigo,
        )

        async def solicitar_activacion(e):
            await abrir_whatsapp()

        boton_solicitar = ft.Button(
            content="Solicitar Activación",
            icon=ft.Icons.SEND,
            on_click=solicitar_activacion,
        )

        campo_codigo = ft.TextField(
            label="Código de activación recibido",
            multiline=False,
            text_size=15,
            bgcolor="#FFFFFF",
            border_radius=14,
        )
        error_activacion = ft.Text("", size=13, color=ROJO, text_align=ft.TextAlign.CENTER)

        def intentar_activar(e):
            codigo = (campo_codigo.value or "").strip()
            if not codigo:
                error_activacion.value = "Introduce el código de activación."
                page.update()
                return
            ok, mensaje, expira = activar_licencia(codigo)
            if not ok:
                error_activacion.value = mensaje
                page.update()
                return
            error_activacion.value = ""
            mostrar_dialogo_activacion(expira)

        boton_activar = ft.Button(
            content="Activar licencia",
            icon=ft.Icons.VERIFIED,
            on_click=intentar_activar,
        )

        aviso = ft.Text(
            "Tus datos están seguros. Al activar la licencia, todo volverá a estar disponible.",
            size=12, color=GRIS, text_align=ft.TextAlign.CENTER,
        )

        contenido.content = ft.Column(
            controls=[
                ft.Container(
                    content=ft.Column(
                        controls=[
                            ft.Text("G", size=50, weight=ft.FontWeight.BOLD, color=DORADO),
                            titulo,
                            subtitulo,
                            ft.Divider(),
                            instrucciones,
                            ft.Text("Tu código de dispositivo:", size=13, color=GRIS),
                            ft.Container(
                                content=codigo_texto,
                                bgcolor="#FBF4E6",
                                padding=15,
                                border_radius=16,
                            ),
                            boton_copiar,
                            aviso_copiado,
                            boton_solicitar,
                            ft.Divider(),
                            campo_codigo,
                            error_activacion,
                            boton_activar,
                            aviso,
                        ],
                        spacing=12,
                        horizontal_alignment=ft.CrossAxisAlignment.CENTER,
                    ),
                    padding=30,
                    bgcolor=FONDO_TARJETA,
                    border_radius=22,
                    margin=20,
                )
            ],
            alignment=ft.MainAxisAlignment.CENTER,
            scroll=ft.ScrollMode.AUTO,
            expand=True,
        )
        page.update()

    def mostrar_dialogo_activacion(expira):
        def cerrar(ev):
            page.pop_dialog()
            mostrar_acceso()

        dialogo = ft.AlertDialog(
            modal=True,
            title=ft.Row(
                controls=[
                    ft.Icon(ft.Icons.VERIFIED, color=VERDE, size=28),
                    ft.Text("Licencia activada", size=20, weight=ft.FontWeight.BOLD, color=AZUL),
                ],
                spacing=10,
            ),
            content=ft.Column(
                controls=[
                    ft.Text(
                        f"Tu licencia está activa hasta el {expira.isoformat()}.",
                        size=15, color=AZUL,
                    ),
                    ft.Text(
                        "Ya puedes usar Gestiova sin restricciones.",
                        size=13, color=GRIS,
                    ),
                ],
                tight=True,
                spacing=8,
            ),
            actions=[
                ft.Button(content="Continuar", on_click=cerrar),
            ],
            actions_alignment=ft.MainAxisAlignment.CENTER,
        )
        page.show_dialog(dialogo)

    def mostrar_configuracion_inicial():
        titulo = ft.Text("Configurar seguridad", size=25, weight=ft.FontWeight.BOLD, color=AZUL)
        explicacion = ft.Text(
            "Antes de utilizar Gestiova, crea los dos PIN de acceso. "
            "El propietario tendrá acceso completo y el administrador "
            "podrá gestionar el negocio sin acceder a los costos.",
            size=14, color=GRIS,
        )
        pin_propietario = ft.TextField(label="PIN del propietario", password=True, keyboard_type=ft.KeyboardType.NUMBER, max_length=6, text_size=15, border_radius=14)
        confirmar_propietario = ft.TextField(label="Confirmar PIN del propietario", password=True, keyboard_type=ft.KeyboardType.NUMBER, max_length=6, text_size=15, border_radius=14)
        pin_administrador = ft.TextField(label="PIN del administrador", password=True, keyboard_type=ft.KeyboardType.NUMBER, max_length=6, text_size=15, border_radius=14)
        confirmar_administrador = ft.TextField(label="Confirmar PIN del administrador", password=True, keyboard_type=ft.KeyboardType.NUMBER, max_length=6, text_size=15, border_radius=14)
        error = ft.Text("", color=ROJO, size=13)

        def crear_pines(e):
            propietario = pin_propietario.value or ""
            propietario_confirmacion = confirmar_propietario.value or ""
            administrador = pin_administrador.value or ""
            administrador_confirmacion = confirmar_administrador.value or ""
            if not re.fullmatch(r"[0-9]{4,6}", propietario):
                error.value = "El PIN del propietario debe tener entre 4 y 6 dígitos."
                page.update()
                return
            if not re.fullmatch(r"[0-9]{4,6}", administrador):
                error.value = "El PIN del administrador debe tener entre 4 y 6 dígitos."
                page.update()
                return
            if propietario != propietario_confirmacion:
                error.value = "Los PIN del propietario no coinciden."
                page.update()
                return
            if administrador != administrador_confirmacion:
                error.value = "Los PIN del administrador no coinciden."
                page.update()
                return
            if propietario == administrador:
                error.value = "Los dos PIN deben ser diferentes."
                page.update()
                return
            guardar_pin("propietario", propietario)
            guardar_pin("administrador", administrador)
            rol_actual["valor"] = "propietario"
            iniciar_aplicacion()

        boton_guardar = ft.Button(content="Guardar PIN y continuar", on_click=crear_pines)

        contenido.content = ft.Column(
            controls=[
                ft.Container(
                    content=ft.Column(
                        controls=[
                            ft.Text("G", size=42, weight=ft.FontWeight.BOLD, color=DORADO),
                            titulo,
                            explicacion,
                            ft.Divider(),
                            ft.Text("PROPIETARIO", weight=ft.FontWeight.BOLD, color=AZUL),
                            pin_propietario,
                            confirmar_propietario,
                            ft.Divider(),
                            ft.Text("ADMINISTRADOR", weight=ft.FontWeight.BOLD, color=AZUL),
                            pin_administrador,
                            confirmar_administrador,
                            error,
                            boton_guardar,
                        ],
                        spacing=12,
                        horizontal_alignment=ft.CrossAxisAlignment.STRETCH,
                    ),
                    padding=25,
                    bgcolor=FONDO_TARJETA,
                    border_radius=22,
                    margin=20,
                )
            ],
            scroll=ft.ScrollMode.AUTO,
            alignment=ft.MainAxisAlignment.CENTER,
            expand=True,
        )
        page.update()

    def mostrar_login():
        titulo = ft.Text("Bienvenido a Gestiova", size=25, weight=ft.FontWeight.BOLD, color=AZUL)
        descripcion = ft.Text("Selecciona tu tipo de acceso e introduce tu PIN.", size=14, color=GRIS)
        selector_rol = ft.Dropdown(
            label="Tipo de acceso",
            value="propietario",
            options=[
                ft.dropdown.Option(key="propietario", text="Propietario"),
                ft.dropdown.Option(key="administrador", text="Administrador"),
            ],
        )
        campo_pin = ft.TextField(label="PIN de acceso", password=True, keyboard_type=ft.KeyboardType.NUMBER, max_length=6, autofocus=True, text_size=15, border_radius=14)
        error = ft.Text("", color=ROJO, size=13)

        def entrar(e):
            rol = selector_rol.value
            pin = campo_pin.value or ""
            if pin_bloqueado(rol):
                minutos = minutos_restantes_bloqueo(rol)
                error.value = f"Acceso bloqueado. Inténtalo de nuevo en {minutos} minuto(s)."
                page.update()
                return
            if not re.fullmatch(r"[0-9]{4,6}", pin):
                error.value = "Introduce un PIN válido."
                page.update()
                return
            if not comprobar_pin(rol, pin):
                registrar_intento_fallido_pin(rol)
                campo_pin.value = ""
                if pin_bloqueado(rol):
                    error.value = f"Demasiados intentos. Acceso bloqueado {MINUTOS_BLOQUEO_PIN} minutos."
                else:
                    error.value = "PIN incorrecto. Inténtalo nuevamente."
                page.update()
                return
            limpiar_intentos_pin(rol)
            rol_actual["valor"] = rol
            iniciar_aplicacion()

        boton_entrar = ft.Button(content="Entrar", on_click=entrar)

        contenido.content = ft.Column(
            controls=[
                ft.Container(
                    content=ft.Column(
                        controls=[
                            ft.Text("G", size=45, weight=ft.FontWeight.BOLD, color=DORADO),
                            titulo,
                            descripcion,
                            selector_rol,
                            campo_pin,
                            error,
                            boton_entrar,
                        ],
                        spacing=15,
                        horizontal_alignment=ft.CrossAxisAlignment.STRETCH,
                    ),
                    padding=25,
                    bgcolor=FONDO_TARJETA,
                    border_radius=22,
                    margin=20,
                )
            ],
            alignment=ft.MainAxisAlignment.CENTER,
            expand=True,
        )
        page.update()

    # ======================================
    # FUNCIONES GENERALES
    # ======================================

    def formato_numero(valor):
        return f"{valor:,.2f}".rstrip("0").rstrip(".")

    def convertir_numero(valor):
        texto = str(valor).strip().replace(",", ".")
        numero = float(texto or "0")
        if not math.isfinite(numero):
            raise ValueError("El número debe ser válido.")
        return numero

    # ======================================
    # INICIO
    # ======================================

    def tarjeta_indicador(titulo, valor, color_valor=AZUL, subtitulo=None):
        controles = [
            ft.Text(titulo, size=11, color=GRIS),
            ft.Text(valor, size=22, weight=ft.FontWeight.BOLD, color=color_valor),
        ]
        if subtitulo:
            controles.append(ft.Text(subtitulo, size=10, color=GRIS))
        return ft.Container(
            content=ft.Column(controls=controles, spacing=3),
            bgcolor=FONDO_TARJETA,
            padding=14,
            border_radius=18,
            expand=True,
            border=ft.Border.all(1, BORDE),
        )

    def pantalla_inicio():
        hoy = date.today().isoformat()
        resumen_hoy = db.execute("""
            SELECT
                COALESCE(SUM(d.vendidos), 0),
                COALESCE(SUM(d.vendidos * d.precio), 0),
                COALESCE(SUM(d.vendidos * d.costo), 0)
            FROM detalle_cierre d
            JOIN cierres c ON c.id = d.cierre_id
            WHERE c.tienda_id = ? AND c.fecha = ? AND c.estado = 'finalizado'
        """, (tienda_principal, hoy)).fetchone()
        unidades_hoy, ventas_hoy, costo_hoy = resumen_hoy
        ganancia_hoy = ventas_hoy - costo_hoy

        turnos_hoy = db.execute("""
            SELECT turno, estado FROM cierres
            WHERE tienda_id = ? AND fecha = ?
        """, (tienda_principal, hoy)).fetchall()
        estado_turnos = {"mañana": "sin abrir", "tarde": "sin abrir"}
        for turno_db, estado_db in turnos_hoy:
            if turno_db in estado_turnos:
                estado_turnos[turno_db] = "finalizado" if estado_db == "finalizado" else "abierto"

        total_productos = db.execute("SELECT COUNT(*) FROM productos WHERE activo = 1").fetchone()[0]

        agotados_lista = db.execute("""
            SELECT p.nombre FROM productos p
            LEFT JOIN existencias_tienda et ON et.producto_id = p.id AND et.tienda_id = ?
            WHERE p.activo = 1 AND COALESCE(et.existencias, 0) <= 0
            ORDER BY p.nombre COLLATE NOCASE ASC
        """, (tienda_principal,)).fetchall()
        agotados = len(agotados_lista)

        bajos_lista = db.execute("""
            SELECT p.nombre, COALESCE(et.existencias, 0), p.umbral_bajas
            FROM productos p
            LEFT JOIN existencias_tienda et ON et.producto_id = p.id AND et.tienda_id = ?
            WHERE p.activo = 1
              AND COALESCE(et.existencias, 0) > 0
              AND COALESCE(et.existencias, 0) <= p.umbral_bajas
            ORDER BY p.nombre COLLATE NOCASE ASC
        """, (tienda_principal,)).fetchall()
        bajos = len(bajos_lista)

        ultimo = db.execute("""
            SELECT fecha, turno FROM cierres
            WHERE tienda_id = ? AND estado = 'finalizado'
            ORDER BY fecha DESC, CASE turno WHEN 'tarde' THEN 0 ELSE 1 END
            LIMIT 1
        """, (tienda_principal,)).fetchone()
        texto_ultimo = f"{ultimo[0]} · {ultimo[1].capitalize()}" if ultimo else "Sin cierres finalizados"

        alertas = []
        if agotados > 0:
            alertas.append(f"Hay {agotados} producto(s) agotado(s).")
        if bajos > 0:
            alertas.append(f"Hay {bajos} producto(s) con pocas unidades.")
        if not turnos_hoy:
            alertas.append("Aún no hay cierres registrados hoy.")

        controles_alertas = []
        for texto_alerta in alertas:
            controles_alertas.append(
                ft.Container(
                    content=ft.Row(
                        controls=[
                            ft.Icon(ft.Icons.INFO_OUTLINE, size=16, color=DORADO),
                            ft.Text(texto_alerta, size=12, color=AZUL, expand=True),
                        ],
                        spacing=8,
                    ),
                    bgcolor="#FBF4E6",
                    padding=10,
                    border_radius=14,
                )
            )

        controles_agotados = []
        if agotados_lista:
            controles_agotados.append(ft.Text("Productos agotados", size=13, weight=ft.FontWeight.BOLD, color=GRIS))
            for (nombre_agotado,) in agotados_lista[:10]:
                controles_agotados.append(
                    ft.Row(
                        controls=[
                            ft.Icon(ft.Icons.ERROR_OUTLINE, size=14, color=ROJO),
                            ft.Text(nombre_agotado, size=12, color=AZUL, expand=True),
                        ],
                        spacing=6,
                    )
                )
            if len(agotados_lista) > 10:
                controles_agotados.append(ft.Text(f"... y {len(agotados_lista) - 10} más.", size=11, color=GRIS))

        tarjetas_resumen = [tarjeta_indicador("Unidades vendidas hoy", formato_numero(unidades_hoy))]
        if es_propietario():
            tarjetas_resumen.append(tarjeta_indicador("Ventas de hoy", formato_numero(ventas_hoy)))
            tarjetas_resumen.append(tarjeta_indicador("Ganancia bruta de hoy", formato_numero(ganancia_hoy), color_valor=VERDE))

        tarjetas_inventario = [
            tarjeta_indicador("Productos activos", str(total_productos)),
            tarjeta_indicador("Agotados", str(agotados), color_valor=ROJO if agotados > 0 else AZUL),
            tarjeta_indicador("Pocas unidades", str(bajos), color_valor=DORADO if bajos > 0 else AZUL),
        ]

        permitido, motivo, tipo, info = acceso_permitido()
        aviso_licencia = None
        if tipo == "prueba":
            aviso_licencia = ft.Container(
                content=ft.Row(
                    controls=[
                        ft.Icon(ft.Icons.TIMER_OUTLINED, size=18, color=DORADO),
                        ft.Text(
                            f"Período de prueba: quedan {info:.1f} horas. "
                            f"Contacta a {CONTACTO_NOMBRE} ({CONTACTO_TELEFONO}) para activar.",
                            size=12, color=AZUL, expand=True,
                        ),
                    ],
                    spacing=8,
                ),
                bgcolor="#FBF4E6", padding=10, border_radius=14,
                margin=ft.Margin(left=20, right=20, top=5, bottom=5),
            )

        return ft.Column(
            controls=[
                ft.Container(
                    content=ft.Row(
                        controls=[
                            ft.Container(
                                content=ft.Text("G", size=38, weight=ft.FontWeight.BOLD, color=DORADO),
                                width=65, height=65, bgcolor=AZUL, border_radius=20,
                                alignment=ft.Alignment.CENTER,
                            ),
                            ft.Column(
                                controls=[
                                    ft.Text("Gestiova", size=27, weight=ft.FontWeight.BOLD, color=AZUL),
                                    ft.Text("GESTIÓN INTELIGENTE", size=10, color=GRIS),
                                ],
                                spacing=2,
                            ),
                            ft.Container(expand=True),
                            ft.IconButton(icon=ft.Icons.SWAP_HORIZ, icon_color=AZUL, tooltip="Cambiar de usuario", on_click=lambda e: cerrar_sesion()),
                        ],
                    ),
                    padding=20,
                ),
            ]
            + ([aviso_licencia] if aviso_licencia else [])
            + [
                ft.Container(
                    content=ft.Column(
                        controls=[
                            ft.Text(f"Resumen de hoy · {hoy}", size=18, weight=ft.FontWeight.BOLD, color=AZUL),
                            ft.Row(controls=tarjetas_resumen, spacing=10),
                        ],
                        spacing=10,
                    ),
                    margin=ft.Margin(left=20, right=20, top=5, bottom=5),
                ),
                ft.Container(
                    content=ft.Column(
                        controls=[
                            ft.Text("Estado de los turnos de hoy", size=13, weight=ft.FontWeight.BOLD, color=GRIS),
                            ft.Row(controls=[
                                ft.Text("Mañana:", size=12, color=GRIS, width=70),
                                ft.Text(
                                    estado_turnos["mañana"].capitalize(),
                                    size=12, weight=ft.FontWeight.BOLD,
                                    color=(VERDE if estado_turnos["mañana"] == "finalizado" else (DORADO if estado_turnos["mañana"] == "abierto" else GRIS)),
                                ),
                            ]),
                            ft.Row(controls=[
                                ft.Text("Tarde:", size=12, color=GRIS, width=70),
                                ft.Text(
                                    estado_turnos["tarde"].capitalize(),
                                    size=12, weight=ft.FontWeight.BOLD,
                                    color=(VERDE if estado_turnos["tarde"] == "finalizado" else (DORADO if estado_turnos["tarde"] == "abierto" else GRIS)),
                                ),
                            ]),
                            ft.Text("Último cierre: " + texto_ultimo, size=11, color=GRIS),
                        ],
                        spacing=6,
                    ),
                    bgcolor=FONDO_TARJETA, padding=18, border_radius=20,
                    margin=ft.Margin(left=20, right=20, top=5, bottom=5),
                    border=ft.Border.all(1, BORDE),
                ),
                ft.Container(
                    content=ft.Column(
                        controls=[
                            ft.Text("Inventario", size=13, weight=ft.FontWeight.BOLD, color=GRIS),
                            ft.Row(controls=tarjetas_inventario, spacing=10),
                        ],
                        spacing=10,
                    ),
                    margin=ft.Margin(left=20, right=20, top=5, bottom=5),
                ),
            ]
            + ([ft.Container(
                content=ft.Column(controls=controles_agotados, spacing=5),
                bgcolor="#FDF3F3", padding=14, border_radius=18,
                margin=ft.Margin(left=20, right=20, top=5, bottom=5),
            )] if controles_agotados else [])
            + ([ft.Container(
                content=ft.Column(
                    controls=[ft.Text("Alertas", size=13, weight=ft.FontWeight.BOLD, color=GRIS), *controles_alertas],
                    spacing=8,
                ),
                margin=ft.Margin(left=20, right=20, top=5, bottom=5),
            )] if controles_alertas else []),
            spacing=10,
            scroll=ft.ScrollMode.AUTO,
            expand=True,
        )

    # ======================================
    # INVENTARIO
    # ======================================

    def pantalla_inventario():
        mostrar_desactivados = False
        busqueda = ft.TextField(hint_text="Buscar producto...", prefix_icon=ft.Icons.SEARCH, border_radius=16, bgcolor=FONDO_TARJETA, expand=True, text_size=15)
        lista_productos = ft.Column(spacing=12)
        contador = ft.Text(color=GRIS, size=13)
        titulo_inventario = ft.Text("Inventario", size=25, weight=ft.FontWeight.BOLD, color=AZUL)
        boton_vista = ft.TextButton("Desactivados", on_click=lambda e: cambiar_vista_productos(e))
        boton_ordenar = ft.IconButton(icon=ft.Icons.SORT, tooltip="Ordenar alfabéticamente", icon_color=AZUL, on_click=lambda e: organizar(e))

        def crear_tarjeta(producto):
            pid, nombre, precio, costo, existencias, umbral = producto
            agotado = existencias <= 0
            pocas = (not agotado) and existencias <= umbral
            datos_economicos = [ft.Text("Venta: " + formato_numero(precio), size=13, color=GRIS)]
            if es_propietario():
                datos_economicos.append(ft.Text("Costo: " + formato_numero(costo), size=13, color=GRIS))
            etiquetas = []
            if agotado:
                etiquetas.append(ft.Container(content=ft.Text("AGOTADO", size=10, weight=ft.FontWeight.BOLD, color="white"), bgcolor=ROJO, padding=ft.Padding(left=6, right=6, top=2, bottom=2), border_radius=8))
            elif pocas:
                etiquetas.append(ft.Container(content=ft.Text("POCAS UNIDADES", size=10, weight=ft.FontWeight.BOLD, color="white"), bgcolor=DORADO, padding=ft.Padding(left=6, right=6, top=2, bottom=2), border_radius=8))
            return ft.Container(
                content=ft.Column(
                    controls=[
                        ft.Row(
                            controls=[
                                ft.Column(
                                    controls=[
                                        ft.Row(controls=[ft.Text(nombre, size=17, weight=ft.FontWeight.BOLD, color=AZUL), *etiquetas], spacing=6, wrap=True),
                                        ft.Text("Existencias: " + formato_numero(existencias) + f"  ·  Umbral: {formato_numero(umbral)}", size=13, color=GRIS),
                                    ],
                                    spacing=5,
                                    expand=True,
                                ),
                                ft.IconButton(icon=ft.Icons.EDIT_OUTLINED, icon_color=AZUL, tooltip="Editar producto", on_click=lambda e, p=producto: abrir_editor(p)),
                                ft.IconButton(icon=ft.Icons.BLOCK, icon_color=ROJO, tooltip="Desactivar producto", on_click=lambda e, p=producto: confirmar_desactivar(p)),
                            ],
                        ),
                        ft.Divider(height=1, color=BORDE),
                        ft.Row(controls=datos_economicos, alignment=ft.MainAxisAlignment.SPACE_BETWEEN),
                    ],
                    spacing=8,
                ),
                bgcolor=FONDO_TARJETA, padding=15, border_radius=20,
                border=ft.Border.all(1, ROJO if agotado else ("#F0D9A8" if pocas else BORDE)),
            )

        def crear_tarjeta_desactivado(producto):
            pid, nombre, precio, costo, existencias, umbral = producto
            datos_economicos = [ft.Text("Venta: " + formato_numero(precio), size=13, color=GRIS)]
            if es_propietario():
                datos_economicos.append(ft.Text("Costo: " + formato_numero(costo), size=13, color=GRIS))
            return ft.Container(
                content=ft.Column(
                    controls=[
                        ft.Row(
                            controls=[
                                ft.Column(
                                    controls=[
                                        ft.Text(nombre, size=17, weight=ft.FontWeight.BOLD, color=AZUL),
                                        ft.Text("Producto desactivado", size=13, color=ROJO),
                                    ],
                                    spacing=5,
                                    expand=True,
                                ),
                                ft.IconButton(icon=ft.Icons.RESTORE, icon_color=VERDE, tooltip="Reactivar producto", on_click=lambda e, p=producto: confirmar_reactivar(p)),
                            ],
                        ),
                        ft.Divider(height=1, color=BORDE),
                        ft.Row(controls=datos_economicos, alignment=ft.MainAxisAlignment.SPACE_BETWEEN),
                        ft.Text("Existencias: " + formato_numero(existencias), size=13, color=GRIS),
                    ],
                    spacing=8,
                ),
                bgcolor="#ECEFF3", padding=15, border_radius=20,
                border=ft.Border.all(1, BORDE),
            )

        def actualizar_lista(filtro=""):
            estado = 0 if mostrar_desactivados else 1
            expresion_costo = "p.costo" if es_propietario() else "0"
            registros = db.execute(f"""
                SELECT p.id, p.nombre, p.precio, {expresion_costo},
                       COALESCE(et.existencias, 0), p.umbral_bajas
                FROM productos p
                LEFT JOIN existencias_tienda et ON et.producto_id = p.id AND et.tienda_id = ?
                WHERE p.activo = ?
                ORDER BY p.orden ASC, p.id ASC
            """, (tienda_principal, estado)).fetchall()
            filtro = filtro.strip().casefold()
            if filtro:
                registros = [p for p in registros if filtro in p[1].casefold()]
            contador.value = f"{len(registros)} productos " + ("desactivados" if mostrar_desactivados else "registrados")
            lista_productos.controls.clear()
            if not registros:
                mensaje = "No hay productos desactivados" if mostrar_desactivados else "No hay productos para mostrar"
                lista_productos.controls.append(
                    ft.Container(
                        content=ft.Column(
                            controls=[
                                ft.Icon(ft.Icons.INVENTORY_2_OUTLINED, size=45, color="#8A96A8"),
                                ft.Text(mensaje, color=GRIS, size=15),
                            ],
                            horizontal_alignment=ft.CrossAxisAlignment.CENTER,
                        ),
                        padding=35,
                        alignment=ft.Alignment.CENTER,
                    )
                )
            else:
                for producto in registros:
                    tarjeta = crear_tarjeta_desactivado(producto) if mostrar_desactivados else crear_tarjeta(producto)
                    lista_productos.controls.append(tarjeta)

        def cambiar_vista_productos(e):
            nonlocal mostrar_desactivados
            mostrar_desactivados = not mostrar_desactivados
            if mostrar_desactivados:
                titulo_inventario.value = "Productos desactivados"
                boton_vista.text = "Ver activos"
                boton_ordenar.visible = False
            else:
                titulo_inventario.value = "Inventario"
                boton_vista.text = "Desactivados"
                boton_ordenar.visible = True
            busqueda.value = ""
            actualizar_lista()
            page.update()

        def buscar_productos(e):
            actualizar_lista(busqueda.value or "")
            page.update()

        busqueda.on_change = buscar_productos

        def buscar_nombre_existente(nombre, id_actual=None):
            registros = db.execute("SELECT id, nombre, activo FROM productos").fetchall()
            nombre_comparado = nombre.strip().casefold()
            for registro in registros:
                pid, nombre_guardado, activo = registro
                if id_actual is not None and pid == id_actual:
                    continue
                if nombre_guardado.strip().casefold() == nombre_comparado:
                    return registro
            return None

        def ir_a_desactivados():
            nonlocal mostrar_desactivados
            page.pop_dialog()
            page.pop_dialog()
            mostrar_desactivados = True
            titulo_inventario.value = "Productos desactivados"
            boton_vista.text = "Ver activos"
            boton_ordenar.visible = False
            busqueda.value = ""
            actualizar_lista()
            page.update()

        def abrir_editor(producto=None):
            editando = producto is not None
            nombre = ft.TextField(label="Nombre del producto", value=producto[1] if editando else "", autofocus=True, text_size=15, border_radius=14)
            precio = ft.TextField(label="Precio de venta", value=str(producto[2]) if editando else "", keyboard_type=ft.KeyboardType.NUMBER, text_size=15, border_radius=14)
            costo = None
            if es_propietario():
                costo = ft.TextField(label="Costo del producto", value=str(producto[3]) if editando else "", keyboard_type=ft.KeyboardType.NUMBER, text_size=15, border_radius=14)
            existencias = ft.TextField(label="Existencias iniciales", value=str(producto[4]) if editando else "0", keyboard_type=ft.KeyboardType.NUMBER, text_size=15, border_radius=14)
            umbral = ft.TextField(label="Pocas unidades (umbral)", value=str(producto[5]) if editando else "5", keyboard_type=ft.KeyboardType.NUMBER, text_size=15, border_radius=14)
            error = ft.Text("", color=ROJO, size=13)

            def guardar(e):
                try:
                    nombre_valor = (nombre.value or "").strip()
                    if not nombre_valor:
                        error.value = "Escribe el nombre del producto."
                        page.update()
                        return
                    precio_valor = convertir_numero(precio.value or "0")
                    costo_valor = convertir_numero(costo.value or "0") if es_propietario() else None
                    existencias_valor = convertir_numero(existencias.value or "0")
                    umbral_valor = convertir_numero(umbral.value or "5")
                    valores_a_validar = [precio_valor, existencias_valor, umbral_valor]
                    if es_propietario():
                        valores_a_validar.append(costo_valor)
                    if min(valores_a_validar) < 0:
                        error.value = "No se permiten valores negativos."
                        page.update()
                        return
                    id_actual = producto[0] if editando else None
                    existente = buscar_nombre_existente(nombre_valor, id_actual)
                    if existente:
                        if existente[2] == 0:
                            def mostrar_producto(e):
                                ir_a_desactivados()
                            dialogo_duplicado = ft.AlertDialog(
                                modal=True,
                                title=ft.Text("Producto existente"),
                                content=ft.Text(f"El producto «{existente[1]}» ya está registrado, pero está desactivado. Puedes recuperarlo desde Productos desactivados."),
                                actions=[
                                    ft.TextButton("Cancelar", on_click=lambda e: page.pop_dialog()),
                                    ft.Button(content="Ver producto", on_click=mostrar_producto),
                                ],
                            )
                            page.show_dialog(dialogo_duplicado)
                        else:
                            error.value = f"Ya existe un producto llamado «{existente[1]}»."
                            page.update()
                        return
                    with _db_lock:
                        with db:
                            if editando:
                                if es_propietario():
                                    db.execute("UPDATE productos SET nombre = ?, precio = ?, costo = ?, umbral_bajas = ? WHERE id = ?", (nombre_valor, precio_valor, costo_valor, umbral_valor, producto[0]))
                                else:
                                    db.execute("UPDATE productos SET nombre = ?, precio = ?, umbral_bajas = ? WHERE id = ?", (nombre_valor, precio_valor, umbral_valor, producto[0]))
                                db.execute("""
                                    INSERT INTO existencias_tienda (tienda_id, producto_id, existencias)
                                    VALUES (?, ?, ?)
                                    ON CONFLICT(tienda_id, producto_id)
                                    DO UPDATE SET existencias = excluded.existencias
                                """, (tienda_principal, producto[0], existencias_valor))
                            else:
                                ultimo = db.execute("SELECT COALESCE(MAX(orden), -1) FROM productos").fetchone()[0]
                                cursor = db.execute("""
                                    INSERT INTO productos (nombre, precio, costo, existencias, activo, orden, umbral_bajas)
                                    VALUES (?, ?, ?, 0, 1, ?, ?)
                                """, (nombre_valor, precio_valor, costo_valor if es_propietario() else 0, ultimo + 1, umbral_valor))
                                nuevo_id = cursor.lastrowid
                                db.execute("INSERT INTO existencias_tienda (tienda_id, producto_id, existencias) VALUES (?, ?, ?)", (tienda_principal, nuevo_id, existencias_valor))
                    page.pop_dialog()
                    actualizar_lista(busqueda.value or "")
                    page.update()
                except ValueError:
                    error.value = "Revisa los números. Utiliza valores válidos."
                    page.update()
                except Exception as ex:
                    error.value = f"Error al guardar: {ex}"
                    page.update()

            dialogo = ft.AlertDialog(
                modal=True,
                title=ft.Text("Editar producto" if editando else "Nuevo producto", color=AZUL, weight=ft.FontWeight.BOLD),
                content=ft.Column(
                    controls=([nombre, precio] + ([costo] if es_propietario() else []) + [existencias, umbral, error]),
                    tight=True, width=350, scroll=ft.ScrollMode.AUTO,
                ),
                actions=[
                    ft.TextButton("Cancelar", on_click=lambda e: page.pop_dialog()),
                    ft.Button(content="Guardar", on_click=guardar),
                ],
                actions_alignment=ft.MainAxisAlignment.END,
            )
            page.show_dialog(dialogo)

        def confirmar_desactivar(producto):
            def desactivar(e):
                with _db_lock:
                    with db:
                        db.execute("UPDATE productos SET activo = 0 WHERE id = ?", (producto[0],))
                page.pop_dialog()
                actualizar_lista(busqueda.value or "")
                page.update()
            dialogo = ft.AlertDialog(
                modal=True,
                title=ft.Text("Desactivar producto"),
                content=ft.Text(f"¿Deseas desactivar {producto[1]}? No aparecerá en el inventario activo, pero conservará su registro."),
                actions=[
                    ft.TextButton("Cancelar", on_click=lambda e: page.pop_dialog()),
                    ft.Button(content="Desactivar", on_click=desactivar),
                ],
            )
            page.show_dialog(dialogo)

        def confirmar_reactivar(producto):
            def reactivar(e):
                with _db_lock:
                    with db:
                        ultimo = db.execute("SELECT COALESCE(MAX(orden), -1) FROM productos WHERE activo = 1").fetchone()[0]
                        db.execute("UPDATE productos SET activo = 1, orden = ? WHERE id = ?", (ultimo + 1, producto[0]))
                page.pop_dialog()
                actualizar_lista(busqueda.value or "")
                page.update()
            dialogo = ft.AlertDialog(
                modal=True,
                title=ft.Text("Reactivar producto"),
                content=ft.Text(f"¿Deseas volver a activar {producto[1]}? Volverá a aparecer en el inventario activo."),
                actions=[
                    ft.TextButton("Cancelar", on_click=lambda e: page.pop_dialog()),
                    ft.Button(content="Reactivar", on_click=reactivar),
                ],
            )
            page.show_dialog(dialogo)

        def organizar(e):
            with _db_lock:
                with db:
                    registros = db.execute("SELECT id FROM productos WHERE activo = 1 ORDER BY nombre COLLATE NOCASE ASC").fetchall()
                    for posicion, registro in enumerate(registros):
                        db.execute("UPDATE productos SET orden = ? WHERE id = ?", (posicion, registro[0]))
            actualizar_lista(busqueda.value or "")
            page.update()

        actualizar_lista()

        return ft.Column(
            controls=[
                ft.Container(
                    content=ft.Row(controls=[titulo_inventario, ft.Container(expand=True), boton_vista, boton_ordenar]),
                    padding=ft.Padding(left=20, right=10, top=20, bottom=5),
                ),
                ft.Container(
                    content=ft.Row(
                        controls=[
                            busqueda,
                            ft.IconButton(icon=ft.Icons.ADD_CIRCLE, icon_color=DORADO, icon_size=35, tooltip="Añadir producto", on_click=lambda e: abrir_editor()),
                        ],
                    ),
                    padding=ft.Padding(left=20, right=20, top=5, bottom=5),
                ),
                ft.Container(content=contador, margin=ft.Margin(left=20, bottom=5)),
                ft.Container(content=lista_productos, padding=ft.Padding(left=20, right=20, top=5, bottom=20)),
            ],
            spacing=5,
            scroll=ft.ScrollMode.AUTO,
            expand=True,
        )

    # ======================================
    # CIERRES DIARIOS
    # ======================================

    def pantalla_cierres():
        fecha_cierre = ft.TextField(label="Fecha del cierre (AAAA-MM-DD)", value=date.today().isoformat(), width=210, text_size=15, border_radius=14)
        turno = {"valor": "mañana"}
        boton_manana = ft.TextButton("Mañana", on_click=lambda e: seleccionar_turno("mañana"))
        boton_tarde = ft.TextButton("Tarde", on_click=lambda e: seleccionar_turno("tarde"))
        estado_texto = ft.Text("Selecciona la fecha y pulsa Abrir fecha.", size=13, color=GRIS)
        lista_cierres = ft.Column(spacing=12)
        cierre = {"id": None, "finalizado": False}
        producto_abierto = {"id": None}
        datos_invalidos = set()

        resumen_previo_unidades = ft.Text("0", size=18, weight=ft.FontWeight.BOLD, color=AZUL)
        resumen_previo_ventas = ft.Text("0", size=18, weight=ft.FontWeight.BOLD, color=AZUL)
        resumen_previo_efectivo = ft.Text("0", size=20, weight=ft.FontWeight.BOLD, color=VERDE)
        resumen_previo_costo = ft.Text("0", size=16, weight=ft.FontWeight.BOLD, color=AZUL)
        resumen_previo_ganancia = ft.Text("0", size=18, weight=ft.FontWeight.BOLD, color=VERDE)

        panel_resumen_previo = ft.Container(
            content=ft.Column(
                controls=[
                    ft.Text("Resumen previo al cierre (según lo introducido)", size=14, weight=ft.FontWeight.BOLD, color=GRIS),
                    ft.Row(
                        controls=[
                            ft.Column(controls=[ft.Text("Unidades vendidas", size=12, color=GRIS), resumen_previo_unidades], spacing=3, expand=True),
                            ft.Column(controls=[ft.Text("Valor de ventas", size=12, color=GRIS), resumen_previo_ventas], spacing=3, expand=True),
                        ],
                        spacing=10,
                    ),
                    ft.Container(
                        content=ft.Row(controls=[ft.Text("Efectivo esperado en caja", size=13, color=GRIS), ft.Container(expand=True), resumen_previo_efectivo]),
                        bgcolor="#E7F0EA", padding=10, border_radius=14,
                    ),
                ]
                + (
                    [
                        ft.Row(
                            controls=[
                                ft.Column(controls=[ft.Text("Costo de mercancía vendida", size=12, color=GRIS), resumen_previo_costo], spacing=3, expand=True),
                                ft.Column(controls=[ft.Text("Ganancia bruta", size=12, color=GRIS), resumen_previo_ganancia], spacing=3, expand=True),
                            ],
                            spacing=10,
                        )
                    ]
                    if es_propietario()
                    else []
                ),
                spacing=8,
            ),
            bgcolor=FONDO_TARJETA, padding=15, border_radius=20,
            border=ft.Border.all(1, BORDE),
            visible=False,
        )

        def recalcular_resumen_previo():
            if cierre["id"] is None or cierre["finalizado"]:
                panel_resumen_previo.visible = False
                return
            registros = db.execute("""
                SELECT
                    COALESCE(SUM(vendidos), 0),
                    COALESCE(SUM(vendidos * precio), 0),
                    COALESCE(SUM(vendidos * costo), 0)
                FROM detalle_cierre WHERE cierre_id = ?
            """, (cierre["id"],)).fetchone()
            unidades_p, ventas_p, costo_p = registros
            ganancia_p = ventas_p - costo_p
            resumen_previo_unidades.value = formato_numero(unidades_p)
            resumen_previo_ventas.value = formato_numero(ventas_p)
            resumen_previo_efectivo.value = formato_numero(ventas_p)
            resumen_previo_costo.value = formato_numero(costo_p)
            resumen_previo_ganancia.value = formato_numero(ganancia_p)
            panel_resumen_previo.visible = True

        def actualizar_selector_turno():
            boton_manana.style = ft.ButtonStyle(color=AZUL if turno["valor"] == "mañana" else GRIS, bgcolor="#E6DCC8" if turno["valor"] == "mañana" else FONDO_TARJETA)
            boton_tarde.style = ft.ButtonStyle(color=AZUL if turno["valor"] == "tarde" else GRIS, bgcolor="#E6DCC8" if turno["valor"] == "tarde" else FONDO_TARJETA)

        def seleccionar_turno(nuevo_turno):
            turno["valor"] = nuevo_turno
            actualizar_selector_turno()
            cierre["id"] = None
            cierre["finalizado"] = False
            producto_abierto["id"] = None
            lista_cierres.controls.clear()
            panel_resumen_previo.visible = False
            boton_finalizar.visible = False
            estado_texto.value = f"Turno de {nuevo_turno} seleccionado. Pulsa Abrir fecha."
            estado_texto.color = GRIS
            page.update()

        boton_finalizar = ft.TextButton("Finalizar cierre", on_click=lambda e: confirmar_finalizar())
        boton_finalizar.visible = False

        def obtener_detalles():
            if cierre["id"] is None:
                return []
            expresion_costo = "costo" if es_propietario() else "0"
            return db.execute(f"""
                SELECT id, producto_id, nombre_producto, precio, {expresion_costo},
                       inicio, entrada, baja, existencias, vendidos,
                       baja_vencido, baja_danado, baja_perdido
                FROM detalle_cierre WHERE cierre_id = ?
                ORDER BY nombre_producto COLLATE NOCASE ASC
            """, (cierre["id"],)).fetchall()

        def preparar_detalles():
            with _db_lock:
                with db:
                    db.execute("""
                        INSERT OR IGNORE INTO detalle_cierre (
                            cierre_id, producto_id, nombre_producto,
                            precio, costo, inicio, entrada, baja,
                            existencias, vendidos,
                            baja_vencido, baja_danado, baja_perdido
                        )
                        SELECT ?, p.id, p.nombre, p.precio, p.costo,
                               COALESCE(et.existencias, 0),
                               0, 0, COALESCE(et.existencias, 0),
                               0, 0, 0, 0
                        FROM productos p
                        LEFT JOIN existencias_tienda et ON et.producto_id = p.id AND et.tienda_id = ?
                        WHERE p.activo = 1
                    """, (cierre["id"], tienda_principal))

        def alternar_tarjeta(detalle_id):
            producto_abierto["id"] = None if producto_abierto["id"] == detalle_id else detalle_id
            actualizar_tarjetas()

        def crear_tarjeta_cierre(registro):
            (
                detalle_id, producto_id, nombre_producto, precio, costo,
                inicio, entrada, baja, existencias, vendidos,
                baja_vencido, baja_danado, baja_perdido
            ) = registro
            abierta = producto_abierto["id"] == detalle_id
            resumen = (
                f"Inicio: {formato_numero(inicio)}   "
                f"Entrada: {formato_numero(entrada)}   "
                f"Baja: {formato_numero(baja)}   "
                f"Final: {formato_numero(existencias)}"
            )
            controles = [
                ft.Row(
                    controls=[
                        ft.Column(
                            controls=[
                                ft.Text(nombre_producto, size=16, weight=ft.FontWeight.BOLD, color=AZUL),
                                ft.Text(resumen, size=11, color=GRIS),
                            ],
                            spacing=5, expand=True,
                        ),
                        ft.IconButton(
                            icon=(ft.Icons.KEYBOARD_ARROW_UP if abierta else ft.Icons.KEYBOARD_ARROW_DOWN),
                            tooltip="Contraer" if abierta else "Modificar",
                            on_click=lambda e, did=detalle_id: alternar_tarjeta(did),
                        ),
                    ],
                    vertical_alignment=ft.CrossAxisAlignment.CENTER,
                )
            ]

            if abierta:
                entrada_campo = ft.TextField(label="Entrada", value=formato_numero(entrada), keyboard_type=ft.KeyboardType.NUMBER, expand=True, disabled=cierre["finalizado"], text_size=14, border_radius=12)
                baja_campo = ft.TextField(label="Baja", value=formato_numero(baja), keyboard_type=ft.KeyboardType.NUMBER, expand=True, disabled=cierre["finalizado"], text_size=14, border_radius=12)
                final_campo = ft.TextField(label="Existencias finales", value=formato_numero(existencias), keyboard_type=ft.KeyboardType.NUMBER, expand=True, disabled=cierre["finalizado"], text_size=14, border_radius=12)
                vencido_campo = ft.TextField(label="Vencidos", value=formato_numero(baja_vencido), keyboard_type=ft.KeyboardType.NUMBER, expand=True, disabled=cierre["finalizado"], text_size=14, border_radius=12)
                danado_campo = ft.TextField(label="Dañados", value=formato_numero(baja_danado), keyboard_type=ft.KeyboardType.NUMBER, expand=True, disabled=cierre["finalizado"], text_size=14, border_radius=12)
                perdido_campo = ft.TextField(label="Perdidos", value=formato_numero(baja_perdido), keyboard_type=ft.KeyboardType.NUMBER, expand=True, disabled=cierre["finalizado"], text_size=14, border_radius=12)
                motivos = ft.Column(
                    controls=[
                        ft.Text("Motivo de la baja", size=13, weight=ft.FontWeight.BOLD, color=GRIS),
                        ft.Row(controls=[vencido_campo, danado_campo, perdido_campo], spacing=7),
                    ],
                    spacing=6, visible=float(baja) > 0,
                )
                vendidos_texto = ft.Text("Vendidos: " + formato_numero(vendidos), size=14, weight=ft.FontWeight.BOLD, color=AZUL)
                motivos_error = ft.Text("", size=12, color=ROJO)
                error_texto = ft.Text("", size=12, color=ROJO)

                def guardar_borrador(e=None):
                    try:
                        entrada_n = convertir_numero(entrada_campo.value or "0")
                        baja_n = convertir_numero(baja_campo.value or "0")
                        final_n = convertir_numero(final_campo.value or "0")
                        vencido_n = convertir_numero(vencido_campo.value or "0")
                        danado_n = convertir_numero(danado_campo.value or "0")
                        perdido_n = convertir_numero(perdido_campo.value or "0")
                        if min(entrada_n, baja_n, final_n, vencido_n, danado_n, perdido_n) < 0:
                            raise ValueError
                        vendidos_n = inicio + entrada_n - baja_n - final_n
                        with _db_lock:
                            with db:
                                db.execute("""
                                    UPDATE detalle_cierre
                                    SET entrada = ?, baja = ?, existencias = ?,
                                        vendidos = ?, baja_vencido = ?,
                                        baja_danado = ?, baja_perdido = ?
                                    WHERE id = ?
                                """, (entrada_n, baja_n, final_n, vendidos_n, vencido_n, danado_n, perdido_n, detalle_id))
                        vendidos_texto.value = "Vendidos: " + formato_numero(vendidos_n)
                        motivos.visible = baja_n > 0
                        suma_motivos = vencido_n + danado_n + perdido_n
                        if not math.isclose(suma_motivos, baja_n, rel_tol=1e-9, abs_tol=1e-6):
                            motivos_error.value = (
                                "Los motivos deben sumar exactamente la baja: "
                                f"{formato_numero(suma_motivos)} de {formato_numero(baja_n)}."
                            )
                        else:
                            motivos_error.value = ""
                        datos_invalidos.discard(detalle_id)
                        error_texto.value = ""
                        estado_texto.value = "Cambios guardados automáticamente."
                        estado_texto.color = VERDE
                        recalcular_resumen_previo()
                    except (ValueError, TypeError):
                        datos_invalidos.add(detalle_id)
                        error_texto.value = "Introduce cantidades numéricas válidas y no negativas."
                        estado_texto.value = "Hay datos pendientes de corregir."
                        estado_texto.color = ROJO
                    page.update()

                entrada_campo.on_change = guardar_borrador
                baja_campo.on_change = guardar_borrador
                final_campo.on_change = guardar_borrador
                vencido_campo.on_change = guardar_borrador
                danado_campo.on_change = guardar_borrador
                perdido_campo.on_change = guardar_borrador

                controles.extend([
                    ft.Divider(height=1, color=BORDE),
                    ft.Text("Inicio: " + formato_numero(inicio), size=13, color=GRIS),
                    ft.Row(controls=[entrada_campo, baja_campo, final_campo], spacing=7),
                    motivos,
                    motivos_error,
                    vendidos_texto,
                    error_texto,
                ])

            return ft.Container(
                content=ft.Column(controls=controles, spacing=10),
                bgcolor=FONDO_TARJETA, padding=15, border_radius=20,
                border=ft.Border.all(1, BORDE),
            )

        def actualizar_tarjetas():
            lista_cierres.controls.clear()
            if cierre["id"] is None:
                boton_finalizar.visible = False
                panel_resumen_previo.visible = False
                page.update()
                return
            registros = obtener_detalles()
            if not registros:
                lista_cierres.controls.append(
                    ft.Container(content=ft.Text("No hay productos activos para este cierre.", color=GRIS, size=15), padding=20)
                )
            else:
                for registro in registros:
                    lista_cierres.controls.append(crear_tarjeta_cierre(registro))
            boton_finalizar.visible = not cierre["finalizado"]
            recalcular_resumen_previo()
            page.update()

        def cargar_cierre(e=None):
            fecha_texto = (fecha_cierre.value or "").strip()
            turno_seleccionado = turno["valor"]
            try:
                fecha_texto = date.fromisoformat(fecha_texto).isoformat()
            except ValueError:
                estado_texto.value = "Fecha no válida. Utiliza el formato AAAA-MM-DD."
                estado_texto.color = ROJO
                page.update()
                return

            # Ya no se exige finalizar la mañana para abrir la tarde.
            registro = db.execute("""
                SELECT id, estado FROM cierres
                WHERE tienda_id = ? AND fecha = ? AND turno = ?
            """, (tienda_principal, fecha_texto, turno_seleccionado)).fetchone()

            if registro is None:
                try:
                    with _db_lock:
                        with db:
                            cursor = db.execute("""
                                INSERT INTO cierres (tienda_id, fecha, turno, estado)
                                VALUES (?, ?, ?, 'abierto')
                            """, (tienda_principal, fecha_texto, turno_seleccionado))
                    cierre["id"] = cursor.lastrowid
                    cierre["finalizado"] = False
                    estado_texto.value = (
                        f"Cierre de {turno_seleccionado} abierto. "
                        "Las cantidades se guardan automáticamente."
                    )
                    estado_texto.color = VERDE
                except sqlite3.IntegrityError:
                    estado_texto.value = "No se pudo crear el cierre para ese turno y fecha."
                    estado_texto.color = ROJO
                    page.update()
                    return
            else:
                cierre["id"] = registro[0]
                cierre["finalizado"] = registro[1] == "finalizado"
                if cierre["finalizado"]:
                    estado_texto.value = (
                        f"Cierre de {turno_seleccionado} finalizado: consulta "
                        "disponible, sin modificaciones."
                    )
                    estado_texto.color = GRIS
                else:
                    estado_texto.value = (
                        f"Borrador del turno de {turno_seleccionado} recuperado. "
                        "Puedes continuar trabajando."
                    )
                    estado_texto.color = VERDE

            producto_abierto["id"] = None
            if not cierre["finalizado"]:
                preparar_detalles()
            actualizar_tarjetas()
            if cierre["finalizado"]:
                mostrar_resumen_cierre()

        def mostrar_resumen_cierre():
            resumen = db.execute("""
                SELECT
                    COALESCE(SUM(vendidos), 0),
                    COALESCE(SUM(baja), 0),
                    COALESCE(SUM(baja_vencido), 0),
                    COALESCE(SUM(baja_danado), 0),
                    COALESCE(SUM(baja_perdido), 0),
                    COALESCE(SUM(vendidos * precio), 0),
                    COUNT(CASE WHEN vendidos > 0 THEN 1 END)
                FROM detalle_cierre WHERE cierre_id = ?
            """, (cierre["id"],)).fetchone()
            (total_vendidos, total_bajas, vencidos, danados, perdidos, importe_ventas, productos_vendidos) = resumen

            controles_economicos = []
            if es_propietario():
                datos_economicos = db.execute("""
                    SELECT
                        COALESCE(SUM(vendidos * costo), 0),
                        COALESCE(SUM(vendidos * (precio - costo)), 0),
                        COALESCE(SUM(baja * costo), 0)
                    FROM detalle_cierre WHERE cierre_id = ?
                """, (cierre["id"],)).fetchone()
                costo_vendido, ganancia_bruta, costo_bajas = datos_economicos
                controles_economicos = [
                    ft.Container(
                        content=ft.Column(
                            controls=[
                                ft.Text("Costo de los productos vendidos", size=13, color=GRIS),
                                ft.Text(formato_numero(costo_vendido), size=20, weight=ft.FontWeight.BOLD, color=AZUL),
                            ],
                            spacing=3,
                        ),
                        bgcolor="#E8ECF1", padding=14, border_radius=16,
                    ),
                    ft.Container(
                        content=ft.Column(
                            controls=[
                                ft.Text("Ganancia bruta", size=13, color=GRIS),
                                ft.Text(formato_numero(ganancia_bruta), size=24, weight=ft.FontWeight.BOLD, color=VERDE),
                                ft.Text("Ventas menos el costo de las unidades vendidas.", size=11, color=GRIS),
                            ],
                            spacing=3,
                        ),
                        bgcolor="#E8ECF1", padding=14, border_radius=16,
                    ),
                    ft.Container(
                        content=ft.Column(
                            controls=[
                                ft.Text("Costo de los productos dados de baja", size=13, color=GRIS),
                                ft.Text(formato_numero(costo_bajas), size=20, weight=ft.FontWeight.BOLD, color=AZUL),
                                ft.Text("Valor de las unidades vencidas, dañadas o perdidas.", size=11, color=GRIS),
                            ],
                            spacing=3,
                        ),
                        bgcolor="#E8ECF1", padding=14, border_radius=16,
                    ),
                ]

            controles_resumen = [
                ft.Text(f"Cierre de {turno['valor']} · {fecha_cierre.value}", size=14, color=GRIS),
                ft.Container(
                    content=ft.Column(
                        controls=[
                            ft.Text("Unidades vendidas", size=13, color=GRIS),
                            ft.Text(formato_numero(total_vendidos), size=25, weight=ft.FontWeight.BOLD, color=AZUL),
                            ft.Text(f"En {productos_vendidos} productos diferentes", size=12, color=GRIS),
                        ],
                        spacing=3,
                    ),
                    bgcolor="#E8ECF1", padding=14, border_radius=16,
                ),
                ft.Container(
                    content=ft.Column(
                        controls=[
                            ft.Text("Valor total de las ventas", size=13, color=GRIS),
                            ft.Text(formato_numero(importe_ventas), size=22, weight=ft.FontWeight.BOLD, color=AZUL),
                            ft.Text("Importe calculado con el precio de venta guardado en el cierre.", size=11, color=GRIS),
                        ],
                        spacing=3,
                    ),
                    bgcolor="#E8ECF1", padding=14, border_radius=16,
                ),
                *controles_economicos,
                ft.Text("Productos dados de baja", size=15, weight=ft.FontWeight.BOLD, color=AZUL),
                ft.Row(controls=[ft.Text("Total de bajas", color=GRIS, size=13), ft.Container(expand=True), ft.Text(formato_numero(total_bajas), weight=ft.FontWeight.BOLD, color=AZUL)]),
                ft.Row(controls=[ft.Text("Vencidos", color=GRIS, size=13), ft.Container(expand=True), ft.Text(formato_numero(vencidos), color=GRIS)]),
                ft.Row(controls=[ft.Text("Dañados", color=GRIS, size=13), ft.Container(expand=True), ft.Text(formato_numero(danados), color=GRIS)]),
                ft.Row(controls=[ft.Text("Perdidos", color=GRIS, size=13), ft.Container(expand=True), ft.Text(formato_numero(perdidos), color=GRIS)]),
                ft.Text(
                    (
                        "La ganancia bruta no descuenta gastos generales. El costo "
                        "de las bajas se muestra por separado."
                        if es_propietario()
                        else "Los costos y las ganancias son información exclusiva del propietario."
                    ),
                    size=11, color=GRIS,
                ),
            ]

            contenido_resumen = ft.Column(controls=controles_resumen, spacing=9, tight=True, scroll=ft.ScrollMode.AUTO)

            def compartir_desde_resumen(ev):
                exportar_cierre_json(fecha_cierre.value, turno["valor"])

            dialogo_resumen = ft.AlertDialog(
                modal=True,
                title=ft.Text("Resumen del cierre", color=AZUL, weight=ft.FontWeight.BOLD),
                content=contenido_resumen,
                actions=[
                    ft.TextButton("Compartir", icon=ft.Icons.SHARE, on_click=compartir_desde_resumen),
                    ft.TextButton("Cerrar", on_click=lambda ev: page.pop_dialog()),
                ],
                actions_alignment=ft.MainAxisAlignment.END,
            )
            page.show_dialog(dialogo_resumen)

        def exportar_cierre_json(fecha, turno_exportar):
            registro = db.execute("""
                SELECT id FROM cierres
                WHERE tienda_id = ? AND fecha = ? AND turno = ?
            """, (tienda_principal, fecha, turno_exportar)).fetchone()
            if not registro:
                return
            cierre_id = registro[0]

            expresion_costo = "costo" if es_propietario() else "0"
            detalles = db.execute(f"""
                SELECT nombre_producto, precio, {expresion_costo},
                       inicio, entrada, baja, existencias, vendidos,
                       baja_vencido, baja_danado, baja_perdido
                FROM detalle_cierre
                WHERE cierre_id = ?
                ORDER BY nombre_producto COLLATE NOCASE ASC
            """, (cierre_id,)).fetchall()

            datos = {
                "tipo": "gestiova_cierre",
                "version": 1,
                "fecha": fecha,
                "turno": turno_exportar,
                "estado": "finalizado",
                "exportado_por": "propietario" if es_propietario() else "administrador",
                "detalles": [],
            }
            for d in detalles:
                (nombre_p, precio_p, costo_p, inicio_p, entrada_p, baja_p,
                 exist_p, vendidos_p, venc_p, dan_p, perd_p) = d
                item = {
                    "nombre_producto": nombre_p,
                    "precio": precio_p,
                    "inicio": inicio_p,
                    "entrada": entrada_p,
                    "baja": baja_p,
                    "existencias": exist_p,
                    "vendidos": vendidos_p,
                    "baja_vencido": venc_p,
                    "baja_danado": dan_p,
                    "baja_perdido": perd_p,
                }
                if es_propietario():
                    item["costo"] = costo_p
                datos["detalles"].append(item)

            nombre_archivo = f"cierre_{fecha}_{turno_exportar}.json"
            temp_path = os.path.join(tempfile.gettempdir(), nombre_archivo)
            with open(temp_path, "w", encoding="utf-8") as f:
                json.dump(datos, f, ensure_ascii=False, indent=2)

            async def hacer_share():
                if share_service is None:
                    estado_texto.value = "La función de compartir no está disponible en esta versión."
                    estado_texto.color = ROJO
                    page.update()
                    return
                try:
                    await share_service.share_files(
                        [ft.ShareFile.from_path(temp_path)],
                        title=f"Cierre {fecha} · {turno_exportar}",
                        text=f"Cierre de Gestiova: {fecha} ({turno_exportar})",
                    )
                except Exception as ex:
                    estado_texto.value = f"No se pudo compartir: {ex}"
                    estado_texto.color = ROJO
                    page.update()

            page.run_task(hacer_share)

        async def exportar_ipv_excel(e=None):
            try:
                registros = db.execute("""
                    SELECT p.nombre, COALESCE(et.existencias, 0), p.precio
                    FROM productos p
                    LEFT JOIN existencias_tienda et ON et.producto_id = p.id AND et.tienda_id = ?
                    WHERE p.activo = 1
                    ORDER BY p.orden ASC, p.id ASC
                """, (tienda_principal,)).fetchall()

                filas = []
                for idx, (nombre, inicio, precio) in enumerate(registros, start=1):
                    filas.append((
                        idx,
                        nombre,
                        inicio,
                        "",
                        "",
                        "",
                        precio,
                        "",
                        "",
                    ))

                nombre_archivo = "IPV_" + datetime.now().strftime("%Y-%m-%d_%H-%M-%S") + ".xlsx"
                temp_path = os.path.join(tempfile.gettempdir(), nombre_archivo)
                generar_xlsx_inventario(temp_path, filas)

                with open(temp_path, "rb") as f:
                    src_bytes = f.read()

                ruta_destino = await selector_archivo.save_file(
                    dialog_title="Guardar Exportar IPV",
                    file_name=nombre_archivo,
                    file_type=ft.FilePickerFileType.CUSTOM,
                    allowed_extensions=["xlsx"],
                    src_bytes=src_bytes,
                )
                try:
                    os.remove(temp_path)
                except OSError:
                    pass

                if not ruta_destino:
                    estado_texto.value = "Exportación IPV cancelada."
                    estado_texto.color = GRIS
                else:
                    estado_texto.value = "Exportación IPV guardada correctamente:\n" + ruta_destino
                    estado_texto.color = VERDE
            except Exception as ex:
                estado_texto.value = f"No se pudo exportar IPV: {ex}"
                estado_texto.color = ROJO
            page.update()

        async def importar_cierre_json(e=None):
            try:
                archivos = await selector_archivo.pick_files(
                    dialog_title="Seleccionar archivo de cierre (.json)",
                    allow_multiple=False,
                    file_type=ft.FilePickerFileType.CUSTOM,
                    allowed_extensions=["json"],
                )
                if not archivos:
                    return
                ruta = archivos[0].path
                if not ruta or not os.path.isfile(ruta):
                    estado_texto.value = "No se pudo acceder al archivo seleccionado."
                    estado_texto.color = ROJO
                    page.update()
                    return

                with open(ruta, "r", encoding="utf-8") as f:
                    datos = json.load(f)

                if datos.get("tipo") != "gestiova_cierre":
                    estado_texto.value = "El archivo no es un cierre válido de Gestiova."
                    estado_texto.color = ROJO
                    page.update()
                    return

                fecha_imp = datos.get("fecha")
                turno_imp = datos.get("turno")
                detalles_imp = datos.get("detalles", [])
                if not fecha_imp or turno_imp not in ("mañana", "tarde") or not detalles_imp:
                    estado_texto.value = "El archivo no tiene la estructura esperada."
                    estado_texto.color = ROJO
                    page.update()
                    return
                try:
                    fecha_imp = date.fromisoformat(fecha_imp).isoformat()
                except ValueError:
                    estado_texto.value = "El archivo contiene una fecha inválida."
                    estado_texto.color = ROJO
                    page.update()
                    return

                existente = db.execute("""
                    SELECT id FROM cierres
                    WHERE tienda_id = ? AND fecha = ? AND turno = ?
                """, (tienda_principal, fecha_imp, turno_imp)).fetchone()

                def hacer_importacion(sobrescribir):
                    with _db_lock:
                        with db:
                            if existente and sobrescribir:
                                db.execute("DELETE FROM detalle_cierre WHERE cierre_id = ?", (existente[0],))
                                db.execute("DELETE FROM cierres WHERE id = ?", (existente[0],))
                            cursor = db.execute("""
                                INSERT INTO cierres (tienda_id, fecha, turno, estado)
                                VALUES (?, ?, ?, 'finalizado')
                            """, (tienda_principal, fecha_imp, turno_imp))
                            nuevo_cierre_id = cursor.lastrowid
                            for item in detalles_imp:
                                db.execute("""
                                    INSERT INTO detalle_cierre (
                                        cierre_id, producto_id, nombre_producto, precio, costo,
                                        inicio, entrada, baja, existencias, vendidos,
                                        baja_vencido, baja_danado, baja_perdido
                                    ) VALUES (?, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                                """, (
                                    nuevo_cierre_id,
                                    item.get("nombre_producto", ""),
                                    item.get("precio", 0),
                                    item.get("costo", 0),
                                    item.get("inicio", 0),
                                    item.get("entrada", 0),
                                    item.get("baja", 0),
                                    item.get("existencias", 0),
                                    item.get("vendidos", 0),
                                    item.get("baja_vencido", 0),
                                    item.get("baja_danado", 0),
                                    item.get("baja_perdido", 0),
                                ))
                    estado_texto.value = f"Cierre importado: {fecha_imp} · {turno_imp.capitalize()}."
                    estado_texto.color = VERDE
                    page.update()

                if existente:
                    def confirmar_sobrescribir(ev):
                        page.pop_dialog()
                        hacer_importacion(True)

                    def cancelar_importacion(ev):
                        page.pop_dialog()

                    dialogo = ft.AlertDialog(
                        modal=True,
                        title=ft.Text("Cierre existente"),
                        content=ft.Text(
                            f"Ya existe un cierre para {fecha_imp} · {turno_imp.capitalize()}. "
                            "¿Deseas sobrescribirlo con el archivo importado?"
                        ),
                        actions=[
                            ft.TextButton("Cancelar", on_click=cancelar_importacion),
                            ft.Button(content="Sobrescribir", on_click=confirmar_sobrescribir),
                        ],
                        actions_alignment=ft.MainAxisAlignment.END,
                    )
                    page.show_dialog(dialogo)
                else:
                    hacer_importacion(False)

            except json.JSONDecodeError:
                estado_texto.value = "El archivo no es un JSON válido."
                estado_texto.color = ROJO
                page.update()
            except Exception as ex:
                estado_texto.value = f"No se pudo importar: {ex}"
                estado_texto.color = ROJO
                page.update()

        def ejecutar_finalizacion(e=None):
            registros = obtener_detalles()
            errores = []
            if not registros:
                errores.append("No hay productos incluidos en el cierre.")
            if datos_invalidos:
                errores.append("Hay campos con valores no válidos o pendientes de corregir.")
            for registro in registros:
                (
                    detalle_id, producto_id, nombre_producto, precio, costo,
                    inicio, entrada, baja, existencias, vendidos,
                    baja_vencido, baja_danado, baja_perdido
                ) = registro
                if min(entrada, baja, existencias, baja_vencido, baja_danado, baja_perdido) < 0:
                    errores.append(f"{nombre_producto}: hay cantidades negativas.")
                    continue
                suma_motivos = baja_vencido + baja_danado + baja_perdido
                if not math.isclose(suma_motivos, baja, rel_tol=1e-9, abs_tol=1e-6):
                    errores.append(f"{nombre_producto}: los motivos no suman la baja total.")
                vendidos_n = inicio + entrada - baja - existencias
                if vendidos_n < -1e-6:
                    errores.append(f"{nombre_producto}: el final supera lo disponible.")
            if errores:
                page.pop_dialog()
                aviso = ft.AlertDialog(
                    modal=True,
                    title=ft.Text("Revisa el cierre"),
                    content=ft.Text("\n".join(errores[:6])),
                    actions=[ft.TextButton("Entendido", on_click=lambda ev: page.pop_dialog())],
                )
                page.show_dialog(aviso)
                page.update()
                return
            try:
                with _db_lock:
                    with db:
                        for registro in registros:
                            (
                                detalle_id, producto_id, nombre_producto, precio, costo,
                                inicio, entrada, baja, existencias, vendidos,
                                baja_vencido, baja_danado, baja_perdido
                            ) = registro
                            vendidos_n = inicio + entrada - baja - existencias
                            db.execute("UPDATE detalle_cierre SET vendidos = ? WHERE id = ?", (vendidos_n, detalle_id))
                            if producto_id is not None:
                                db.execute("""
                                    INSERT INTO existencias_tienda (tienda_id, producto_id, existencias)
                                    VALUES (?, ?, ?)
                                    ON CONFLICT(tienda_id, producto_id)
                                    DO UPDATE SET existencias = excluded.existencias
                                """, (tienda_principal, producto_id, existencias))
                        db.execute("UPDATE cierres SET estado = 'finalizado' WHERE id = ?", (cierre["id"],))
                cierre["finalizado"] = True
                page.pop_dialog()
                estado_texto.value = (
                    f"Cierre de {turno['valor']} finalizado. "
                    + ("Las existencias pasan al turno de la tarde."
                       if turno["valor"] == "mañana"
                       else "Las existencias quedan como inicio del próximo día.")
                )
                estado_texto.color = VERDE
                producto_abierto["id"] = None
                panel_resumen_previo.visible = False
                actualizar_tarjetas()
                mostrar_resumen_cierre()
                page.update()
            except Exception as ex:
                page.pop_dialog()
                estado_texto.value = f"No se pudo finalizar: {ex}"
                estado_texto.color = ROJO
                page.update()

        def confirmar_finalizar():
            if cierre["id"] is None or cierre["finalizado"]:
                return
            dialogo = ft.AlertDialog(
                modal=True,
                title=ft.Text(f"Finalizar cierre de {turno['valor']}"),
                content=ft.Text(
                    "¿Confirmas que deseas finalizar este turno? Las existencias finales "
                    "quedarán guardadas para "
                    + ("el cierre de la tarde." if turno["valor"] == "mañana"
                       else "el inicio del próximo día.")
                ),
                actions=[
                    ft.TextButton("Seguir revisando", on_click=lambda e: page.pop_dialog()),
                    ft.Button(content="Sí, finalizar", on_click=ejecutar_finalizacion),
                ],
                actions_alignment=ft.MainAxisAlignment.END,
            )
            page.show_dialog(dialogo)

        def abrir_cierre_desde_historial(fecha, turno_historial):
            fecha_cierre.value = fecha
            turno["valor"] = turno_historial
            actualizar_selector_turno()
            page.pop_dialog()
            cargar_cierre()

        def eliminar_cierre_historial(fecha, turno_historial):
            registro_estado = db.execute("""
                SELECT estado FROM cierres
                WHERE tienda_id = ? AND fecha = ? AND turno = ?
            """, (tienda_principal, fecha, turno_historial)).fetchone()
            if registro_estado is None:
                return
            if registro_estado[0] != "finalizado":
                aviso = ft.AlertDialog(
                    modal=True,
                    title=ft.Text("No se puede eliminar"),
                    content=ft.Text(
                        "Solo se pueden eliminar cierres finalizados. "
                        "Este cierre está abierto como borrador."
                    ),
                    actions=[ft.TextButton("Entendido", on_click=lambda ev: page.pop_dialog())],
                )
                page.show_dialog(aviso)
                page.update()
                return

            if turno_historial == "mañana":
                existe_tarde = db.execute("""
                    SELECT 1 FROM cierres WHERE tienda_id = ? AND fecha = ? AND turno = 'tarde'
                """, (tienda_principal, fecha)).fetchone()
                if existe_tarde:
                    aviso = ft.AlertDialog(
                        modal=True,
                        title=ft.Text("No se puede eliminar"),
                        content=ft.Text(
                            f"Existe un cierre de la tarde para el {fecha}. "
                            "Elimina primero el cierre de la tarde antes de "
                            "eliminar el de la mañana."
                        ),
                        actions=[ft.TextButton("Entendido", on_click=lambda ev: page.pop_dialog())],
                    )
                    page.show_dialog(aviso)
                    page.update()
                    return

            def confirmar_eliminar(ev):
                page.pop_dialog()
                try:
                    with _db_lock:
                        with db:
                            cierre_id = db.execute("""
                                SELECT id FROM cierres WHERE tienda_id = ? AND fecha = ? AND turno = ?
                            """, (tienda_principal, fecha, turno_historial)).fetchone()
                            if cierre_id:
                                db.execute("DELETE FROM detalle_cierre WHERE cierre_id = ?", (cierre_id[0],))
                                db.execute("DELETE FROM cierres WHERE id = ?", (cierre_id[0],))
                    page.pop_dialog()
                    mostrar_historial()
                    page.update()
                except Exception as ex:
                    page.pop_dialog()
                    aviso = ft.AlertDialog(
                        modal=True,
                        title=ft.Text("Error al eliminar"),
                        content=ft.Text(f"No se pudo eliminar el cierre: {ex}"),
                        actions=[ft.TextButton("Entendido", on_click=lambda ev: page.pop_dialog())],
                    )
                    page.show_dialog(aviso)
                    page.update()

            dialogo = ft.AlertDialog(
                modal=True,
                title=ft.Text("Eliminar cierre del historial"),
                content=ft.Text(
                    f"¿Deseas eliminar el cierre de {turno_historial.capitalize()} "
                    f"del {fecha}? Esta acción no se puede deshacer y los datos "
                    "del cierre se perderán permanentemente."
                ),
                actions=[
                    ft.TextButton("Cancelar", on_click=lambda ev: page.pop_dialog()),
                    ft.Button(content="Sí, eliminar", on_click=confirmar_eliminar),
                ],
                actions_alignment=ft.MainAxisAlignment.END,
            )
            page.show_dialog(dialogo)

        def mostrar_historial(e=None):
            registros = db.execute("""
                SELECT c.id, c.fecha, c.turno, c.estado, COUNT(d.id) AS cantidad_productos
                FROM cierres c
                LEFT JOIN detalle_cierre d ON d.cierre_id = c.id
                WHERE c.tienda_id = ?
                GROUP BY c.id, c.fecha, c.turno, c.estado
                ORDER BY c.fecha DESC, CASE c.turno WHEN 'tarde' THEN 0 ELSE 1 END
            """, (tienda_principal,)).fetchall()

            elementos = ft.Column(spacing=10, scroll=ft.ScrollMode.AUTO)

            if not registros:
                elementos.controls.append(
                    ft.Container(
                        content=ft.Text(
                            "Todavía no hay cierres registrados.",
                            color=GRIS,
                            text_align=ft.TextAlign.CENTER,
                            size=15,
                        ),
                        padding=25,
                        alignment=ft.Alignment.CENTER,
                    )
                )
            else:
                for cierre_id, fecha, turno_historial, estado, cantidad_productos in registros:
                    finalizado = estado == "finalizado"
                    texto_estado = "Finalizado" if finalizado else "Abierto"
                    color_estado = VERDE if finalizado else DORADO

                    botones_accion = [
                        ft.TextButton(
                            "Consultar",
                            on_click=(lambda ev, f=fecha, t=turno_historial: abrir_cierre_desde_historial(f, t)),
                        ),
                    ]
                    if finalizado:
                        botones_accion.append(
                            ft.IconButton(
                                icon=ft.Icons.SHARE,
                                icon_color=AZUL,
                                tooltip="Compartir cierre",
                                on_click=(lambda ev, f=fecha, t=turno_historial: exportar_cierre_json(f, t)),
                            )
                        )
                        botones_accion.append(
                            ft.IconButton(
                                icon=ft.Icons.DELETE_OUTLINE,
                                icon_color=ROJO,
                                tooltip="Eliminar cierre",
                                on_click=(lambda ev, f=fecha, t=turno_historial: eliminar_cierre_historial(f, t)),
                            )
                        )

                    elementos.controls.append(
                        ft.Container(
                            content=ft.Column(
                                controls=[
                                    ft.Text(
                                        f"{fecha} · {turno_historial.capitalize()}",
                                        size=15,
                                        weight=ft.FontWeight.BOLD,
                                        color=AZUL,
                                    ),
                                    ft.Text(
                                        f"{cantidad_productos} productos · {texto_estado}",
                                        size=12,
                                        color=color_estado,
                                    ),
                                    ft.Row(
                                        controls=botones_accion,
                                        spacing=4,
                                        wrap=True,
                                        alignment=ft.MainAxisAlignment.END,
                                    ),
                                ],
                                spacing=4,
                            ),
                            bgcolor=FONDO_TARJETA,
                            padding=12,
                            border_radius=16,
                            border=ft.Border.all(1, BORDE),
                        )
                    )

            dialogo_historial = ft.AlertDialog(
                modal=True,
                title=ft.Text("Historial de cierres", color=AZUL, weight=ft.FontWeight.BOLD),
                content=elementos,
                actions=[ft.TextButton("Cerrar", on_click=lambda ev: page.pop_dialog())],
                actions_alignment=ft.MainAxisAlignment.END,
            )
            page.show_dialog(dialogo_historial)

        boton_historial = ft.TextButton("Historial", icon=ft.Icons.HISTORY, on_click=mostrar_historial)
        boton_importar = ft.TextButton("Importar cierre", icon=ft.Icons.UPLOAD_FILE, on_click=importar_cierre_json)
        boton_exportar_ipv = ft.Button(
            content="Exportar IPV",
            icon=ft.Icons.TABLE_CHART,
            on_click=exportar_ipv_excel,
        )
        boton_cargar = ft.Button(content="Abrir cierre", on_click=cargar_cierre)

        actualizar_selector_turno()

        return ft.Column(
            controls=[
                ft.Container(
                    content=ft.Text("Cierres por turno", size=25, weight=ft.FontWeight.BOLD, color=AZUL),
                    padding=ft.Padding(left=20, right=20, top=20, bottom=5),
                ),
                ft.Container(
                    content=ft.Row(
                        controls=[
                            fecha_cierre,
                            ft.Row(controls=[boton_manana, boton_tarde], spacing=2),
                            boton_cargar,
                            boton_exportar_ipv,
                            boton_historial,
                            boton_importar,
                        ],
                        wrap=True,
                        vertical_alignment=ft.CrossAxisAlignment.CENTER,
                    ),
                    padding=ft.Padding(left=20, right=20, top=5, bottom=5),
                ),
                ft.Container(
                    content=estado_texto,
                    padding=ft.Padding(left=20, right=20, top=5, bottom=5),
                ),
                ft.Container(
                    content=lista_cierres,
                    padding=ft.Padding(left=20, right=20, top=5, bottom=10),
                    expand=True,
                ),
                ft.Container(
                    content=panel_resumen_previo,
                    padding=ft.Padding(left=20, right=20, top=5, bottom=5),
                ),
                ft.Container(
                    content=boton_finalizar,
                    padding=ft.Padding(left=20, right=20, top=5, bottom=15),
                    alignment=ft.Alignment.CENTER,
                ),
            ],
            spacing=5,
            scroll=ft.ScrollMode.AUTO,
            expand=True,
        )
        # ======================================
    # HERRAMIENTAS
    # ======================================

    def pantalla_herramientas():
        estado_respaldo = ft.Text(
            "Guarda una copia de los datos de Gestiova en otra ubicación.",
            size=13, color=GRIS, text_align=ft.TextAlign.CENTER,
        )

        async def crear_copia_seguridad(e):
            if not es_propietario():
                estado_respaldo.value = "Solo el propietario puede crear copias de seguridad."
                estado_respaldo.color = ROJO
                page.update()
                return
            try:
                nombre_archivo = "gestiova_respaldo_" + datetime.now().strftime("%Y-%m-%d_%H-%M-%S") + ".db"
                temp_path = os.path.join(tempfile.gettempdir(), "gestiova_temp_backup.db")
                with _db_lock:
                    db.commit()
                    conexion_respaldo = sqlite3.connect(temp_path)
                    try:
                        db.backup(conexion_respaldo)
                        comprobacion = conexion_respaldo.execute("PRAGMA integrity_check").fetchone()[0]
                    finally:
                        conexion_respaldo.close()
                if comprobacion != "ok":
                    raise RuntimeError("La copia se creó, pero no superó la comprobación de integridad.")
                with open(temp_path, "rb") as f:
                    src_bytes = f.read()
                ruta_destino = await selector_archivo.save_file(
                    dialog_title="Guardar copia de seguridad de Gestiova",
                    file_name=nombre_archivo,
                    file_type=ft.FilePickerFileType.CUSTOM,
                    allowed_extensions=["db"],
                    src_bytes=src_bytes,
                )
                try:
                    os.remove(temp_path)
                except OSError:
                    pass
                if not ruta_destino:
                    estado_respaldo.value = "Creación de copia cancelada."
                    estado_respaldo.color = GRIS
                    page.update()
                    return
                estado_respaldo.value = "Copia de seguridad creada y verificada correctamente:\n" + ruta_destino
                estado_respaldo.color = VERDE
            except Exception as ex:
                estado_respaldo.value = f"No se pudo crear la copia: {ex}"
                estado_respaldo.color = ROJO
            page.update()

        async def restaurar_copia_seguridad(e):
            if not es_propietario():
                estado_respaldo.value = "Solo el propietario puede restaurar copias de seguridad."
                estado_respaldo.color = ROJO
                page.update()
                return
            try:
                archivos = await selector_archivo.pick_files(
                    dialog_title="Seleccionar copia de seguridad de Gestiova",
                    allow_multiple=False,
                    file_type=ft.FilePickerFileType.CUSTOM,
                    allowed_extensions=["db"],
                )
                if not archivos:
                    estado_respaldo.value = "Restauración cancelada. No se seleccionó ningún archivo."
                    estado_respaldo.color = GRIS
                    page.update()
                    return
                ruta_seleccionada = archivos[0].path
                if not ruta_seleccionada or not os.path.isfile(ruta_seleccionada):
                    raise ValueError("No se pudo acceder al archivo seleccionado.")
                ruta_actual = db.execute("PRAGMA database_list").fetchone()[2]
                if (ruta_actual and os.path.normcase(os.path.abspath(ruta_seleccionada)) == os.path.normcase(os.path.abspath(ruta_actual))):
                    raise ValueError("Selecciona una copia de seguridad, no la base de datos que está usando Gestiova.")
                estado_respaldo.value = "Copia seleccionada. Esperando confirmación..."
                estado_respaldo.color = GRIS
                page.update()

                async def confirmar_restauracion(ev):
                    page.pop_dialog()
                    estado_respaldo.value = "Comprobando la copia y preparando la restauración..."
                    estado_respaldo.color = GRIS
                    page.update()
                    ruta_respaldo_previo = None
                    conexion_origen = None
                    try:
                        conexion_origen = sqlite3.connect(ruta_seleccionada, timeout=10)
                        integridad = conexion_origen.execute("PRAGMA integrity_check").fetchone()
                        if not integridad or integridad[0] != "ok":
                            raise ValueError("El archivo seleccionado está dañado o no supera la comprobación de integridad.")
                        tablas = {fila[0] for fila in conexion_origen.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
                        estructura_requerida = {
                            "productos": {"id", "nombre", "precio", "costo", "existencias", "activo", "orden"},
                            "tiendas": {"id", "nombre", "activo", "fecha_creacion"},
                            "existencias_tienda": {"id", "tienda_id", "producto_id", "existencias"},
                            "cierres": {"id", "tienda_id", "fecha", "turno", "estado", "fecha_creacion"},
                            "detalle_cierre": {"id", "cierre_id", "producto_id", "nombre_producto", "precio", "costo", "inicio", "entrada", "baja", "existencias", "vendidos", "baja_vencido", "baja_danado", "baja_perdido"},
                            "configuracion": {"clave", "valor"},
                            "gastos": {"id", "concepto", "importe", "moneda", "fecha", "categoria", "observaciones", "fecha_creacion"},
                        }
                        faltan_tablas = set(estructura_requerida) - tablas
                        if faltan_tablas:
                            raise ValueError("El archivo no parece una copia válida de Gestiova. Faltan tablas: " + ", ".join(sorted(faltan_tablas)))
                        for tabla, columnas_requeridas in estructura_requerida.items():
                            columnas = {fila[1] for fila in conexion_origen.execute(f'PRAGMA table_info("{tabla}")').fetchall()}
                            faltan_columnas = columnas_requeridas - columnas
                            if faltan_columnas:
                                raise ValueError(f"La tabla {tabla} no tiene la estructura esperada.")
                        errores_fk = conexion_origen.execute("PRAGMA foreign_key_check").fetchall()
                        if errores_fk:
                            raise ValueError("La copia contiene relaciones internas inconsistentes y no puede restaurarse.")
                        with _db_lock:
                            db.commit()
                            carpeta_db = os.path.dirname(os.path.abspath(ruta_actual)) if ruta_actual else os.getcwd()
                            nombre_previo = "gestiova_antes_de_restaurar_" + datetime.now().strftime("%Y-%m-%d_%H-%M-%S") + ".db"
                            ruta_respaldo_previo = os.path.join(carpeta_db, nombre_previo)
                            conexion_previa = sqlite3.connect(ruta_respaldo_previo)
                            try:
                                db.backup(conexion_previa)
                                integridad_previa = conexion_previa.execute("PRAGMA integrity_check").fetchone()[0]
                            finally:
                                conexion_previa.close()
                            if integridad_previa != "ok":
                                raise RuntimeError("No se pudo verificar la copia automática de seguridad. No se restauró nada.")
                            conexion_origen.backup(db)
                            db.commit()
                            db.execute("PRAGMA foreign_keys = ON")
                            integridad_final = db.execute("PRAGMA integrity_check").fetchone()[0]
                            errores_fk_finales = db.execute("PRAGMA foreign_key_check").fetchall()
                            if integridad_final != "ok" or errores_fk_finales:
                                raise RuntimeError("La comprobación posterior a la restauración no fue satisfactoria.")
                        estado_respaldo.value = (
                            "Copia restaurada correctamente. Cierra y vuelve a abrir "
                            "Gestiova para cargar todos los datos.\n"
                            "La base de datos que tenías antes quedó protegida en:\n"
                            + ruta_respaldo_previo
                        )
                        estado_respaldo.color = VERDE
                    except Exception as ex:
                        if ruta_respaldo_previo and os.path.isfile(ruta_respaldo_previo):
                            try:
                                conexion_seguridad = sqlite3.connect(ruta_respaldo_previo)
                                try:
                                    with _db_lock:
                                        conexion_seguridad.backup(db)
                                        db.commit()
                                        db.execute("PRAGMA foreign_keys = ON")
                                finally:
                                    conexion_seguridad.close()
                            except Exception as error_retorno:
                                estado_respaldo.value = (
                                    f"Error al restaurar: {ex}. Además, no se pudo "
                                    "recuperar automáticamente la base anterior: "
                                    f"{error_retorno}. Conserva este archivo: {ruta_respaldo_previo}"
                                )
                                estado_respaldo.color = ROJO
                                page.update()
                                if conexion_origen:
                                    conexion_origen.close()
                                return
                        estado_respaldo.value = f"No se restauró la copia: {ex}"
                        if ruta_respaldo_previo:
                            estado_respaldo.value += "\nLa copia automática de seguridad está en: " + ruta_respaldo_previo
                        estado_respaldo.color = ROJO
                    finally:
                        if conexion_origen:
                            conexion_origen.close()
                        page.update()

                dialogo_restaurar = ft.AlertDialog(
                    modal=True,
                    title=ft.Text("¿Restaurar esta copia de seguridad?"),
                    content=ft.Text(
                        "Los datos actuales de Gestiova serán sustituidos por los "
                        "de la copia seleccionada. Antes se guardará automáticamente "
                        "una copia de los datos actuales. Después de restaurar, "
                        "deberás cerrar y volver a abrir la aplicación."
                    ),
                    actions=[
                        ft.TextButton("Cancelar", on_click=lambda ev: page.pop_dialog()),
                        ft.Button(content="Sí, restaurar copia", on_click=confirmar_restauracion),
                    ],
                )
                page.show_dialog(dialogo_restaurar)
            except Exception as ex:
                estado_respaldo.value = f"No se pudo seleccionar la copia: {ex}"
                estado_respaldo.color = ROJO
                page.update()

        # CONTADOR
        DENOMINACIONES = {
            "CUP": [20000, 10000, 5000, 2000, 1000, 500, 200, 100, 50, 20, 10, 5, 3, 1],
            "USD": [100, 50, 20, 10, 5, 1],
            "EUR": [500, 200, 100, 50, 20, 10, 5],
        }

        def cargar_contador():
            guardado = obtener_configuracion("contador_efectivo")
            if not guardado:
                return {"CUP": {}, "USD": {}, "EUR": {}}
            try:
                datos = json.loads(guardado)
                for moneda in ("CUP", "USD", "EUR"):
                    datos.setdefault(moneda, {})
                return datos
            except Exception:
                return {"CUP": {}, "USD": {}, "EUR": {}}

        def guardar_contador(datos):
            guardar_configuracion("contador_efectivo", json.dumps(datos))

        contador_datos = cargar_contador()
        moneda_actual = {"valor": "CUP"}
        campo_cantidades = {}
        total_moneda_texto = ft.Text("0", size=22, weight=ft.FontWeight.BOLD, color=AZUL)
        lista_denominaciones = ft.Column(spacing=8)
        estado_contador = ft.Text("", size=12, color=GRIS)

        def recalcular_total():
            total = 0.0
            for den, campo in campo_cantidades.items():
                try:
                    cant = convertir_numero(campo.value or "0")
                    if cant < 0:
                        cant = 0
                    total += den * cant
                except (ValueError, TypeError):
                    pass
            total_moneda_texto.value = formato_numero(total)

        def actualizar_campo(den, campo):
            try:
                cant = convertir_numero(campo.value or "0")
                if cant < 0:
                    cant = 0
                contador_datos[moneda_actual["valor"]][str(den)] = cant
            except (ValueError, TypeError):
                contador_datos[moneda_actual["valor"]][str(den)] = 0
            guardar_contador(contador_datos)
            recalcular_total()
            page.update()

        def construir_denominaciones():
            lista_denominaciones.controls.clear()
            campo_cantidades.clear()
            moneda = moneda_actual["valor"]
            for den in DENOMINACIONES[moneda]:
                valor_guardado = contador_datos[moneda].get(str(den), 0)
                campo = ft.TextField(value=formato_numero(valor_guardado), keyboard_type=ft.KeyboardType.NUMBER, width=90, text_size=14, border_radius=12)
                campo_cantidades[den] = campo
                campo.on_change = lambda e, d=den, c=campo: actualizar_campo(d, c)
                lista_denominaciones.controls.append(
                    ft.Row(
                        controls=[
                            ft.Text(f"{formato_numero(den)} {moneda}", size=14, color=AZUL, width=120),
                            campo,
                            ft.Text("×", size=14, color=GRIS),
                            ft.Text(formato_numero(den), size=13, color=GRIS),
                        ],
                        spacing=6,
                        vertical_alignment=ft.CrossAxisAlignment.CENTER,
                    )
                )
            recalcular_total()

        def cambiar_moneda(e):
            moneda_actual["valor"] = selector_moneda.value or "CUP"
            construir_denominaciones()
            estado_contador.value = ""
            page.update()

        selector_moneda = ft.Dropdown(
            label="Moneda",
            value="CUP",
            width=140,
            options=[
                ft.dropdown.Option(key="CUP", text="CUP"),
                ft.dropdown.Option(key="USD", text="USD"),
                ft.dropdown.Option(key="EUR", text="EUR"),
            ],
        )
        selector_moneda.on_select = cambiar_moneda

        def limpiar_contador(e):
            moneda = moneda_actual["valor"]
            contador_datos[moneda] = {}
            guardar_contador(contador_datos)
            construir_denominaciones()
            estado_contador.value = f"Contador de {moneda} reiniciado."
            estado_contador.color = GRIS
            page.update()

        construir_denominaciones()

        contador_efectivo = ft.Column(
            controls=[
                ft.Text("Contador de efectivo", size=20, weight=ft.FontWeight.BOLD, color=AZUL),
                ft.Text("Introduce la cantidad de billetes o monedas por denominación. El total se calcula automáticamente y se guarda.", size=13, color=GRIS),
                ft.Row(controls=[selector_moneda, ft.TextButton("Limpiar moneda", on_click=limpiar_contador)], spacing=10, vertical_alignment=ft.CrossAxisAlignment.CENTER),
                lista_denominaciones,
                ft.Divider(height=1, color=BORDE),
                ft.Row(controls=[ft.Text("Total contado", size=14, color=GRIS), ft.Container(expand=True), total_moneda_texto]),
                estado_contador,
            ],
            spacing=10,
        )

        # CAMBIO
        entrada_precio = ft.TextField(label="Precio a pagar", keyboard_type=ft.KeyboardType.NUMBER, width=150, text_size=15, border_radius=14)
        entrada_pagado = ft.TextField(label="Importe pagado", keyboard_type=ft.KeyboardType.NUMBER, width=150, text_size=15, border_radius=14)
        cambio_texto = ft.Text("0", size=20, weight=ft.FontWeight.BOLD, color=VERDE)
        error_cambio = ft.Text("", size=12, color=ROJO)

        def calcular_cambio(e=None):
            try:
                precio = convertir_numero(entrada_precio.value or "0")
                pagado = convertir_numero(entrada_pagado.value or "0")
                if precio < 0 or pagado < 0:
                    raise ValueError
                cambio = pagado - precio
                if cambio < 0:
                    cambio_texto.value = "Falta " + formato_numero(abs(cambio))
                    cambio_texto.color = ROJO
                else:
                    cambio_texto.value = formato_numero(cambio)
                    cambio_texto.color = VERDE
                error_cambio.value = ""
            except (ValueError, TypeError):
                cambio_texto.value = "—"
                error_cambio.value = "Introduce números válidos y no negativos."
            page.update()

        entrada_precio.on_change = calcular_cambio
        entrada_pagado.on_change = calcular_cambio

        calculadora_cambio = ft.Column(
            controls=[
                ft.Text("Calculadora de cambio", size=20, weight=ft.FontWeight.BOLD, color=AZUL),
                ft.Text("Calcula cuánto debes entregar al cliente.", size=13, color=GRIS),
                ft.Row(controls=[entrada_precio, entrada_pagado], spacing=10),
                ft.Row(controls=[ft.Text("Cambio", size=14, color=GRIS), ft.Container(expand=True), cambio_texto]),
                error_cambio,
            ],
            spacing=10,
        )

        # MARGEN
        contenido_margen = None
        if es_propietario():
            entrada_costo = ft.TextField(label="Costo del producto", keyboard_type=ft.KeyboardType.NUMBER, width=150, text_size=15, border_radius=14)
            entrada_margen = ft.TextField(label="Margen deseado (%)", keyboard_type=ft.KeyboardType.NUMBER, width=150, text_size=15, border_radius=14)
            precio_sugerido = ft.Text("0", size=20, weight=ft.FontWeight.BOLD, color=AZUL)
            ganancia_sugerida = ft.Text("0", size=14, color=VERDE)
            error_margen = ft.Text("", size=12, color=ROJO)

            def calcular_margen(e=None):
                try:
                    costo = convertir_numero(entrada_costo.value or "0")
                    margen = convertir_numero(entrada_margen.value or "0")
                    if costo < 0 or margen < 0:
                        raise ValueError
                    precio = costo * (1 + margen / 100)
                    precio_sugerido.value = formato_numero(precio)
                    ganancia_sugerida.value = "Ganancia por unidad: " + formato_numero(precio - costo)
                    error_margen.value = ""
                except (ValueError, TypeError):
                    precio_sugerido.value = "—"
                    ganancia_sugerida.value = ""
                    error_margen.value = "Introduce números válidos y no negativos."
                page.update()

            entrada_costo.on_change = calcular_margen
            entrada_margen.on_change = calcular_margen

            contenido_margen = ft.Column(
                controls=[
                    ft.Text("Calculadora de precio y margen", size=20, weight=ft.FontWeight.BOLD, color=AZUL),
                    ft.Text("Solo propietario. Calcula el precio de venta a partir del costo y el margen deseado.", size=13, color=GRIS),
                    ft.Row(controls=[entrada_costo, entrada_margen], spacing=10),
                    ft.Row(controls=[ft.Text("Precio de venta sugerido", size=14, color=GRIS), ft.Container(expand=True), precio_sugerido]),
                    ganancia_sugerida,
                    error_margen,
                ],
                spacing=10,
            )

        # GASTOS
        contenido_gastos = None
        if es_propietario():
            gasto_concepto = ft.TextField(label="Concepto", width=260, text_size=15, border_radius=14)
            gasto_importe = ft.TextField(label="Importe", keyboard_type=ft.KeyboardType.NUMBER, width=140, text_size=15, border_radius=14)
            gasto_moneda = ft.Dropdown(label="Moneda", value="CUP", width=110, options=[ft.dropdown.Option(key=m, text=m) for m in ("CUP", "USD", "EUR")])
            gasto_fecha = ft.TextField(label="Fecha (AAAA-MM-DD)", value=date.today().isoformat(), width=160, text_size=15, border_radius=14)
            gasto_categoria = ft.Dropdown(label="Categoría", value="Otros", width=170, options=[ft.dropdown.Option(key=c, text=c) for c in CATEGORIAS_GASTO])
            gasto_observaciones = ft.TextField(label="Observaciones (opcional)", width=260, text_size=15, border_radius=14)
            gasto_error = ft.Text("", size=12, color=ROJO)
            lista_gastos = ft.Column(spacing=8)
            filtro_periodo = ft.Dropdown(
                label="Período", value="mes", width=150,
                options=[
                    ft.dropdown.Option(key="hoy", text="Hoy"),
                    ft.dropdown.Option(key="semana", text="Esta semana"),
                    ft.dropdown.Option(key="mes", text="Este mes"),
                    ft.dropdown.Option(key="personalizado", text="Personalizado"),
                ],
            )
            filtro_desde = ft.TextField(label="Desde (AAAA-MM-DD)", width=150, visible=False, text_size=15, border_radius=14)
            filtro_hasta = ft.TextField(label="Hasta (AAAA-MM-DD)", width=150, visible=False, text_size=15, border_radius=14)
            total_gastos_texto = ft.Text("", size=14, color=AZUL)

            def rango_fechas():
                periodo = filtro_periodo.value or "mes"
                hoy = date.today()
                if periodo == "hoy":
                    return hoy.isoformat(), hoy.isoformat()
                elif periodo == "semana":
                    inicio = hoy - timedelta(days=hoy.weekday())
                    return inicio.isoformat(), hoy.isoformat()
                elif periodo == "mes":
                    inicio = hoy.replace(day=1)
                    return inicio.isoformat(), hoy.isoformat()
                else:
                    return (filtro_desde.value or "").strip(), (filtro_hasta.value or "").strip()

            def actualizar_lista_gastos(e=None):
                desde, hasta = rango_fechas()
                if desde and hasta:
                    registros = db.execute("""
                        SELECT id, concepto, importe, moneda, fecha, categoria, observaciones
                        FROM gastos WHERE fecha >= ? AND fecha <= ?
                        ORDER BY fecha DESC, id DESC
                    """, (desde, hasta)).fetchall()
                else:
                    registros = db.execute("""
                        SELECT id, concepto, importe, moneda, fecha, categoria, observaciones
                        FROM gastos ORDER BY fecha DESC, id DESC LIMIT 200
                    """).fetchall()
                lista_gastos.controls.clear()
                totales = {"CUP": 0.0, "USD": 0.0, "EUR": 0.0}
                for gid, concepto, importe, moneda, fecha, categoria, observaciones in registros:
                    if moneda in totales:
                        totales[moneda] += importe

                    def eliminar_gasto(ev, gid=gid, concepto=concepto):
                        def confirmar(ev2):
                            page.pop_dialog()
                            with _db_lock:
                                with db:
                                    db.execute("DELETE FROM gastos WHERE id = ?", (gid,))
                            actualizar_lista_gastos()
                            page.update()
                        dlg = ft.AlertDialog(
                            modal=True,
                            title=ft.Text("Eliminar gasto"),
                            content=ft.Text(f"¿Eliminar el gasto «{concepto}»?"),
                            actions=[
                                ft.TextButton("Cancelar", on_click=lambda ev2: page.pop_dialog()),
                                ft.Button(content="Eliminar", on_click=confirmar),
                            ],
                        )
                        page.show_dialog(dlg)

                    lista_gastos.controls.append(
                        ft.Container(
                            content=ft.Row(
                                controls=[
                                    ft.Column(
                                        controls=[
                                            ft.Text(f"{concepto} · {categoria}", size=14, weight=ft.FontWeight.BOLD, color=AZUL),
                                            ft.Text(
                                                f"{fecha} · {formato_numero(importe)} {moneda}"
                                                + (f" · {observaciones}" if observaciones else ""),
                                                size=12, color=GRIS,
                                            ),
                                        ],
                                        spacing=3, expand=True,
                                    ),
                                    ft.IconButton(icon=ft.Icons.DELETE_OUTLINE, icon_color=ROJO, tooltip="Eliminar gasto", on_click=eliminar_gasto),
                                ],
                            ),
                            bgcolor=FONDO_TARJETA, padding=10, border_radius=14,
                            border=ft.Border.all(1, BORDE),
                        )
                    )
                totales_texto = "Totales: " + "  ·  ".join(f"{formato_numero(v)} {m}" for m, v in totales.items() if v > 0)
                total_gastos_texto.value = totales_texto if totales_texto != "Totales: " else "Sin gastos en el período."

            def guardar_gasto(e):
                try:
                    concepto = (gasto_concepto.value or "").strip()
                    if not concepto:
                        gasto_error.value = "Escribe el concepto."
                        page.update()
                        return
                    importe = convertir_numero(gasto_importe.value or "0")
                    if importe <= 0:
                        gasto_error.value = "El importe debe ser mayor que cero."
                        page.update()
                        return
                    fecha_texto = (gasto_fecha.value or "").strip()
                    try:
                        fecha_texto = date.fromisoformat(fecha_texto).isoformat()
                    except ValueError:
                        gasto_error.value = "Fecha no válida (AAAA-MM-DD)."
                        page.update()
                        return
                    moneda = gasto_moneda.value or "CUP"
                    categoria = gasto_categoria.value or "Otros"
                    observaciones = (gasto_observaciones.value or "").strip()
                    with _db_lock:
                        with db:
                            db.execute("""
                                INSERT INTO gastos (concepto, importe, moneda, fecha, categoria, observaciones)
                                VALUES (?, ?, ?, ?, ?, ?)
                            """, (concepto, importe, moneda, fecha_texto, categoria, observaciones))
                    gasto_concepto.value = ""
                    gasto_importe.value = ""
                    gasto_observaciones.value = ""
                    gasto_error.value = ""
                    actualizar_lista_gastos()
                    page.update()
                except (ValueError, TypeError):
                    gasto_error.value = "Importe no válido."
                    page.update()

            boton_guardar_gasto = ft.Button(content="Registrar gasto", on_click=guardar_gasto)

            def cambiar_periodo(e=None):
                personalizado = filtro_periodo.value == "personalizado"
                filtro_desde.visible = personalizado
                filtro_hasta.visible = personalizado
                actualizar_lista_gastos()
                page.update()

            filtro_periodo.on_select = cambiar_periodo
            filtro_desde.on_change = lambda e: actualizar_lista_gastos()
            filtro_hasta.on_change = lambda e: actualizar_lista_gastos()

            actualizar_lista_gastos()

            contenido_gastos = ft.Column(
                controls=[
                    ft.Text("Gastos", size=20, weight=ft.FontWeight.BOLD, color=AZUL),
                    ft.Text("Registra los gastos generales del negocio. Solo propietario.", size=13, color=GRIS),
                    ft.Row(controls=[gasto_concepto, gasto_importe, gasto_moneda], spacing=8, wrap=True),
                    ft.Row(controls=[gasto_fecha, gasto_categoria, boton_guardar_gasto], spacing=8, wrap=True),
                    gasto_observaciones,
                    gasto_error,
                    ft.Divider(height=1, color=BORDE),
                    ft.Row(controls=[filtro_periodo, filtro_desde, filtro_hasta], spacing=8, wrap=True),
                    total_gastos_texto,
                    lista_gastos,
                ],
                spacing=10,
            )

        # INFORMES
        contenido_informes = None
        if es_propietario():
            informe_periodo = ft.Dropdown(
                label="Período", value="mes", width=160,
                options=[
                    ft.dropdown.Option(key="hoy", text="Hoy"),
                    ft.dropdown.Option(key="semana", text="Esta semana"),
                    ft.dropdown.Option(key="mes", text="Este mes"),
                    ft.dropdown.Option(key="personalizado", text="Personalizado"),
                ],
            )
            informe_desde = ft.TextField(label="Desde (AAAA-MM-DD)", width=150, visible=False, text_size=15, border_radius=14)
            informe_hasta = ft.TextField(label="Hasta (AAAA-MM-DD)", width=150, visible=False, text_size=15, border_radius=14)
            resultado_informe = ft.Column(spacing=8)

            def rango_informe():
                periodo = informe_periodo.value or "mes"
                hoy = date.today()
                if periodo == "hoy":
                    return hoy.isoformat(), hoy.isoformat()
                elif periodo == "semana":
                    inicio = hoy - timedelta(days=hoy.weekday())
                    return inicio.isoformat(), hoy.isoformat()
                elif periodo == "mes":
                    inicio = hoy.replace(day=1)
                    return inicio.isoformat(), hoy.isoformat()
                else:
                    return (informe_desde.value or "").strip(), (informe_hasta.value or "").strip()

            def calcular_informe(e=None):
                desde, hasta = rango_informe()
                if not desde or not hasta:
                    resultado_informe.controls.clear()
                    resultado_informe.controls.append(ft.Text("Introduce un período válido.", color=ROJO, size=13))
                    page.update()
                    return

                ventas = db.execute("""
                    SELECT
                        COALESCE(SUM(d.vendidos * d.precio), 0),
                        COALESCE(SUM(d.vendidos * d.costo), 0),
                        COALESCE(SUM(d.baja * d.costo), 0)
                    FROM detalle_cierre d
                    JOIN cierres c ON c.id = d.cierre_id
                    WHERE c.tienda_id = ? AND c.estado = 'finalizado'
                      AND c.fecha >= ? AND c.fecha <= ?
                """, (tienda_principal, desde, hasta)).fetchone()
                ventas_totales, costo_vendido, costo_bajas = ventas
                ganancia_bruta = ventas_totales - costo_vendido

                gastos_por_moneda = db.execute("""
                    SELECT moneda, COALESCE(SUM(importe), 0) FROM gastos
                    WHERE fecha >= ? AND fecha <= ? GROUP BY moneda
                """, (desde, hasta)).fetchall()
                gastos_dict = {"CUP": 0.0, "USD": 0.0, "EUR": 0.0}
                for moneda, total in gastos_por_moneda:
                    if moneda in gastos_dict:
                        gastos_dict[moneda] = total

                gastos_cup = gastos_dict["CUP"]
                beneficio_neto_cup = ganancia_bruta - gastos_cup

                resultado_informe.controls.clear()
                resultado_informe.controls.extend([
                    ft.Text(f"Período: {desde} → {hasta}", size=13, color=GRIS),
                    ft.Container(
                        content=ft.Column(
                            controls=[
                                ft.Text("Ventas totales", size=13, color=GRIS),
                                ft.Text(formato_numero(ventas_totales), size=20, weight=ft.FontWeight.BOLD, color=AZUL),
                            ],
                            spacing=3,
                        ),
                        bgcolor="#E8ECF1", padding=12, border_radius=14,
                    ),
                    ft.Container(
                        content=ft.Column(
                            controls=[
                                ft.Text("Costo de mercancía vendida", size=13, color=GRIS),
                                ft.Text(formato_numero(costo_vendido), size=20, weight=ft.FontWeight.BOLD, color=AZUL),
                            ],
                            spacing=3,
                        ),
                        bgcolor="#E8ECF1", padding=12, border_radius=14,
                    ),
                    ft.Container(
                        content=ft.Column(
                            controls=[
                                ft.Text("Ganancia bruta", size=13, color=GRIS),
                                ft.Text(formato_numero(ganancia_bruta), size=22, weight=ft.FontWeight.BOLD, color=VERDE),
                                ft.Text("Ventas − costo de mercancía vendida.", size=11, color=GRIS),
                            ],
                            spacing=3,
                        ),
                        bgcolor="#E8ECF1", padding=12, border_radius=14,
                    ),
                    ft.Container(
                        content=ft.Column(
                            controls=[
                                ft.Text("Costo de bajas (informativo)", size=13, color=GRIS),
                                ft.Text(formato_numero(costo_bajas), size=18, weight=ft.FontWeight.BOLD, color=AZUL),
                            ],
                            spacing=3,
                        ),
                        bgcolor="#E8ECF1", padding=12, border_radius=14,
                    ),
                    ft.Text("Gastos generales por moneda", size=13, color=GRIS),
                    ft.Row(
                        controls=[ft.Text(f"{m}: {formato_numero(v)}", size=14, color=AZUL) for m, v in gastos_dict.items()],
                        spacing=15, wrap=True,
                    ),
                    ft.Container(
                        content=ft.Column(
                            controls=[
                                ft.Text("Beneficio neto estimado (CUP)", size=13, color=GRIS),
                                ft.Text(formato_numero(beneficio_neto_cup), size=22, weight=ft.FontWeight.BOLD, color=VERDE if beneficio_neto_cup >= 0 else ROJO),
                                ft.Text("Ganancia bruta − gastos en CUP. Los gastos en USD/EUR no se convierten automáticamente.", size=11, color=GRIS),
                            ],
                            spacing=3,
                        ),
                        bgcolor="#E8ECF1", padding=12, border_radius=14,
                    ),
                ])
                page.update()

            def cambiar_periodo_informe(e=None):
                personalizado = informe_periodo.value == "personalizado"
                informe_desde.visible = personalizado
                informe_hasta.visible = personalizado
                calcular_informe()
                page.update()

            informe_periodo.on_select = cambiar_periodo_informe
            informe_desde.on_change = lambda e: calcular_informe()
            informe_hasta.on_change = lambda e: calcular_informe()

            calcular_informe()

            contenido_informes = ft.Column(
                controls=[
                    ft.Text("Informes financieros", size=20, weight=ft.FontWeight.BOLD, color=AZUL),
                    ft.Text("Resumen económico del período. Solo propietario.", size=13, color=GRIS),
                    ft.Row(controls=[informe_periodo, informe_desde, informe_hasta], spacing=8, wrap=True),
                    resultado_informe,
                ],
                spacing=10,
            )

        # COPIA DE SEGURIDAD
        if es_propietario():
            contenido_seguridad = ft.Column(
                controls=[
                    ft.Icon(ft.Icons.SHIELD_OUTLINED, size=48, color=DORADO),
                    ft.Text("Copias de seguridad", size=20, weight=ft.FontWeight.BOLD, color=AZUL),
                    ft.Text(
                        "Protege los productos, existencias, cierres, costos y "
                        "configuración de Gestiova. Guarda la copia en una memoria "
                        "USB u otra ubicación distinta a la de la aplicación.",
                        size=14, color=GRIS, text_align=ft.TextAlign.CENTER,
                    ),
                    ft.Button(content="Crear copia de seguridad", icon=ft.Icons.BACKUP_OUTLINED, on_click=crear_copia_seguridad),
                    ft.Button(content="Restaurar copia de seguridad", icon=ft.Icons.RESTORE_OUTLINED, on_click=restaurar_copia_seguridad),
                    ft.Text(
                        "Al restaurar, Gestiova guardará primero una copia automática "
                        "de los datos actuales.",
                        size=12, color=GRIS, text_align=ft.TextAlign.CENTER,
                    ),
                    estado_respaldo,
                ],
                spacing=15,
                horizontal_alignment=ft.CrossAxisAlignment.CENTER,
                tight=True,
            )
        else:
            contenido_seguridad = ft.Column(
                controls=[
                    ft.Icon(ft.Icons.LOCK_OUTLINE, size=48, color=GRIS),
                    ft.Text("Función exclusiva del propietario", size=17, weight=ft.FontWeight.BOLD, color=AZUL),
                    ft.Text(
                        "Las copias contienen información confidencial del negocio, "
                        "incluidos costos y datos de seguridad.",
                        size=14, color=GRIS, text_align=ft.TextAlign.CENTER,
                    ),
                ],
                spacing=12,
                horizontal_alignment=ft.CrossAxisAlignment.CENTER,
                tight=True,
            )

        secciones = [
            ft.Container(content=contador_efectivo, bgcolor=FONDO_TARJETA, padding=20, border_radius=22, margin=ft.Margin(left=20, right=20, top=15, bottom=10), border=ft.Border.all(1, BORDE)),
            ft.Container(content=calculadora_cambio, bgcolor=FONDO_TARJETA, padding=20, border_radius=22, margin=ft.Margin(left=20, right=20, top=10, bottom=10), border=ft.Border.all(1, BORDE)),
        ]
        if contenido_margen is not None:
            secciones.append(ft.Container(content=contenido_margen, bgcolor=FONDO_TARJETA, padding=20, border_radius=22, margin=ft.Margin(left=20, right=20, top=10, bottom=10), border=ft.Border.all(1, BORDE)))
        if contenido_gastos is not None:
            secciones.append(ft.Container(content=contenido_gastos, bgcolor=FONDO_TARJETA, padding=20, border_radius=22, margin=ft.Margin(left=20, right=20, top=10, bottom=10), border=ft.Border.all(1, BORDE)))
        if contenido_informes is not None:
            secciones.append(ft.Container(content=contenido_informes, bgcolor=FONDO_TARJETA, padding=20, border_radius=22, margin=ft.Margin(left=20, right=20, top=10, bottom=10), border=ft.Border.all(1, BORDE)))
        secciones.append(ft.Container(content=contenido_seguridad, bgcolor=FONDO_TARJETA, padding=25, border_radius=22, margin=ft.Margin(left=20, right=20, top=10, bottom=20), border=ft.Border.all(1, BORDE)))

        return ft.Column(
            controls=[
                ft.Container(
                    content=ft.Row(
                        controls=[
                            ft.Text("Herramientas", size=25, weight=ft.FontWeight.BOLD, color=AZUL),
                            ft.Container(expand=True),
                            ft.TextButton(
                                "Volver a Ajustes",
                                on_click=lambda e: ir_a_ajustes(),
                            ),
                        ],
                    ),
                    padding=ft.Padding(left=20, right=20, top=20, bottom=5),
                ),
                *secciones,
            ],
            spacing=5,
            scroll=ft.ScrollMode.AUTO,
            expand=True,
        )

    # ======================================
    # AJUSTES
    # ======================================

    def ir_a_ajustes():
        contenido.content = pantalla_ajustes()
        page.update()

    def ir_a_herramientas():
        contenido.content = pantalla_herramientas()
        page.update()

    def ir_a_licencia():
        contenido.content = pantalla_licencia()
        page.update()

    def ir_a_info():
        contenido.content = pantalla_info()
        page.update()

    def ir_a_cambiar_pin():
        contenido.content = pantalla_cambiar_pin()
        page.update()

    def ir_a_inventario():
        contenido.content = pantalla_inventario()
        page.update()

    def ir_a_cierres():
        contenido.content = pantalla_cierres()
        page.update()

    def ir_a_inicio():
        contenido.content = pantalla_inicio()
        page.update()

    def cerrar_sesion():
        rol_actual["valor"] = None
        mostrar_acceso()

    def fila_ajuste(icono, titulo, descripcion, on_click):
        return ft.Container(
            content=ft.Row(
                controls=[
                    ft.Container(
                        content=ft.Icon(icono, size=22, color=AZUL),
                        width=44,
                        height=44,
                        bgcolor="#E8ECF1",
                        border_radius=14,
                        alignment=ft.Alignment.CENTER,
                    ),
                    ft.Column(
                        controls=[
                            ft.Text(titulo, size=17, weight=ft.FontWeight.BOLD, color=AZUL),
                            ft.Text(descripcion, size=13, color=GRIS, max_lines=2, overflow=ft.TextOverflow.ELLIPSIS),
                        ],
                        spacing=2,
                        expand=True,
                    ),
                    ft.Icon(ft.Icons.ARROW_FORWARD_IOS, size=17, color=GRIS),
                ],
                vertical_alignment=ft.CrossAxisAlignment.CENTER,
            ),
            bgcolor=FONDO_TARJETA,
            padding=16,
            border_radius=18,
            margin=ft.Margin(left=20, right=20, top=5, bottom=5),
            border=ft.Border.all(1, BORDE),
            on_click=on_click,
        )

    def pantalla_ajustes():
        return ft.Column(
            controls=[
                ft.Container(
                    content=ft.Text("Ajustes", size=25, weight=ft.FontWeight.BOLD, color=AZUL),
                    padding=ft.Padding(left=20, right=20, top=20, bottom=5),
                ),
                fila_ajuste(
                    ft.Icons.LOCK_RESET,
                    "Cambiar mi PIN",
                    "Actualiza tu PIN de acceso.",
                    ir_a_cambiar_pin,
                ),
                fila_ajuste(
                    ft.Icons.BUILD_OUTLINED,
                    "Herramientas",
                    "Contador de efectivo, calculadoras, gastos, informes y copias.",
                    ir_a_herramientas,
                ),
                fila_ajuste(
                    ft.Icons.VERIFIED_OUTLINED,
                    "Activar / Renovación de licencia",
                    "Estado de la licencia, pago y código de activación.",
                    ir_a_licencia,
                ),
                fila_ajuste(
                    ft.Icons.INFO_OUTLINE,
                    "Información de la aplicación",
                    "Versión, contacto del desarrollador y detalles.",
                    ir_a_info,
                ),
            ],
            spacing=5,
            scroll=ft.ScrollMode.AUTO,
            expand=True,
        )

    def pantalla_cambiar_pin():
        rol = rol_actual["valor"]
        titulo_rol = "Propietario" if rol == "propietario" else "Administrador"
        pin_actual = ft.TextField(label="PIN actual", password=True, keyboard_type=ft.KeyboardType.NUMBER, max_length=6, text_size=15, border_radius=14)
        pin_nuevo = ft.TextField(label="PIN nuevo", password=True, keyboard_type=ft.KeyboardType.NUMBER, max_length=6, text_size=15, border_radius=14)
        pin_confirmar = ft.TextField(label="Confirmar PIN nuevo", password=True, keyboard_type=ft.KeyboardType.NUMBER, max_length=6, text_size=15, border_radius=14)
        error = ft.Text("", size=13, color=ROJO)
        exito = ft.Text("", size=13, color=VERDE)

        def guardar_cambio(e):
            actual = pin_actual.value or ""
            nuevo = pin_nuevo.value or ""
            confirmar = pin_confirmar.value or ""
            if not re.fullmatch(r"[0-9]{4,6}", actual):
                error.value = "Introduce tu PIN actual."
                page.update()
                return
            if not comprobar_pin(rol, actual):
                error.value = "El PIN actual es incorrecto."
                page.update()
                return
            if not re.fullmatch(r"[0-9]{4,6}", nuevo):
                error.value = "El PIN nuevo debe tener entre 4 y 6 dígitos."
                page.update()
                return
            if nuevo != confirmar:
                error.value = "El PIN nuevo y su confirmación no coinciden."
                page.update()
                return
            if nuevo == actual:
                error.value = "El PIN nuevo debe ser diferente al actual."
                page.update()
                return
            guardar_pin(rol, nuevo)
            limpiar_intentos_pin(rol)
            pin_actual.value = ""
            pin_nuevo.value = ""
            pin_confirmar.value = ""
            error.value = ""
            exito.value = "PIN actualizado correctamente."
            page.update()

        return ft.Column(
            controls=[
                ft.Container(
                    content=ft.Row(
                        controls=[
                            ft.Text(f"Cambiar PIN · {titulo_rol}", size=22, weight=ft.FontWeight.BOLD, color=AZUL),
                            ft.Container(expand=True),
                            ft.TextButton("Volver a Ajustes", on_click=lambda e: ir_a_ajustes()),
                        ],
                    ),
                    padding=ft.Padding(left=20, right=20, top=20, bottom=5),
                ),
                ft.Container(
                    content=ft.Column(
                        controls=[
                            ft.Text(
                                "Introduce tu PIN actual y el nuevo PIN. El nuevo debe tener entre 4 y 6 dígitos.",
                                size=13, color=GRIS,
                            ),
                            pin_actual,
                            pin_nuevo,
                            pin_confirmar,
                            error,
                            exito,
                            ft.Button(content="Guardar nuevo PIN", icon=ft.Icons.LOCK_RESET, on_click=guardar_cambio),
                        ],
                        spacing=12,
                    ),
                    bgcolor=FONDO_TARJETA, padding=20, border_radius=22,
                    margin=ft.Margin(left=20, right=20, top=10, bottom=10),
                    border=ft.Border.all(1, BORDE),
                ),
            ],
            spacing=5,
            scroll=ft.ScrollMode.AUTO,
            expand=True,
        )

    def pantalla_licencia():
        permitido, motivo, tipo, info = acceso_permitido()
        licencia_valida = tipo == "licencia"
        expira = None
        if licencia_valida:
            _, _, _, expira = licencia_activa()

        aviso_copiado = ft.Text("", size=12, color=VERDE)

        def copiar_tarjeta(e):
            aviso_copiado.value = "Número de tarjeta copiado."
            page.update()

        def copiar_telefono(e):
            aviso_copiado.value = "Número de teléfono copiado."
            page.update()

        def copiar_codigo(e):
            aviso_copiado.value = "Código de dispositivo copiado."
            page.update()

        async def solicitar_activacion(e):
            await abrir_whatsapp()

        campo_codigo = ft.TextField(
            label="Código de activación recibido",
            multiline=False,
            text_size=15,
            bgcolor="#FFFFFF",
            border_radius=14,
        )
        mensaje = ft.Text("", size=13, color=GRIS)

        def activar(e):
            codigo = (campo_codigo.value or "").strip()
            if not codigo:
                mensaje.value = "Introduce el código de activación."
                mensaje.color = ROJO
                page.update()
                return
            ok, msg, expira_nueva = activar_licencia(codigo)
            mensaje.value = msg
            mensaje.color = VERDE if ok else ROJO
            if ok:
                mostrar_dialogo_activacion(expira_nueva)
            page.update()

        if licencia_valida:
            # Vista de licencia activa: sin campo de activación, con estado visible.
            fecha_txt = expira.isoformat() if expira else ""
            bloque_estado = ft.Container(
                content=ft.Column(
                    controls=[
                        ft.Icon(ft.Icons.VERIFIED, size=48, color=VERDE),
                        ft.Text("Licencia activa", size=22, weight=ft.FontWeight.BOLD, color=VERDE),
                        ft.Text(
                            f"Tu licencia está activa hasta el {fecha_txt}.",
                            size=15, color=AZUL,
                        ),
                        ft.Text(
                            "Ya puedes usar Gestiova sin restricciones.",
                            size=13, color=GRIS,
                        ),
                    ],
                    spacing=8,
                    horizontal_alignment=ft.CrossAxisAlignment.CENTER,
                ),
                bgcolor="#E7F0EA", padding=20, border_radius=18,
                border=ft.Border.all(1, "#BFD8C8"),
            )
            cuerpo = ft.Column(
                controls=[
                    ft.Text(f"Estado: licencia activa. Quedan {info} día(s).", size=16, weight=ft.FontWeight.BOLD, color=VERDE),
                    ft.Divider(),
                    bloque_estado,
                    ft.Text(
                        f"Contacto: {CONTACTO_NOMBRE} · {CONTACTO_TELEFONO}",
                        size=13, color=GRIS, text_align=ft.TextAlign.CENTER,
                    ),
                ],
                spacing=12,
            )
        else:
            if tipo == "prueba":
                estado = f"Período de prueba activo. Quedan {info:.1f} horas."
                color_estado = DORADO
            else:
                estado = motivo
                color_estado = ROJO

            cuerpo = ft.Column(
                controls=[
                    ft.Text(estado, size=16, weight=ft.FontWeight.BOLD, color=color_estado),
                    ft.Divider(),
                    ft.Text("Pasos para activar tu licencia", size=16, weight=ft.FontWeight.BOLD, color=AZUL),
                    ft.Text(
                        f"1. Transfiere {PRECIO_LICENCIA} a la tarjeta:\n"
                        f"   {TARJETA_PAGO}\n"
                        f"2. Haz una captura de la transferencia.\n"
                        f"3. Pulsa «Solicitar Activación» y envía la captura por WhatsApp.\n"
                        f"4. Cuando recibas el código de activación, pégalo abajo y pulsa «Activar licencia».",
                        size=14, color=GRIS,
                    ),
                    ft.Row(
                        controls=[
                            ft.Text(f"Tarjeta: {TARJETA_PAGO}", size=15, color=AZUL, selectable=True),
                            ft.IconButton(
                                icon=ft.Icons.COPY,
                                icon_size=20,
                                tooltip="Copiar tarjeta",
                                action=ft.CopyToClipboard(TARJETA_PAGO),
                                on_click=copiar_tarjeta,
                            ),
                        ],
                        spacing=6,
                        vertical_alignment=ft.CrossAxisAlignment.CENTER,
                    ),
                    ft.Row(
                        controls=[
                            ft.Text(f"Teléfono: {CONTACTO_TELEFONO}", size=15, color=AZUL, selectable=True),
                            ft.IconButton(
                                icon=ft.Icons.COPY,
                                icon_size=20,
                                tooltip="Copiar teléfono",
                                action=ft.CopyToClipboard(CONTACTO_TELEFONO),
                                on_click=copiar_telefono,
                            ),
                        ],
                        spacing=6,
                        vertical_alignment=ft.CrossAxisAlignment.CENTER,
                    ),
                    ft.Divider(),
                    ft.Text("Tu código de dispositivo:", size=14, color=GRIS),
                    ft.Row(
                        controls=[
                            ft.Container(
                                content=ft.Text(codigo_dispositivo, size=19, weight=ft.FontWeight.BOLD, color=DORADO),
                                bgcolor="#FBF4E6", padding=12, border_radius=14,
                                expand=True,
                            ),
                            ft.IconButton(
                                icon=ft.Icons.COPY,
                                icon_size=20,
                                tooltip="Copiar código",
                                action=ft.CopyToClipboard(codigo_dispositivo),
                                on_click=copiar_codigo,
                            ),
                        ],
                        spacing=6,
                        vertical_alignment=ft.CrossAxisAlignment.CENTER,
                    ),
                    aviso_copiado,
                    ft.Button(
                        content="Solicitar Activación",
                        icon=ft.Icons.SEND,
                        on_click=solicitar_activacion,
                    ),
                    ft.Divider(),
                    ft.Text("Introduce el código recibido:", size=14, color=GRIS),
                    campo_codigo,
                    mensaje,
                    ft.Button(content="Activar licencia", icon=ft.Icons.VERIFIED, on_click=activar),
                ],
                spacing=10,
            )

        return ft.Column(
            controls=[
                ft.Container(
                    content=ft.Row(
                        controls=[
                            ft.Text("Licencia", size=25, weight=ft.FontWeight.BOLD, color=AZUL),
                            ft.Container(expand=True),
                            ft.TextButton("Volver a Ajustes", on_click=lambda e: ir_a_ajustes()),
                        ],
                    ),
                    padding=ft.Padding(left=20, right=20, top=20, bottom=5),
                ),
                ft.Container(
                    content=cuerpo,
                    bgcolor=FONDO_TARJETA, padding=20, border_radius=22,
                    margin=ft.Margin(left=20, right=20, top=10, bottom=10),
                    border=ft.Border.all(1, BORDE),
                ),
            ],
            spacing=5,
            scroll=ft.ScrollMode.AUTO,
            expand=True,
        )

    def pantalla_info():
        return ft.Column(
            controls=[
                ft.Container(
                    content=ft.Row(
                        controls=[
                            ft.Text("Información", size=25, weight=ft.FontWeight.BOLD, color=AZUL),
                            ft.Container(expand=True),
                            ft.TextButton("Volver a Ajustes", on_click=lambda e: ir_a_ajustes()),
                        ],
                    ),
                    padding=ft.Padding(left=20, right=20, top=20, bottom=5),
                ),
                ft.Container(
                    content=ft.Column(
                        controls=[
                            ft.Text("Gestiova", size=22, weight=ft.FontWeight.BOLD, color=AZUL),
                            ft.Text("Gestión inteligente para tu negocio.", size=14, color=GRIS),
                            ft.Divider(),
                            ft.Text(f"Desarrollador: {CONTACTO_NOMBRE}", size=15, color=AZUL),
                            ft.Text(f"Teléfono: {CONTACTO_TELEFONO}", size=15, color=AZUL),
                            ft.Text(f"Precio de licencia: {PRECIO_LICENCIA}", size=15, color=AZUL),
                            ft.Text(f"Tarjeta: {TARJETA_PAGO}", size=15, color=AZUL),
                            ft.Divider(),
                            ft.Text(
                                "Los datos se guardan localmente en tu dispositivo. "
                                "Usa las copias de seguridad para protegerlos.",
                                size=13, color=GRIS,
                            ),
                        ],
                        spacing=10,
                    ),
                    bgcolor=FONDO_TARJETA, padding=20, border_radius=22,
                    margin=ft.Margin(left=20, right=20, top=10, bottom=10),
                    border=ft.Border.all(1, BORDE),
                ),
            ],
            spacing=5,
            scroll=ft.ScrollMode.AUTO,
            expand=True,
        )

    # ======================================
    # NAVEGACIÓN PRINCIPAL
    # ======================================

    def iniciar_aplicacion():
        page.navigation_bar = ft.NavigationBar(
            selected_index=0,
            destinations=[
                ft.NavigationBarDestination(icon=ft.Icons.HOME_OUTLINED, selected_icon=ft.Icons.HOME, label="Inicio"),
                ft.NavigationBarDestination(icon=ft.Icons.INVENTORY_2_OUTLINED, selected_icon=ft.Icons.INVENTORY_2, label="Inventario"),
                ft.NavigationBarDestination(icon=ft.Icons.ASSIGNMENT_OUTLINED, selected_icon=ft.Icons.ASSIGNMENT, label="Cierres"),
                ft.NavigationBarDestination(icon=ft.Icons.SETTINGS_OUTLINED, selected_icon=ft.Icons.SETTINGS, label="Ajustes"),
            ],
            on_change=lambda e: cambiar_pestana(e),
        )
        contenido.content = pantalla_inicio()
        page.update()

    def cambiar_pestana(e):
        indice = e.control.selected_index
        if indice == 0:
            contenido.content = pantalla_inicio()
        elif indice == 1:
            contenido.content = pantalla_inventario()
        elif indice == 2:
            contenido.content = pantalla_cierres()
        elif indice == 3:
            contenido.content = pantalla_ajustes()
        page.update()

    page.add(contenido)
    mostrar_acceso()


if __name__ == "__main__":
    ft.run(main)
