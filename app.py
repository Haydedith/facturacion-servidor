"""
Mesa de Facturación Tándem — servidor (backend)
------------------------------------------------
Recibe las solicitudes del portal, las guarda en Supabase y envía el correo con adjuntos por Brevo.

Configuración: todo se define en Render → Environment (nunca en este archivo).
  Obligatorias : SUPABASE_URL, SUPABASE_KEY (clave service_role), BREVO_API_KEY
  Inicio de sesión (Etapa 3):
    AUTH_SECRET       texto largo y secreto (mínimo 32 caracteres) para firmar las sesiones
    ADMIN_EMAILS      correos de administradores, separados por coma (por defecto hparaguay@tandem.pe)
    AUTH_OBLIGATORIA  "true" = nadie entra sin iniciar sesión; "false" = modo de transición
    SESION_HORAS      duración de la sesión (por defecto 8)
  Conexión con SAP (Etapa 2):
    SAP_AGENT_KEY     llave secreta (mínimo 32 caracteres) que usa el script de SAP de la administradora
  Facturación de intereses: tablas intereses_empresas e intereses_pedidos (ACTUALIZAR_SUPABASE_intereses.sql)
  Opcionales   : SENDER_EMAIL, NOTIFY_EMAIL (puede ser varios, separados por coma), ALLOWED_ORIGINS
"""
import base64
import hashlib
import hmac
import html
import json
import logging
import os
import re
import secrets
import time
import unicodedata
from datetime import datetime, timedelta, timezone
from functools import wraps

import requests
from flask import Flask, g, jsonify, request
from flask_cors import CORS
from itsdangerous import BadSignature, URLSafeTimedSerializer
from werkzeug.exceptions import HTTPException

# ─── CONFIGURACIÓN ───────────────────────────────────────────────────────────
BREVO_API_KEY = os.getenv('BREVO_API_KEY', '')
SENDER_EMAIL = os.getenv('SENDER_EMAIL', 'hparaguay@tandem.pe')
SENDER_NAME = 'Mesa de Facturación Tándem'
NOTIFY_EMAIL = os.getenv('NOTIFY_EMAIL', 'hparaguay@tandem.pe')

SUPABASE_URL = os.getenv('SUPABASE_URL', '').rstrip('/')
SUPABASE_KEY = os.getenv('SUPABASE_KEY', '')
SUPABASE_TABLE = 'solicitudes'

# Solo este sitio puede usar el servidor desde un navegador (se pueden poner varios separados por coma).
ALLOWED_ORIGINS = [o.strip() for o in os.getenv('ALLOWED_ORIGINS', 'https://haydedith.github.io').split(',') if o.strip()]

# Inicio de sesión por código enviado al correo
AUTH_SECRET = os.getenv('AUTH_SECRET', '')
AUTH_OBLIGATORIA = os.getenv('AUTH_OBLIGATORIA', 'false').strip().lower() in ('1', 'true', 'si', 'sí', 'yes')
ADMIN_EMAILS = {e.strip().lower() for e in os.getenv('ADMIN_EMAILS', 'hparaguay@tandem.pe').split(',') if e.strip()}
try:
    SESION_HORAS = float(os.getenv('SESION_HORAS', '8'))
except ValueError:
    SESION_HORAS = 8.0
CODIGO_MINUTOS = 10        # el código vence a los 10 minutos
MAX_INTENTOS = 5           # intentos por código antes de invalidarlo
MAX_CODIGOS_15MIN = 3      # códigos que se pueden pedir por correo en 15 minutos
EMAIL_RE = re.compile(r'^[^@\s]+@[^@\s]+\.[^@\s]+$')
# Valores de respaldo: se usan solo mientras en Supabase no existan la tabla tipos_documento ni la columna empresas.sociedad
TIPOS_DOC = ('Factura', 'Nota de Crédito', 'Nota de Débito', 'Boleta')
SOCIEDADES = ('Panorama Outsourcing', 'Sinercorp', 'Panorama Staff', 'Tándem')
EMPRESA_SOCIEDAD_DEFECTO = {'P. Outsourcing': 'Panorama Outsourcing', 'P. Staff': 'Panorama Staff', 'Sinercorp': 'Sinercorp', 'Tándem': 'Tándem'}
SKIP_VAL_DEFECTO = ('SD FMRETAIL', 'TIC')   # solicitantes que omiten la validación del nombre del cliente (si no existe la columna)

ESTADOS_VALIDOS = ('Pendiente', 'Facturado', 'Enviado')

# ─── CONEXIÓN CON SAP (el script corre en el computador de la administradora) ───
SAP_AGENT_KEY = os.getenv('SAP_AGENT_KEY', '')
LINEAS_TABLE = 'solicitud_lineas'
MAX_LINEAS = 10
RETENCION_DIAS_LINEAS = 30             # el detalle de las líneas se borra 30 días después de crear el pedido en SAP
FACTURA_NUM_RE = re.compile(r'^[A-Z0-9][A-Z0-9\-/]{2,29}$')   # n.º de factura que anota la administradora (ej. F001-00001234)
PEDIDO_RE = re.compile(r'^\d{5,12}$')   # n.º de pedido SAP: solo dígitos (hoy facturas 3xxxxx, notas de crédito 6xxxxx)
FACTURA_SD_RE = re.compile(r'^9\d{6,11}$')  # factura SD (empieza con 9)
RESULTADOS_SAP = ('Creado', 'Error', 'Manual')
SOL_ID_RE = re.compile(r'^SOL-[A-Z0-9]{4,20}$')
EXT_PERMITIDAS = ('.pdf', '.xlsx', '.xls')
MAX_ARCHIVOS = 20                        # varios archivos del mismo tipo (p. ej. una HES por línea) más los demás documentos
MAX_BYTES_ARCHIVO = 15 * 1024 * 1024     # máximo por archivo (igual que el portal)
MAX_BYTES_TOTAL = 15 * 1024 * 1024       # entre todos los adjuntos. Brevo admite 20 MB por correo ya codificado (base64 ≈ +33 %): ~14 MB reales es lo seguro

app = Flask(__name__)
app.config['MAX_CONTENT_LENGTH'] = 30 * 1024 * 1024
CORS(app, origins=ALLOWED_ORIGINS)
logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
log = app.logger


# ─── UTILIDADES ──────────────────────────────────────────────────────────────
def ahora():
    return datetime.now(timezone.utc).isoformat()


def sb_configurado():
    return bool(SUPABASE_URL and SUPABASE_KEY)


def sb_headers(extra=None):
    h = {'apikey': SUPABASE_KEY, 'Authorization': f'Bearer {SUPABASE_KEY}', 'Content-Type': 'application/json'}
    if extra:
        h.update(extra)
    return h


def limpiar(valor, maximo=500):
    """Texto simple: sin saltos de línea raros, recortado."""
    s = '' if valor is None else str(valor)
    s = re.sub(r'[\r\n\t]+', ' ', s).strip()
    return s[:maximo]


def nombre_seguro(nombre):
    """Evita rutas, caracteres raros y nombres larguísimos en los adjuntos."""
    n = os.path.basename(str(nombre or 'documento').replace('\\', '/'))
    n = re.sub(r'[^\w.\-() ]', '_', n, flags=re.UNICODE).strip(' .')
    return (n[:120] or 'documento')


def firma_valida(ext, contenido):
    """Comprueba que el archivo realmente sea de ese tipo (no solo que lo diga el nombre)."""
    if ext == '.pdf':
        return contenido[:5] == b'%PDF-'
    if ext in ('.xlsx', '.xls'):
        return contenido[:2] == b'PK' or contenido[:4] == b'\xd0\xcf\x11\xe0'
    return False


def a_monto(valor):
    """Convierte a número con 2 decimales; si no es un número razonable devuelve None."""
    try:
        n = float(valor)
    except (TypeError, ValueError):
        return None
    if n != n or n < 0 or n > 1e10:
        return None
    return round(n, 2)


def texto_mat(valor):
    """El MAT puede venir como texto o como número (164, 164.0): siempre se devuelve como texto limpio."""
    if valor is None or isinstance(valor, bool):
        return ''
    if isinstance(valor, float) and valor.is_integer():
        valor = int(valor)
    return str(valor).strip()[:60]


def a_moneda(valor):
    t = str(valor or '').strip().upper()
    return t if t in ('PEN', 'USD') else None


def a_numero(valor, maximo=1e10, decimales=4):
    """Número no negativo y razonable, o None."""
    try:
        n = float(valor)
    except (TypeError, ValueError):
        return None
    if n != n or n < 0 or n > maximo:
        return None
    return round(n, decimales)


CORREO_RE = re.compile(r'^[^\s@;,]+@[^\s@;,]+\.[^\s@;,]{2,}$')


def correos_validos(valor, maximo=10):
    """Correos en copia que indica el solicitante: separados por coma, punto y coma o espacio. Se descartan los que no parecen correo."""
    vistos, salida = set(), []
    for x in re.split(r'[\s,;]+', str(valor or '')):
        x = x.strip().lower()
        if x and len(x) <= 120 and CORREO_RE.match(x) and x not in vistos:
            vistos.add(x); salida.append(x)
    return '; '.join(salida[:maximo])


def limpiar_lineas(valor):
    """Líneas de la plantilla que leyó el portal. Devuelve una lista limpia (máximo MAX_LINEAS); lo inválido se descarta."""
    if not isinstance(valor, list):
        return []
    salida = []
    for x in valor[:MAX_LINEAS]:
        if not isinstance(x, dict):
            continue
        cantidad = a_numero(x.get('cantidad'), 1e7, 3)
        precio = a_numero(x.get('precio', x.get('precio_unit')), 1e9, 4)
        if not cantidad or precio is None:
            continue
        salida.append({'linea': len(salida) + 1, 'cantidad': cantidad,
                       'glosa': limpiar(x.get('glosa'), 40), 'glosa2': limpiar(x.get('glosa2'), 35),
                       'moneda': a_moneda(x.get('moneda')) or 'PEN', 'precio_unit': precio,
                       'subtotal': a_numero(x.get('subtotal'), 1e10, 2),
                       'engagement': limpiar(x.get('eng', x.get('engagement')), 60), 'cebe': limpiar(x.get('cebe'), 20)})
    return salida


def lineas_con_mas_de_2_decimales(valor):
    """SAP solo acepta 2 decimales en importes. Devuelve los N.º de línea cuyo precio unitario o subtotal traen más."""
    malas = []
    if not isinstance(valor, list):
        return malas
    for i, x in enumerate(valor[:MAX_LINEAS], 1):
        if not isinstance(x, dict):
            continue
        for campo in ('precio', 'precio_unit', 'subtotal'):
            try:
                n = float(x.get(campo))
            except (TypeError, ValueError):
                continue
            if n == n and abs(n * 100 - round(n * 100)) > 1e-6:
                malas.append(i); break
    return malas


def normalizar_doc(valor):
    """N.º de documento SAP sin espacios ni ceros iniciales (SAP muestra 0093641620; se escribe 93641620)."""
    return re.sub(r'\s', '', str(valor or '')).lstrip('0')


def error(mensaje, codigo):
    return jsonify({'ok': False, 'error': mensaje}), codigo


# ─── INICIO DE SESIÓN: códigos por correo y sesiones firmadas ────────────────
def es_si(valor):
    """La base guarda 'Si'/'No' (texto) o true/false: se aceptan ambos."""
    return str(valor).strip().lower() in ('si', 'sí', 'true', '1', 'yes', 'x')


def parse_ts(texto):
    """Convierte fechas de Supabase (con o sin fracciones/zonas) en datetime con zona UTC."""
    m = re.match(r'^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2}):(\d{2})(?:\.(\d+))?(Z|[+-]\d{2}(?::?\d{2})?)?$',
                 str(texto or '').strip())
    if not m:
        raise ValueError('fecha inválida')
    y, mo, d, h, mi, se, frac, zona = m.groups()
    micro = int((frac or '0')[:6].ljust(6, '0'))
    dt = datetime(int(y), int(mo), int(d), int(h), int(mi), int(se), micro, tzinfo=timezone.utc)
    if zona and zona != 'Z':
        signo = 1 if zona[0] == '+' else -1
        hh = int(zona[1:3])
        mm = int(zona[4:6] if ':' in zona else zona[3:5] or 0)
        dt = dt - signo * timedelta(hours=hh, minutes=mm)
    return dt


def ip_cliente():
    return (request.headers.get('X-Forwarded-For', '').split(',')[0].strip() or request.remote_addr or 'desconocida')


_limites = {}


def dentro_del_limite(clave, maximo, ventana_s):
    """Límite simple en memoria: máximo N intentos por ventana de tiempo."""
    t = time.time()
    lista = [x for x in _limites.get(clave, []) if t - x < ventana_s]
    if len(lista) >= maximo:
        _limites[clave] = lista
        return False
    lista.append(t)
    _limites[clave] = lista
    if len(_limites) > 5000:  # limpieza para no crecer sin fin
        for k in [k for k, v in _limites.items() if not v or t - v[-1] > 3600]:
            _limites.pop(k, None)
    return True


def auth_configurada():
    return len(AUTH_SECRET) >= 32


def _serializador():
    return URLSafeTimedSerializer(AUTH_SECRET, salt='mesa-facturacion-sesion')


def hash_codigo(correo, codigo):
    return hmac.new(AUTH_SECRET.encode(), f'{correo}:{codigo}'.encode(), hashlib.sha256).hexdigest()


_cache_solicitantes = {'t': 0.0, 'datos': []}


def solicitantes_activos():
    """Lista de usuarios (se guarda 60 s en memoria para no consultar Supabase en cada petición).
    Columnas opcionales de la tabla solicitantes: rol ('admin') y omitir_validacion_cliente ('Si'/'No')."""
    if time.time() - _cache_solicitantes['t'] < 60 and _cache_solicitantes['datos']:
        return _cache_solicitantes['datos']
    filas, usadas = consulta_con_opcionales('solicitantes', {'limit': 1000}, 'nombre,activo,correo',
                                            [('rol',), ('omitir_validacion_cliente',)])
    hay_omitir = 'omitir_validacion_cliente' in usadas
    datos = []
    for x in filas:
        nombre = x.get('nombre') or ''
        datos.append({'nombre': nombre, 'correo': (x.get('correo') or '').strip().lower(), 'activo': es_si(x.get('activo')),
                      'rol': str(x.get('rol') or '').strip().lower(),
                      'omitir': es_si(x.get('omitir_validacion_cliente')) if hay_omitir else nombre in SKIP_VAL_DEFECTO})
    _cache_solicitantes.update({'t': time.time(), 'datos': datos})
    return datos


ROLES_VISOR = ('visor', 'visualizador', 'lector')   # valores de la columna «rol» de la tabla solicitantes


def buscar_usuario(correo):
    """Usuario activo con ese correo (sin distinguir mayúsculas) o None. Es administradora si su correo está en
    ADMIN_EMAILS (Render) o si su rol en la tabla solicitantes es 'admin'."""
    correo = (correo or '').strip().lower()
    for u in solicitantes_activos():
        if u['activo'] and u['correo'] == correo:
            admin = correo in ADMIN_EMAILS or u['rol'] == 'admin'
            # Visualizador: ve todo el Panel y el Monitoreo igual que la administradora, pero no puede cambiar nada.
            visor = (not admin) and u['rol'] in ROLES_VISOR
            return {'nombre': u['nombre'], 'correo': u['correo'], 'admin': admin, 'visor': visor,
                    'omitir': bool(u['omitir'])}
    return None


def protegido(solo_admin=False):
    """Protege una ruta. Con AUTH_OBLIGATORIA=true exige sesión; en modo transición deja pasar sin sesión
    (como antes), pero si llega una sesión la valida y la usa."""
    def deco(fn):
        @wraps(fn)
        def envoltura(*args, **kwargs):
            g.usuario = None
            cab = request.headers.get('Authorization', '')
            token = cab[7:].strip() if cab.lower().startswith('bearer ') else ''
            if token:
                if not auth_configurada():
                    log.error('Llegó una sesión pero falta AUTH_SECRET (mínimo 32 caracteres) en Render → Environment')
                    return error('El inicio de sesión no está configurado en el servidor.', 503)
                try:
                    datos = _serializador().loads(token, max_age=int(SESION_HORAS * 3600))
                except BadSignature:
                    return error('Tu sesión venció. Ingresa de nuevo.', 401)
                try:
                    usuario = buscar_usuario(datos.get('c'))
                except Exception as ex:
                    log.error('No se pudo validar la sesión: %s', ex)
                    return error('No se pudo validar tu sesión. Intenta de nuevo en un momento.', 502)
                if not usuario:
                    return error('Tu sesión venció. Ingresa de nuevo.', 401)
                g.usuario = usuario
            elif AUTH_OBLIGATORIA:
                return error('Debes iniciar sesión.', 401)
            if solo_admin and g.usuario is not None and not g.usuario['admin']:
                return error('No tienes permiso para esta acción.', 403)
            return fn(*args, **kwargs)
        return envoltura
    return deco


def enviar_correo_brevo(destino, asunto, html_cuerpo):
    r = requests.post('https://api.brevo.com/v3/smtp/email',
                      headers={'api-key': BREVO_API_KEY, 'Content-Type': 'application/json', 'Accept': 'application/json'},
                      json={'sender': {'name': SENDER_NAME, 'email': SENDER_EMAIL}, 'to': [{'email': destino}],
                            'subject': asunto, 'htmlContent': html_cuerpo}, timeout=30)
    if r.status_code not in (200, 201):
        raise RuntimeError(f'Brevo respondió {r.status_code}: {r.text[:200]}')


def tipo_clave_supabase():
    """Dice qué clase de clave hay en SUPABASE_KEY (sin mostrarla): conviene service_role o secret."""
    k = SUPABASE_KEY
    if k.startswith('sb_secret_'):
        return 'secret'
    if k.startswith('sb_publishable_'):
        return 'publishable (anon)'
    partes = k.split('.')
    if len(partes) == 3:
        try:
            carga = partes[1] + '=' * (-len(partes[1]) % 4)
            return json.loads(base64.urlsafe_b64decode(carga)).get('role', 'desconocida')
        except Exception:
            return 'desconocida'
    return 'desconocida'


@app.route('/auth/solicitar', methods=['POST'])
def auth_solicitar():
    """Paso 1: la persona escribe su correo y se le envía un código de 6 dígitos."""
    if not (auth_configurada() and sb_configurado() and BREVO_API_KEY):
        log.error('Inicio de sesión sin configurar: faltan AUTH_SECRET (32+ caracteres), SUPABASE_* o BREVO_API_KEY')
        return error('El inicio de sesión aún no está configurado. Avisa a la administradora.', 503)
    if not dentro_del_limite(f'sol:{ip_cliente()}', 10, 600):
        return error('Demasiados intentos. Espera unos minutos e intenta de nuevo.', 429)
    datos = request.get_json(silent=True) or {}
    correo = limpiar(datos.get('correo'), 120).lower()
    if not EMAIL_RE.match(correo):
        return error('Escribe un correo válido.', 400)
    mensaje = 'Si el correo está registrado, te enviamos un código. Revisa tu bandeja de entrada y el correo no deseado.'

    try:
        usuario = buscar_usuario(correo)
    except Exception as ex:
        log.error('Login: no se pudo leer solicitantes: %s', ex)
        return error('No se pudo conectar con el sistema. Intenta de nuevo en un minuto.', 502)
    if not usuario:
        return jsonify({'ok': True, 'mensaje': mensaje}), 200  # misma respuesta: no se revela quién está registrado

    try:
        desde = (datetime.now(timezone.utc) - timedelta(minutes=15)).isoformat()
        r = requests.get(f'{SUPABASE_URL}/rest/v1/login_codes',
                         params={'select': 'id', 'correo': f'eq.{correo}', 'created_at': f'gte.{desde}'},
                         headers=sb_headers(), timeout=15)
        r.raise_for_status()
        if len(r.json()) >= MAX_CODIGOS_15MIN:
            return error('Pediste varios códigos seguidos. Espera unos minutos e intenta de nuevo.', 429)
        requests.patch(f'{SUPABASE_URL}/rest/v1/login_codes', params={'correo': f'eq.{correo}', 'used': 'eq.false'},
                       headers=sb_headers({'Prefer': 'return=minimal'}), json={'used': True}, timeout=15)
        codigo = f'{secrets.randbelow(10 ** 6):06d}'
        vence = (datetime.now(timezone.utc) + timedelta(minutes=CODIGO_MINUTOS)).isoformat()
        r = requests.post(f'{SUPABASE_URL}/rest/v1/login_codes', headers=sb_headers({'Prefer': 'return=minimal'}),
                          json={'correo': correo, 'code_hash': hash_codigo(correo, codigo), 'expires_at': vence}, timeout=15)
        r.raise_for_status()
    except Exception as ex:
        log.error('Login: no se pudo guardar el código para %s: %s', correo, ex)
        return error('No se pudo generar el código. Intenta de nuevo en un minuto.', 502)

    cuerpo = (f'<p>Hola {html.escape(usuario["nombre"])},</p>'
              f'<p>Tu código para ingresar a la Mesa de Facturación Tándem es:</p>'
              f'<p style="font-size:28px;font-weight:bold;letter-spacing:6px;">{codigo}</p>'
              f'<p>Vence en {CODIGO_MINUTOS} minutos. Si no lo pediste tú, ignora este mensaje.</p>')
    try:
        enviar_correo_brevo(correo, 'Tu código de acceso a la Mesa de Facturación', cuerpo)
    except Exception as ex:
        log.error('Login: no se pudo enviar el código a %s: %s', correo, ex)
        return error('No se pudo enviar el correo con el código. Intenta de nuevo en un minuto.', 502)
    return jsonify({'ok': True, 'mensaje': mensaje}), 200


@app.route('/auth/verificar', methods=['POST'])
def auth_verificar():
    """Paso 2: la persona escribe el código y recibe una sesión."""
    if not (auth_configurada() and sb_configurado()):
        return error('El inicio de sesión aún no está configurado. Avisa a la administradora.', 503)
    if not dentro_del_limite(f'ver:{ip_cliente()}', 20, 600):
        return error('Demasiados intentos. Espera unos minutos e intenta de nuevo.', 429)
    datos = request.get_json(silent=True) or {}
    correo = limpiar(datos.get('correo'), 120).lower()
    codigo = re.sub(r'\D', '', str(datos.get('codigo') or ''))
    if not EMAIL_RE.match(correo) or len(codigo) != 6:
        return error('Escribe el código de 6 dígitos.', 400)
    incorrecto = 'Código incorrecto o vencido. Pide uno nuevo si hace falta.'

    try:
        usuario = buscar_usuario(correo)
        if not usuario:
            return error(incorrecto, 401)
        r = requests.get(f'{SUPABASE_URL}/rest/v1/login_codes',
                         params={'select': 'id,code_hash,expires_at,attempts', 'correo': f'eq.{correo}',
                                 'used': 'eq.false', 'order': 'created_at.desc', 'limit': 1},
                         headers=sb_headers(), timeout=15)
        r.raise_for_status()
        filas = r.json()
        if not filas:
            return error(incorrecto, 401)
        fila = filas[0]
        if parse_ts(fila['expires_at']) < datetime.now(timezone.utc):
            return error(incorrecto, 401)
        if int(fila.get('attempts') or 0) >= MAX_INTENTOS:
            return error('Demasiados intentos con ese código. Pide uno nuevo.', 401)
        marca = {'Prefer': 'return=minimal'}
        filtro = {'id': f'eq.{fila["id"]}'}
        if not hmac.compare_digest(str(fila['code_hash']), hash_codigo(correo, codigo)):
            requests.patch(f'{SUPABASE_URL}/rest/v1/login_codes', params=filtro, headers=sb_headers(marca),
                           json={'attempts': int(fila.get('attempts') or 0) + 1}, timeout=15)
            return error('Código incorrecto. Revisa el número e intenta de nuevo.', 401)
        requests.patch(f'{SUPABASE_URL}/rest/v1/login_codes', params=filtro, headers=sb_headers(marca),
                       json={'used': True}, timeout=15)
    except Exception as ex:
        log.error('Login: no se pudo verificar el código de %s: %s', correo, ex)
        return error('No se pudo verificar el código. Intenta de nuevo en un minuto.', 502)

    token = _serializador().dumps({'c': usuario['correo']})
    return jsonify({'ok': True, 'token': token, 'horas': SESION_HORAS,
                    'usuario': {'nombre': usuario['nombre'], 'correo': usuario['correo'], 'admin': usuario['admin'], 'visor': usuario['visor'], 'omitir': usuario['omitir']}}), 200


@app.route('/auth/yo', methods=['GET'])
@protegido()
def auth_yo():
    """Para que el portal compruebe, al abrirse, que su sesión guardada sigue vigente."""
    if g.usuario is None:
        return error('Debes iniciar sesión.', 401)
    return jsonify({'ok': True, 'usuario': g.usuario}), 200


# ─── DATOS DEL CLIENTE, REGLAS Y AVISOS ──────────────────────────────────────
def cliente_del_usuario(nombre, id_cliente):
    """Fila del cliente asignado a esa persona (nombre, empresa, MAT y si está activo) o None.
    El MAT puede estar en una columna mat o MAT; si no existe, queda vacío. Si no hay columna activo, todos están activos."""
    filas, usadas = consulta_con_opcionales('clientes_por_solicitante',
                                            {'solicitante': f'eq.{nombre}', 'id_cliente': f'eq.{id_cliente}', 'limit': 1},
                                            'nombre_cliente,empresa', [('mat', 'MAT'), ('activo',)])
    if not filas:
        return None
    fila = filas[0]
    fila['mat'] = texto_mat(fila.get('mat', fila.get('MAT')))
    fila['activo'] = esta_activo(fila.get('activo')) if 'activo' in usadas else True
    return fila


def regla_cliente(id_cliente):
    """Documentos que exige el cliente: (requiere_oc, requiere_plantilla), o None si el cliente no tiene reglas."""
    r = requests.get(f'{SUPABASE_URL}/rest/v1/reglas_documentos',
                     params={'select': 'oc,plantilla', 'id_cliente': f'eq.{id_cliente}', 'limit': 1},
                     headers=sb_headers(), timeout=15)
    r.raise_for_status()
    filas = r.json()
    if not filas:
        return None
    return es_si(filas[0].get('oc')), es_si(filas[0].get('plantilla'))


_avisos_config = {}


def avisar_cliente_incompleto(id_cliente, cliente, solicitante, faltantes):
    """Avisa por correo a la administradora (una vez cada 6 horas por cliente) que a un cliente le falta configuración."""
    clave = (id_cliente, tuple(sorted(faltantes)))
    t = time.time()
    if t - _avisos_config.get(clave, 0) < 6 * 3600 or not BREVO_API_KEY:
        return
    _avisos_config[clave] = t
    detalle = {'mat': 'no tiene <b>MAT</b> (columna MAT de la tabla <i>clientes_por_solicitante</i>)',
               'reglas': 'no tiene <b>reglas de documentos</b> (una fila con su <i>id_cliente</i> en la tabla <i>reglas_documentos</i>)'}
    lista = ''.join(f'<li>{detalle[x]}</li>' for x in faltantes)
    cuerpo = (f'<p>Un solicitante intentó enviar una solicitud para un cliente que no está completamente configurado en Supabase:</p>'
              f'<p><b>Cliente:</b> {html.escape(cliente or "")} ({html.escape(id_cliente)})<br>'
              f'<b>Solicitante:</b> {html.escape(solicitante or "")}</p><p>Le falta:</p><ul>{lista}</ul>'
              f'<p>Mientras tanto, el portal no le permite enviar solicitudes para ese cliente.</p>')
    for destino in [x.strip() for x in NOTIFY_EMAIL.split(',') if x.strip()]:
        try:
            enviar_correo_brevo(destino, f'Falta configurar el cliente {id_cliente}', cuerpo)
        except Exception as ex:
            log.error('No se pudo avisar a %s de la configuración incompleta de %s: %s', destino, id_cliente, ex)


def guardar_lineas(sol_id, lineas):
    """Guarda el detalle de las líneas (lo que el script de SAP necesita para crear el pedido). Reintentar no duplica."""
    if not lineas:
        return True
    filas = [{**l, 'sol_id': sol_id} for l in lineas]
    r = requests.post(f'{SUPABASE_URL}/rest/v1/{LINEAS_TABLE}', params={'on_conflict': 'sol_id,linea'},
                      headers=sb_headers({'Prefer': 'resolution=merge-duplicates,return=minimal'}), json=filas, timeout=15)
    if r.status_code in (200, 201, 204):
        return True
    log.error('No se guardaron las líneas de %s: %s %s', sol_id, r.status_code, (r.text or '')[:200])
    return False


def insertar_solicitud(fila, extras):
    """Inserta la solicitud. Si Supabase dice que una columna opcional todavía no existe, la quita y reintenta."""
    extras = dict(extras)
    r = None
    for _ in range(len(extras) + 1):
        r = requests.post(f'{SUPABASE_URL}/rest/v1/{SUPABASE_TABLE}', headers=sb_headers({'Prefer': 'return=minimal'}),
                          json={**fila, **extras}, timeout=15)
        if r.status_code != 400 or not extras:
            return r
        texto = r.text or ''
        m = re.search(r"'([a-z_]+)' column", texto)
        columna = m.group(1) if m and m.group(1) in extras else next((k for k in extras if k in texto), None)
        if columna is None:
            return r
        log.warning('Falta la columna %s en Supabase; se guarda sin ese dato', columna)
        extras.pop(columna)
    return r


# ─── FILTRO DE DUPLICADOS ─────────────────────────────────────────────────────────────────────────
# «Mismo pedido» = mismo cliente + misma OC + mismo monto (sin IGV) + misma descripción de las líneas (glosas, que suelen traer
# la HES o el mes). Así un servicio mensual con el mismo monto pero otra HES/mes NO se toma por duplicado.
#   · exacta (mismos 4 datos) y reciente        → BLOQUEA (solo la administradora puede forzarla)
#   · la anterior quedó con error en SAP         → AVISA («con_error»): puede continuar si confirma
#   · exacta pero de hace mucho / solo cliente+OC+monto → AVISA («parecida»): puede continuar si confirma
# Cuando continúa tras el aviso, la solicitud queda marcada (duplicado_de / duplicado_nivel) y el correo a la
# administradora lleva «POSIBLE DUPLICADO» en el asunto y un recuadro con las solicitudes parecidas.
DUPLICADO_DIAS_BLOQUEO = 15


def _norm_txt(t):
    t = ''.join(c for c in unicodedata.normalize('NFD', str(t or '')) if unicodedata.category(c) != 'Mn')
    return re.sub(r'[^A-Z0-9]+', ' ', t.upper()).strip()


def _norm_oc(oc):
    o = re.sub(r'\s', '', str(oc or '')).upper()
    return '' if o in ('', 'SINOC') else o


def descripcion_de_lineas(lineas):
    """Misma descripción que se guarda en la solicitud (columna descripcion)."""
    partes = (' '.join(x for x in (l.get('glosa'), l.get('glosa2')) if x).strip() for l in lineas)
    return ' · '.join(t for t in partes if t)[:600]


def evaluar_duplicado(id_cliente, oc_numero, montos, moneda, desc, excluir_sol_id=''):
    """Compara con las solicitudes anteriores del mismo cliente. Devuelve {'nivel': ninguno|aviso|bloqueo, 'coincidencias': [...]}.
    Si no se puede consultar la base, devuelve «ninguno» (no se frena el trabajo por una falla del filtro)."""
    vacio = {'nivel': 'ninguno', 'coincidencias': []}
    if not sb_configurado() or not id_cliente:
        return vacio
    usa_sin_igv = 'monto_sin_igv' in montos
    nuevo = montos.get('monto_sin_igv') if usa_sin_igv else montos.get('monto_total')
    if nuevo is None:
        return vacio
    try:
        r = requests.get(f'{SUPABASE_URL}/rest/v1/{SUPABASE_TABLE}',
                         params={'select': 'sol_id,solicitante,estado,estado_sap,oc_numero,monto_sin_igv,monto_total,moneda,descripcion,fecha_solicitud',
                                 'id_cliente': f'eq.{id_cliente}', 'order': 'fecha_solicitud.desc', 'limit': 300},
                         headers=sb_headers(), timeout=15)
        r.raise_for_status()
        previas = r.json()
    except Exception as ex:
        log.error('Filtro de duplicados: no se pudo consultar %s: %s', id_cliente, ex)
        return vacio
    oc_n, desc_n = _norm_oc(oc_numero), _norm_txt(desc)
    ahora_utc = datetime.now(timezone.utc)
    coincidencias, bloquea = [], False
    for p in previas:
        if p.get('sol_id') == excluir_sol_id:
            continue
        previo = p.get('monto_sin_igv') if usa_sin_igv else p.get('monto_total')
        try:
            if previo is None or round(float(previo), 2) != round(float(nuevo), 2):
                continue
        except (TypeError, ValueError):
            continue
        if _norm_oc(p.get('oc_numero')) != oc_n:
            continue
        if moneda and p.get('moneda') and a_moneda(p.get('moneda')) != moneda:
            continue
        con_error = (p.get('estado_sap') or '') == 'Error'
        exacta = bool(desc_n) and _norm_txt(p.get('descripcion')) == desc_n
        try:
            dias = (ahora_utc - parse_ts(p.get('fecha_solicitud'))).days
        except Exception:
            dias = 0
        if con_error:
            tipo = 'con_error'
        elif exacta and dias <= DUPLICADO_DIAS_BLOQUEO:
            tipo = 'exacta'
            bloquea = True
        else:
            tipo = 'parecida'
        coincidencias.append({'sol_id': p.get('sol_id'), 'solicitante': p.get('solicitante') or '', 'estado': p.get('estado') or '',
                              'estado_sap': p.get('estado_sap') or '', 'fecha': p.get('fecha_solicitud'), 'tipo': tipo})
    if not coincidencias:
        return vacio
    return {'nivel': 'bloqueo' if bloquea else 'aviso', 'coincidencias': coincidencias[:5]}


def _fecha_corta(ts):
    try:
        return parse_ts(ts).astimezone(timezone(timedelta(hours=-5))).strftime('%d/%m/%Y %H:%M')
    except Exception:
        return str(ts or '')[:16]


def texto_coincidencias(res):
    return '; '.join(f"{c['sol_id']} ({c['solicitante'] or '—'}, {_fecha_corta(c['fecha'])}, {c['estado'] or '—'}"
                     + (', con error en SAP' if c['tipo'] == 'con_error' else '') + ')' for c in res['coincidencias'])


def mensaje_duplicado(res, puede_forzar):
    lista = texto_coincidencias(res)
    if res['nivel'] == 'bloqueo':
        m = 'Esta solicitud ya fue enviada: ' + lista + '. Para no generar duplicados no se puede enviar de nuevo.'
        return m + (' Como administradora puedes forzar el envío.' if puede_forzar else ' Si crees que es distinta, consulta con la administradora.')
    if any(c['tipo'] == 'con_error' for c in res['coincidencias']):
        return ('Ya existe una solicitud anterior de este cliente con la misma OC y monto que quedó con error: ' + lista
                + '. Antes de volver a enviar, ¿estás segura de que no es la misma? Se avisará a la administradora.')
    return ('Encontramos solicitudes anteriores muy parecidas (mismo cliente, OC y monto): ' + lista
            + '. ¿Estás segura de volver a enviar? Se avisará a la administradora para que lo valide.')


def datos_para_duplicado(data):
    """Lo que el filtro necesita de lo que manda el portal."""
    montos = {k: v for k, v in (('monto_total', a_monto(data.get('monto_total'))),
                                ('monto_sin_igv', a_monto(data.get('monto_sin_igv')))) if v is not None}
    return (limpiar(data.get('id_cliente'), 40), limpiar(data.get('oc_numero'), 120), montos, a_moneda(data.get('moneda')),
            descripcion_de_lineas(limpiar_lineas(data.get('lineas'))))


@app.route('/solicitud/verificar', methods=['POST'])
@protegido()
def verificar_solicitud():
    """El portal pregunta antes de enviar si ya existe algo igual o parecido. No guarda nada."""
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return error('Datos incompletos.', 400)
    id_cliente, oc, montos, moneda, desc = datos_para_duplicado(data)
    res = evaluar_duplicado(id_cliente, oc, montos, moneda, desc, limpiar(data.get('sol_id'), 40))
    puede_forzar = bool(g.usuario is not None and g.usuario['admin'])
    res['mensaje'] = mensaje_duplicado(res, puede_forzar) if res['nivel'] != 'ninguno' else ''
    res['puede_forzar'] = puede_forzar
    return jsonify(res), 200


@app.route('/avisos/cliente-incompleto', methods=['POST'])
@protegido()
def aviso_cliente_incompleto():
    """El portal avisa aquí cuando alguien elige un cliente sin MAT o sin reglas; se envía un correo a la administradora."""
    if g.usuario is None:
        return error('Debes iniciar sesión.', 401)
    if g.usuario['visor']:
        return error('Tu usuario es solo de consulta.', 403)
    if not dentro_del_limite(f'cfg:{ip_cliente()}', 20, 3600):
        return error('Demasiados avisos. Intenta más tarde.', 429)
    id_cliente = limpiar((request.get_json(silent=True) or {}).get('id_cliente'), 40)
    try:
        fila = cliente_del_usuario(g.usuario['nombre'], id_cliente)
        if not fila:
            return error('Ese cliente no está asignado a tu usuario.', 403)
        regla = regla_cliente(id_cliente)
    except Exception as ex:
        log.error('Aviso de configuración: no se pudo leer el cliente %s: %s', id_cliente, ex)
        return error('No se pudo validar el cliente.', 502)
    faltantes = [x for x, falta in (('mat', not fila.get('mat')), ('reglas', regla is None)) if falta]
    if faltantes:
        avisar_cliente_incompleto(id_cliente, limpiar(fila.get('nombre_cliente'), 200), g.usuario['nombre'], faltantes)
    return jsonify({'ok': True, 'avisado': bool(faltantes), 'faltan': faltantes}), 200


# ─── LECTURA FLEXIBLE DE SUPABASE Y CONFIGURACIÓN QUE SE ADMINISTRA DESDE LAS TABLAS ──────────────
_columnas_ok = {}


def esta_activo(valor):
    """Una columna 'activo' vacía cuenta como activa; solo 'No' (u otro valor negativo) desactiva."""
    if valor is None or str(valor).strip() == '':
        return True
    return es_si(valor)


def consulta_con_opcionales(tabla, params, base, grupos, tolerar_404=False):
    """Lee una tabla pidiendo las columnas base y, si existen, las opcionales. Cada grupo son nombres alternativos de
    una misma columna (por ejemplo mat o MAT). Devuelve (filas, columnas_opcionales_usadas). Recuerda 5 minutos cuál
    combinación funcionó; después vuelve a probar, para notar columnas nuevas que agregues en Supabase."""
    from itertools import product
    url = f'{SUPABASE_URL}/rest/v1/{tabla}'
    clave = (tabla, base, tuple(tuple(g) for g in grupos))
    combos = list(product(*[tuple(g) + (None,) for g in grupos]))
    previo = _columnas_ok.get(clave)
    if previo and time.time() - previo[1] < 300 and previo[0] in combos:
        combos = [previo[0]]
    ultimo = None
    for combo in combos:
        columnas = base + ''.join(f',{c}' for c in combo if c)
        r = requests.get(url, params={**params, 'select': columnas}, headers=sb_headers(), timeout=15)
        if r.status_code == 404 and tolerar_404:
            return None, ()
        if r.status_code == 400:
            ultimo = r
            continue
        r.raise_for_status()
        _columnas_ok[clave] = (combo, time.time())
        return r.json(), tuple(c for c in combo if c)
    if previo:  # la combinación recordada dejó de funcionar: se vuelve a probar todo desde cero
        _columnas_ok.pop(clave, None)
        return consulta_con_opcionales(tabla, params, base, grupos, tolerar_404)
    ultimo.raise_for_status()


_cache_dinamica = {'t': 0.0, 'datos': None}


def config_dinamica():
    """Sociedades, relación empresa→sociedad y tipos de documento. Salen de Supabase (empresas.sociedad y la tabla
    tipos_documento); si todavía no existen se usan los valores de respaldo. Se guardan 60 s en memoria."""
    if _cache_dinamica['datos'] and time.time() - _cache_dinamica['t'] < 60:
        return _cache_dinamica['datos']
    mapa, sociedades, tipos = dict(EMPRESA_SOCIEDAD_DEFECTO), list(SOCIEDADES), list(TIPOS_DOC)
    try:
        filas, usadas = consulta_con_opcionales('empresas', {'limit': 200}, 'nombre,activo', [('sociedad',)])
        if 'sociedad' in usadas:
            mapa = {}
            for f in filas:
                nombre, soc = str(f.get('nombre') or '').strip(), str(f.get('sociedad') or '').strip()
                if not soc and nombre in SOCIEDADES:
                    soc = nombre        # la empresa se llama igual que su sociedad y la columna quedó vacía
                if nombre and soc and esta_activo(f.get('activo')):
                    mapa[nombre] = soc
            if mapa:
                sociedades = list(dict.fromkeys(mapa.values()))
            else:       # la columna existe pero está vacía: se mantienen los valores de respaldo (igual que el portal)
                mapa, sociedades = dict(EMPRESA_SOCIEDAD_DEFECTO), list(SOCIEDADES)
                log.warning('Configuración: empresas.sociedad está vacía; se usan las sociedades de respaldo.')
    except Exception as ex:
        log.error('Configuración: no se pudo leer empresas (se usan los valores de respaldo): %s', ex)
    try:
        filas, usadas = consulta_con_opcionales('tipos_documento', {'limit': 200}, 'nombre,activo', [('orden',)], tolerar_404=True)
        if filas is not None:
            activos = [f for f in filas if str(f.get('nombre') or '').strip() and esta_activo(f.get('activo'))]
            if 'orden' in usadas:
                activos.sort(key=lambda f: (f.get('orden') is None, f.get('orden') or 0))
            if activos:
                tipos = [str(f['nombre']).strip() for f in activos]
    except Exception as ex:
        log.error('Configuración: no se pudo leer tipos_documento (se usan los valores de respaldo): %s', ex)
    datos = {'mapa': mapa, 'sociedades': sociedades, 'tipos_doc': tipos}
    _cache_dinamica.update({'t': time.time(), 'datos': datos})
    return datos


def preparar_adjuntos(archivos):
    """Devuelve (lista_para_brevo, mensaje_de_error). Valida cantidad, tamaño y tipo."""
    if not isinstance(archivos, list):
        return [], 'Formato de archivos inválido.'
    if len(archivos) > MAX_ARCHIVOS:
        return [], f'Demasiados archivos (máximo {MAX_ARCHIVOS}).'
    salida, total = [], 0
    for a in archivos:
        if not isinstance(a, dict):
            return [], 'Formato de archivos inválido.'
        b64 = a.get('base64') or ''
        if not b64:
            continue
        nombre = nombre_seguro(a.get('nombre'))
        ext = os.path.splitext(nombre)[1].lower()
        if ext not in EXT_PERMITIDAS:
            return [], f'Tipo de archivo no permitido: {nombre}. Solo se aceptan PDF y Excel.'
        if ',' in b64:
            b64 = b64.split(',', 1)[1]
        b64 = re.sub(r'\s+', '', b64)
        try:
            contenido = base64.b64decode(b64, validate=True)
        except Exception:
            return [], f'El archivo {nombre} está dañado o incompleto.'
        if len(contenido) > MAX_BYTES_ARCHIVO:
            return [], f'El archivo {nombre} es demasiado grande.'
        if not firma_valida(ext, contenido):
            return [], f'El archivo {nombre} no parece ser un {ext[1:].upper()} válido.'
        total += len(contenido)
        if total > MAX_BYTES_TOTAL:
            return [], 'Los archivos juntos pesan demasiado. Reduce o comprime algunos.'
        salida.append({'name': nombre, 'content': b64})
    return salida, None


# ─── ERRORES: siempre en JSON y sin datos internos ───────────────────────────
@app.errorhandler(413)
def demasiado_grande(_e):
    return error('Los archivos son demasiado grandes. Reduce su tamaño e intenta de nuevo.', 413)


@app.errorhandler(Exception)
def error_general(e):
    if isinstance(e, HTTPException):
        return error(e.name, e.code or 500)
    log.exception('Error no controlado')
    return error('Error interno del servidor.', 500)


# ─── ESTADO DEL SERVIDOR ─────────────────────────────────────────────────────
@app.route('/', methods=['GET'])
def home():
    return jsonify({'status': 'ok', 'servicio': 'Mesa de Facturación Tándem - backend'}), 200


@app.route('/health', methods=['GET'])
def health():
    """/health = el servidor responde. /health?deep=1 = además toca Supabase (evita que se pause)."""
    if not request.args.get('deep'):
        return jsonify({'status': 'ok'}), 200
    if not sb_configurado():
        return jsonify({'status': 'degraded', 'db': 'no configurada'}), 503
    try:
        r = requests.get(f'{SUPABASE_URL}/rest/v1/empresas', params={'select': 'nombre', 'limit': 1},
                         headers=sb_headers(), timeout=15)
        if r.ok:
            return jsonify({'status': 'ok', 'db': 'ok', 'clave': tipo_clave_supabase(),
                            'sesion_obligatoria': AUTH_OBLIGATORIA, 'login_listo': auth_configurada(),
                            'sap_activado': bool(SAP_AGENT_KEY)}), 200
        log.error('Health: Supabase respondió %s', r.status_code)
    except Exception as e:
        log.error('Health: no se pudo contactar Supabase: %s', e)
    return jsonify({'status': 'degraded', 'db': 'error'}), 503


# ─── RECIBIR SOLICITUD ───────────────────────────────────────────────────────
@app.route('/solicitud', methods=['POST'])
@protegido()
def recibir_solicitud():
    if g.usuario is not None and g.usuario['visor']:
        return error('Tu usuario es solo de consulta: no puede crear solicitudes.', 403)
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return error('Datos incompletos.', 400)

    sol_id = limpiar(data.get('sol_id'), 40)
    if not SOL_ID_RE.match(sol_id):
        return error('Código de solicitud inválido.', 400)

    solicitante = limpiar(data.get('solicitante'), 120)
    correo_sol = limpiar(data.get('correo_sol'), 120)
    cliente = limpiar(data.get('cliente'), 200)
    id_cliente = limpiar(data.get('id_cliente'), 40)
    empresa = limpiar(data.get('empresa'), 80)
    tipo_doc = limpiar(data.get('tipo_doc'), 40)
    sociedad = limpiar(data.get('sociedad'), 60)
    documentos_info = limpiar(data.get('documentos_info') or data.get('documentos'), 300)
    notas = limpiar(data.get('notas'), 1500)
    correos_cc = correos_validos(data.get('correos_cc'))
    fecha_hora = limpiar(data.get('fecha_hora'), 40) or ahora()
    montos = {k: v for k, v in (('monto_total', a_monto(data.get('monto_total'))),
                                ('monto_sin_igv', a_monto(data.get('monto_sin_igv')))) if v is not None}
    moneda = a_moneda(data.get('moneda'))
    oc_numero = limpiar(data.get('oc_numero'), 120)
    credito = limpiar(data.get('credito'), 20)
    cebe = limpiar(data.get('cebe'), 20)
    lineas = limpiar_lineas(data.get('lineas'))
    malas = lineas_con_mas_de_2_decimales(data.get('lineas'))
    if malas:
        return error('SAP solo acepta 2 decimales en los importes. Corrige el Precio Unit. de la(s) línea(s) ' + ', '.join(map(str, malas)) + ' en la plantilla y vuelve a subirla.', 400)

    if not solicitante or not cliente or not id_cliente:
        return error('Faltan datos obligatorios (solicitante o cliente).', 400)

    # Con sesión iniciada, la identidad, el cliente y el MAT salen de la base de datos, no del navegador.
    mat = ''
    if g.usuario is not None:
        cfg = config_dinamica()
        if tipo_doc not in cfg['tipos_doc'] or sociedad not in cfg['sociedades']:
            return error('Tipo de documento o sociedad no válidos.', 400)
        try:
            fila_cli = cliente_del_usuario(g.usuario['nombre'], id_cliente)
            regla = regla_cliente(id_cliente) if fila_cli else None
        except Exception as ex:
            log.error('No se pudo validar el cliente %s de %s: %s', id_cliente, g.usuario['nombre'], ex)
            return error('No se pudo validar el cliente. Intenta de nuevo en un minuto.', 502)
        if not fila_cli:
            return error('Ese cliente no está asignado a tu usuario.', 403)
        if not fila_cli.get('activo', True):
            return error('Este cliente está desactivado. Avisa a la administradora.', 403)
        solicitante = limpiar(g.usuario['nombre'], 120)
        correo_sol = limpiar(g.usuario['correo'], 120)
        cliente = limpiar(fila_cli.get('nombre_cliente'), 200)
        empresa = limpiar(fila_cli.get('empresa'), 80)
        mat = texto_mat(fila_cli.get('mat'))
        faltantes = [x for x, falta in (('mat', not mat), ('reglas', regla is None)) if falta]
        if faltantes:
            avisar_cliente_incompleto(id_cliente, cliente, solicitante, faltantes)
            if 'mat' in faltantes:
                return error('Este cliente todavía no tiene MAT configurado. Ya se avisó a la administradora; '
                             'no se puede enviar hasta que lo configure.', 422)
            return error('Este cliente todavía no tiene reglas de documentos configuradas. Ya se avisó a la administradora; '
                         'no se puede enviar hasta que lo configure.', 422)
        requiere_oc, requiere_plantilla = regla
        if requiere_oc:
            if not oc_numero or oc_numero.upper() == 'SIN OC':
                return error('No se pudo identificar el N.º de OC. Sube de nuevo una OC con texto legible.', 422)
        else:
            # El cliente no tiene la OC como documento obligatorio, pero si la plantilla trae una OC en su celda, se respeta.
            oc_numero = oc_numero if (oc_numero and oc_numero.upper() != 'SIN OC') else 'SIN OC'
        if requiere_plantilla and not credito:
            return error('No se pudo leer el crédito (celda D8) de la plantilla. Vuelve a subirla.', 422)
        if not requiere_plantilla:
            credito = ''
            cebe = ''
            lineas = []   # sin plantilla no hay detalle de líneas

    adjuntos, problema = preparar_adjuntos(data.get('archivos', []))
    if problema:
        return error(problema, 400)

    if not BREVO_API_KEY:
        log.error('Falta BREVO_API_KEY en Render → Environment')
        return error('El servidor no tiene configurado el envío de correo. Avisa a la administradora.', 500)

    # 1) Guardar en Supabase. Si falla, igual se envía el correo y se avisa con un mensaje claro.
    aviso = None
    dup = {'nivel': 'ninguno', 'coincidencias': []}
    if sb_configurado():
        try:
            ya_existe = False
            r_chk = requests.get(f'{SUPABASE_URL}/rest/v1/{SUPABASE_TABLE}',
                                 params={'select': 'sol_id', 'sol_id': f'eq.{sol_id}', 'limit': 1},
                                 headers=sb_headers(), timeout=15)
            if r_chk.ok and r_chk.json():
                ya_existe = True  # reintento del mismo envío: no se duplica el registro
            if not ya_existe:
                dup = evaluar_duplicado(id_cliente, oc_numero, montos, moneda, descripcion_de_lineas(lineas), sol_id)
                puede_forzar = bool(g.usuario is not None and g.usuario['admin'])
                if dup['nivel'] == 'bloqueo' and not (puede_forzar and data.get('forzar_duplicado') is True):
                    log.info('Duplicado bloqueado %s: %s', sol_id, texto_coincidencias(dup))
                    return jsonify({'error': mensaje_duplicado(dup, puede_forzar), 'duplicado': dup, 'puede_forzar': puede_forzar}), 409
                if dup['nivel'] == 'aviso' and data.get('confirmo_duplicado') is not True:
                    return jsonify({'error': mensaje_duplicado(dup, puede_forzar), 'duplicado': dup, 'requiere_confirmacion': True}), 409
            if not ya_existe:
                fila = {
                    'sol_id': sol_id, 'solicitante': solicitante, 'correo_solicitante': correo_sol,
                    'cliente': cliente, 'id_cliente': id_cliente, 'empresa': empresa,
                    'tipo_doc': tipo_doc, 'sociedad': sociedad, 'documentos': documentos_info,
                    'notas': notas, 'estado': 'Pendiente',
                }
                extras = dict(montos)
                if montos and moneda:
                    extras['moneda'] = moneda
                for clave, valor in (('oc_numero', oc_numero), ('credito', credito), ('mat', mat), ('cebe', cebe), ('correos_cc', correos_cc)):
                    if valor:
                        extras[clave] = valor
                # Texto de la descripción del servicio (para «Mis solicitudes»): queda guardado aunque luego se limpie el detalle de líneas
                desc = ' · '.join(t for t in (' '.join(x for x in (l.get('glosa'), l.get('glosa2')) if x).strip() for l in lineas) if t)
                if desc:
                    extras['descripcion'] = desc[:600]
                if dup['nivel'] != 'ninguno':       # siguió adelante tras el aviso (o la administradora la forzó): queda marcada
                    extras['duplicado_de'] = (dup['coincidencias'][0]['sol_id'] or '')[:40]
                    extras['duplicado_nivel'] = 'forzada' if dup['nivel'] == 'bloqueo' else dup['coincidencias'][0]['tipo']
                r_db = insertar_solicitud(fila, extras)
                if r_db.status_code not in (200, 201, 204, 409):  # 409 = ya existía (carrera entre dos envíos)
                    log.error('Supabase no guardó %s: %s %s', sol_id, r_db.status_code, r_db.text[:300])
                    aviso = 'No se pudo guardar en el sistema de seguimiento.'
            if lineas:
                try:
                    guardar_lineas(sol_id, lineas)   # si la tabla aún no existe solo se deja constancia en el registro del servidor
                except Exception as ex:
                    log.error('No se pudieron guardar las líneas de %s: %s', sol_id, ex)
        except Exception as e:
            log.error('No se pudo contactar Supabase al guardar %s: %s', sol_id, e)
            aviso = 'No se pudo guardar en el sistema de seguimiento.'
    else:
        log.error('Falta SUPABASE_URL / SUPABASE_KEY en Render → Environment')
        aviso = 'No se pudo guardar en el sistema de seguimiento.'

    # 2) Enviar el correo con adjuntos por Brevo. Es el único medio que lleva los documentos:
    #    si falla se responde con error para que el portal permita reintentar (el reintento no duplica el registro).
    e = html.escape
    cuerpo = f"""
    <h2>Nueva solicitud de facturación</h2>
    <p><b>Código:</b> {e(sol_id)}</p>
    <p><b>Solicitante:</b> {e(solicitante)} ({e(correo_sol)})</p>
    <p><b>Empresa:</b> {e(empresa)}</p>
    <p><b>Cliente:</b> {e(cliente)} ({e(id_cliente)})</p>
    <p><b>Tipo de documento:</b> {e(tipo_doc)}</p>
    <p><b>Sociedad:</b> {e(sociedad)}</p>
    <p><b>ID de cliente (ENG):</b> {e(id_cliente)} &nbsp;|&nbsp; <b>N.º de OC:</b> {e(oc_numero) or '—'} &nbsp;|&nbsp; <b>Crédito:</b> {e(credito) or '—'} &nbsp;|&nbsp; <b>MAT:</b> {e(mat) or '—'}</p>
    <p><b>Monto:</b> {e(('%s %s con IGV' % (moneda or 'PEN', format(montos['monto_total'], ',.2f')))) if 'monto_total' in montos else '—'}</p>
    <p><b>Sustentos incluidos:</b> {e(documentos_info)}</p>
    <p><b>Notas:</b> {e(notas) or '—'}</p>
    <p><b>Fecha y hora de recepción:</b> {e(fecha_hora)}</p>
    """
    prefijo_asunto = ''
    if dup['nivel'] != 'ninguno':
        prefijo_asunto = '⚠ POSIBLE DUPLICADO — '
        motivo = ('Un solicitante la envió tras el aviso de duplicado.' if dup['nivel'] == 'aviso'
                  else 'La administradora forzó el envío pese al bloqueo de duplicado.')
        cuerpo = (f'<div style="background:#fff3cd;border:2px solid #e0a800;padding:12px;margin-bottom:14px;">'
                  f'<b>⚠ POSIBLE DUPLICADO — validar antes de procesar.</b><br>{e(motivo)}<br>'
                  f'Solicitudes parecidas: {e(texto_coincidencias(dup))}</div>') + cuerpo
    destinatarios = [{'email': x.strip()} for x in NOTIFY_EMAIL.split(',') if x.strip()]
    payload = {
        'sender': {'name': SENDER_NAME, 'email': SENDER_EMAIL},
        'to': destinatarios,
        'subject': f'{prefijo_asunto}Nueva solicitud de facturación: {sol_id} — {cliente}',
        'htmlContent': cuerpo,
    }
    if adjuntos:
        payload['attachment'] = adjuntos

    try:
        r = requests.post('https://api.brevo.com/v3/smtp/email',
                          headers={'api-key': BREVO_API_KEY, 'Content-Type': 'application/json', 'Accept': 'application/json'},
                          json=payload, timeout=120)
    except Exception as ex:
        log.error('No se pudo contactar a Brevo para %s: %s', sol_id, ex)
        return error('No se pudo enviar el correo al equipo de facturación. Intenta de nuevo en un minuto.', 502)

    if r.status_code not in (200, 201):
        log.error('Brevo rechazó %s: %s %s', sol_id, r.status_code, r.text[:300])
        if adjuntos and (r.status_code == 413 or re.search(r'size|large|exceed|limit', r.text or '', re.I)):
            return error('Los archivos adjuntos pesan demasiado para enviarse por correo. Comprime los PDF (o quita alguno) e intenta de nuevo.', 413)
        return error('No se pudo enviar el correo al equipo de facturación. Intenta de nuevo en un minuto.', 502)

    return jsonify({'ok': True, 'sol_id': sol_id, 'aviso': aviso}), 200


# ─── CONFIGURACIÓN PARA EL PORTAL (solicitantes, clientes, reglas) ────────────
@app.route('/config', methods=['GET'])
@protegido()
def obtener_config():
    if not sb_configurado():
        log.error('Falta SUPABASE_URL / SUPABASE_KEY en Render → Environment')
        return error('Base de datos no configurada.', 500)

    def sb_get(tabla, select, tolerar_400=False):
        r = requests.get(f'{SUPABASE_URL}/rest/v1/{tabla}', params={'select': select, 'limit': 1000},
                         headers=sb_headers(), timeout=15)
        if tolerar_400 and r.status_code == 400:
            return None
        r.raise_for_status()
        return r.json()

    try:
        solicitantes = sb_get('solicitantes', 'nombre,activo,correo')
        empresas = sb_get('empresas', 'nombre,activo')
        clientes, usadas_cli = consulta_con_opcionales('clientes_por_solicitante', {'limit': 1000},
                                                       'solicitante,nombre_cliente,id_cliente,empresa', [('mat', 'MAT'), ('activo',)])
        if 'activo' in usadas_cli:   # los clientes desactivados no se ofrecen en el portal
            clientes = [c for c in clientes if esta_activo(c.get('activo'))]
        cfg = config_dinamica()
        reglas, _ = consulta_con_opcionales('reglas_documentos', {'limit': 1000},
                                            'id_cliente,nombre_cliente,plantilla,oc,hes,acta_conformidad,'
                                            'excel_liquidacion,aceptacion_servicio,cdr,adicionales,notas', [('sin_igv',)])
    except Exception as ex:
        log.error('/config: no se pudo leer Supabase: %s', ex)
        return error('No se pudo leer la configuración. Intenta de nuevo en unos minutos.', 502)

    # Con sesión iniciada, cada persona recibe solo lo suyo: sus clientes y las reglas de esos clientes.
    if g.usuario is not None:
        clientes = [c for c in clientes if c['solicitante'] == g.usuario['nombre']]
        ids = {c['id_cliente'] for c in clientes}
        reglas = [r for r in reglas if r['id_cliente'] in ids]
        solicitantes = [x for x in solicitantes if (x.get('correo') or '').strip().lower() == g.usuario['correo']]

    return jsonify({
        'solicitantes': [[r['nombre'], r['activo'], r['correo']] for r in solicitantes],
        'empresas': [[r['nombre'], r['activo']] for r in empresas],
        'sociedades': cfg['sociedades'],
        'empresa_sociedad': cfg['mapa'],
        'tipos_documento': cfg['tipos_doc'],
        'clientes': [[r['solicitante'], r['nombre_cliente'], r['id_cliente'], r['empresa'], texto_mat(r.get('mat', r.get('MAT'))) or None] for r in clientes],
        'reglas': [[r['id_cliente'], r['nombre_cliente'], r['plantilla'], r['oc'], r['hes'],
                    r['acta_conformidad'], r['excel_liquidacion'], r['aceptacion_servicio'],
                    r['cdr'], r['adicionales'], r['notas'], r.get('sin_igv') or ''] for r in reglas],
    }), 200


# ─── LISTAR SOLICITUDES (Mis solicitudes / Panel) ────────────────────────────
@app.route('/solicitudes', methods=['GET'])
@protegido()
def listar_solicitudes():
    if not sb_configurado():
        log.error('Falta SUPABASE_URL / SUPABASE_KEY en Render → Environment')
        return error('Base de datos no configurada.', 500)
    params = {'select': '*', 'order': 'fecha_solicitud.desc', 'limit': 500}
    if g.usuario is not None and not g.usuario['admin'] and not g.usuario['visor']:
        params['solicitante'] = f'eq.{g.usuario["nombre"]}'  # cada persona ve solo sus solicitudes
    try:
        r = requests.get(f'{SUPABASE_URL}/rest/v1/{SUPABASE_TABLE}', params=params,
                         headers=sb_headers(), timeout=15)
    except Exception as ex:
        log.error('/solicitudes: no se pudo contactar Supabase: %s', ex)
        return error('No se pudo leer las solicitudes. Intenta de nuevo en unos minutos.', 502)
    if not r.ok:
        log.error('/solicitudes: Supabase respondió %s %s', r.status_code, r.text[:300])
        return error('No se pudo leer las solicitudes. Intenta de nuevo en unos minutos.', 502)
    return jsonify(r.json()), 200


# ─── CAMBIAR ESTADO (Panel de Facturación) ───────────────────────────────────
def _leer_fila(sol_id):
    """Devuelve (fila|None, nivel). El nivel indica qué columnas existen en Supabase:
    'completo' (fechas + actualizado_por), 'fechas' o 'basico' (solo estado y fecha_respuesta)."""
    url = f'{SUPABASE_URL}/rest/v1/{SUPABASE_TABLE}'
    niveles = (('completo', 'sol_id,estado,fecha_facturado,fecha_envio,actualizado_por'),
               ('fechas', 'sol_id,estado,fecha_facturado,fecha_envio'),
               ('basico', 'sol_id,estado'))
    for nivel, columnas in niveles:
        r = requests.get(url, params={'select': columnas, 'sol_id': f'eq.{sol_id}', 'limit': 1},
                         headers=sb_headers(), timeout=15)
        if r.status_code == 400 and nivel != 'basico':
            continue  # esas columnas todavía no existen: se prueba con menos
        r.raise_for_status()
        filas = r.json()
        return (filas[0] if filas else None), nivel


@app.route('/solicitudes/<sol_id>/estado', methods=['POST'])
@protegido(solo_admin=True)
def actualizar_estado(sol_id):
    if not sb_configurado():
        log.error('Falta SUPABASE_URL / SUPABASE_KEY en Render → Environment')
        return error('Base de datos no configurada.', 500)
    if not SOL_ID_RE.match(sol_id):
        return error('Código de solicitud inválido.', 400)

    data = request.get_json(silent=True) or {}
    nuevo = limpiar(data.get('estado'), 20)
    if nuevo not in ESTADOS_VALIDOS:
        return error('Estado no válido.', 400)

    try:
        fila, nivel = _leer_fila(sol_id)
        if fila is None:
            return error('No se encontró la solicitud.', 404)

        # El estado solo avanza: Pendiente → Facturado → Enviado. No se puede retroceder ni saltar un paso.
        actual = fila.get('estado') if fila.get('estado') in ESTADOS_VALIDOS else 'Pendiente'
        if nuevo == actual:
            return jsonify({'ok': True}), 200
        if ESTADOS_VALIDOS.index(nuevo) < ESTADOS_VALIDOS.index(actual):
            return error(f'No se puede volver de «{actual}» a «{nuevo}»: el estado solo avanza.', 409)
        if ESTADOS_VALIDOS.index(nuevo) > ESTADOS_VALIDOS.index(actual) + 1:
            return error(f'Primero marca «{ESTADOS_VALIDOS[ESTADOS_VALIDOS.index(actual) + 1]}».', 409)

        if nuevo == 'Facturado':
            # Nunca «Facturado» con el N° Factura vacío: el solicitante vería una factura sin número.
            rn = requests.get(f'{SUPABASE_URL}/rest/v1/{SUPABASE_TABLE}', params={'select': 'factura_numero', 'sol_id': f'eq.{sol_id}', 'limit': 1},
                              headers=sb_headers(), timeout=15)
            rn.raise_for_status()
            if not str(((rn.json() or [{}])[0]).get('factura_numero') or '').strip():
                return error('Primero anota el N° Factura de esta solicitud: no puede quedar «Facturado» sin número de factura.', 409)

        t = ahora()  # la hora la pone el servidor, no el navegador
        if nivel != 'basico':
            if nuevo == 'Pendiente':
                body = {'estado': nuevo, 'fecha_respuesta': None, 'fecha_facturado': None, 'fecha_envio': None}
            elif nuevo == 'Facturado':
                body = {'estado': nuevo, 'fecha_respuesta': t, 'fecha_facturado': t, 'fecha_envio': None}
            else:  # Enviado
                body = {'estado': nuevo, 'fecha_respuesta': t, 'fecha_envio': t,
                        'fecha_facturado': fila.get('fecha_facturado') or t}
            if nivel == 'completo':
                body['actualizado_por'] = g.usuario['nombre'] if g.usuario is not None else None
        else:
            body = {'estado': nuevo, 'fecha_respuesta': None if nuevo == 'Pendiente' else t}

        r = requests.patch(f'{SUPABASE_URL}/rest/v1/{SUPABASE_TABLE}', params={'sol_id': f'eq.{sol_id}'},
                           headers=sb_headers({'Prefer': 'return=minimal'}), json=body, timeout=15)
    except Exception as ex:
        log.error('Estado de %s: no se pudo contactar Supabase: %s', sol_id, ex)
        return error('No se pudo guardar el cambio. Intenta de nuevo en unos minutos.', 502)

    if not r.ok:
        log.error('Estado de %s: Supabase respondió %s %s', sol_id, r.status_code, r.text[:300])
        return error('No se pudo guardar el cambio. Intenta de nuevo en unos minutos.', 502)
    return jsonify({'ok': True}), 200



# ─── PEDIDO Y FACTURA SD (los escribe la administradora desde su Panel o el script de SAP) ──────
def _patch_solicitud(sol_id, cambios):
    """Actualiza la solicitud. Devuelve (ok, mensaje, codigo). Si faltan las columnas de SAP en Supabase lo dice claro."""
    try:
        r = requests.patch(f'{SUPABASE_URL}/rest/v1/{SUPABASE_TABLE}', params={'sol_id': f'eq.{sol_id}'},
                           headers=sb_headers({'Prefer': 'return=minimal'}), json=cambios, timeout=15)
    except Exception as ex:
        log.error('SAP %s: no se pudo contactar Supabase: %s', sol_id, ex)
        return False, 'No se pudo guardar el cambio. Intenta de nuevo en unos minutos.', 502
    if r.status_code == 400 and 'column' in (r.text or '').lower():
        log.error('SAP %s: faltan columnas en Supabase: %s', sol_id, (r.text or '')[:200])
        return False, 'Faltan las columnas de SAP en Supabase. Ejecuta el archivo ACTUALIZAR_SUPABASE_sap.sql.', 409
    if not r.ok:
        log.error('SAP %s: Supabase respondió %s %s', sol_id, r.status_code, (r.text or '')[:300])
        return False, 'No se pudo guardar el cambio. Intenta de nuevo en unos minutos.', 502
    return True, '', 200


@app.route('/solicitudes/<sol_id>/sap', methods=['POST'])
@protegido(solo_admin=True)
def actualizar_sap(sol_id):
    """La administradora anota a mano el pedido (2…/6…) y la factura SD (9…), autoriza un reproceso o pide reintentar."""
    if not sb_configurado():
        return error('Base de datos no configurada.', 500)
    if not SOL_ID_RE.match(sol_id):
        return error('Código de solicitud inválido.', 400)
    data = request.get_json(silent=True) or {}
    cambios = {}
    # Lo que registró el script de SAP no se edita a mano (ni desde el Panel): solo queda abierto lo que el script no llenó.
    if 'pedido_sap' in data or 'factura_sd' in data:
        try:
            rm = requests.get(f'{SUPABASE_URL}/rest/v1/{SUPABASE_TABLE}',
                              params={'select': 'estado_sap,pedido_auto,factura_sd_auto,estado_factura,estado_cobranza,tipo_doc', 'sol_id': f'eq.{sol_id}'},
                              headers=sb_headers(), timeout=15)
            if rm.status_code == 400 and 'column' in (rm.text or '').lower():
                return error('Faltan las columnas pedido_auto y factura_sd_auto en Supabase (ejecuta ACTUALIZAR_SUPABASE_campos_automaticos.sql).', 409)
            rm.raise_for_status()
            marca = (rm.json() or [None])[0]
        except Exception as ex:
            log.error('SAP %s leer marcas: %s', sol_id, ex)
            return error('No se pudo leer la solicitud. Intenta de nuevo.', 502)
        if not marca:
            return error('No se encontró la solicitud.', 404)
        if 'pedido_sap' in data and marca.get('pedido_auto') is True and marca.get('estado_sap') == 'Creado':
            return error('El n.º de pedido lo registró el script de SAP y no se puede editar a mano.', 409)
        if 'factura_sd' in data and marca.get('factura_sd_auto') is True:
            return error('La factura SD la registró el script de SAP y no se puede editar a mano.', 409)
    if 'pedido_sap' in data:
        p = normalizar_doc(data.get('pedido_sap'))
        if p and not PEDIDO_RE.match(p):
            return error('El n.º de pedido debe llevar solo dígitos (entre 5 y 12).', 400)
        cambios['pedido_sap'] = p or None
        cambios['pedido_auto'] = False if p else None   # anotado a mano: no es del script, se puede corregir
        if p:   # anotado a mano: queda como creado para que el script no lo vuelva a crear
            cambios.update({'estado_sap': 'Creado', 'fecha_pedido_sap': ahora(), 'error_sap': None})
    if 'factura_numero' in data:
        n = re.sub(r'\s', '', str(data.get('factura_numero') or '')).upper()
        if n and not FACTURA_NUM_RE.match(n):
            return error('El n.º de factura solo puede llevar letras, números y guiones (por ejemplo F001-00001234).', 400)
        try:
            rf2 = requests.get(f'{SUPABASE_URL}/rest/v1/{SUPABASE_TABLE}',
                               params={'select': 'estado,estado_factura,numero_oficial,factura_numero,estado_sap,estado_cobranza,tipo_doc,fecha_factura_sd', 'sol_id': f'eq.{sol_id}', 'limit': 1},
                               headers=sb_headers(), timeout=15)
            rf2.raise_for_status()
            act = (rf2.json() or [None])[0]
        except Exception as ex:
            log.error('SAP %s leer N° factura: %s', sol_id, ex)
            return error('No se pudo leer la solicitud. Intenta de nuevo.', 502)
        if not act:
            return error('No se encontró la solicitud.', 404)
        oficial = str(act.get('numero_oficial') or '').strip().upper()
        if act.get('estado_factura') == 'Facturado' and oficial and str(act.get('factura_numero') or '').strip().upper() == oficial:
            return error('El N° Factura lo registró el script de SAP y no se puede editar a mano.', 409)
        if not n and act.get('estado') in ('Facturado', 'Enviado'):
            return error('No se puede dejar vacío el N° Factura de una solicitud que ya está «Facturado» o «Enviado».', 409)
        cambios['factura_numero'] = n or None
        # N.º de factura anotado a mano = «Asignar serie y correlativo» ya hecho (IDCP + ZSDP001): la solicitud queda igual que si lo
        # hubiera hecho el script, con los pasos anteriores completos. No se pisa nada que ya esté registrado.
        if n and act.get('tipo_doc') == 'Factura' and act.get('estado_factura') != 'Facturado':
            t = ahora()
            cambios.update({'estado_factura': 'Facturado', 'fecha_envio_sunat': t, 'error_factura': None, 'paso_error': None})
            if act.get('estado_sap') != 'Creado':
                cambios.update({'estado_sap': 'Creado', 'fecha_pedido_sap': t, 'error_sap': None})
            if act.get('estado_cobranza') != 'Liberado':
                cambios.update({'estado_cobranza': 'Liberado', 'fecha_liberado': t})
            if not act.get('fecha_factura_sd'):
                cambios['fecha_factura_sd'] = t
            if act.get('estado') == 'Pendiente':
                cambios.update({'estado': 'Facturado', 'fecha_respuesta': t, 'fecha_facturado': t})
    if 'factura_sd' in data:
        f = normalizar_doc(data.get('factura_sd'))
        if f and not FACTURA_SD_RE.match(f):
            return error('La factura SD debe empezar con 9 y llevar solo dígitos.', 400)
        cambios['factura_sd'] = f or None
        cambios['factura_sd_auto'] = False if f else None
        # Factura SD hecha a mano (VF01 fuera del script): la solicitud queda lista para «Asignar serie y correlativo».
        # Si SAP dejó facturar es porque Cobranza ya liberó el pedido, así que también se marca como liberado.
        if f and marca.get('estado_sap') in ('Creado', 'Error', None, '') and marca.get('tipo_doc') == 'Factura' and not marca.get('estado_factura'):
            if marca.get('estado_sap') != 'Creado':     # el pedido lo creaste tú en SAP (sin n.º en el portal): ya no está «con error» ni «pendiente»
                cambios.update({'estado_sap': 'Creado', 'fecha_pedido_sap': ahora(), 'error_sap': None})
            cambios.update({'estado_factura': 'Con factura SD', 'fecha_factura_sd': ahora(), 'error_factura': None, 'paso_error': None})
            if marca.get('estado_cobranza') != 'Liberado':
                cambios.update({'estado_cobranza': 'Liberado', 'fecha_liberado': ahora()})
        elif not f and marca.get('estado_factura') == 'Con factura SD' and marca.get('factura_sd_auto') is False:
            cambios.update({'estado_factura': None, 'fecha_factura_sd': None})      # se borró el número a mano: vuelve a la etapa anterior
    if 'autoriza_reproceso' in data:
        cambios['autoriza_reproceso'] = data.get('autoriza_reproceso') is True
    if data.get('reintentar') is True:
        cambios.update({'estado_sap': None, 'error_sap': None, 'pedido_auto': None})
    # Cobranza / factura de clientes externos: solo se puede reiniciar lo que quedó en Borrador o con error
    # (así «Reintentar» no vuelve a crear el pedido ni duplica una factura).
    if data.get('reintentar_factura') is True or data.get('reiniciar_cobranza') is True or data.get('numero_oficial'):
        if data.get('reintentar_factura') is True:
            try:
                rf = requests.get(f'{SUPABASE_URL}/rest/v1/{SUPABASE_TABLE}', params={'select': 'estado_factura,paso_error,factura_sd', 'sol_id': f'eq.{sol_id}'},
                                  headers=sb_headers(), timeout=15)
                rf.raise_for_status()
                fila = (rf.json() or [None])[0]
            except Exception as ex:
                log.error('SAP %s leer factura: %s', sol_id, ex)
                return error('No se pudo leer la solicitud. Intenta de nuevo.', 502)
            if not fila:
                return error('No se encontró la solicitud.', 404)
            est = fila.get('estado_factura') or ''
            if est == 'Error':
                paso = fila.get('paso_error') or 'VF01'
            elif est in ('IDCP en proceso', 'ZSDP001 en proceso'):
                paso = est.split(' ')[0]
            else:
                return error('Esa solicitud no está en un estado que se pueda reiniciar.', 409)
            if paso not in EXT_PASOS or (paso == 'VF01' and fila.get('factura_sd')):
                return error('Esa solicitud no está en un estado que se pueda reiniciar.', 409)
            filtro = {'sol_id': f'eq.{sol_id}', 'estado_factura': f'eq.{est}'}
            if paso == 'VF01':
                filtro['factura_sd'] = 'is.null'
            camb = {'estado_factura': EXT_PASOS[paso][0], 'error_factura': None, 'paso_error': None}
        elif data.get('numero_oficial'):
            # Anotar a mano el n.º oficial (si IDCP numeró pero el script no lo pudo leer): queda «Numerado» y sigue a ZSDP001
            of = limpiar(data.get('numero_oficial'), 25).upper()
            if not OFICIAL_RE.match(of):
                return error('El n.º oficial no tiene el formato 01-0F001-0046821.', 400)
            filtro = {'sol_id': f'eq.{sol_id}', 'factura_sd': 'not.is.null',
                      'or': '(estado_factura.eq."Con factura SD",estado_factura.eq.Numerado,estado_factura.eq.Error,estado_factura.eq."IDCP en proceso")'}
            camb = {'numero_oficial': of, 'estado_factura': 'Numerado', 'error_factura': None, 'paso_error': None}
        else:
            filtro = {'sol_id': f'eq.{sol_id}', 'factura_sd': 'is.null', 'estado_cobranza': 'eq.Borrador'}
            camb = {'estado_cobranza': None, 'cobranza_ref': None}
        try:
            r = requests.patch(f'{SUPABASE_URL}/rest/v1/{SUPABASE_TABLE}', params=filtro,
                               headers=sb_headers({'Prefer': 'return=representation'}), json=camb, timeout=15)
            if r.status_code == 400 and 'column' in (r.text or '').lower():
                return error(FALTAN_COLUMNAS_COB, 409)
            r.raise_for_status()
            if not r.json():
                return error('Esa solicitud no está en un estado que se pueda reiniciar.', 409)
        except Exception as ex:
            log.error('SAP %s reiniciar: %s', sol_id, ex)
            return error('No se pudo guardar el cambio. Intenta de nuevo en unos minutos.', 502)
        if not cambios:
            return jsonify({'ok': True}), 200
    if not cambios:
        return error('No hay nada que guardar.', 400)
    ok, mensaje, codigo = _patch_solicitud(sol_id, cambios)
    return (jsonify({'ok': True}), 200) if ok else error(mensaje, codigo)


# ─── CONEXIÓN CON EL SCRIPT DE SAP (corre en el computador de la administradora; entra con una llave aparte) ──
def agente(fn):
    """Protege las rutas /sap/*: solo quien tenga la llave SAP_AGENT_KEY (Render → Environment)."""
    @wraps(fn)
    def envoltura(*args, **kwargs):
        if len(SAP_AGENT_KEY) < 32:
            return error('La conexión con SAP no está activada en el servidor.', 503)
        if not sb_configurado():
            return error('Base de datos no configurada.', 500)
        clave = request.headers.get('X-Agent-Key', '')
        if not hmac.compare_digest(clave.encode('utf-8'), SAP_AGENT_KEY.encode('utf-8')):
            if not dentro_del_limite(f'agente:{ip_cliente()}', 10, 600):
                return error('Demasiados intentos. Espera unos minutos.', 429)
            return error('No autorizado.', 401)
        return fn(*args, **kwargs)
    return envoltura


# ─── ENTREGA AL CLIENTE (BizLinks → correo en Outlook) ───────────────────────────────────────
# El script de entrega pide las facturas ya enviadas a SUNAT (estado «Facturado») que aún no se entregan, y va informando:
#   En proceso → Borrador (correo listo en Outlook) → Enviado (ya lo enviaste; la solicitud pasa a «Enviado»)  ·  o Error.
ENT_ESTADOS = ('En proceso', 'Borrador', 'Enviado', 'Error')
FALTAN_COLUMNAS_ENT = 'Faltan las columnas de entrega en Supabase. Ejecuta el archivo ACTUALIZAR_SUPABASE_entrega.sql.'


@app.route('/sap/entrega', methods=['GET'])
@agente
def entrega_lista():
    """?estado=pendientes (por defecto: Facturado sin entregar, o con error para reintentar) | borradores (correos por confirmar envío)."""
    modo = request.args.get('estado', 'pendientes')
    filtro = {'select': '*', 'estado_sap': 'eq.Creado', 'tipo_doc': 'eq.Factura', 'order': 'fecha_facturado.asc', 'limit': '100'}
    if modo == 'borradores':
        filtro['entrega_estado'] = 'eq.Borrador'
    else:
        filtro.update({'estado_factura': 'eq.Facturado', 'estado': 'eq.Facturado', 'factura_numero': 'not.is.null',
                       'or': '(entrega_estado.is.null,entrega_estado.eq.Error)'})
    try:
        r = requests.get(f'{SUPABASE_URL}/rest/v1/{SUPABASE_TABLE}', params=filtro, headers=sb_headers(), timeout=20)
        if r.status_code == 400:
            return error(FALTAN_COLUMNAS_ENT, 409)
        r.raise_for_status()
        return jsonify({'solicitudes': r.json()}), 200
    except Exception as ex:
        log.error('SAP entrega lista: %s', ex)
        return error('No se pudo leer la lista de entregas.', 502)


@app.route('/sap/entrega/estado', methods=['POST'])
@agente
def entrega_estado():
    data = request.get_json(silent=True) or {}
    sol_id, res = limpiar(data.get('sol_id'), 40), limpiar(data.get('resultado'), 12)
    if not SOL_ID_RE.match(sol_id) or res not in ENT_ESTADOS:
        return error('Datos inválidos.', 400)
    filtro = {'sol_id': f'eq.{sol_id}', 'estado_sap': 'eq.Creado', 'estado_factura': 'eq.Facturado'}
    if res == 'En proceso':
        filtro['or'] = '(entrega_estado.is.null,entrega_estado.eq.Error)'
        cambios = {'entrega_estado': 'En proceso', 'entrega_error': None}
    elif res == 'Borrador':
        filtro['or'] = '(entrega_estado.is.null,entrega_estado.eq.En proceso,entrega_estado.eq.Error)'
        cambios = {'entrega_estado': 'Borrador', 'entrega_ref': limpiar(data.get('ref'), 120) or None, 'entrega_error': None}
    elif res == 'Enviado':
        filtro['entrega_estado'] = 'in.(Borrador,En proceso)'
        cambios = {'entrega_estado': 'Enviado', 'fecha_entrega': limpiar(data.get('fecha'), 40) or ahora()}
    else:
        filtro['or'] = '(entrega_estado.is.null,entrega_estado.eq.En proceso,entrega_estado.eq.Error)'
        cambios = {'entrega_estado': 'Error', 'entrega_error': limpiar(data.get('error'), 290) or 'Error sin detalle'}
    try:
        r = requests.patch(f'{SUPABASE_URL}/rest/v1/{SUPABASE_TABLE}', params=filtro,
                           headers=sb_headers({'Prefer': 'return=representation'}), json=cambios, timeout=20)
        if r.status_code == 400 and 'column' in (r.text or '').lower():
            return error(FALTAN_COLUMNAS_ENT, 409)
        r.raise_for_status()
        hecho = r.json()
        if res == 'Enviado' and hecho:
            # El correo ya salió: la solicitud pasa a «Enviado» (solo si seguía «Facturado»)
            t = cambios['fecha_entrega']
            requests.patch(f'{SUPABASE_URL}/rest/v1/{SUPABASE_TABLE}', params={'sol_id': f'eq.{sol_id}', 'estado': 'eq.Facturado'},
                           headers=sb_headers(), json={'estado': 'Enviado', 'fecha_envio': t}, timeout=20)
        return jsonify({'ok': True, 'actualizadas': len(hecho)}), 200
    except Exception as ex:
        log.error('SAP entrega estado: %s', ex)
        return error('No se pudo guardar el cambio. Intenta de nuevo.', 502)


@app.route('/sap/pendientes', methods=['GET'])
@agente
def sap_pendientes():
    """Solicitudes que el script de SAP todavía no procesó, con el detalle de sus líneas (las más antiguas primero)."""
    try:
        limite = min(max(int(request.args.get('limite', 20)), 1), 50)
    except ValueError:
        limite = 20
    try:
        r = requests.get(f'{SUPABASE_URL}/rest/v1/{SUPABASE_TABLE}',
                         params={'select': '*', 'estado': 'eq.Pendiente', 'estado_sap': 'is.null',
                                 'order': 'fecha_solicitud.asc', 'limit': limite}, headers=sb_headers(), timeout=20)
        if r.status_code == 400:
            return error('Faltan las columnas de SAP en Supabase. Ejecuta el archivo ACTUALIZAR_SUPABASE_sap.sql.', 409)
        r.raise_for_status()
        filas = r.json()
        por_sol = {}
        ids = [f['sol_id'] for f in filas if SOL_ID_RE.match(str(f.get('sol_id', '')))]
        if ids:
            rl = requests.get(f'{SUPABASE_URL}/rest/v1/{LINEAS_TABLE}',
                              params={'select': '*', 'sol_id': 'in.(' + ','.join(ids) + ')', 'order': 'linea.asc'},
                              headers=sb_headers(), timeout=20)
            if rl.ok:
                for l in rl.json():
                    por_sol.setdefault(l['sol_id'], []).append(l)
            else:
                log.error('SAP pendientes: no se pudieron leer las líneas: %s', rl.status_code)
    except Exception as ex:
        log.error('SAP pendientes: %s', ex)
        return error('No se pudo leer las solicitudes. Intenta de nuevo en un momento.', 502)
    return jsonify({'solicitudes': [{**f, 'lineas': por_sol.get(f['sol_id'], [])} for f in filas]}), 200


@app.route('/sap/resultado', methods=['POST'])
@agente
def sap_resultado():
    """El script informa qué pasó con una solicitud: Creado (con su n.º de pedido), Error (con el motivo) o Manual (no se automatiza)."""
    data = request.get_json(silent=True) or {}
    sol_id = limpiar(data.get('sol_id'), 40)
    resultado = limpiar(data.get('resultado'), 12)
    if not SOL_ID_RE.match(sol_id) or resultado not in RESULTADOS_SAP:
        return error('Datos inválidos.', 400)
    cambios = {'estado_sap': resultado, 'error_sap': limpiar(data.get('error'), 300) or None}
    if resultado == 'Creado':
        p = normalizar_doc(data.get('pedido_sap'))
        if not PEDIDO_RE.match(p):
            return error('El n.º de pedido debe empezar con 2 (factura) o 6 (nota de crédito).', 400)
        cambios.update({'pedido_sap': p, 'fecha_pedido_sap': ahora(), 'error_sap': None, 'pedido_auto': True})
    ok, mensaje, codigo = _patch_solicitud(sol_id, cambios)
    return (jsonify({'ok': True}), 200) if ok else error(mensaje, codigo)


# ─── COBRANZA Y FACTURA SD DE CLIENTES EXTERNOS ────────────────────────────────────────────
# Después de crear el pedido (Z002) el script arma el correo a Cobranza; cuando ellos responden «LIBERADO» el script
# hace la VF01 y anota la factura SD. Aquí solo se guarda cada avance (los pasos los hace el script en el computador).
COB_ESTADOS = ('Borrador', 'Enviado', 'Liberado')
EXT_PASOS = {   # paso: (estado desde el que se toma, estado «en proceso», estado al terminar bien) — la VF01 conserva «En proceso»
    'VF01': (None, 'En proceso', 'Con factura SD'),
    'IDCP': ('Con factura SD', 'IDCP en proceso', 'Numerado'),
    'ZSDP001': ('Numerado', 'ZSDP001 en proceso', 'Facturado'),
}
COB_REF_RE = re.compile(r'^COB-\d{8}-\d{4}-[A-Z0-9]{4}$')
COB_CAMPOS = ('sol_id,solicitante,cliente,id_cliente,sociedad,tipo_doc,pedido_sap,monto_total,moneda,estado_sap,'
              'estado_cobranza,cobranza_ref,fecha_cobranza,fecha_liberado,estado_factura,error_factura,factura_sd,autoriza_reproceso')
FALTAN_COLUMNAS_COB = 'Faltan las columnas de Cobranza en Supabase. Ejecuta el archivo ACTUALIZAR_SUPABASE_cobranza.sql.'


@app.route('/sap/cobranza', methods=['GET'])
@agente
def sap_cobranza_lista():
    """Pedidos de facturas ya creados en SAP que todavía no tienen factura SD, con su avance con Cobranza."""
    try:
        limite = min(max(int(request.args.get('limite', 200)), 1), 500)
    except ValueError:
        limite = 200
    try:
        r = requests.get(f'{SUPABASE_URL}/rest/v1/{SUPABASE_TABLE}',
                         params={'select': COB_CAMPOS, 'estado': 'eq.Pendiente', 'estado_sap': 'eq.Creado',
                                 'pedido_sap': 'not.is.null', 'factura_sd': 'is.null', 'tipo_doc': 'eq.Factura',
                                 'order': 'fecha_pedido_sap.asc', 'limit': limite},
                         headers=sb_headers(), timeout=20)
        if r.status_code == 400:
            return error(FALTAN_COLUMNAS_COB, 409)
        r.raise_for_status()
        return jsonify({'solicitudes': r.json()}), 200
    except Exception as ex:
        log.error('SAP cobranza lista: %s', ex)
        return error('No se pudo leer los pedidos. Intenta de nuevo en un momento.', 502)


@app.route('/sap/cobranza/estado', methods=['POST'])
@agente
def sap_cobranza_estado():
    """El script avisa el avance con Cobranza de varios pedidos a la vez: {sol_ids:[…], estado: Borrador|Enviado|Liberado,
    ref?, fecha?}. Borrador = correo armado en Outlook (aún sin enviar); Enviado = ya salió; Liberado = Cobranza respondió LIBERADO."""
    data = request.get_json(silent=True) or {}
    ids, estado = data.get('sol_ids'), limpiar(data.get('estado'), 12)
    if not isinstance(ids, list) or not ids or len(ids) > 100 or estado not in COB_ESTADOS:
        return error('Datos inválidos.', 400)
    ids = [limpiar(x, 40) for x in ids]
    if not all(SOL_ID_RE.match(x) for x in ids):
        return error('Datos inválidos.', 400)
    filtro = {'sol_id': 'in.(' + ','.join(ids) + ')', 'estado_sap': 'eq.Creado', 'factura_sd': 'is.null'}
    if estado == 'Borrador':
        ref = limpiar(data.get('ref'), 30)
        if not COB_REF_RE.match(ref):
            return error('Código de correo inválido.', 400)
        # Barrido: un correo nuevo puede volver a incluir pedidos que quedaron sin enviar (Borrador) o sin respuesta de Cobranza (Enviado)
        filtro['or'] = '(estado_cobranza.is.null,estado_cobranza.eq.Borrador,estado_cobranza.eq.Enviado)'
        cambios = {'estado_cobranza': 'Borrador', 'cobranza_ref': ref}
    elif estado == 'Enviado':
        filtro['estado_cobranza'] = 'eq.Borrador'
        cambios = {'estado_cobranza': 'Enviado', 'fecha_cobranza': limpiar(data.get('fecha'), 40) or ahora()}
    else:
        filtro['estado_cobranza'] = 'in.(Borrador,Enviado)'
        cambios = {'estado_cobranza': 'Liberado', 'fecha_liberado': limpiar(data.get('fecha'), 40) or ahora()}
        if data.get('ref'):
            filtro['cobranza_ref'] = 'eq.' + limpiar(data.get('ref'), 30)
    try:
        r = requests.patch(f'{SUPABASE_URL}/rest/v1/{SUPABASE_TABLE}', params=filtro,
                           headers=sb_headers({'Prefer': 'return=representation'}), json=cambios, timeout=20)
        if r.status_code == 400 and 'column' in (r.text or '').lower():
            return error(FALTAN_COLUMNAS_COB, 409)
        r.raise_for_status()
        return jsonify({'ok': True, 'actualizadas': len(r.json())}), 200
    except Exception as ex:
        log.error('SAP cobranza estado: %s', ex)
        return error('No se pudo guardar el cambio. Intenta de nuevo.', 502)


# ─── ÓRDENES DESDE EL PANEL (botones «Masivo») ───────────────────────────────────────────────
# El Panel no ejecuta SAP: deja una orden en cola y el script (modo --escuchar, en tu PC) la toma, la ejecuta y reporta el resultado.
ORDEN_ACCIONES = {'pedido': 'Generar pedido', 'liberacion': 'Enviar a liberación', 'factura_sd': 'Generar factura SD',
                  'serie': 'Asignar serie y correlativo', 'entrega': 'Enviar al cliente', 'boletos': 'Emitir boletas gratuitas', 'boletos_nc': 'Anular boletas con Nota de Crédito'}
AGENTE_VISTO = {'t': None}
FALTA_ORDENES = 'Falta la tabla ordenes_sap en Supabase (ejecuta ACTUALIZAR_SUPABASE_ordenes.sql).'


def _ordenes_url():
    return f'{SUPABASE_URL}/rest/v1/ordenes_sap'


def _liberar_ordenes_viejas():
    """Una orden «En curso» desde hace más de 60 min: el script se cerró sin avisar; se libera para poder pedirla otra vez."""
    hace = (datetime.now(timezone.utc) - timedelta(minutes=60)).isoformat()
    requests.patch(_ordenes_url(), params={'estado': 'eq.En curso', 'tomado': f'lt.{hace}'}, headers=sb_headers({'Prefer': 'return=minimal'}),
                   json={'estado': 'Error', 'terminado': ahora(), 'resumen': 'El script no informó el resultado (se cerró o se perdió la conexión).'}, timeout=15)


@app.route('/sap/ordenes/<int:orden_id>/cancelar', methods=['POST'])
@protegido(solo_admin=True)
def cancelar_orden(orden_id):
    """La administradora cancela una orden que quedó en espera o trabada (así vuelve a quedar libre el botón)."""
    if not sb_configurado():
        return error('Base de datos no configurada.', 500)
    try:
        r = requests.patch(_ordenes_url(), params={'id': f'eq.{orden_id}', 'estado': 'in.(Pendiente,"En curso")'},
                           headers=sb_headers({'Prefer': 'return=representation'}),
                           json={'estado': 'Error', 'terminado': ahora(), 'resumen': 'Cancelada desde el Panel.'}, timeout=15)
        r.raise_for_status()
        return jsonify({'ok': True, 'canceladas': len(r.json())}), 200
    except Exception as ex:
        log.error('Cancelar orden %s: %s', orden_id, ex)
        return error('No se pudo cancelar la orden. Intenta de nuevo.', 502)


@app.route('/sap/ordenes', methods=['POST'])
@protegido(solo_admin=True)
def crear_orden():
    """La administradora pide una acción masiva: {accion: pedido|liberacion|factura_sd|serie}."""
    if not sb_configurado():
        return error('Base de datos no configurada.', 500)
    data = request.get_json(silent=True) or {}
    accion = limpiar(data.get('accion'), 20)
    if accion not in ORDEN_ACCIONES:
        return error('Acción no válida.', 400)
    sol_ids = None
    if data.get('sol_ids') is not None:                    # selección hecha en el Panel (vale para los 4 pasos)
        crudo = data.get('sol_ids')
        if not isinstance(crudo, list) or not (1 <= len(crudo) <= 100):
            return error('Selecciona entre 1 y 100 solicitudes.', 400)
        sol_ids = sorted({str(x).strip() for x in crudo})
        if any(not re.fullmatch(r'SOL-[A-Z0-9]{4,12}', x) for x in sol_ids):
            return error('Códigos de solicitud no válidos.', 400)
    try:
        _liberar_ordenes_viejas()
        r = requests.get(_ordenes_url(), params={'select': 'id,accion,estado', 'accion': f'eq.{accion}',
                                                  'estado': 'in.(Pendiente,"En curso")', 'limit': 1}, headers=sb_headers(), timeout=15)
        if r.status_code in (400, 404):
            return error(FALTA_ORDENES, 409)
        r.raise_for_status()
        if r.json():
            return error(f'«{ORDEN_ACCIONES[accion]}» ya está en cola o en curso. Espera a que termine.', 409)
        quien = g.usuario['nombre'] if getattr(g, 'usuario', None) else None
        cuerpo = {'accion': accion, 'solicitado_por': quien}
        if sol_ids:
            cuerpo['sol_ids'] = sol_ids
        r2 = requests.post(_ordenes_url(), headers=sb_headers({'Prefer': 'return=representation'}),
                           json=cuerpo, timeout=15)
        r2.raise_for_status()
        return jsonify({'ok': True, 'id': (r2.json() or [{}])[0].get('id')}), 200
    except Exception as ex:
        log.error('Orden %s: %s', accion, ex)
        return error('No se pudo registrar la orden. Intenta de nuevo.', 502)


@app.route('/sap/ordenes/estado', methods=['GET'])
@protegido()
def estado_ordenes():
    """Últimas órdenes y si el script está conectado (lo vio en los últimos 90 s)."""
    if not sb_configurado():
        return error('Base de datos no configurada.', 500)
    try:
        _liberar_ordenes_viejas()                      # una orden trabada ya no mantiene el botón bloqueado ni el «conectado» falso
    except Exception as ex:
        log.warning('No se pudieron liberar órdenes viejas: %s', ex)
    try:
        r = requests.get(_ordenes_url(), params={'select': 'id,accion,estado,solicitado_por,creado,tomado,terminado,resumen',
                                                  'order': 'id.desc', 'limit': 8}, headers=sb_headers(), timeout=15)
        if r.status_code in (400, 404):
            return error(FALTA_ORDENES, 409)
        r.raise_for_status()
    except Exception as ex:
        log.error('Estado de órdenes: %s', ex)
        return error('No se pudo leer el estado.', 502)
    ordenes = r.json()
    visto = AGENTE_VISTO['t']
    activo = bool(visto and (time.time() - visto) < 90) or any(o.get('estado') == 'En curso' for o in ordenes)
    return jsonify({'ordenes': ordenes, 'script_conectado': activo}), 200


@app.route('/sap/ordenes', methods=['GET'])
@agente
def ordenes_pendientes():
    """El script pregunta cada pocos segundos si hay órdenes (esto también lo marca como «conectado»)."""
    AGENTE_VISTO['t'] = time.time()
    try:
        r = requests.get(_ordenes_url(), params={'select': 'id,accion,creado,sol_ids', 'estado': 'eq.Pendiente', 'order': 'id.asc', 'limit': 10},
                         headers=sb_headers(), timeout=15)
        if r.status_code in (400, 404):
            return error(FALTA_ORDENES, 409)
        r.raise_for_status()
        return jsonify({'ordenes': r.json()}), 200
    except Exception as ex:
        log.error('Órdenes pendientes: %s', ex)
        return error('No se pudo leer las órdenes.', 502)


@app.route('/sap/ordenes/<int:orden_id>/estado', methods=['GET'])
@agente
def orden_estado_agente(orden_id):
    """El script pregunta si su orden sigue «En curso» (si la cancelaste desde el Panel, ya no lo está y el script se detiene)."""
    AGENTE_VISTO['t'] = time.time()
    try:
        r = requests.get(_ordenes_url(), params={'select': 'id,estado,resumen', 'id': f'eq.{orden_id}', 'limit': 1}, headers=sb_headers(), timeout=15)
        r.raise_for_status()
        filas = r.json()
    except Exception as ex:
        log.error('Estado de la orden %s: %s', orden_id, ex)
        return error('No se pudo leer la orden.', 502)
    if not filas:
        return error('Orden no encontrada.', 404)
    return jsonify({'estado': filas[0].get('estado'), 'resumen': filas[0].get('resumen')}), 200


@app.route('/sap/ordenes/<int:orden_id>', methods=['POST'])
@agente
def orden_avance(orden_id):
    """El script informa: {estado: En curso|Terminada|Error, resumen?}. «En curso» solo se acepta una vez."""
    AGENTE_VISTO['t'] = time.time()
    data = request.get_json(silent=True) or {}
    estado = limpiar(data.get('estado'), 12)
    if estado not in ('En curso', 'Terminada', 'Error'):
        return error('Datos inválidos.', 400)
    filtro = {'id': f'eq.{orden_id}'}
    if estado == 'En curso':
        filtro['estado'] = 'eq.Pendiente'
        cambios = {'estado': 'En curso', 'tomado': ahora()}
    else:
        filtro['estado'] = 'eq.En curso'
        cambios = {'estado': estado, 'terminado': ahora(), 'resumen': limpiar(data.get('resumen'), 400) or None}
    try:
        r = requests.patch(_ordenes_url(), params=filtro, headers=sb_headers({'Prefer': 'return=representation'}), json=cambios, timeout=15)
        r.raise_for_status()
        if not r.json():
            return error('Esa orden no está en el estado esperado (la tomó otra corrida o ya terminó).', 409)
        return jsonify({'ok': True}), 200
    except Exception as ex:
        log.error('Orden %s: %s', orden_id, ex)
        return error('No se pudo guardar el avance.', 502)


@app.route('/sap/factura', methods=['POST'])
@agente
def sap_factura_externo():
    """El script avisa un paso de la factura de una solicitud liberada por Cobranza:
    {sol_id, paso?: VF01|IDCP|ZSDP001 (por defecto VF01), resultado: En proceso|OK|Error, factura_sd?, numero_oficial?, error?}.
    «En proceso» solo se acepta una vez (así dos corridas no hacen dos veces el mismo paso).
    Estados: vacío → En proceso (VF01) → Con factura SD → IDCP en proceso → Numerado → ZSDP001 en proceso → Facturado.
    «Facturado» (ya enviado a SUNAT) es lo único que cambia el estado de la solicitud a Facturado."""
    data = request.get_json(silent=True) or {}
    sol_id, resultado = limpiar(data.get('sol_id'), 40), limpiar(data.get('resultado'), 12)
    paso = limpiar(data.get('paso'), 10).upper() or 'VF01'
    if not SOL_ID_RE.match(sol_id) or resultado not in ('En proceso', 'OK', 'Error') or paso not in EXT_PASOS:
        return error('Datos inválidos.', 400)
    desde, en_proceso, hecho = EXT_PASOS[paso]
    filtro = {'sol_id': f'eq.{sol_id}', 'estado_sap': 'eq.Creado'}
    if paso == 'VF01':
        filtro['factura_sd'] = 'is.null'
    else:
        filtro['factura_sd'] = 'not.is.null'
    despues_de_envio = False
    if resultado == 'En proceso':
        filtro.update(_filtro_estado_factura(desde))
        if paso == 'VF01':
            filtro['estado_cobranza'] = 'eq.Liberado'
        cambios = {'estado_factura': en_proceso, 'error_factura': None, 'paso_error': None}
    elif resultado == 'OK':
        filtro['estado_factura'] = f'eq.{en_proceso}'
        cambios = {'estado_factura': hecho, 'error_factura': None, 'paso_error': None}
        if paso == 'VF01':
            f = normalizar_doc(data.get('factura_sd'))
            if not FACTURA_SD_RE.match(f):
                return error('La factura SD debe empezar con 9 y llevar solo dígitos.', 400)
            cambios.update({'factura_sd': f, 'fecha_factura_sd': ahora(), 'factura_sd_auto': True})
        if data.get('numero_oficial'):
            of = limpiar(data.get('numero_oficial'), 25).upper()
            if not OFICIAL_RE.match(of):
                return error('El n.º oficial no tiene el formato 01-0F001-0046821.', 400)
            cambios['numero_oficial'] = of
        if paso == 'ZSDP001':
            cambios['fecha_envio_sunat'] = ahora()
            despues_de_envio = True
    else:
        filtro['estado_factura'] = f'eq.{en_proceso}'
        cambios = {'estado_factura': 'Error', 'paso_error': paso, 'error_factura': limpiar(data.get('error'), 300) or 'Error sin detalle'}
    try:
        r = requests.patch(f'{SUPABASE_URL}/rest/v1/{SUPABASE_TABLE}', params=filtro,
                           headers=sb_headers({'Prefer': 'return=representation'}), json=cambios, timeout=15)
        if r.status_code == 400 and 'column' in (r.text or '').lower():
            return error(FALTAN_COLUMNAS_COB, 409)
        r.raise_for_status()
        if not r.json():
            return error(f'Esa solicitud no está en el estado esperado para {paso} (la tomó otra corrida o ya avanzó).', 409)
        if despues_de_envio:
            # Recién ahora la solicitud cuenta como «Facturado» (ya está en SUNAT), y con su N° Factura completo (el n.º oficial) en el
            # MISMO guardado: nunca queda «Facturado» con el número vacío. Si ya había uno anotado a mano, no se pisa. Nunca retrocede un estado.
            t = ahora()
            fila = r.json()[0] or {}
            oficial = str(fila.get('numero_oficial') or '').strip().upper()
            poner_num = bool(OFICIAL_RE.match(oficial)) and not str(fila.get('factura_numero') or '').strip()
            cambios2 = {'estado': 'Facturado', 'fecha_respuesta': t, 'fecha_facturado': t}
            if poner_num:
                cambios2['factura_numero'] = oficial
            r2 = requests.patch(f'{SUPABASE_URL}/rest/v1/{SUPABASE_TABLE}', params={'sol_id': f'eq.{sol_id}', 'estado': 'eq.Pendiente'},
                                headers=sb_headers({'Prefer': 'return=minimal'}), json=cambios2, timeout=15)
            if not r2.ok:
                log.error('SAP factura %s: ZSDP001 guardado pero no se pudo marcar Facturado: %s', sol_id, r2.status_code)
            if poner_num:                                    # si la solicitud ya no estaba «Pendiente», igual se completa el número
                try:
                    requests.patch(f'{SUPABASE_URL}/rest/v1/{SUPABASE_TABLE}', params={'sol_id': f'eq.{sol_id}', 'factura_numero': 'is.null'},
                                   headers=sb_headers({'Prefer': 'return=minimal'}), json={'factura_numero': oficial}, timeout=15)
                except Exception as ex2:
                    log.error('SAP factura %s: no se pudo completar el N° Factura: %s', sol_id, ex2)
    except Exception as ex:
        log.error('SAP factura %s %s: %s', sol_id, paso, ex)
        return error('No se pudo guardar el resultado. Intenta de nuevo.', 502)
    return jsonify({'ok': True}), 200


@app.route('/sap/externos/facturar', methods=['GET'])
@agente
def sap_externos_facturar():
    """Facturas SD de clientes externos que ya tienen VF01 y todavía no llegan a SUNAT (Con factura SD o Numerado),
    con el detalle de sus líneas, el lote y libro de IDCP por org. de ventas y qué clientes paran en la VF01."""
    try:
        limite = min(max(int(request.args.get('limite', 200)), 1), 500)
    except ValueError:
        limite = 200
    try:
        r = requests.get(f'{SUPABASE_URL}/rest/v1/{SUPABASE_TABLE}',
                         params={'select': '*', 'estado_sap': 'eq.Creado', 'tipo_doc': 'eq.Factura', 'factura_sd': 'not.is.null',
                                 'or': '(estado_factura.eq."Con factura SD",estado_factura.eq.Numerado)',
                                 'order': 'fecha_factura_sd.asc', 'limit': limite}, headers=sb_headers(), timeout=20)
        if r.status_code == 400:
            return error(FALTAN_COLUMNAS_COB, 409)
        r.raise_for_status()
        filas = r.json()
        por_sol = {}
        ids = [f['sol_id'] for f in filas if SOL_ID_RE.match(str(f.get('sol_id', '')))]
        if ids:
            rl = requests.get(f'{SUPABASE_URL}/rest/v1/{LINEAS_TABLE}',
                              params={'select': '*', 'sol_id': 'in.(' + ','.join(ids) + ')', 'order': 'linea.asc'},
                              headers=sb_headers(), timeout=20)
            rl.raise_for_status()
            for l in rl.json():
                por_sol.setdefault(l['sol_id'], []).append(l)
        rr = requests.get(f'{SUPABASE_URL}/rest/v1/reglas_documentos', params={'select': 'id_cliente,solo_vf01', 'limit': 1000},
                          headers=sb_headers(), timeout=20)
        if rr.status_code == 400:     # sin la columna no se sabría qué clientes paran en VF01: mejor no avanzar nada
            return error('Falta la columna solo_vf01 en reglas_documentos (Supabase).', 409)
        rr.raise_for_status()
        solo = {str(x.get('id_cliente') or '').strip(): str(x.get('solo_vf01') or '').strip() for x in rr.json()}
        re_ = requests.get(f'{SUPABASE_URL}/rest/v1/{INT_EMPRESAS}',
                           params={'select': 'org_ventas,lote_idcp,libro_idcp', 'org_ventas': 'not.is.null', 'limit': 100},
                           headers=sb_headers(), timeout=15)
        re_.raise_for_status()
        lotes = {str(e.get('org_ventas') or '').strip().upper(): {'lote_idcp': str(e.get('lote_idcp') or '').strip().upper(),
                                                                  'libro_idcp': str(e.get('libro_idcp') or '').strip()} for e in re_.json()}
    except Exception as ex:
        log.error('SAP externos facturar: %s', ex)
        return error('No se pudo leer las facturas por avanzar. Intenta de nuevo en un momento.', 502)
    sols = [{**f, 'lineas': por_sol.get(f['sol_id'], []), 'solo_vf01': solo.get(str(f.get('id_cliente') or '').strip(), '')} for f in filas]
    return jsonify({'solicitudes': sols, 'lotes': lotes}), 200


@app.route('/sap/limpiar', methods=['POST'])
@agente
def sap_limpiar():
    """Borra el detalle de las líneas de los pedidos creados hace más de RETENCION_DIAS_LINEAS días."""
    limite = (datetime.now(timezone.utc) - timedelta(days=RETENCION_DIAS_LINEAS)).isoformat()
    try:
        r = requests.get(f'{SUPABASE_URL}/rest/v1/{SUPABASE_TABLE}',
                         params={'select': 'sol_id', 'estado_sap': 'eq.Creado', 'fecha_pedido_sap': f'lt.{limite}', 'limit': 500},
                         headers=sb_headers(), timeout=20)
        if r.status_code == 400:
            return error('Faltan las columnas de SAP en Supabase. Ejecuta el archivo ACTUALIZAR_SUPABASE_sap.sql.', 409)
        r.raise_for_status()
        ids = [f['sol_id'] for f in r.json() if SOL_ID_RE.match(str(f.get('sol_id', '')))]
        if ids:
            rd = requests.delete(f'{SUPABASE_URL}/rest/v1/{LINEAS_TABLE}', params={'sol_id': 'in.(' + ','.join(ids) + ')'},
                                 headers=sb_headers({'Prefer': 'return=minimal'}), timeout=20)
            if not rd.ok and rd.status_code != 404:
                log.error('SAP limpiar: Supabase respondió %s', rd.status_code)
                return error('No se pudo limpiar. Intenta de nuevo.', 502)
    except Exception as ex:
        log.error('SAP limpiar: %s', ex)
        return error('No se pudo limpiar. Intenta de nuevo.', 502)
    return jsonify({'ok': True, 'solicitudes_limpiadas': len(ids)}), 200


# ─── FACTURACIÓN DE INTERESES (préstamos intercompañía) ──────────────────────
# Solo la administradora. Ella sube el Excel «Relación de Préstamos Vigentes» en la pestaña Intereses del portal;
# se guarda un pedido por fila en intereses_pedidos y el script de SAP los crea (ZSIV, material 259).
# Las equivalencias empresa → org. de ventas / código SAP están en la tabla intereses_empresas (Supabase).
INT_EMPRESAS = 'intereses_empresas'
INT_PEDIDOS = 'intereses_pedidos'
INT_MAX_FILAS = 500
INT_ESTADOS = ('En proceso', 'Creado', 'Error')
ORG_VENTAS_RE = re.compile(r'^[A-Z0-9]{4}$')
CODIGO_SAP_RE = re.compile(r'^\d{5,10}$')
PERIODO_RE = re.compile(r'^\d{4}-\d{2}-\d{2}$')


def norm_empresa(valor):
    """«Tándem», «TANDEM » y «tandem» son la misma empresa: sin tildes, en mayúsculas y con un solo espacio."""
    t = unicodedata.normalize('NFKD', str(valor or ''))
    t = ''.join(c for c in t if not unicodedata.combining(c))
    return re.sub(r'\s+', ' ', t).strip().upper()


def solo_administradora(fn):
    """Más estricto que protegido(solo_admin=True): exige sesión iniciada aunque el portal esté en modo transición."""
    @wraps(fn)
    def envoltura(*args, **kwargs):
        if g.usuario is None:
            return error('Debes iniciar sesión.', 401)
        if not g.usuario['admin']:
            return error('Esta opción es solo para la administradora.', 403)
        if not sb_configurado():
            return error('Base de datos no configurada.', 500)
        return fn(*args, **kwargs)
    return protegido()(envoltura)


def _falta_tabla(r):
    return r.status_code in (404,) or (r.status_code == 400 and 'relation' in (r.text or '').lower()) or \
        'PGRST205' in (r.text or '') or 'does not exist' in (r.text or '')


AVISO_SQL_INTERESES = 'Faltan las tablas de intereses en Supabase. Ejecuta el archivo ACTUALIZAR_SUPABASE_intereses.sql.'


def empresas_intereses():
    """Lista de equivalencias {nombre_normalizado: {...}}. Lanza LookupError si la tabla no existe."""
    r = requests.get(f'{SUPABASE_URL}/rest/v1/{INT_EMPRESAS}',
                     params={'select': 'nombre_excel,org_ventas,codigo_sap,activo,solo_aviso', 'limit': 500},
                     headers=sb_headers(), timeout=15)
    if _falta_tabla(r):
        raise LookupError(AVISO_SQL_INTERESES)
    r.raise_for_status()
    salida = {}
    for f in r.json():
        if not es_si(f.get('activo', 'Si')):
            continue
        org = re.sub(r'\s', '', str(f.get('org_ventas') or '')).upper()
        cod = re.sub(r'\s', '', str(f.get('codigo_sap') or ''))
        salida[norm_empresa(f.get('nombre_excel'))] = {
            'nombre': str(f.get('nombre_excel') or '').strip(),
            'org_ventas': org if ORG_VENTAS_RE.match(org) else '',
            'codigo_sap': cod if CODIGO_SAP_RE.match(cod) else '',
            'org_invalida': bool(org) and not ORG_VENTAS_RE.match(org),
            'codigo_invalido': bool(cod) and not CODIGO_SAP_RE.match(cod),
            # Si = las facturas PARA esta empresa se emiten por otro medio: solo se avisa, no se crea pedido
            'solo_aviso': es_si(f.get('solo_aviso') or 'No'),
        }
    return salida


@app.route('/intereses/config', methods=['GET'])
@solo_administradora
def intereses_config():
    try:
        emp = empresas_intereses()
    except LookupError as ex:
        return error(str(ex), 409)
    except Exception as ex:
        log.error('Intereses config: %s', ex)
        return error('No se pudo leer la configuración de intereses. Intenta de nuevo.', 502)
    return jsonify({'empresas': list(emp.values())}), 200


@app.route('/intereses', methods=['GET'])
@solo_administradora
def intereses_listar():
    try:
        r = requests.get(f'{SUPABASE_URL}/rest/v1/{INT_PEDIDOS}',
                         params={'select': '*', 'order': 'periodo.desc,item.asc', 'limit': 3000},
                         headers=sb_headers(), timeout=20)
        if _falta_tabla(r):
            return error(AVISO_SQL_INTERESES, 409)
        r.raise_for_status()
    except Exception as ex:
        log.error('Intereses listar: %s', ex)
        return error('No se pudo leer los pedidos de intereses. Intenta de nuevo.', 502)
    return jsonify({'pedidos': r.json()}), 200


@app.route('/intereses/lote', methods=['POST'])
@solo_administradora
def intereses_lote():
    """Recibe las filas leídas del Excel. El servidor vuelve a resolver org. de ventas y código SAP desde Supabase
    (no confía en lo que calculó el navegador). Subir el mismo Excel otra vez no duplica: actualiza lo que aún
    no se creó y avisa si algo ya creado cambió de importe."""
    data = request.get_json(silent=True) or {}
    periodo = limpiar(data.get('periodo'), 10)
    filas = data.get('filas')
    if not PERIODO_RE.match(periodo):
        return error('No se reconoció la fecha de cierre del Excel.', 400)
    try:
        datetime.strptime(periodo, '%Y-%m-%d')
    except ValueError:
        return error('No se reconoció la fecha de cierre del Excel.', 400)
    if not isinstance(filas, list) or not filas:
        return error('El Excel no trae filas para facturar.', 400)
    if len(filas) > INT_MAX_FILAS:
        return error(f'Máximo {INT_MAX_FILAS} filas por carga.', 400)
    try:
        emp = empresas_intereses()
    except LookupError as ex:
        return error(str(ex), 409)
    except Exception as ex:
        log.error('Intereses lote (config): %s', ex)
        return error('No se pudo leer la configuración de intereses. Intenta de nuevo.', 502)

    validas, rechazadas, fuera, en_cero, vistos, solo_aviso = [], [], 0, 0, set(), []
    for x in filas:
        if not isinstance(x, dict):
            continue
        try:
            item = int(x.get('item'))
        except (TypeError, ValueError):
            rechazadas.append({'item': x.get('item'), 'motivo': 'La fila no tiene n.º de Item.'})
            continue
        presta, recibe = limpiar(x.get('presta'), 80), limpiar(x.get('recibe'), 80)
        importe = a_monto(x.get('importe'))
        if item in vistos:
            rechazadas.append({'item': item, 'motivo': 'El Item está repetido en el Excel.'})
            continue
        vistos.add(item)
        e_presta = emp.get(norm_empresa(presta))
        if not e_presta or not e_presta['org_ventas']:
            fuera += 1          # la emite otra empresa: no la facturas tú
            continue
        if importe is None or importe <= 0:
            en_cero += 1
            continue
        e_recibe = emp.get(norm_empresa(recibe))
        if e_recibe and e_recibe['solo_aviso']:
            # Se emite por otro medio (Hiraeth, Wuyak, Aontas…): no va a la cola de pedidos, solo se informa.
            solo_aviso.append({'item': item, 'presta': e_presta['nombre'] or presta, 'recibe': e_recibe['nombre'] or recibe, 'importe': importe})
            continue
        if not e_recibe or not e_recibe['codigo_sap']:
            rechazadas.append({'item': item, 'motivo': f'Falta el código SAP de «{recibe}» en intereses_empresas.'})
            continue
        if norm_empresa(presta) == norm_empresa(recibe):
            rechazadas.append({'item': item, 'motivo': 'Presta y Recibe son la misma empresa.'})
            continue
        fila_excel = x.get('fila')
        ya = normalizar_doc(x.get('pedido_sap'))      # n.º de pedido que ya estaba anotado junto a la fila en el Excel
        if ya and not PEDIDO_RE.match(ya):
            ya = ''
        validas.append({'periodo': periodo, 'item': item, 'pedido_previo': ya or None,
                        'fila_excel': int(fila_excel) if isinstance(fila_excel, (int, float)) else None,
                        'presta': e_presta['nombre'] or presta, 'recibe': e_recibe['nombre'] or recibe,
                        'org_ventas': e_presta['org_ventas'], 'solicitante_sap': e_recibe['codigo_sap'],
                        'importe': importe})

    try:
        r = requests.get(f'{SUPABASE_URL}/rest/v1/{INT_PEDIDOS}',
                         params={'select': 'id,item,importe,estado_sap,pedido_sap,org_ventas,solicitante_sap',
                                 'periodo': f'eq.{periodo}', 'limit': 3000}, headers=sb_headers(), timeout=20)
        if _falta_tabla(r):
            return error(AVISO_SQL_INTERESES, 409)
        r.raise_for_status()
        existentes = {int(f['item']): f for f in r.json()}

        nuevos, actualizados, sin_cambio, avisos = [], 0, 0, []
        for v in validas:
            ex = existentes.get(v['item'])
            previo = v.pop('pedido_previo')
            marca_creado = {'estado_sap': 'Creado', 'pedido_sap': previo, 'error_sap': None, 'fecha_pedido_sap': ahora()} if previo else {}
            if ex is None:
                nuevos.append({**v, **marca_creado, 'cargado_por': g.usuario['nombre']})
                continue
            igual = (round(float(ex.get('importe') or 0), 2) == v['importe'] and ex.get('org_ventas') == v['org_ventas']
                     and ex.get('solicitante_sap') == v['solicitante_sap'])
            if ex.get('estado_sap') in ('Creado', 'En proceso'):
                if previo and ex.get('pedido_sap') and previo != ex.get('pedido_sap'):
                    avisos.append(f"Item {v['item']}: el Excel dice pedido {previo}, pero el portal tiene {ex.get('pedido_sap')}. Revisa en SAP.")
                elif igual:
                    sin_cambio += 1
                else:
                    avisos.append(f"Item {v['item']}: ya tiene pedido {ex.get('pedido_sap') or '(en proceso)'} con otros datos "
                                  f"(antes S/ {float(ex.get('importe') or 0):,.2f}, ahora S/ {v['importe']:,.2f}). No se cambió.")
                continue
            if igual and ex.get('estado_sap') is None and not previo:
                sin_cambio += 1
                continue
            cambios = {k: v[k] for k in ('fila_excel', 'presta', 'recibe', 'org_ventas', 'solicitante_sap', 'importe')}
            cambios.update(marca_creado or {'estado_sap': None, 'error_sap': None})
            rp = requests.patch(f'{SUPABASE_URL}/rest/v1/{INT_PEDIDOS}',
                                params={'id': f"eq.{ex['id']}", 'or': '(estado_sap.is.null,estado_sap.eq.Error)'},
                                headers=sb_headers({'Prefer': 'return=minimal'}), json=cambios, timeout=15)
            rp.raise_for_status()
            actualizados += 1
        if nuevos:
            for n in nuevos:
                for k in ('estado_sap', 'pedido_sap', 'error_sap', 'fecha_pedido_sap'):
                    n.setdefault(k, None)
            ri = requests.post(f'{SUPABASE_URL}/rest/v1/{INT_PEDIDOS}', params={'on_conflict': 'periodo,item'},
                               headers=sb_headers({'Prefer': 'resolution=ignore-duplicates,return=minimal'}),
                               json=nuevos, timeout=20)
            if not ri.ok:
                log.error('Intereses lote: Supabase respondió %s %s', ri.status_code, (ri.text or '')[:300])
                return error('No se pudo guardar la carga. Intenta de nuevo.', 502)
    except Exception as ex:
        log.error('Intereses lote: %s', ex)
        return error('No se pudo guardar la carga. Intenta de nuevo.', 502)

    return jsonify({'ok': True, 'nuevos': len(nuevos), 'ya_con_pedido': sum(1 for n in nuevos if n.get('pedido_sap')),
                    'actualizados': actualizados, 'sin_cambio': sin_cambio,
                    'fuera_de_alcance': fuera, 'en_cero': en_cero, 'rechazadas': rechazadas, 'avisos': avisos,
                    'solo_aviso': solo_aviso}), 200


@app.route('/intereses/quitar', methods=['POST'])
@solo_administradora
def intereses_quitar():
    """Quita del período lo que todavía no tiene pedido (sin crear o con error). Lo creado nunca se borra."""
    data = request.get_json(silent=True) or {}
    periodo = limpiar(data.get('periodo'), 10)
    if not PERIODO_RE.match(periodo):
        return error('Período inválido.', 400)
    try:
        r = requests.delete(f'{SUPABASE_URL}/rest/v1/{INT_PEDIDOS}',
                            params={'periodo': f'eq.{periodo}', 'or': '(estado_sap.is.null,estado_sap.eq.Error)'},
                            headers=sb_headers({'Prefer': 'return=representation'}), timeout=20)
        r.raise_for_status()
        n = len(r.json() or [])
    except Exception as ex:
        log.error('Intereses quitar: %s', ex)
        return error('No se pudo quitar. Intenta de nuevo.', 502)
    return jsonify({'ok': True, 'quitados': n}), 200


@app.route('/intereses/<int:pid>/sap', methods=['POST'])
@solo_administradora
def intereses_sap_manual(pid):
    """Anotar a mano el n.º de pedido (queda Creado) o pedir que el script lo vuelva a intentar."""
    data = request.get_json(silent=True) or {}
    if 'pedido_sap' in data:
        p = normalizar_doc(data.get('pedido_sap'))
        if not PEDIDO_RE.match(p):
            return error('El n.º de pedido debe llevar solo dígitos (entre 5 y 12).', 400)
        cambios = {'pedido_sap': p, 'estado_sap': 'Creado', 'error_sap': None, 'fecha_pedido_sap': ahora()}
        filtro = {'id': f'eq.{pid}'}
    elif data.get('reintentar') is True:
        cambios = {'estado_sap': None, 'error_sap': None}
        filtro = {'id': f'eq.{pid}', 'estado_sap': 'in.(Error,"En proceso")'}
    else:
        return error('No hay nada que guardar.', 400)
    try:
        r = requests.patch(f'{SUPABASE_URL}/rest/v1/{INT_PEDIDOS}', params=filtro,
                           headers=sb_headers({'Prefer': 'return=representation'}), json=cambios, timeout=15)
        r.raise_for_status()
        if not r.json():
            return error('No se encontró el pedido o ya fue creado.', 409)
    except Exception as ex:
        log.error('Intereses %s manual: %s', pid, ex)
        return error('No se pudo guardar. Intenta de nuevo.', 502)
    return jsonify({'ok': True}), 200


@app.route('/sap/intereses/pendientes', methods=['GET'])
@agente
def sap_intereses_pendientes():
    """Pedidos de intereses que el script de SAP todavía no creó (los más antiguos primero)."""
    try:
        limite = min(max(int(request.args.get('limite', 200)), 1), 500)
    except ValueError:
        limite = 200
    try:
        r = requests.get(f'{SUPABASE_URL}/rest/v1/{INT_PEDIDOS}',
                         params={'select': '*', 'estado_sap': 'is.null', 'order': 'periodo.asc,item.asc', 'limit': limite},
                         headers=sb_headers(), timeout=20)
        if _falta_tabla(r):
            return jsonify({'pedidos': [], 'aviso': AVISO_SQL_INTERESES}), 200
        r.raise_for_status()
    except Exception as ex:
        log.error('SAP intereses pendientes: %s', ex)
        return error('No se pudo leer los pedidos de intereses. Intenta de nuevo en un momento.', 502)
    return jsonify({'pedidos': r.json()}), 200


@app.route('/sap/intereses/resultado', methods=['POST'])
@agente
def sap_intereses_resultado():
    """El script avisa: «En proceso» (justo antes de abrir VA01), «Creado» con su n.º o «Error» con el motivo.
    «En proceso» solo se acepta si nadie más lo tomó, así dos corridas no crean el mismo pedido."""
    data = request.get_json(silent=True) or {}
    try:
        pid = int(data.get('id'))
    except (TypeError, ValueError):
        return error('Datos inválidos.', 400)
    resultado = limpiar(data.get('resultado'), 12)
    if resultado not in INT_ESTADOS:
        return error('Datos inválidos.', 400)
    cambios = {'estado_sap': resultado, 'error_sap': limpiar(data.get('error'), 300) or None}
    if resultado == 'En proceso':
        filtro = {'id': f'eq.{pid}', 'estado_sap': 'is.null'}
    else:
        filtro = {'id': f'eq.{pid}', 'or': '(estado_sap.is.null,estado_sap.eq."En proceso")'}
    if resultado == 'Creado':
        p = normalizar_doc(data.get('pedido_sap'))
        if not PEDIDO_RE.match(p):
            return error('El n.º de pedido debe llevar solo dígitos (entre 5 y 12).', 400)
        cambios.update({'pedido_sap': p, 'fecha_pedido_sap': ahora(), 'error_sap': None})
    try:
        r = requests.patch(f'{SUPABASE_URL}/rest/v1/{INT_PEDIDOS}', params=filtro,
                           headers=sb_headers({'Prefer': 'return=representation'}), json=cambios, timeout=15)
        r.raise_for_status()
        if not r.json():
            return error('Ese pedido ya no está pendiente (lo tomó otra corrida o se quitó del portal).', 409)
    except Exception as ex:
        log.error('SAP intereses resultado %s: %s', pid, ex)
        return error('No se pudo guardar el resultado. Intenta de nuevo.', 502)
    return jsonify({'ok': True}), 200



# ─── INTERESES: FACTURA SD (VF01) → N.º OFICIAL (IDCP) → SUNAT (ZSDP001) ─────────────────────
# Estados de estado_factura (columna de intereses_pedidos):
#   vacío → «VF01 en proceso» → «Con factura SD» → «IDCP en proceso» → Numerado → «ZSDP001 en proceso» → Facturado
#   «Facturado» = ya enviado a SUNAT (antes de eso NO se considera facturado).
#   Error (paso_error dice en qué paso). «… en proceso» = el script lo tomó; nadie más lo toca.
FACTURA_RE = re.compile(r'^\d{6,12}$')          # factura SD (hoy 9xxxxxxx)
OFICIAL_RE = re.compile(r'^[0-9A-Z]{2}-[0-9A-Z]{4,5}-\d{7,8}$')   # 01-0F001-0046821
FACT_PASOS = {
    # paso: (estado desde el que se toma, estado «en proceso», estado al terminar bien)
    'VF01': (None, 'VF01 en proceso', 'Con factura SD'),
    'IDCP': ('Con factura SD', 'IDCP en proceso', 'Numerado'),
    'ZSDP001': ('Numerado', 'ZSDP001 en proceso', 'Facturado'),
}
FACT_ANTERIOR = {'VF01': None, 'IDCP': 'Con factura SD', 'ZSDP001': 'Numerado'}   # adónde vuelve al reintentar


def _filtro_estado_factura(estado):
    return {'estado_factura': 'is.null'} if estado is None else {'estado_factura': f'eq.{estado}'}   # sin comillas: en un filtro simple se tomarían literalmente


@app.route('/sap/intereses/facturar', methods=['GET'])
@agente
def sap_intereses_facturar():
    """Pedidos de intereses ya creados que todavía no llegan a SUNAT (vacío, «Con factura SD» o Numerado),
    con el lote y libro de IDCP de su org. de ventas."""
    try:
        limite = min(max(int(request.args.get('limite', 200)), 1), 500)
    except ValueError:
        limite = 200
    try:
        r = requests.get(f'{SUPABASE_URL}/rest/v1/{INT_PEDIDOS}',
                         params={'select': '*', 'estado_sap': 'eq.Creado', 'pedido_sap': 'not.is.null',
                                 'or': '(estado_factura.is.null,estado_factura.eq."Con factura SD",estado_factura.eq.Numerado)',
                                 'order': 'periodo.asc,item.asc', 'limit': limite},
                         headers=sb_headers(), timeout=20)
        if _falta_tabla(r) or (r.status_code == 400 and 'estado_factura' in (r.text or '')):
            return jsonify({'pedidos': [], 'aviso': 'Faltan las columnas de facturación de intereses en Supabase.'}), 200
        r.raise_for_status()
        pedidos = r.json()
        re_ = requests.get(f'{SUPABASE_URL}/rest/v1/{INT_EMPRESAS}',
                           params={'select': 'org_ventas,lote_idcp,libro_idcp', 'org_ventas': 'not.is.null', 'limit': 100},
                           headers=sb_headers(), timeout=15)
        re_.raise_for_status()
        lotes = {str(e.get('org_ventas') or '').strip().upper(): e for e in re_.json()}
    except Exception as ex:
        log.error('SAP intereses facturar: %s', ex)
        return error('No se pudo leer los pedidos de intereses por facturar. Intenta de nuevo en un momento.', 502)
    for p in pedidos:
        e = lotes.get(str(p.get('org_ventas') or '').upper()) or {}
        p['lote_idcp'] = str(e.get('lote_idcp') or '').strip().upper()
        p['libro_idcp'] = str(e.get('libro_idcp') or '').strip()
    return jsonify({'pedidos': pedidos}), 200


@app.route('/sap/intereses/factura', methods=['POST'])
@agente
def sap_intereses_factura():
    """El script avisa el avance de un paso: {id, paso: VF01|IDCP|ZSDP001, resultado: En proceso|OK|Error,
    factura_sd?, numero_oficial?, error?}. Solo se acepta si el pedido está en el estado que corresponde."""
    data = request.get_json(silent=True) or {}
    try:
        pid = int(data.get('id'))
    except (TypeError, ValueError):
        return error('Datos inválidos.', 400)
    paso, resultado = limpiar(data.get('paso'), 10).upper(), limpiar(data.get('resultado'), 12)
    if paso not in FACT_PASOS or resultado not in ('En proceso', 'OK', 'Error'):
        return error('Datos inválidos.', 400)
    desde, en_proceso, hecho = FACT_PASOS[paso]
    filtro = {'id': f'eq.{pid}', 'estado_sap': 'eq.Creado'}
    if resultado == 'En proceso':
        filtro.update(_filtro_estado_factura(desde))
        cambios = {'estado_factura': en_proceso, 'error_factura': None, 'paso_error': None}
    elif resultado == 'OK':
        filtro.update(_filtro_estado_factura(en_proceso))
        cambios = {'estado_factura': hecho, 'error_factura': None, 'paso_error': None}
        if paso == 'VF01':
            f = normalizar_doc(data.get('factura_sd'))
            if not FACTURA_RE.match(f):
                return error('El n.º de factura SD debe llevar solo dígitos (6 a 12).', 400)
            cambios.update({'factura_sd': f, 'fecha_factura': ahora()})
        if data.get('numero_oficial'):
            of = limpiar(data.get('numero_oficial'), 25).upper()
            if not OFICIAL_RE.match(of):
                return error('El n.º oficial no tiene el formato 01-0F001-0046821.', 400)
            cambios['numero_oficial'] = of
        if paso == 'ZSDP001':
            cambios['fecha_envio_sunat'] = ahora()
    else:
        filtro.update(_filtro_estado_factura(en_proceso))
        cambios = {'estado_factura': 'Error', 'paso_error': paso, 'error_factura': limpiar(data.get('error'), 300) or 'Error sin detalle'}
    try:
        r = requests.patch(f'{SUPABASE_URL}/rest/v1/{INT_PEDIDOS}', params=filtro,
                           headers=sb_headers({'Prefer': 'return=representation'}), json=cambios, timeout=15)
        r.raise_for_status()
        if not r.json():
            return error(f'Ese pedido no está en el estado esperado para {paso} (lo tomó otra corrida o ya avanzó).', 409)
    except Exception as ex:
        log.error('SAP intereses factura %s %s: %s', pid, paso, ex)
        return error('No se pudo guardar el resultado. Intenta de nuevo.', 502)
    return jsonify({'ok': True}), 200


@app.route('/intereses/<int:pid>/factura', methods=['POST'])
@solo_administradora
def intereses_factura_manual(pid):
    """Desde la pestaña Intereses: «reintentar» (vuelve al paso que falló o quedó en proceso)
    o anotar a mano la factura SD (queda «Con factura SD»), el n.º oficial (queda «Numerado») o marcar «Facturado» (ya enviado a SUNAT)."""
    data = request.get_json(silent=True) or {}
    if data.get('reintentar') is True:
        try:
            r = requests.get(f'{SUPABASE_URL}/rest/v1/{INT_PEDIDOS}', params={'select': 'estado_factura,paso_error', 'id': f'eq.{pid}'},
                             headers=sb_headers(), timeout=15)
            r.raise_for_status()
            fila = (r.json() or [None])[0]
        except Exception as ex:
            log.error('Intereses %s reintentar factura: %s', pid, ex)
            return error('No se pudo leer el pedido. Intenta de nuevo.', 502)
        if not fila:
            return error('No se encontró el pedido.', 404)
        est = fila.get('estado_factura') or ''
        if est == 'Error':
            paso = fila.get('paso_error') or 'VF01'
        elif est.endswith(' en proceso'):
            paso = est.split(' ')[0]
        else:
            return error('Solo se puede reintentar un paso con error o que quedó en proceso.', 409)
        cambios = {'estado_factura': FACT_ANTERIOR.get(paso), 'error_factura': None, 'paso_error': None}
        filtro = {'id': f'eq.{pid}', 'estado_factura': f'eq.{est}'}
    elif data.get('factura_sd'):
        f = normalizar_doc(data.get('factura_sd'))
        if not FACTURA_RE.match(f):
            return error('El n.º de factura SD debe llevar solo dígitos (6 a 12).', 400)
        cambios = {'factura_sd': f, 'estado_factura': 'Con factura SD', 'error_factura': None, 'paso_error': None, 'fecha_factura': ahora()}
        filtro = {'id': f'eq.{pid}', 'estado_sap': 'eq.Creado',
                  'or': '(estado_factura.is.null,estado_factura.eq.Error,estado_factura.eq."VF01 en proceso")'}
    elif data.get('numero_oficial') and data.get('enviado') is not True:
        # Anotar a mano el n.º oficial (si IDCP lo numeró pero el script no lo pudo leer): queda «Numerado» y sigue a ZSDP001
        of = limpiar(data.get('numero_oficial'), 25).upper()
        if not OFICIAL_RE.match(of):
            return error('El n.º oficial no tiene el formato 01-0F001-0046821.', 400)
        cambios = {'numero_oficial': of, 'estado_factura': 'Numerado', 'error_factura': None, 'paso_error': None}
        filtro = {'id': f'eq.{pid}', 'factura_sd': 'not.is.null',
                  'or': '(estado_factura.eq."Con factura SD",estado_factura.eq.Numerado,estado_factura.eq.Error,estado_factura.eq."IDCP en proceso")'}
    elif data.get('enviado') is True:
        of = limpiar(data.get('numero_oficial'), 25).upper()
        if of and not OFICIAL_RE.match(of):
            return error('El n.º oficial no tiene el formato 01-0F001-0046821.', 400)
        cambios = {'estado_factura': 'Facturado', 'error_factura': None, 'paso_error': None, 'fecha_envio_sunat': ahora()}
        if of:
            cambios['numero_oficial'] = of
        filtro = {'id': f'eq.{pid}', 'factura_sd': 'not.is.null', 'estado_factura': 'neq.Facturado'}
    else:
        return error('No hay nada que guardar.', 400)
    try:
        r = requests.patch(f'{SUPABASE_URL}/rest/v1/{INT_PEDIDOS}', params=filtro,
                           headers=sb_headers({'Prefer': 'return=representation'}), json=cambios, timeout=15)
        r.raise_for_status()
        if not r.json():
            return error('El pedido no está en un estado que permita ese cambio.', 409)
    except Exception as ex:
        log.error('Intereses %s factura manual: %s', pid, ex)
        return error('No se pudo guardar. Intenta de nuevo.', 502)
    return jsonify({'ok': True}), 200



# ═════════ Entrega de facturas de intereses (PDF de BizLinks + correo) ═════════
# Después de ZSDP001 el script baja de BizLinks el PDF de cada factura «Facturado», arma un zip por
# empresa y deja el correo listo en Outlook. Aquí solo se consulta el mes y se anota qué ya se bajó.

@app.route('/sap/intereses/entrega', methods=['GET'])
@agente
def sap_intereses_entrega():
    """Todas las filas del periodo pedido (o del último periodo cargado), para decidir si el mes ya está
    completo (todo «Facturado») y qué facturas hay que bajar de BizLinks."""
    periodo = (request.args.get('periodo') or '').strip()
    if periodo and not re.match(r'^\d{4}-\d{2}-\d{2}$', periodo):
        return error('Periodo inválido (usa AAAA-MM-DD).', 400)
    campos = ('id,periodo,item,presta,recibe,org_ventas,importe,estado_sap,pedido_sap,factura_sd,'
              'numero_oficial,estado_factura,fecha_envio_sunat,pdf_bizlinks,fecha_correo')
    try:
        if not periodo:
            r = requests.get(f'{SUPABASE_URL}/rest/v1/{INT_PEDIDOS}',
                             params={'select': 'periodo', 'order': 'periodo.desc', 'limit': 1},
                             headers=sb_headers(), timeout=15)
            if _falta_tabla(r):
                return jsonify({'periodo': None, 'pedidos': []}), 200
            r.raise_for_status()
            if not r.json():
                return jsonify({'periodo': None, 'pedidos': []}), 200
            periodo = r.json()[0]['periodo']
        r = requests.get(f'{SUPABASE_URL}/rest/v1/{INT_PEDIDOS}',
                         params={'select': campos, 'periodo': f'eq.{periodo}', 'order': 'org_ventas.asc,item.asc',
                                 'limit': 1000},
                         headers=sb_headers(), timeout=20)
        if r.status_code == 400 and 'fecha_correo' in (r.text or ''):
            return error('Faltan las columnas pdf_bizlinks y fecha_correo en Supabase.', 409)
        r.raise_for_status()
    except Exception as ex:
        log.error('SAP intereses entrega: %s', ex)
        return error('No se pudo leer los pedidos de intereses del mes. Intenta de nuevo en un momento.', 502)
    return jsonify({'periodo': periodo, 'pedidos': r.json()}), 200


@app.route('/sap/intereses/entrega', methods=['POST'])
@agente
def sap_intereses_entrega_anotar():
    """El script avisa lo que bajó: {pdf: {id: nombre_pdf}, correo: [ids]}.
    Solo se anota en filas ya «Facturado» (enviadas a SUNAT)."""
    data = request.get_json(silent=True) or {}
    pdf = data.get('pdf') or {}
    correo = data.get('correo') or []
    if not isinstance(pdf, dict) or not isinstance(correo, list):
        return error('Formato inválido.', 400)
    anotados = 0
    try:
        for pid, nombre in pdf.items():
            pid, nombre = str(pid).strip(), str(nombre or '').strip()[:120]
            if not pid.isdigit() or not re.match(r'^[\w .\-]+\.pdf$', nombre, re.I):
                continue
            r = requests.patch(f'{SUPABASE_URL}/rest/v1/{INT_PEDIDOS}',
                               params={'id': f'eq.{pid}', 'estado_factura': 'eq.Facturado'},
                               json={'pdf_bizlinks': nombre}, headers=sb_headers({'Prefer': 'return=representation'}),
                               timeout=15)
            r.raise_for_status()
            anotados += len(r.json())
        ids = [str(i) for i in correo if str(i).isdigit()]
        if ids:
            r = requests.patch(f'{SUPABASE_URL}/rest/v1/{INT_PEDIDOS}',
                               params={'id': f'in.({",".join(ids)})', 'estado_factura': 'eq.Facturado',
                                       'pdf_bizlinks': 'not.is.null'},
                               json={'fecha_correo': ahora()}, headers=sb_headers({'Prefer': 'return=representation'}),
                               timeout=15)
            r.raise_for_status()
            anotados += len(r.json())
    except Exception as ex:
        log.error('SAP intereses entrega anotar: %s', ex)
        return error('No se pudo anotar la descarga. Intenta de nuevo.', 502)
    return jsonify({'ok': True, 'anotados': anotados}), 200


# ═════════ Boletas de venta a TÍTULO GRATUITO (SUNAT) ═════════
# Proceso independiente: la administradora carga un Excel (sociedad, DNI/CEX, nombre, importe) y una descripción para el lote; el script
# boletos_sunat.py emite cada boleta en SUNAT (SOL), baja el PDF, arma un ZIP por sociedad y deja el correo en Outlook.
BOLETOS = 'boletos_gratuitos'
BOLETOS_SOC = {'S010': 'Panorama Outsourcing', 'S020': 'Sinercorp', 'S040': 'Panorama Staff', 'S090': 'Tándem'}
AVISO_SQL_BOLETOS = 'Falta la tabla boletos_gratuitos en Supabase (ejecuta ACTUALIZAR_SUPABASE_boletos.sql).'
BOLETO_DNI_RE = re.compile(r'\d{8}')
BOLETO_CEX_RE = re.compile(r'[A-Z0-9]{9,12}')


def _mas_de_2_dec(n):
    return abs(n * 100 - round(n * 100)) > 1e-6


def validar_boletos(filas, descripcion):
    """Devuelve (filas_limpias, errores). El servidor no confía en lo que validó el navegador."""
    errores, limpias, vistos = [], [], set()
    if not (3 <= len(descripcion) <= 200):
        errores.append('Escribe la descripción de la boleta (entre 3 y 200 caracteres), por ejemplo: OBSEQUIO PERSONAL DIA DEL PADRE.')
    if not isinstance(filas, list) or not (1 <= len(filas) <= 300):
        return [], ['El lote debe tener entre 1 y 300 filas.']
    for i, f in enumerate(filas, 1):
        if not isinstance(f, dict):
            errores.append(f'Fila {i}: no es válida.'); continue
        soc = limpiar(f.get('sociedad'), 10).upper()
        tipo = limpiar(f.get('tipo_doc'), 5).upper()
        doc = re.sub(r'\s+', '', limpiar(f.get('num_doc'), 20)).upper()
        nombre = re.sub(r'\s+', ' ', limpiar(f.get('nombre'), 120)).upper()
        try:
            imp = float(f.get('importe'))
        except (TypeError, ValueError):
            imp = None
        if soc not in BOLETOS_SOC:
            errores.append(f'Fila {i}: la sociedad debe ser S010, S020, S040 o S090.')
        if tipo == 'DNI' and not BOLETO_DNI_RE.fullmatch(doc):
            errores.append(f'Fila {i}: el DNI debe tener 8 dígitos ({doc or "vacío"}).')
        elif tipo == 'CEX' and not BOLETO_CEX_RE.fullmatch(doc):
            errores.append(f'Fila {i}: el CEX debe tener entre 9 y 12 letras o números ({doc or "vacío"}).')
        elif tipo not in ('DNI', 'CEX'):
            errores.append(f'Fila {i}: el tipo de documento debe ser DNI o CEX.')
        if len(nombre) < 3:
            errores.append(f'Fila {i}: falta el nombre completo.')
        if imp is None or imp != imp or not (0 < imp <= 99999):
            errores.append(f'Fila {i}: el importe debe ser mayor que 0.')
        elif _mas_de_2_dec(imp):
            errores.append(f'Fila {i}: el importe ({imp}) tiene más de 2 decimales y SUNAT no los acepta.')
        clave = (soc, doc)
        if clave in vistos:
            errores.append(f'Fila {i}: {doc} está repetido para la sociedad {soc} en este lote (saldría dos veces la boleta).')
        vistos.add(clave)
        limpias.append({'sociedad': soc, 'tipo_doc': tipo, 'num_doc': doc, 'nombre': nombre, 'importe': round(imp, 2) if imp else None})
    return limpias, errores


@app.route('/boletos', methods=['GET'])
@protegido()
def boletos_listar():
    if g.usuario is None:
        return error('Debes iniciar sesión.', 401)
    try:
        r = requests.get(f'{SUPABASE_URL}/rest/v1/{BOLETOS}', params={'select': '*', 'order': 'id.desc', 'limit': 3000},
                         headers=sb_headers(), timeout=20)
        if _falta_tabla(r):
            return error(AVISO_SQL_BOLETOS, 409)
        r.raise_for_status()
    except Exception as ex:
        log.error('Boletos listar: %s', ex)
        return error('No se pudo leer las boletas. Intenta de nuevo.', 502)
    return jsonify({'boletos': r.json(), 'sociedades': BOLETOS_SOC}), 200


@app.route('/boletos/lote', methods=['POST'])
@solo_administradora
def boletos_lote():
    data = request.get_json(silent=True) or {}
    descripcion = re.sub(r'\s+', ' ', limpiar(data.get('descripcion'), 200)).upper()
    filas, errores = validar_boletos(data.get('filas'), descripcion)
    if errores:
        return error(' · '.join(errores[:8]) + (f' · (y {len(errores) - 8} más)' if len(errores) > 8 else ''), 400)
    try:
        # No emitir dos veces la misma boleta: misma sociedad + documento + descripción ya emitida o en curso
        r = requests.get(f'{SUPABASE_URL}/rest/v1/{BOLETOS}', params={
            'select': 'sociedad,num_doc,estado,lote', 'descripcion': f'eq.{descripcion}', 'estado': 'in.(Pendiente,"En proceso",Emitida)',
            'num_doc': 'in.(' + ','.join(sorted({f['num_doc'] for f in filas})) + ')', 'limit': 1000}, headers=sb_headers(), timeout=20)
        if _falta_tabla(r):
            return error(AVISO_SQL_BOLETOS, 409)
        r.raise_for_status()
        ya = {(x['sociedad'], x['num_doc']): x['lote'] for x in r.json()}
        dup = [f for f in filas if (f['sociedad'], f['num_doc']) in ya]
        if dup:
            lista = ', '.join(f"{f['num_doc']} ({ya[(f['sociedad'], f['num_doc'])]})" for f in dup[:6])
            return error(f'Con esa misma descripción ya hay boleta para: {lista}. Quítalos del Excel o cambia la descripción.', 409)
        lote = datetime.now(timezone(timedelta(hours=-5))).strftime('BG-%Y%m%d-%H%M%S')
        quien = g.usuario['nombre'] if getattr(g, 'usuario', None) else None
        cuerpo = [{**f, 'lote': lote, 'descripcion': descripcion, 'creado_por': quien} for f in filas]
        r2 = requests.post(f'{SUPABASE_URL}/rest/v1/{BOLETOS}', headers=sb_headers({'Prefer': 'return=minimal'}), json=cuerpo, timeout=30)
        r2.raise_for_status()
    except Exception as ex:
        log.error('Boletos lote: %s', ex)
        return error('No se pudo guardar el lote. Intenta de nuevo.', 502)
    return jsonify({'ok': True, 'lote': lote, 'filas': len(filas)}), 200


@app.route('/boletos/quitar', methods=['POST'])
@solo_administradora
def boletos_quitar():
    """Quita boletas que todavía no se emitieron (un lote completo o algunas): Pendiente y Error.
    «En proceso» solo con forzar=true (la administradora confirma que en SUNAT NO se emitió). Las Emitidas nunca."""
    data = request.get_json(silent=True) or {}
    filtro = {'estado': 'in.(Pendiente,Error,"En proceso")' if data.get('forzar') is True else 'in.(Pendiente,Error)'}
    filtro['serie_numero'] = 'is.null'
    if data.get('lote'):
        filtro['lote'] = f"eq.{limpiar(data.get('lote'), 30)}"
    elif isinstance(data.get('ids'), list) and data['ids'] and all(str(x).isdigit() for x in data['ids']):
        filtro['id'] = 'in.(' + ','.join(str(int(x)) for x in data['ids'][:500]) + ')'
    else:
        return error('Indica el lote o las boletas.', 400)
    try:
        r = requests.delete(f'{SUPABASE_URL}/rest/v1/{BOLETOS}', params=filtro, headers=sb_headers({'Prefer': 'return=representation'}), timeout=20)
        r.raise_for_status()
    except Exception as ex:
        log.error('Boletos quitar: %s', ex)
        return error('No se pudo quitar. Intenta de nuevo.', 502)
    return jsonify({'ok': True, 'quitadas': len(r.json() or [])}), 200


@app.route('/boletos/manual', methods=['POST'])
@solo_administradora
def boletos_manual():
    """La administradora emitió esas boletas a mano en SUNAT (p. ej. de extranjeros): quedan «Emitida · MANUAL» (sin PDF aquí).
    Solo las que no tienen número y están Pendiente, Error o En proceso. Las ya Emitidas no se tocan."""
    data = request.get_json(silent=True) or {}
    filtro = {'estado': 'in.(Pendiente,Error,"En proceso")', 'serie_numero': 'is.null'}
    if isinstance(data.get('ids'), list) and data['ids'] and all(str(x).isdigit() for x in data['ids']):
        filtro['id'] = 'in.(' + ','.join(str(int(x)) for x in data['ids'][:500]) + ')'
    elif data.get('lote') and data.get('solo_extranjeros') is True:
        filtro['lote'] = f"eq.{limpiar(data.get('lote'), 30)}"
        filtro['tipo_doc'] = 'neq.DNI'
    else:
        return error('Indica las boletas.', 400)
    try:
        r = requests.patch(f'{SUPABASE_URL}/rest/v1/{BOLETOS}', params=filtro, headers=sb_headers({'Prefer': 'return=representation'}),
                           json={'estado': 'Emitida', 'serie_numero': 'MANUAL', 'error': None}, timeout=20)
        r.raise_for_status()
    except Exception as ex:
        log.error('Boletos manual: %s', ex)
        return error('No se pudo marcar. Intenta de nuevo.', 502)
    return jsonify({'ok': True, 'marcadas': len(r.json() or [])}), 200


NC_SERIE = re.compile(r'[A-Z0-9]{4}-\d{1,8}')


@app.route('/boletos/nc', methods=['POST'])
@solo_administradora
def boletos_nc_marcar():
    """Deja «Pendiente de Nota de Crédito» las boletas EMITIDAS POR EL SCRIPT (con n.º real) del lote/sociedad indicados.
    Las «MANUAL» no tienen número aquí y no se incluyen (esas se anulan a mano). Las que ya tienen su NC no se tocan."""
    data = request.get_json(silent=True) or {}
    lote = limpiar(data.get('lote'), 30)
    if not lote:
        return error('Indica el lote.', 400)
    filtro = {'select': 'id,sociedad,serie_numero,nc_estado', 'lote': f'eq.{lote}', 'estado': 'eq.Emitida', 'limit': 3000}
    if data.get('sociedad'):
        filtro['sociedad'] = f"eq.{limpiar(data.get('sociedad'), 6)}"
    try:
        r = requests.get(f'{SUPABASE_URL}/rest/v1/{BOLETOS}', params=filtro, headers=sb_headers(), timeout=20)
        if r.status_code == 400 and 'nc_estado' in (r.text or ''):
            return error('Falta actualizar la base de datos (columnas nc_estado…). Avisa para aplicarla.', 409)
        r.raise_for_status()
        filas = r.json() or []
        buenas = [f for f in filas if NC_SERIE.fullmatch(str(f.get('serie_numero') or '')) and (f.get('nc_estado') in (None, 'Error', 'Pendiente'))]
        ya_nc = [f for f in filas if f.get('nc_estado') in ('Emitida', 'En proceso')]
        manuales = [f for f in filas if not NC_SERIE.fullmatch(str(f.get('serie_numero') or ''))]
        ids = [f['id'] for f in buenas if f.get('nc_estado') != 'Pendiente']
        if ids:
            r2 = requests.patch(f'{SUPABASE_URL}/rest/v1/{BOLETOS}', params={'id': 'in.(' + ','.join(str(int(i)) for i in ids) + ')', 'estado': 'eq.Emitida'},
                                headers=sb_headers({'Prefer': 'return=minimal'}), json={'nc_estado': 'Pendiente', 'nc_error': None}, timeout=20)
            r2.raise_for_status()
    except Exception as ex:
        log.error('Boletos NC marcar: %s', ex)
        return error('No se pudo preparar la anulación. Intenta de nuevo.', 502)
    return jsonify({'ok': True, 'por_anular': len(buenas), 'ya_anuladas_o_en_proceso': len(ya_nc), 'manuales_sin_numero': len(manuales)}), 200


# ─── ANUNCIOS (avisos que ve cada solicitante al entrar; los administra la administradora) ──────────────────────────────
ANUNCIOS = 'anuncios'
ANUNCIO_TIPOS = ('aviso', 'urgente', 'info')


def _fecha_anuncio(v):
    """'' / None → None; ISO 8601 (con o sin zona; sin zona se toma hora de Lima) → ISO con zona. ValueError si no se entiende."""
    v = (str(v) if v is not None else '').strip()
    if not v:
        return None
    try:
        d = datetime.fromisoformat(v.replace('Z', '+00:00'))
    except ValueError:
        raise ValueError('Fecha no válida.')
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone(timedelta(hours=-5)))
    return d.isoformat()


def _anuncio_vigente(a, ahora):
    def f(v):
        try:
            return datetime.fromisoformat(str(v).replace('Z', '+00:00')) if v else None
        except ValueError:
            return None
    d, h = f(a.get('desde')), f(a.get('hasta'))
    return bool(a.get('activo')) and (d is None or d <= ahora) and (h is None or ahora <= h)


@app.route('/anuncios', methods=['GET'])
@protegido()
def anuncios_vigentes():
    """Los anuncios activos y dentro de su ventana de fechas. Solo para solicitantes (la administradora y los visualizadores
    los gestionan en su pestaña «Anuncios» y no ven el cartel)."""
    if g.usuario is not None and (g.usuario['admin'] or g.usuario['visor']):
        return jsonify({'anuncios': []}), 200
    if not sb_configurado():
        return jsonify({'anuncios': []}), 200
    try:
        r = requests.get(f'{SUPABASE_URL}/rest/v1/{ANUNCIOS}', params={'select': '*', 'activo': 'eq.true', 'order': 'id.desc', 'limit': 50},
                         headers=sb_headers(), timeout=15)
        if _falta_tabla(r):
            return jsonify({'anuncios': []}), 200
        r.raise_for_status()
        ahora = datetime.now(timezone.utc)
        lista = [{'id': a['id'], 'titulo': a.get('titulo') or '', 'texto': a['texto'], 'tipo': a.get('tipo') or 'aviso'}
                 for a in (r.json() or []) if _anuncio_vigente(a, ahora)]
    except Exception as ex:
        log.error('Anuncios: %s', ex)
        return jsonify({'anuncios': []}), 200            # un fallo aquí nunca debe estorbar el trabajo del solicitante
    return jsonify({'anuncios': lista}), 200


@app.route('/anuncios/todos', methods=['GET'])
@solo_administradora
def anuncios_todos():
    try:
        r = requests.get(f'{SUPABASE_URL}/rest/v1/{ANUNCIOS}', params={'select': '*', 'order': 'id.desc', 'limit': 200},
                         headers=sb_headers(), timeout=15)
        if _falta_tabla(r):
            return error('Falta crear la tabla «anuncios» en la base de datos.', 500)
        r.raise_for_status()
    except Exception as ex:
        log.error('Anuncios todos: %s', ex)
        return error('No se pudieron leer los anuncios.', 502)
    ahora = datetime.now(timezone.utc)
    return jsonify({'anuncios': [{**a, 'vigente': _anuncio_vigente(a, ahora)} for a in (r.json() or [])]}), 200


@app.route('/anuncios', methods=['POST'])
@solo_administradora
def anuncios_guardar():
    """Crea (sin id) o edita (con id) un anuncio. Campos: titulo, texto, tipo, activo, desde, hasta."""
    data = request.get_json(silent=True) or {}
    texto = limpiar(data.get('texto'), 1500)
    if not texto:
        return error('Escribe el texto del anuncio.', 400)
    tipo = data.get('tipo') if data.get('tipo') in ANUNCIO_TIPOS else 'aviso'
    try:
        desde, hasta = _fecha_anuncio(data.get('desde')), _fecha_anuncio(data.get('hasta'))
    except ValueError:
        return error('Una de las fechas no es válida.', 400)
    if desde and hasta and hasta < desde:
        return error('La fecha «hasta» es anterior a «desde».', 400)
    fila = {'titulo': limpiar(data.get('titulo'), 120), 'texto': texto, 'tipo': tipo, 'activo': bool(data.get('activo', True)),
            'desde': desde, 'hasta': hasta, 'actualizado': datetime.now(timezone.utc).isoformat()}
    try:
        if data.get('id'):
            r = requests.patch(f'{SUPABASE_URL}/rest/v1/{ANUNCIOS}', params={'id': f"eq.{int(data['id'])}"},
                               headers=sb_headers({'Prefer': 'return=representation'}), json=fila, timeout=15)
        else:
            r = requests.post(f'{SUPABASE_URL}/rest/v1/{ANUNCIOS}', headers=sb_headers({'Prefer': 'return=representation'}), json=fila, timeout=15)
        r.raise_for_status()
    except (TypeError, ValueError):
        return error('Anuncio no válido.', 400)
    except Exception as ex:
        log.error('Anuncios guardar: %s', ex)
        return error('No se pudo guardar el anuncio. Intenta de nuevo.', 502)
    return jsonify({'ok': True, 'anuncio': (r.json() or [None])[0]}), 200


@app.route('/anuncios/<int:aid>/borrar', methods=['POST'])
@solo_administradora
def anuncios_borrar(aid):
    try:
        r = requests.delete(f'{SUPABASE_URL}/rest/v1/{ANUNCIOS}', params={'id': f'eq.{aid}'}, headers=sb_headers(), timeout=15)
        r.raise_for_status()
    except Exception as ex:
        log.error('Anuncios borrar: %s', ex)
        return error('No se pudo borrar el anuncio.', 502)
    return jsonify({'ok': True}), 200


@app.route('/boletos/nc/quitar', methods=['POST'])
@solo_administradora
def boletos_nc_quitar():
    """Arrepentimiento antes de correr: las «Pendiente de NC» vuelven a no tener NC."""
    data = request.get_json(silent=True) or {}
    lote = limpiar(data.get('lote'), 30)
    if not lote:
        return error('Indica el lote.', 400)
    try:
        r = requests.patch(f'{SUPABASE_URL}/rest/v1/{BOLETOS}', params={'lote': f'eq.{lote}', 'nc_estado': 'eq.Pendiente'},
                           headers=sb_headers({'Prefer': 'return=representation'}), json={'nc_estado': None}, timeout=20)
        r.raise_for_status()
    except Exception as ex:
        log.error('Boletos NC quitar: %s', ex)
        return error('No se pudo quitar. Intenta de nuevo.', 502)
    return jsonify({'ok': True, 'quitadas': len(r.json() or [])}), 200


@app.route('/sap/boletos/nc/pendientes', methods=['GET'])
@agente
def sap_boletos_nc_pendientes():
    """Para el script: boletas con NC pendiente (nc_estado = Pendiente), más cuántas NC ya se emitieron (para «las primeras con tu OK»)."""
    try:
        r = requests.get(f'{SUPABASE_URL}/rest/v1/{BOLETOS}', params={'select': '*', 'estado': 'eq.Emitida', 'nc_estado': 'eq.Pendiente', 'order': 'id.asc', 'limit': 1000},
                         headers=sb_headers(), timeout=20)
        if r.status_code == 400 and 'nc_estado' in (r.text or ''):
            return jsonify({'boletos': [], 'emitidas_nc': 0, 'aviso': 'Falta actualizar la base de datos (columnas nc_estado…).'}), 200
        r.raise_for_status()
        pend = [f for f in (r.json() or []) if NC_SERIE.fullmatch(str(f.get('serie_numero') or ''))]
        cuentas = {}
        for estado in ('Emitida', 'En proceso'):
            c = requests.get(f'{SUPABASE_URL}/rest/v1/{BOLETOS}', params={'select': 'id', 'nc_estado': f'eq.{estado}', 'limit': 1},
                             headers={**sb_headers(), 'Prefer': 'count=exact'}, timeout=20)
            c.raise_for_status()
            cuentas[estado] = int((c.headers.get('Content-Range') or '*/0').split('/')[-1] or 0)
    except Exception as ex:
        log.error('SAP boletos NC pendientes: %s', ex)
        return error('No se pudo leer las notas de crédito. Intenta de nuevo en un momento.', 502)
    return jsonify({'boletos': pend, 'emitidas_nc': cuentas['Emitida'], 'en_proceso': cuentas['En proceso']}), 200


@app.route('/sap/boletos/nc/resultado', methods=['POST'])
@agente
def sap_boletos_nc_resultado():
    """{id, resultado: En proceso|Emitida|Error, nc_numero?, nc_archivo?, error?}. «Emitida» es definitiva: esa NC nunca se vuelve a emitir."""
    data = request.get_json(silent=True) or {}
    try:
        bid = int(data.get('id'))
    except (TypeError, ValueError):
        return error('Falta el id de la boleta.', 400)
    res = limpiar(data.get('resultado'), 20)
    if res == 'En proceso':
        cambios, desde = {'nc_estado': 'En proceso', 'nc_error': None}, 'in.(Pendiente,Error,"En proceso")'
    elif res == 'Emitida':
        n = limpiar(data.get('nc_numero'), 30).upper()
        if not NC_SERIE.fullmatch(n):
            return error('El número de la nota de crédito debe ser como BC01-123.', 400)
        cambios, desde = {'nc_estado': 'Emitida', 'nc_numero': n, 'nc_archivo': limpiar(data.get('nc_archivo'), 200) or None, 'nc_error': None, 'nc_fecha': ahora()}, 'in.(Pendiente,"En proceso",Error)'
    elif res == 'Error':
        cambios, desde = {'nc_estado': 'Error', 'nc_error': limpiar(data.get('error'), 300) or 'Error sin detalle'}, 'in.(Pendiente,"En proceso")'
    else:
        return error('Resultado no válido.', 400)
    try:
        r = requests.patch(f'{SUPABASE_URL}/rest/v1/{BOLETOS}', params={'id': f'eq.{bid}', 'estado': 'eq.Emitida', 'nc_estado': desde},
                           headers=sb_headers({'Prefer': 'return=representation'}), json=cambios, timeout=15)
        r.raise_for_status()
        if not r.json():
            return error('Esa boleta no está en un estado que permita ese cambio (¿su NC ya estaba emitida?).', 409)
    except Exception as ex:
        log.error('SAP boletos NC resultado %s: %s', bid, ex)
        return error('No se pudo guardar el resultado. Intenta de nuevo.', 502)
    return jsonify({'ok': True}), 200


@app.route('/boletos/nc/manual', methods=['POST'])
@solo_administradora
def boletos_nc_manual():
    """Marca «NC emitida a mano» (nc_numero = MANUAL) boletas cuya NC hiciste tú en SUNAT (p. ej. las boletas emitidas a mano)."""
    data = request.get_json(silent=True) or {}
    if not (isinstance(data.get('ids'), list) and data['ids'] and all(str(x).isdigit() for x in data['ids'])):
        return error('Indica las boletas.', 400)
    try:
        r = requests.patch(f'{SUPABASE_URL}/rest/v1/{BOLETOS}',
                           params={'id': 'in.(' + ','.join(str(int(x)) for x in data['ids'][:500]) + ')', 'estado': 'eq.Emitida', 'or': '(nc_estado.is.null,nc_estado.neq.Emitida)'},
                           headers=sb_headers({'Prefer': 'return=representation'}),
                           json={'nc_estado': 'Emitida', 'nc_numero': 'MANUAL', 'nc_error': None, 'nc_fecha': ahora()}, timeout=20)
        r.raise_for_status()
    except Exception as ex:
        log.error('Boletos NC manual: %s', ex)
        return error('No se pudo marcar. Intenta de nuevo.', 502)
    return jsonify({'ok': True, 'marcadas': len(r.json() or [])}), 200


@app.route('/boletos/reintentar', methods=['POST'])
@solo_administradora
def boletos_reintentar():
    data = request.get_json(silent=True) or {}
    filtro = {'estado': 'eq.Error'}
    if data.get('lote'):
        filtro['lote'] = f"eq.{limpiar(data.get('lote'), 30)}"
    elif isinstance(data.get('ids'), list) and data['ids'] and all(str(x).isdigit() for x in data['ids']):
        filtro['id'] = 'in.(' + ','.join(str(int(x)) for x in data['ids'][:500]) + ')'
    else:
        return error('Indica el lote o las boletas.', 400)
    try:
        r = requests.patch(f'{SUPABASE_URL}/rest/v1/{BOLETOS}', params=filtro, headers=sb_headers({'Prefer': 'return=representation'}),
                           json={'estado': 'Pendiente', 'error': None}, timeout=20)
        r.raise_for_status()
    except Exception as ex:
        log.error('Boletos reintentar: %s', ex)
        return error('No se pudo reintentar. Intenta de nuevo.', 502)
    return jsonify({'ok': True, 'reintentadas': len(r.json() or [])}), 200


@app.route('/sap/boletos/pendientes', methods=['GET'])
@agente
def sap_boletos_pendientes():
    """Boletas por emitir (más antiguas primero) y cuántas se han emitido en total (el script pide tu OK en las primeras)."""
    try:
        r = requests.get(f'{SUPABASE_URL}/rest/v1/{BOLETOS}', params={'select': '*', 'estado': 'eq.Pendiente', 'order': 'id.asc', 'limit': 500},
                         headers=sb_headers(), timeout=20)
        if _falta_tabla(r):
            return jsonify({'boletos': [], 'emitidas': 0, 'aviso': AVISO_SQL_BOLETOS}), 200
        r.raise_for_status()
        pend = r.json()
        r2 = requests.get(f'{SUPABASE_URL}/rest/v1/{BOLETOS}', params={'select': 'id', 'estado': 'eq.Emitida', 'limit': 1},
                          headers={**sb_headers(), 'Prefer': 'count=exact'}, timeout=20)
        r2.raise_for_status()
        total = int((r2.headers.get('Content-Range') or '*/0').split('/')[-1] or 0)
        r3 = requests.get(f'{SUPABASE_URL}/rest/v1/{BOLETOS}', params={'select': 'id', 'estado': 'eq.En proceso', 'limit': 1},
                          headers={**sb_headers(), 'Prefer': 'count=exact'}, timeout=20)
        r3.raise_for_status()
        en_proceso = int((r3.headers.get('Content-Range') or '*/0').split('/')[-1] or 0)
    except Exception as ex:
        log.error('SAP boletos pendientes: %s', ex)
        return error('No se pudo leer las boletas. Intenta de nuevo en un momento.', 502)
    return jsonify({'boletos': pend, 'emitidas': total, 'en_proceso': en_proceso}), 200


@app.route('/sap/boletos/resultado', methods=['POST'])
@agente
def sap_boletos_resultado():
    """{id, resultado: En proceso|Emitida|Error, serie_numero?, archivo?, error?}. «Emitida» es definitiva: nunca se vuelve a emitir."""
    data = request.get_json(silent=True) or {}
    try:
        bid = int(data.get('id'))
    except (TypeError, ValueError):
        return error('Falta el id de la boleta.', 400)
    res = limpiar(data.get('resultado'), 20)
    if res == 'En proceso':
        cambios, desde = {'estado': 'En proceso', 'error': None}, 'in.(Pendiente,Error,"En proceso")'
    elif res == 'Emitida':
        sn = limpiar(data.get('serie_numero'), 30).upper()
        if not re.fullmatch(r'[A-Z0-9]{4}-\d{1,8}', sn):
            return error('El número de boleta debe ser como B001-00000123.', 400)
        cambios, desde = {'estado': 'Emitida', 'serie_numero': sn, 'archivo': limpiar(data.get('archivo'), 200) or None,
                          'error': None, 'fecha_emision': ahora()}, 'in.(Pendiente,"En proceso",Error)'
    elif res == 'Error':
        cambios, desde = {'estado': 'Error', 'error': limpiar(data.get('error'), 300) or 'Error sin detalle'}, 'in.(Pendiente,"En proceso")'
    else:
        return error('Resultado no válido.', 400)
    try:
        r = requests.patch(f'{SUPABASE_URL}/rest/v1/{BOLETOS}', params={'id': f'eq.{bid}', 'estado': desde},
                           headers=sb_headers({'Prefer': 'return=representation'}), json=cambios, timeout=15)
        r.raise_for_status()
        if not r.json():
            return error('Esa boleta no está en un estado que permita ese cambio (¿ya estaba emitida?).', 409)
    except Exception as ex:
        log.error('SAP boletos resultado %s: %s', bid, ex)
        return error('No se pudo guardar el resultado. Intenta de nuevo.', 502)
    return jsonify({'ok': True}), 200


@app.route('/sap/boletos/entrega', methods=['GET'])
@agente
def sap_boletos_entrega_listar():
    """Boletas emitidas cuyo correo aún no está armado (o falló). Con ?estado=borradores: las que ya tienen borrador (para detectar el envío).
    «abiertos» = lotes que todavía tienen boletas sin emitir: su correo se arma recién cuando el lote está completo."""
    solo_borradores = request.args.get('estado') == 'borradores'
    filtro = {'select': '*', 'estado': 'eq.Emitida', 'order': 'id.asc', 'limit': 1000}
    if solo_borradores:
        filtro['entrega_estado'] = 'eq.Borrador'
    else:
        filtro['or'] = '(entrega_estado.is.null,entrega_estado.eq.Error)'
    try:
        r = requests.get(f'{SUPABASE_URL}/rest/v1/{BOLETOS}', params=filtro, headers=sb_headers(), timeout=20)
        if _falta_tabla(r):
            return jsonify({'boletos': [], 'abiertos': []}), 200
        r.raise_for_status()
        r2 = requests.get(f'{SUPABASE_URL}/rest/v1/{BOLETOS}', params={'select': 'lote', 'estado': 'in.(Pendiente,"En proceso",Error)', 'limit': 2000},
                          headers=sb_headers(), timeout=20)
        r2.raise_for_status()
    except Exception as ex:
        log.error('SAP boletos entrega: %s', ex)
        return error('No se pudo leer las boletas. Intenta de nuevo.', 502)
    return jsonify({'boletos': r.json(), 'abiertos': sorted({x['lote'] for x in r2.json()})}), 200


@app.route('/sap/boletos/entrega', methods=['POST'])
@agente
def sap_boletos_entrega_marcar():
    """{lote, resultado: Borrador|Enviado|Error, error?}: marca el correo del lote (todas sus boletas emitidas)."""
    data = request.get_json(silent=True) or {}
    lote = limpiar(data.get('lote'), 30)
    res = limpiar(data.get('resultado'), 20)
    if not lote or res not in ('Borrador', 'Enviado', 'Error'):
        return error('Datos no válidos.', 400)
    cambios = {'entrega_estado': res, 'entrega_error': limpiar(data.get('error'), 300) or None if res == 'Error' else None}
    if res == 'Enviado':
        cambios['fecha_entrega'] = limpiar(data.get('fecha'), 40) or ahora()
    desde = {'Borrador': '(entrega_estado.is.null,entrega_estado.eq.Error,entrega_estado.eq.Borrador)',
             'Enviado': '(entrega_estado.eq.Borrador,entrega_estado.is.null,entrega_estado.eq.Error)',
             'Error': '(entrega_estado.is.null,entrega_estado.eq.Error,entrega_estado.eq.Borrador)'}[res]
    try:
        r = requests.patch(f'{SUPABASE_URL}/rest/v1/{BOLETOS}', params={'lote': f'eq.{lote}', 'estado': 'eq.Emitida', 'or': desde},
                           headers=sb_headers({'Prefer': 'return=representation'}), json=cambios, timeout=20)
        r.raise_for_status()
    except Exception as ex:
        log.error('SAP boletos entrega %s: %s', lote, ex)
        return error('No se pudo guardar. Intenta de nuevo.', 502)
    return jsonify({'ok': True, 'actualizadas': len(r.json() or [])}), 200



if __name__ == '__main__':
    app.run(host='0.0.0.0', port=int(os.getenv('PORT', 5000)))
