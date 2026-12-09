"""Completa los mails que faltan:
 1) si la empresa tiene web, entra a su web (inicio, contacto, nosotros...) y saca el mail de ahí;
 2) si no tiene web, la busca en internet con Gemini (búsqueda de Google) y verifica que la página sea de esa empresa.
Nunca inventa un mail: solo usa mails que aparecen escritos en la página real."""
import re, html as _html
import requests
from .comun import *

MAIL_RE = re.compile(r"[a-zA-Z0-9._%+-]+@[a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)*\.[a-zA-Z]{2,}")
URL_RE = re.compile(r"https?://[^\s)\]>\"'<]+")
BASURA = ("example", "sentry", "wixpress", "godaddy", "domain.com", "tu@", "usuario@", "correo@", "nombre@",
          ".png", ".jpg", ".gif", ".webp", ".svg", "@2x")
NO_ES_SITIO = ("facebook.", "instagram.", "linkedin.", "twitter.", "x.com", "youtube.", "tiktok.", "mercadolibre.",
               "paginasamarillas.", "guialocal.", "google.", "wikipedia.", "cylex.", "yelp.", "tripadvisor.",
               "bing.", "duckduckgo.", "wa.me", "whatsapp.", "vertexaisearch", "infobae.", "clarin.", "lanacion.")
RUTAS = ("", "/contacto", "/contact", "/contactenos", "/contacto/", "/nosotros", "/quienes-somos", "/contact-us")


def bajar(url):
    try:
        r = requests.get(url, timeout=15, headers={"User-Agent": "Mozilla/5.0"})
        return r.text if r.status_code == 200 else ""
    except Exception:
        return ""


def extraer_mails(h):
    h = _html.unescape(h)
    h = re.sub(r"\s*[\[\(]\s*(at|arroba)\s*[\]\)]\s*", "@", h, flags=re.I)
    h = re.sub(r"\s*[\[\(]\s*(dot|punto)\s*[\]\)]\s*", ".", h, flags=re.I)
    mails = [m.lower() for m in MAIL_RE.findall(h)]
    return [m for m in mails if not any(b in m for b in BASURA)]


def mail_de_sitio(web):
    """Devuelve el mejor mail que aparece en la web, o None."""
    if not web.startswith("http"):
        web = "https://" + web
    dominio = re.sub(r"^https?://(www\.)?", "", web).split("/")[0].lower()
    hallados = []
    for ruta in RUTAS:
        h = bajar(web.rstrip("/") + ruta)
        hallados += extraer_mails(h)
        if hallados and ruta:
            break
    propios = [m for m in hallados if dominio.split(".")[0] in m]
    return (propios or hallados or [None])[0]


def es_de_la_empresa(web, nombre):
    """La página tiene que nombrar a la empresa (evita que la IA nos mande a una web equivocada)."""
    h = bajar(web).lower()
    palabras = [w for w in re.findall(r"[a-záéíóúñ0-9]{4,}", nombre.lower()) if w not in ("s.a.", "s.r.l.")]
    return bool(h) and any(w in h for w in palabras[:3])


def buscar_web(nombre, ciudad):
    txt = gemini(f"Busca en internet el sitio web oficial de la empresa «{nombre}»" + (f" de {ciudad}" if ciudad else "") +
                 " (Argentina). Responde SOLO con la dirección web (URL) del sitio oficial. "
                 "Si no tiene sitio propio o no estás seguro, responde SIN_SITIO.", None, False, True)
    for u in URL_RE.findall(txt):
        u = u.rstrip(".,;")
        if not any(x in u.lower() for x in NO_ES_SITIO):
            return u
    return None


def main():
    odoo = Odoo()
    nuevo = odoo.etapa("Nuevo")
    sin_mail, sin_web = odoo.etiqueta("SIN_MAIL"), odoo.etiqueta("SIN_WEB")
    # 1) empresas con web pero sin mail
    ok = rev = 0
    for l in odoo.buscar("crm.lead", [("email_from", "=", False), ("website", "!=", False), ("stage_id", "=", nuevo),
                                      ("tag_ids", "not in", [sin_mail])], ["id", "website"], 40):
        rev += 1
        mail = mail_de_sitio(l["website"])
        if mail:
            odoo.escribir("crm.lead", [l["id"]], {"email_from": mail}); ok += 1
        else:
            odoo.escribir("crm.lead", [l["id"]], {"tag_ids": [(4, sin_mail)]})
    # 2) empresas sin web y sin mail: buscar la web con IA (tope diario para cuidar el plan gratis)
    tope, usadas, webs = int(env("MAX_BUSQUEDAS_WEB", "15")), 0, 0
    for l in odoo.buscar("crm.lead", [("email_from", "=", False), ("website", "=", False), ("stage_id", "=", nuevo),
                                      ("tag_ids", "not in", [sin_mail, sin_web])], ["id", "partner_name", "name", "city"], tope):
        usadas += 1
        try:
            url = buscar_web(l["partner_name"] or l["name"], l["city"] or "")
        except Exception as ex:
            print("Búsqueda web detenida:", str(ex)[:100])
            break
        if not url or not es_de_la_empresa(url, l["partner_name"] or l["name"]):
            odoo.escribir("crm.lead", [l["id"]], {"tag_ids": [(4, sin_web)]})
            continue
        webs += 1
        mail = mail_de_sitio(url)
        vals = {"website": url}
        if mail:
            vals["email_from"] = mail; ok += 1
        else:
            vals["tag_ids"] = [(4, sin_mail)]
        odoo.escribir("crm.lead", [l["id"]], vals)
    print(f"Verificador: {ok} mails encontrados; {webs} webs nuevas; {rev + usadas} contactos revisados.")
    tg_enviar(f"🔍 Verificador: {ok} mails encontrados ({webs} webs halladas con IA).")


if __name__ == "__main__":
    main()
