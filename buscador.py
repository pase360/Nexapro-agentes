"""Busca empresas nuevas y las carga en el CRM:
 - embudo B: clientes PARA cada empresa cliente (según su orden /buscar)
 - embudo A: empresas a las que ofrecerles tu servicio (según tus órdenes /captar)"""
from datetime import date
import requests
from .comun import *


def lugares(b):
    r = requests.get("https://api.geoapify.com/v2/places", timeout=60, params={
        "categories": ",".join(b["categorias"]),
        "filter": f"circle:{b['lon']},{b['lat']},{b['radio_m']}",
        "bias": f"proximity:{b['lon']},{b['lat']}",
        "limit": 30,
        "offset": (date.today().toordinal() % 10) * 30,   # cada día mira una "página" distinta
        "apiKey": env("GEOAPIFY_API_KEY", obligatorio=True)})
    if r.status_code != 200:
        raise RuntimeError(f"Geoapify respondió {r.status_code}: {r.text[:150]}")
    return r.json().get("features", [])


def cargar(odoo, b, tags, tag_unica, team, sufijo, cupo):
    nuevos = 0
    for f in lugares(b):
        if nuevos >= cupo:
            break
        p = f["properties"]
        nombre, pid = p.get("name"), p.get("place_id")
        if not nombre or not pid:
            continue
        if odoo.buscar("crm.lead", [("description", "ilike", f"geoapify:{pid}"), ("tag_ids", "in", [tag_unica])], ["id"], 1):
            continue
        c = p.get("contact") or {}
        odoo.crear("crm.lead", {
            "name": nombre + sufijo, "partner_name": nombre, "type": "opportunity",
            "email_from": c.get("email") or p.get("email") or False,
            "phone": c.get("phone") or p.get("phone") or False,
            "website": p.get("website") or c.get("website") or False,
            "street": p.get("address_line2") or p.get("street") or False,
            "city": p.get("city") or False,
            "stage_id": odoo.etapa("Nuevo"), "team_id": team or False,
            "tag_ids": [(6, 0, tags)],
            "description": f"<p>{', '.join(p.get('categories', [])[:3])}<br/>geoapify:{pid}</p>"})
        nuevos += 1
    return nuevos


def main():
    odoo = Odoo()
    tope = int(env("MAX_LEADS_DIA", "30"))
    team_a, team_b = int(odoo.param("team.A", "0")), int(odoo.param("team.B", "0"))
    campanas = []
    for e in cargar_empresas(odoo):
        for b in [x for x in busquedas_de(e) if not x.get("prueba")]:
            t = [odoo.etiqueta("PROSPECTO"), odoo.etiqueta("TIPO:CLIENTE"), odoo.etiqueta(f"EMPRESA:{e['slug']}")]
            campanas.append((b, t, t[2], team_b, f" - {e['nombre']}", f"clientes para {e['nombre']} en {b['zona'][:30]}"))
    for c in [x for x in cargar_captaciones(odoo) if not x.get('prueba')]:
        t = [odoo.etiqueta("PROSPECTO"), odoo.etiqueta("TIPO:EMPRESA"), odoo.etiqueta("RUBRO:" + c["id"])]
        campanas.append((c, t, t[1], team_a, "", f"empresas de {c['rubro']}"))
    if not campanas:
        tg_enviar("ℹ️ El buscador no tiene órdenes. Usa /buscar o /captar (mira /ayuda).")
        return
    cupo = max(tope // len(campanas), 3)
    resumen = []
    for b, tags, unica, team, sufijo, desc in campanas:
        try:
            resumen.append(f"{cargar(odoo, b, tags, unica, team, sufijo, cupo)} {desc}")
        except Exception as ex:
            tg_enviar(f"⚠️ Buscador ({desc}): {ex}")
    tg_enviar("🔎 Buscador cargó en el CRM: " + "; ".join(resumen))


if __name__ == "__main__":
    main()
