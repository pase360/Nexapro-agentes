"""Herramientas comunes: Odoo, Gemini (IA), Telegram y mail."""
import os, re, json, glob, time, imaplib, smtplib, email, html
from email.message import EmailMessage
from email.header import decode_header, make_header
from email.utils import parseaddr
from datetime import date
import requests

PREFIJO_ETAPA = "CL - "


def env(nombre, defecto=None, obligatorio=False):
    valor = os.environ.get(nombre) or defecto
    if obligatorio and not valor:
        raise SystemExit(f"Falta la clave {nombre}. Cárgala en GitHub > Settings > Secrets.")
    return valor


def limpiar_html(t):
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", t or "")).strip()


# ---------------------------------------------------------------- Odoo
class Odoo:
    def __init__(self):
        self.url = env("ODOO_URL", obligatorio=True).rstrip("/")
        self.db = env("ODOO_DB", obligatorio=True)
        self.user = env("ODOO_USER", obligatorio=True)
        self.key = env("ODOO_API_KEY", obligatorio=True)
        cid = env("ODOO_COMPANY_ID")
        self.ctx = {"allowed_company_ids": [int(cid)]} if cid else {}
        self.uid = self._rpc("common", "authenticate", [self.db, self.user, self.key, {}])
        if not self.uid:
            raise SystemExit("Odoo no aceptó los datos. Revisa ODOO_URL, ODOO_DB, ODOO_USER y ODOO_API_KEY.")
        self._tags, self._etapas = {}, {}

    def _rpc(self, servicio, metodo, args):
        r = requests.post(self.url + "/jsonrpc", timeout=90, json={
            "jsonrpc": "2.0", "method": "call", "id": 1,
            "params": {"service": servicio, "method": metodo, "args": args}})
        r.raise_for_status()
        d = r.json()
        if d.get("error"):
            raise RuntimeError(d["error"].get("data", {}).get("message") or str(d["error"]))
        return d["result"]

    def call(self, modelo, metodo, args=None, **kw):
        if self.ctx:
            kw["context"] = self.ctx
        return self._rpc("object", "execute_kw", [self.db, self.uid, self.key, modelo, metodo, args or [], kw])

    def buscar(self, modelo, dominio, campos, limite=0, orden=None):
        kw = {"fields": campos}
        if limite:
            kw["limit"] = limite
        if orden:
            kw["order"] = orden
        return self.call(modelo, "search_read", [dominio], **kw)

    def contar(self, modelo, dominio):
        return self.call(modelo, "search_count", [dominio])

    def crear(self, modelo, valores):
        return self.call(modelo, "create", [valores])

    def escribir(self, modelo, ids, valores):
        return self.call(modelo, "write", [ids, valores])

    def nota(self, lead_id, texto):
        try:
            self.call("crm.lead", "message_post", [[lead_id]], body="<p>" + html.escape(texto) + "</p>")
        except Exception as e:  # la nota es un extra: si falla, seguimos
            print("No pude guardar la nota:", e)

    def compania(self):
        """Número de la compañía NexaPro en Odoo (ODOO_COMPANY_ID), o False. Sirve para que los contactos no se mezclen con otras compañías."""
        cid = env("ODOO_COMPANY_ID")
        return int(cid) if cid else False

    def param(self, nombre, defecto=None):
        v = self.call("ir.config_parameter", "get_param", ["nexapro." + nombre])
        return v or defecto

    def set_param(self, nombre, valor):
        self.call("ir.config_parameter", "set_param", ["nexapro." + nombre, str(valor)])

    def etiqueta(self, nombre):
        if nombre not in self._tags:
            r = self.buscar("crm.tag", [("name", "=", nombre)], ["id"], 1)
            self._tags[nombre] = r[0]["id"] if r else self.crear("crm.tag", {"name": nombre})
        return self._tags[nombre]

    def etapa(self, nombre):
        if nombre not in self._etapas:
            r = self.buscar("crm.stage", [("name", "=", PREFIJO_ETAPA + nombre)], ["id"], 1)
            if not r:
                raise SystemExit(f"Falta la etapa '{nombre}'. Ejecuta primero la tarea 'preparar'.")
            self._etapas[nombre] = r[0]["id"]
        return self._etapas[nombre]


# ---------------------------------------------------------------- IA (Gemini, plan gratis)
# Google retira modelos seguido. Por eso, antes de usar la IA, el agente le pregunta a Google qué modelos existen HOY,
# elige el mejor "flash" disponible y, si uno falla (retirado, sin cupo gratis, etc.), prueba el siguiente.
_MODELOS = None      # lista ordenada de modelos candidatos (se arma una vez por corrida)
_BUENO = None        # el último que funcionó
_AVISADO = False


def modelos_disponibles():
    """Pregunta a Google qué modelos hay hoy. Devuelve nombres tipo 'gemini-3.8-flash', el mejor primero."""
    global _MODELOS
    if _MODELOS is not None:
        return _MODELOS
    hallados, token = [], None
    try:
        for _ in range(5):
            params = {"pageSize": 1000}
            if token:
                params["pageToken"] = token
            r = requests.get("https://generativelanguage.googleapis.com/v1beta/models", params=params, timeout=30,
                             headers={"x-goog-api-key": env("GEMINI_API_KEY", obligatorio=True)})
            if r.status_code != 200:
                print("No pude pedir la lista de modelos:", r.status_code, r.text[:120])
                break
            d = r.json()
            for m in d.get("models", []):
                n = m["name"].replace("models/", "")
                mt = re.fullmatch(r"gemini-(\d+(?:\.\d+)?)-flash(-lite)?", n)   # solo versiones estables: sin preview, image, tts, live...
                if mt and "generateContent" in m.get("supportedGenerationMethods", []):
                    hallados.append((0 if mt.group(2) else 1, float(mt.group(1)), n))
            token = d.get("nextPageToken")
            if not token:
                break
    except Exception as ex:
        print("No pude pedir la lista de modelos:", str(ex)[:120])
    hallados.sort(key=lambda x: (-x[0], -x[1]))          # primero los "flash" normales (versión más nueva), después los "lite"
    nombres = [n for _, _, n in hallados] + ["gemini-flash-latest"]
    _MODELOS = nombres
    return nombres


def modelos_candidatos():
    manual = env("GEMINI_MODEL")
    orden = ([manual] if manual else []) + modelos_disponibles()
    vistos, salida = set(), []
    for m in orden:
        if m not in vistos:
            vistos.add(m)
            salida.append(m)
    return salida


def gemini(prompt, sistema=None, json_salida=False, buscar=False):
    global _BUENO, _AVISADO
    cuerpo = {"contents": [{"role": "user", "parts": [{"text": prompt}]}]}
    if sistema:
        cuerpo["systemInstruction"] = {"parts": [{"text": sistema}]}
    if buscar:   # Gemini con búsqueda de Google (devuelve texto libre)
        cuerpo["tools"] = [{"google_search": {}}]
    elif json_salida:
        cuerpo["generationConfig"] = {"responseMimeType": "application/json"}
    candidatos = modelos_candidatos()
    orden = ([_BUENO] if _BUENO else []) + [m for m in candidatos if m != _BUENO]
    ultimo = ""
    for modelo in orden:
        r = None
        for intento in range(3):
            r = requests.post(f"https://generativelanguage.googleapis.com/v1beta/models/{modelo}:generateContent",
                              headers={"x-goog-api-key": env("GEMINI_API_KEY", obligatorio=True)}, json=cuerpo, timeout=120)
            if r.status_code in (500, 503):
                time.sleep(10 * (intento + 1))
                continue
            break
        if r.status_code != 200:
            ultimo = f"{modelo}: {r.status_code} {r.text[:120]}"
            print("Gemini: paso al siguiente modelo.", ultimo)
            continue                                    # modelo retirado, sin cupo o no sirve: pruebo el siguiente
        try:
            texto = "".join(x.get("text", "") for x in r.json()["candidates"][0]["content"]["parts"])
        except Exception:
            ultimo = f"{modelo}: respuesta vacía"
            continue
        manual = env("GEMINI_MODEL")
        if manual and modelo != manual and not _AVISADO:
            _AVISADO = True
            tg_enviar(f"⚠️ El modelo de Gemini que pusiste en GEMINI_MODEL ({manual}) ya no funciona. Estoy usando {modelo}. "
                      "Borra el secreto GEMINI_MODEL y el agente elige solo el mejor disponible.")
        _BUENO = modelo
        if json_salida and not buscar:
            texto = re.sub(r"^```(?:json)?|```$", "", texto.strip(), flags=re.M).strip()
            return json.loads(texto)
        return texto
    raise RuntimeError("Gemini no respondió con ningún modelo (límite del plan gratis o servicio caído). Último error: " + ultimo)


# ---------------------------------------------------------------- Telegram
def tg_enviar(texto):
    token, chat = env("TELEGRAM_BOT_TOKEN"), env("TELEGRAM_CHAT_ID")
    if not token or not chat:
        print("[Telegram no configurado]", texto)
        return
    requests.post(f"https://api.telegram.org/bot{token}/sendMessage",
                  json={"chat_id": chat, "text": texto[:4000]}, timeout=30)


def tg_novedades(desde):
    token = env("TELEGRAM_BOT_TOKEN")
    if not token:
        return []
    r = requests.get(f"https://api.telegram.org/bot{token}/getUpdates",
                     params={"offset": desde, "timeout": 0}, timeout=30).json()
    return r.get("result", [])


# ---------------------------------------------------------------- Mail
def enviar_mail(para, asunto, cuerpo, reply_to_msgid=None, baja=True):
    desde = env("MAIL_FROM", obligatorio=True)
    m = EmailMessage()
    m["From"] = f'{env("MAIL_FROM_NOMBRE", "")} <{desde}>'
    m["To"] = para
    m["Subject"] = asunto
    if baja:
        m["List-Unsubscribe"] = f"<mailto:{desde}?subject=BAJA>"
        cuerpo += "\n\n--\nSi no desea recibir más mensajes, responda BAJA."
    if reply_to_msgid:
        m["In-Reply-To"] = reply_to_msgid
        m["References"] = reply_to_msgid
    m.set_content(cuerpo)
    with smtplib.SMTP(env("SMTP_HOST", obligatorio=True), int(env("SMTP_PORT", "587")), timeout=60) as s:
        s.starttls()
        s.login(env("SMTP_USER", obligatorio=True), env("SMTP_PASS", obligatorio=True))
        s.send_message(m)


def _decodificar(valor):
    try:
        return str(make_header(decode_header(valor or "")))
    except Exception:
        return valor or ""


def _texto(msg):
    def dec(p):
        datos = p.get_payload(decode=True) or b""
        try:
            return datos.decode(p.get_content_charset() or "utf-8", "replace")
        except LookupError:
            return datos.decode("utf-8", "replace")
    if msg.is_multipart():
        for p in msg.walk():
            if p.get_content_type() == "text/plain" and not p.get_filename():
                return dec(p)
        for p in msg.walk():
            if p.get_content_type() == "text/html":
                return limpiar_html(dec(p))
        return ""
    return dec(msg)


def limpiar_respuesta(t):
    lineas = []
    for l in (t or "").splitlines():
        if l.strip().startswith(">"):
            continue
        if re.match(r"^\s*(El .*escribi|On .*wrote|De:|From:|-----)", l):
            break
        lineas.append(l)
    return "\n".join(lineas).strip()[:3000]


def leer_mails_nuevos(maximo=30):
    """Devuelve (conexion, lista de mails sin leer). Usa una casilla EXCLUSIVA para esto."""
    M = imaplib.IMAP4_SSL(env("IMAP_HOST", obligatorio=True))
    M.login(env("IMAP_USER", obligatorio=True), env("IMAP_PASS", obligatorio=True))
    M.select("INBOX")
    _, datos = M.search(None, "UNSEEN")
    salida = []
    for i in datos[0].split()[:maximo]:
        _, d = M.fetch(i, "(BODY.PEEK[])")
        msg = email.message_from_bytes(d[0][1])
        salida.append({"imap_id": i, "de": parseaddr(msg["From"])[1].lower(),
                       "asunto": _decodificar(msg["Subject"]), "msgid": msg["Message-ID"],
                       "texto": limpiar_respuesta(_texto(msg))})
    return M, salida


# ---------------------------------------------------------------- Empresas clientes (viven en Odoo)
CATEGORIAS_OK = [
    "commercial", "commercial.trade", "commercial.agrarian", "commercial.food_and_drink", "commercial.vehicle",
    "commercial.houseware_and_hardware", "commercial.furniture_and_interior", "commercial.supermarket",
    "commercial.convenience", "commercial.department_store", "commercial.shopping_mall", "commercial.marketplace",
    "commercial.clothing", "commercial.elektronics", "commercial.garden", "commercial.health_and_beauty",
    "commercial.pet", "commercial.outdoor_and_sport", "commercial.stationery",
    "production", "production.factory", "production.brewery", "production.winery", "production.cheese",
    "production.distillery", "office.company", "office.logistics", "office.accountant", "office.lawyer",
    "office.estate_agent", "office.it", "office.insurance", "office.security", "office.consulting",
    "office.advertising_agency", "office.architect", "office.coworking", "catering.restaurant", "catering.cafe",
    "catering.bar", "catering.fast_food", "accommodation.hotel", "healthcare.clinic_or_praxis",
    "healthcare.pharmacy", "healthcare.dentist", "education.school", "education.college", "education.university",
    "service.vehicle.repair", "service.vehicle", "service.cleaning", "service.electrician", "service.carpenter",
    "service.beauty", "service.financial", "service.taxi", "service.travel_agency", "rental.car", "rental.storage",
    "pet.veterinary", "pet.shop", "activity.sport_club", "building.commercial"]


def slugify(t):
    import unicodedata
    t = unicodedata.normalize("NFKD", t).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", "-", t).strip("-")[:40] or "empresa"


def guardar_empresa(odoo, e):
    slugs = json.loads(odoo.param("empresas", "[]"))
    if e["slug"] not in slugs:
        slugs.append(e["slug"])
        odoo.set_param("empresas", json.dumps(slugs))
    odoo.set_param("empresa." + e["slug"], json.dumps(e, ensure_ascii=False))


def cargar_empresa(odoo, slug):
    return json.loads(odoo.param("empresa." + slug, "{}")) or None


def cargar_empresas(odoo, solo_activas=True):
    salida = []
    for s in json.loads(odoo.param("empresas", "[]")):
        e = cargar_empresa(odoo, s)
        if e and (e.get("activa") or not solo_activas):
            salida.append(e)
    return salida


def busquedas_de(e):
    """Zonas de búsqueda de una empresa cliente (puede tener varias)."""
    return e.get("busquedas") or ([e["busqueda"]] if e.get("busqueda") else [])


def cargar_captaciones(odoo):
    return json.loads(odoo.param("captaciones", "[]"))


def guardar_captaciones(odoo, lista):
    odoo.set_param("captaciones", json.dumps(lista, ensure_ascii=False))


def geocodificar(texto):
    r = requests.get("https://api.geoapify.com/v1/geocode/search", timeout=30, params={
        "text": texto, "filter": "countrycode:ar", "format": "json", "limit": 1,
        "apiKey": env("GEOAPIFY_API_KEY", obligatorio=True)}).json()
    res = r.get("results") or []
    if not res:
        return None
    return {"lat": res[0]["lat"], "lon": res[0]["lon"], "zona": res[0].get("formatted", texto)}


def elegir_categorias(que, por_defecto):
    r = gemini(f"Elige de 1 a 4 categorías de esta lista que sirvan para encontrar: {que}.\n"
               f"Lista: {', '.join(CATEGORIAS_OK)}\n"
               'Devuelve JSON {"categorias":["..."]} usando SOLO nombres de la lista.', None, True)
    cats = [c for c in r.get("categorias", []) if c in CATEGORIAS_OK]
    return cats or por_defecto


def como_funciona():
    n = env("EMPRESA_NOMBRE", "NexaPro")
    return (f"{n} consigue clientes para su empresa y los administra. Cómo funciona: "
            "1) Usted nos cuenta por mail qué ofrece, sus zonas, precios y condiciones (un cuestionario corto). "
            "2) Buscamos empresas y personas que necesiten su servicio y las contactamos por mail. "
            "3) Respondemos sus dudas con la información que usted nos dio; si no sabemos algo, se lo consultamos por mail y guardamos la respuesta. "
            "4) Cuando alguien quiere contratar, le enviamos sus datos para que lo atienda. "
            "5) Los pedidos siguientes de ese cliente nos llegan a nosotros y se los derivamos. "
            f"6) Usted paga un abono mensual fijo por cada cliente que le consigamos y que siga siendo su cliente (referencia: {pesos(env('CUOTA_DEFAULT', '10000'))} por mes por cliente), tenga o no pedidos ese mes; "
            "si no hay clientes, no paga nada. Las condiciones exactas están en el contrato. No necesita instalar nada ni usar ninguna aplicación: todo se hace por mail.")


def oferta_texto(odoo):
    t = como_funciona() + " No se garantiza una cantidad de clientes."
    extra = odoo.param("oferta")
    if extra:
        t += "\nDatos adicionales: " + extra
    ap = json.loads(odoo.param("aprendido._propio", "[]"))
    if ap:
        t += "\nRespuestas confirmadas por el dueño:\n" + "\n".join(f"- {a['p']} -> {a['r']}" for a in ap)
    return t


def manual_texto(odoo, e):
    t = f"Empresa: {e['nombre']}\nQué ofrece: {e.get('que_ofrece', '')}\n"
    for k, v in e.get("manual", {}).items():
        t += f"{k}: {', '.join(v) if isinstance(v, list) else v}\n"
    aprendido = json.loads(odoo.param("aprendido." + e["slug"], "[]"))
    if aprendido:
        t += "\nRespuestas confirmadas por el dueño:\n" + "\n".join(f"- {a['p']} -> {a['r']}" for a in aprendido)
    return t


def pesos(n):
    return "$" + f"{int(n):,}".replace(",", ".")


def datos_propios():
    """El contrato necesita los datos legales de tu empresa: sin ellos no se manda nada."""
    faltan = [n for n in ("EMPRESA_RAZON_SOCIAL", "EMPRESA_CUIT", "EMPRESA_DOMICILIO") if not env(n)]
    if faltan:
        raise RuntimeError("Antes de empezar completa estos secretos en GitHub: " + ", ".join(faltan) + " (los necesita el contrato).")


def contrato_texto(e):
    ruta = os.path.join(os.path.dirname(__file__), "..", "contrato_modelo.txt")
    with open(ruta, encoding="utf-8") as f:
        t = f.read()
    emp = env("EMPRESA_NOMBRE", "NexaPro")
    cuota, cp = int(e.get("cuota_mensual", 0) or 0), int(e.get("cuota_pedido", 0) or 0)
    if cuota <= 0 and cp <= 0:
        raise RuntimeError(f"La tarifa de {e['nombre']} está en cero. Ponla con /tarifa antes de mandar el contrato.")
    partes_precio = []
    if cuota > 0:
        partes_precio.append(f"LA EMPRESA pagará a {emp} un abono de {pesos(cuota)} por mes por cada cliente vigente, haya o no haya realizado pedidos en el mes.")
    if cp > 0:
        partes_precio.append(("Además, " if cuota > 0 else "") + f"LA EMPRESA pagará {pesos(cp)} por cada pedido que {emp} le derive de esos clientes, que se factura al mes siguiente.")
    detalle = {(True, True): " por los clientes vigentes a esa fecha y por los pedidos derivados durante el mes anterior",
               (True, False): " por los clientes vigentes a esa fecha",
               (False, True): " por los pedidos derivados durante el mes anterior"}[(cuota > 0, cp > 0)]
    return t.format(EMPRESA=emp, RAZON_SOCIAL=env("EMPRESA_RAZON_SOCIAL", ""), CUIT=env("EMPRESA_CUIT", ""),
                    DOMICILIO=env("EMPRESA_DOMICILIO", ""), CLIENTE=e["nombre"], FECHA=date.today().strftime("%d/%m/%Y"),
                    PRECIO=" ".join(partes_precio), FACTURA_DETALLE=detalle)


def wa_enviar(numero, texto):
    """Manda un WhatsApp (solo funciona dentro de las 24 h de que el cliente escribió)."""
    r = requests.post(f"https://graph.facebook.com/{env('WHATSAPP_API_VERSION', 'v23.0')}/{env('WHATSAPP_PHONE_ID', obligatorio=True)}/messages",
                      headers={"Authorization": "Bearer " + env("WHATSAPP_TOKEN", obligatorio=True)}, timeout=30,
                      json={"messaging_product": "whatsapp", "to": numero, "type": "text", "text": {"body": texto[:4000]}})
    if r.status_code != 200:
        raise RuntimeError(f"WhatsApp {r.status_code}: {r.text[:150]}")


def firma():
    t = f"\n\n{env('EMPRESA_NOMBRE', 'Asistente virtual')} · Asistente virtual"
    n = re.sub(r"\D", "", env("WHATSAPP_NUMERO", ""))
    if n:
        t += f"\nTambién puede escribirnos por WhatsApp: https://wa.me/{n}"
    return t
