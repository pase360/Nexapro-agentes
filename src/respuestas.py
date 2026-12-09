"""Lee los mails, responde, avisa por Telegram y obedece tus órdenes."""
import re, json, uuid, html
from datetime import datetime
from .comun import *

AYUDA = """Órdenes (sepáralas con | ):
/empresa_nueva slug | Nombre | mail del dueño | abono por cliente | monto por pedido
   da de alta una empresa cliente: cuestionario, contrato y aceptación, todo por mail
/buscar slug | zona | qué buscar | radio_km
   busca CLIENTES para esa empresa; cada /buscar con otra zona se SUMA (ej: /buscar transporte-amigo | Buenos Aires | mayoristas | 40)
/buscar_quitar slug | zona
   saca una zona de búsqueda (una empresa puede tener varias zonas)
/tarifa slug | abono por cliente por mes | monto por pedido
   cambia la tarifa de una empresa (antes de que firme el contrato); 0 = sin cargo
/baja ID  - un cliente dejó de ser cliente de la empresa: deja de contar para el abono
/captar rubro | zona | radio_km
   busca EMPRESAS a las que ofrecerles tu servicio (ej: /captar transporte de cargas | Córdoba)
/entrevistar ID | abono | monto por pedido  - (solo si desactivas AUTO_ENTREVISTA) manda el cuestionario a una empresa interesada
/ok ID  - pasa un cliente interesado a su empresa
/no ID  - descartar  |  /activo ID  - marcar a mano un cliente como activo (normalmente pasa solo con su primer pedido)
/r CODIGO respuesta  - responde una pregunta que te hizo el agente
/oferta texto  - dato extra sobre tu servicio
/prueba mail_empresa | mail_cliente  - PRUEBA completa con dos empresas inventadas (usa dos mails tuyos)
/prueba_rapida mail_empresa | mail_cliente  - PRUEBA con la empresa ya firmada (para probar clientes y pedidos)
/prueba_borrar  - borra todos los datos de prueba
/empresas  |  /estado  |  /pausa  |  /seguir"""

SLUG_PRUEBA = slugify("Transportes de Prueba")
PLACEHOLDER = {"id": "prueba", "zona": "(prueba)", "lat": 0, "lon": 0, "radio_m": 0, "categorias": [], "que": "prueba", "prueba": True}
MANUAL_PRUEBA = {"servicios": "Transporte de cargas generales en camión y utilitario, hasta 10 toneladas",
                 "zonas": "Córdoba, Buenos Aires y rutas entre ambas", "precios": "$120 por km; mínimo $15.000 por viaje",
                 "horarios": "Lunes a viernes de 8 a 18", "condiciones": "Pago contra entrega o a 15 días con factura; seguro de carga incluido",
                 "no_hace": "Cargas peligrosas ni mudanzas", "datos_para_pedido": ["dirección de carga", "dirección de entrega", "tipo y peso de la carga", "fecha deseada"]}

ETAPAS_B = ("Nuevo", "Contactado", "Respondió", "Interesado", "Pasado a la empresa", "Activo")
ETAPAS_A = ("Nuevo", "Contactado", "Respondió", "Interesado", "Entrevista", "Contrato", "Empresa activa")


def tarifa_texto(e):
    cp = int(e.get("cuota_pedido", 0) or 0)
    return f"abono {pesos(e.get('cuota_mensual', 0))} por cliente por mes" + (f" + {pesos(cp)} por pedido" if cp > 0 else ", sin cargo por pedido")


def numero(t):
    return int(re.sub(r"\D", "", t) or 0)


def pendientes(odoo):
    return json.loads(odoo.param("pendientes", "{}"))


def guardar_pendientes(odoo, d):
    odoo.set_param("pendientes", json.dumps(d, ensure_ascii=False))


def asunto_re(a):
    return a if a.lower().startswith("re:") else "Re: " + a


def info_tags(odoo, lead):
    nombres = [t["name"] for t in odoo.buscar("crm.tag", [("id", "in", lead["tag_ids"])], ["name"])]
    tipo = "A" if "TIPO:EMPRESA" in nombres else "B"
    slug = next((n[8:] for n in nombres if n.startswith("EMPRESA:")), None)
    return tipo, slug


# ------------------------------------------------------------ acciones
def pasar(odoo, e, lead_id):
    lead = odoo.buscar("crm.lead", [("id", "=", lead_id)],
                       ["name", "partner_name", "email_from", "phone", "street", "city", "website"], 1)[0]
    notas = odoo.buscar("mail.message", [("model", "=", "crm.lead"), ("res_id", "=", lead_id)], ["body"], 8, "id desc")
    hist = "\n".join("- " + limpiar_html(n["body"])[:400] for n in reversed(notas))
    cuerpo = (f"Hola, tiene un nuevo cliente interesado en sus servicios.\n\n"
              f"Empresa: {lead['partner_name'] or lead['name']}\nMail: {lead['email_from'] or '-'}\n"
              f"Teléfono: {lead['phone'] or '-'}\nDirección: {lead['street'] or '-'} {lead['city'] or ''}\n"
              f"Web: {lead['website'] or '-'}\n\nResumen de la conversación:\n{hist}\n\n"
              "Por favor contáctelo a la brevedad. Cualquier pedido futuro de este cliente le llegará por nuestro canal.")
    enviar_mail(e["dueno_email"], f"Nuevo cliente para usted: {lead['partner_name'] or lead['name']}", cuerpo, baja=False)
    odoo.escribir("crm.lead", [lead_id], {"stage_id": odoo.etapa("Pasado a la empresa")})
    odoo.nota(lead_id, f"Pasado a {e['nombre']}.")
    tg_enviar(f"📨 Cliente {lead_id} pasado a {e['nombre']}.")


def mover_lead(odoo, mail, etapa):
    try:
        for l in odoo.buscar("crm.lead", [("email_from", "ilike", mail), ("tag_ids", "in", [odoo.etiqueta("TIPO:EMPRESA")])], ["id"], 1):
            odoo.escribir("crm.lead", [l["id"]], {"stage_id": odoo.etapa(etapa)})
            odoo.nota(l["id"], f"Etapa: {etapa}.")
    except Exception as ex:
        print("No pude mover el lead:", str(ex)[:100])


def iniciar_entrevista(odoo, sl, nombre, mail, lead_id=None, cuota=None, cuota_pedido=None):
    datos_propios()
    e = cargar_empresa(odoo, sl) or {}
    e.update({"slug": sl, "nombre": nombre, "dueno_email": mail, "activa": False, "estado": "entrevista",
              "cuota_mensual": cuota if cuota is not None else e.get("cuota_mensual", int(env("CUOTA_DEFAULT", "10000"))),
              "cuota_pedido": cuota_pedido if cuota_pedido is not None else e.get("cuota_pedido", int(env("CUOTA_PEDIDO_DEFAULT", "0"))),
              "manual": e.get("manual", {}), "prueba": e.get("prueba", sl == SLUG_PRUEBA)})
    guardar_empresa(odoo, e)
    cuerpo = (f"Hola, soy el asistente virtual de {env('EMPRESA_NOMBRE', 'NexaPro')}. Nos dedicamos a conseguirle clientes a empresas "
              "como la suya y a administrarlos.\n\n" + como_funciona() + "\n\nPara empezar necesito que responda este mail con estos datos (en texto libre):\n\n"
              "1. ¿Qué servicio o producto ofrece exactamente?\n2. ¿A qué tipo de clientes les sirve?\n"
              "3. ¿En qué zonas trabaja y cuál es su ciudad base?\n4. Precios, o cómo cotiza.\n5. Horarios.\n"
              "6. Condiciones (forma de pago, seguro, plazos).\n7. ¿Qué NO hace?\n"
              "8. ¿Qué datos necesita de un cliente para tomar un pedido?\n\n"
              "Cuando reciba sus respuestas le enviaré el contrato para que lo revise y lo acepte por este mismo medio.")
    enviar_mail(mail, f"[E:{sl}] Datos para empezar a conseguirle clientes a {nombre}", cuerpo, baja=False)
    if lead_id:
        odoo.escribir("crm.lead", [lead_id], {"stage_id": odoo.etapa("Entrevista")})
        odoo.nota(lead_id, "Cuestionario enviado.")
    try:
        if not odoo.buscar("res.partner", [("email", "=", mail)], ["id"], 1):
            odoo.crear("res.partner", {"name": nombre, "email": mail, "is_company": True, "company_id": odoo.compania()})
    except Exception as ex:
        print("No pude crear el contacto:", str(ex)[:100])


def procesar_entrevista(odoo, e, m):
    r = gemini(f"El dueño de {e['nombre']} respondió el cuestionario:\n{m['texto']}\n\n"
               f"Datos que ya teníamos: {json.dumps(e.get('manual', {}), ensure_ascii=False)}\n"
               'Devuelve JSON: {"que_ofrece":"","a_quien_le_sirve":"","ciudad_base":"","manual":{"servicios":"","zonas":"","precios":"",'
               '"horarios":"","condiciones":"","no_hace":"","datos_para_pedido":[]}}. '
               'Usa solo lo que dijo; no inventes; deja "" o [] lo que no dijo.',
               "Eres un asistente que ordena los datos de una empresa.", True)
    man = e.get("manual", {})
    for k, v in (r.get("manual") or {}).items():
        if v:
            man[k] = v
    e["manual"] = man
    for k in ("que_ofrece", "a_quien_le_sirve", "ciudad_base"):
        e[k] = r.get(k) or e.get(k, "")
    faltan = [k for k in ("servicios", "zonas", "precios") if not man.get(k)]
    asunto = m["asunto"] if "[E:" in m["asunto"] else f"[E:{e['slug']}] " + m["asunto"]
    if faltan:
        guardar_empresa(odoo, e)
        enviar_mail(e["dueno_email"], asunto_re(asunto),
                    "Gracias. Para atender bien a sus futuros clientes me falta saber: " + ", ".join(faltan) + ". ¿Me los puede indicar?",
                    baja=False)
        tg_enviar(f"📝 {e['nombre']} respondió pero faltan datos ({', '.join(faltan)}). Se los pedí por mail.")
        return
    e["estado"] = "contrato"
    guardar_empresa(odoo, e)
    cuerpo = ("Gracias, ya tenemos los datos de su servicio. A continuación está el contrato para que lo revise.\n\n"
              + contrato_texto(e) + "\n\n---\nPara aceptarlo, responda este mail escribiendo ACEPTO e indicando: razón social, CUIT, "
              "domicilio y nombre y cargo de quien acepta. Si tiene dudas, escríbalas por este mismo medio.")
    enviar_mail(e["dueno_email"], f"[C:{e['slug']}] Contrato de servicio con {env('EMPRESA_NOMBRE', 'NexaPro')}", cuerpo, baja=False)
    mover_lead(odoo, e["dueno_email"], "Contrato")
    tg_enviar(f"📄 {e['nombre']} completó el cuestionario. Ya le mandé el contrato ({tarifa_texto(e)}).")


def auto_busqueda(odoo, e):
    if env("AUTO_BUSQUEDA") == "0" or busquedas_de(e) or not e.get("ciudad_base"):
        return None
    g = geocodificar(e["ciudad_base"])
    if not g:
        return None
    que = e.get("a_quien_le_sirve") or e.get("que_ofrece", "")
    cats = elegir_categorias(que, ["commercial.trade", "production.factory"])
    b = {"id": slugify(g["zona"])[:30], "zona": g["zona"], "lat": g["lat"], "lon": g["lon"], "radio_m": 20000, "categorias": cats, "que": que}
    e["busquedas"] = [b]
    e.pop("busqueda", None)
    guardar_empresa(odoo, e)
    return b


def procesar_contrato(odoo, e, m):
    contrato = contrato_texto(e)
    asunto = asunto_re(m["asunto"])
    r = gemini(f"Contrato enviado a {e['nombre']}:\n{contrato[:3500]}\n\nRespuesta del dueño:\n{m['texto']}\n\n"
               'Devuelve JSON: {"acepta":false,"razon_social":"","cuit":"","domicilio":"","firmante":"","cargo":"","duda":null}. '
               '"acepta" es true SOLO si acepta de forma explícita (por ejemplo escribe ACEPTO). Si pregunta algo, ponlo en "duda". No inventes datos.',
               "Eres un asistente administrativo. Nunca des por aceptado un contrato si la aceptación no es explícita.", True)
    if r.get("duda"):
        x = gemini(f"CONTRATO:\n{contrato[:3500]}\n\nPregunta de la empresa: {r['duda']}\n"
                   'Responde breve usando SOLO el contrato. Si no está en el contrato, "sin_respuesta" es true. '
                   'JSON {"respuesta":"...","sin_respuesta":false}', "Eres un asistente virtual. No inventes condiciones.", True)
        if x.get("sin_respuesta"):
            enviar_mail(e["dueno_email"], asunto, "Gracias por su consulta. La derivo y le respondemos a la brevedad." + firma(), baja=False)
            tg_enviar(f"❓ {e['nombre']} pregunta sobre el contrato algo que no puedo responder:\n{r['duda']}\n\nRespóndele tú por mail a {e['dueno_email']}.")
        else:
            enviar_mail(e["dueno_email"], asunto, x["respuesta"] + "\n\nCuando quiera aceptar, responda ACEPTO." + firma(), baja=False)
        return
    if not r.get("acepta"):
        enviar_mail(e["dueno_email"], asunto, "Para aceptar el contrato, responda este mail escribiendo ACEPTO e indicando razón social, CUIT, "
                    "domicilio y nombre y cargo de quien acepta.", baja=False)
        return
    faltan = [k for k in ("razon_social", "cuit", "domicilio", "firmante") if not r.get(k)]
    if faltan:
        enviar_mail(e["dueno_email"], asunto, "Gracias por aceptar. Para dejar constancia me falta: " + ", ".join(faltan) + ".", baja=False)
        return
    ahora = datetime.utcnow().strftime("%d/%m/%Y %H:%M UTC")
    e["contrato"] = {"fecha": ahora, "razon_social": r["razon_social"], "cuit": r["cuit"], "domicilio": r["domicilio"],
                     "firmante": r["firmante"], "cargo": r.get("cargo", ""), "mail_id": m["msgid"], "texto": m["texto"][:400]}
    e["estado"], e["activa"] = "firmado", True
    guardar_empresa(odoo, e)
    constancia = (f"CONSTANCIA DE ACEPTACIÓN ({ahora})\nEmpresa: {r['razon_social']} - CUIT {r['cuit']}\nDomicilio: {r['domicilio']}\n"
                  f"Acepta: {r['firmante']} {r.get('cargo', '')}\nTarifa: {tarifa_texto(e)}.")
    try:
        for p in odoo.buscar("res.partner", [("email", "=", e["dueno_email"])], ["id"], 1):
            odoo.call("res.partner", "message_post", [[p["id"]]], body="<pre>" + html.escape(constancia) + "</pre>")
    except Exception as ex:
        print("No pude guardar la constancia en el contacto:", str(ex)[:100])
    mover_lead(odoo, e["dueno_email"], "Empresa activa")
    if e.get("prueba"):
        e["busquedas"] = [PLACEHOLDER]
        guardar_empresa(odoo, e)
        b = None
    else:
        b = auto_busqueda(odoo, e)
    enviar_mail(e["dueno_email"], asunto, "Recibimos su aceptación. Esta es la constancia:\n\n" + constancia +
                "\n\nEmpezamos a buscarle clientes. Le avisaremos cuando haya uno interesado." + firma(), baja=False)
    tg_enviar(f"✅ {e['nombre']} ACEPTÓ el contrato.\n{constancia}\n\n" +
              ("🧪 Modo prueba: no busco clientes reales. Para que le escriba al cliente de prueba: GitHub > Actions > Agentes > Run workflow > tarea 'prueba'."
               if e.get("prueba") else
               f"Empecé a buscarle clientes en {b['zona']} (radio 20 km). Puedes cambiarlo con /buscar {e['slug']} | zona | qué buscar."
               if b else f"Dime dónde buscarle clientes:\n/buscar {e['slug']} | zona | qué tipo de empresas") +
              f"\nTarifa pactada: {tarifa_texto(e)}.")


def responder_pendiente(odoo, qid, texto):
    p = pendientes(odoo)
    if qid not in p:
        return False
    d = p.pop(qid)
    r = gemini(f"Un posible cliente preguntó: {d['pregunta']}\nRespuesta confirmada: {texto}\n"
               'Redacta la respuesta al cliente, breve y amable, usando SOLO esa respuesta. JSON {"respuesta":"..."}',
               "Eres un asistente virtual. No agregues datos que no estén en la respuesta confirmada.", True)
    enviado = False
    if d.get("numero"):
        try:
            wa_enviar(d["numero"], r["respuesta"])
            enviado = True
        except Exception as ex:
            print("WhatsApp falló, pruebo por mail:", str(ex)[:100])
    if not enviado and d.get("mail"):
        enviar_mail(d["mail"], asunto_re(d["asunto"]), r["respuesta"] + firma(), reply_to_msgid=d.get("msgid"), baja=False)
        enviado = True
    ap = json.loads(odoo.param("aprendido." + d["slug"], "[]"))
    ap.append({"p": d["pregunta"], "r": texto[:500]})
    odoo.set_param("aprendido." + d["slug"], json.dumps(ap, ensure_ascii=False))
    guardar_pendientes(odoo, p)
    if enviado:
        odoo.nota(d["lead"], "Respuesta confirmada y enviada al cliente.")
    else:
        tg_enviar(f"⚠️ Guardé la respuesta, pero no pude enviársela al cliente (pasaron más de 24 h en WhatsApp y no tiene mail). Respuesta: {r['respuesta']}")
    return True


# ------------------------------------------------------------ órdenes de Telegram
def partes(resto):
    return [x.strip() for x in resto.split("|")]


def cmd_buscar(odoo, resto):
    a = partes(resto)
    if len(a) < 3:
        return "Uso: /buscar slug | zona | qué buscar | radio_km (opcional)"
    e = cargar_empresa(odoo, a[0])
    if not e:
        return f"No existe la empresa '{a[0]}'. Mira /empresas."
    g = geocodificar(a[1])
    if not g:
        return f"No encontré la zona '{a[1]}'."
    km = float(a[3]) if len(a) > 3 and a[3] else 15
    cats = elegir_categorias(a[2], ["commercial.trade", "production.factory"])
    b = {"id": slugify(g["zona"])[:30], "zona": g["zona"], "lat": g["lat"], "lon": g["lon"], "radio_m": int(km * 1000),
         "categorias": cats, "que": a[2]}
    e["busquedas"] = [x for x in busquedas_de(e) if x["id"] != b["id"]] + [b]   # misma zona: se reemplaza; otra zona: se suma
    e.pop("busqueda", None)
    guardar_empresa(odoo, e)
    aviso = "" if e.get("activa") else "\n⚠️ Todavía no completó el cuestionario: no se enviarán mails hasta entonces."
    return (f"🔎 Listo. Para {e['nombre']} buscaré «{a[2]}» en {g['zona']} (radio {km:g} km).\n"
            f"Categorías: {', '.join(cats)}.\nAhora busca en {len(e['busquedas'])} zona(s). Para sacar una: /buscar_quitar {e['slug']} | zona.{aviso}")


def cmd_buscar_quitar(odoo, resto):
    a = partes(resto)
    if len(a) < 2:
        return "Uso: /buscar_quitar slug | zona"
    e = cargar_empresa(odoo, a[0])
    if not e:
        return f"No existe la empresa '{a[0]}'."
    clave = slugify(a[1])
    quedan = [x for x in busquedas_de(e) if clave not in x["id"] and a[1].lower() not in x["zona"].lower()]
    sacadas = len(busquedas_de(e)) - len(quedan)
    e["busquedas"] = quedan
    e.pop("busqueda", None)
    guardar_empresa(odoo, e)
    return f"Listo: saqué {sacadas} zona(s). Le quedan {len(quedan)}."


def cmd_captar(odoo, resto):
    a = partes(resto)
    if len(a) < 2:
        return "Uso: /captar rubro | zona | radio_km (opcional)"
    g = geocodificar(a[1])
    if not g:
        return f"No encontré la zona '{a[1]}'."
    km = float(a[2]) if len(a) > 2 and a[2] else 15
    cats = elegir_categorias("empresas de " + a[0], ["office.company"])
    cid = slugify(a[0] + " " + a[1])[:30]
    lista = [c for c in cargar_captaciones(odoo) if c["id"] != cid]
    lista.append({"id": cid, "rubro": a[0], "zona": g["zona"], "lat": g["lat"], "lon": g["lon"],
                  "radio_m": int(km * 1000), "categorias": cats})
    guardar_captaciones(odoo, lista)
    return f"🎯 Listo. Buscaré empresas de «{a[0]}» en {g['zona']} (radio {km:g} km) para ofrecerles tu servicio.\nCategorías: {', '.join(cats)}."


def cmd_empresa_nueva(odoo, resto):
    a = partes(resto)
    if len(a) < 3 or "@" not in a[2]:
        return "Uso: /empresa_nueva slug | Nombre | mail del dueño | abono por cliente (opcional) | monto por pedido (opcional)"
    sl = slugify(a[0])
    cuota = numero(a[3]) if len(a) > 3 and a[3] else None
    cp = numero(a[4]) if len(a) > 4 and a[4] else None
    iniciar_entrevista(odoo, sl, a[1], a[2], None, cuota, cp)
    return f"📨 Listo. Le mandé el cuestionario a {a[2]}. Tarifa: {tarifa_texto(cargar_empresa(odoo, sl))}. Cuando responda y acepte el contrato, la empresa '{sl}' queda activa."


def cmd_tarifa(odoo, resto):
    a = partes(resto)
    if len(a) < 2:
        return "Uso: /tarifa slug | abono por cliente por mes | monto por pedido (opcional, 0 = sin cargo)"
    e = cargar_empresa(odoo, a[0])
    if not e:
        return f"No existe la empresa '{a[0]}'. Mira /empresas."
    nueva, nuevo_p = numero(a[1]), (numero(a[2]) if len(a) > 2 and a[2] != "" else int(e.get("cuota_pedido", 0) or 0))
    if nueva <= 0 and nuevo_p <= 0:
        return "Las dos tarifas están en cero: no habría nada que cobrar. Pon al menos una."
    e["cuota_mensual"], e["cuota_pedido"] = nueva, nuevo_p
    guardar_empresa(odoo, e)
    aviso = ("\n⚠️ Esta empresa ya firmó el contrato con otra tarifa: ponte de acuerdo con ella por mail antes de cobrar la nueva."
             if e.get("estado") == "firmado" else "\nVa a figurar en el contrato que se le envía.")
    return f"💲 Tarifa de {e['nombre']}: {tarifa_texto(e)}.{aviso}"


def cmd_baja(odoo, arg):
    lid = int(arg)
    odoo.escribir("crm.lead", [lid], {"stage_id": odoo.etapa("Perdido")})
    odoo.nota(lid, "Baja del cliente: deja de contar para el abono mensual.")
    return f"Listo: el cliente {lid} dejó de ser vigente y no se factura más."


def cmd_entrevistar(odoo, empresas_todas, resto):
    a = partes(resto)
    arg = a[0]
    cuota = numero(a[1]) if len(a) > 1 and a[1] else None
    cp = numero(a[2]) if len(a) > 2 and a[2] else None
    lead = odoo.buscar("crm.lead", [("id", "=", int(arg))], ["id", "name", "partner_name", "email_from"], 1)[0]
    if not lead["email_from"]:
        return "Ese contacto no tiene mail."
    nombre = lead["partner_name"] or lead["name"]
    iniciar_entrevista(odoo, slugify(nombre), nombre, lead["email_from"], lead["id"], cuota, cp)
    return f"📨 Le mandé el cuestionario a {nombre}. Cuando responda y acepte el contrato queda activa."


def cmd_empresas(odoo):
    txt = []
    for e in cargar_empresas(odoo, False):
        zonas = busquedas_de(e)
        txt.append(f"• {e['slug']} ({e['nombre']}) - {'ACTIVA' if e.get('activa') else 'esperando cuestionario'} - {tarifa_texto(e)}"
                   + ("".join(f"\n   busca: {b['que']} en {b['zona']} ({b['radio_m'] // 1000} km)" for b in zonas) or "\n   sin orden de búsqueda"))
    cap = [f"• {c['rubro']} en {c['zona']}" for c in cargar_captaciones(odoo)]
    return ("Empresas clientes:\n" + ("\n".join(txt) or "ninguna") + "\n\nCaptación:\n" + ("\n".join(cap) or "ninguna"))


def cmd_prueba(odoo, resto, rapida):
    a = partes(resto)
    if len(a) < 2 or "@" not in a[0] or "@" not in a[1] or a[0].lower() == a[1].lower():
        return "Uso: /prueba mail_empresa | mail_cliente | teléfono (opcional)\nSon DOS mails distintos tuyos, a los que puedas entrar."
    if not rapida:
        datos_propios()
    mail_e, mail_c = a[0].lower(), a[1].lower()
    tel = a[2] if len(a) > 2 else False
    tp = odoo.etiqueta("PRUEBA")
    team_a, team_b = int(odoo.param("team.A", "0")) or False, int(odoo.param("team.B", "0")) or False
    cli = odoo.crear("crm.lead", {
        "name": "[PRUEBA] Cliente de Prueba - Transportes de Prueba", "partner_name": "Cliente de Prueba", "type": "opportunity",
        "email_from": mail_c, "phone": tel, "stage_id": odoo.etapa("Nuevo"), "team_id": team_b,
        "tag_ids": [(6, 0, [odoo.etiqueta("PROSPECTO"), odoo.etiqueta("TIPO:CLIENTE"), odoo.etiqueta("EMPRESA:" + SLUG_PRUEBA), tp])],
        "description": "<p>Contacto de prueba</p>"})
    if rapida:
        guardar_empresa(odoo, {"slug": SLUG_PRUEBA, "nombre": "Transportes de Prueba", "dueno_email": mail_e, "activa": True,
                               "estado": "firmado", "prueba": True, "cuota_mensual": int(env("CUOTA_DEFAULT", "10000")),
                               "cuota_pedido": int(env("CUOTA_PEDIDO_DEFAULT", "0")),
                               "que_ofrece": "Transporte de cargas generales", "a_quien_le_sirve": "Comercios y fábricas",
                               "ciudad_base": "Córdoba", "manual": MANUAL_PRUEBA, "busquedas": [PLACEHOLDER]})
        return (f"🧪 Prueba rápida lista.\n• Empresa (tu cliente, ya firmada): {mail_e}\n• Cliente de la empresa: {mail_c} (contacto {cli})\n\n"
                "Paso 1: GitHub > Actions > Agentes > Run workflow > tarea 'prueba'. Le llega un mail a " + mail_c + ".\n"
                "Paso 2: responde ese mail desde " + mail_c + " (ej. 'me interesa, necesito llevar 2 pallets a Buenos Aires').\n"
                "Paso 3: tarea 'respuestas' (o espera hasta una hora). El agente contesta con el manual.\n"
                f"Paso 4: cuando diga que quiere contratar, te llega un aviso: escribe /ok {cli} y la empresa ({mail_e}) recibe sus datos.\n"
                f"Paso 5: desde ahora cada mail nuevo que mandes desde {mail_c} es un PEDIDO: llega a {mail_e}, y el primero marca al cliente como Activo. Haz varios.")
    emp = odoo.crear("crm.lead", {
        "name": "[PRUEBA] Transportes de Prueba", "partner_name": "Transportes de Prueba", "type": "opportunity",
        "email_from": mail_e, "stage_id": odoo.etapa("Nuevo"), "team_id": team_a,
        "tag_ids": [(6, 0, [odoo.etiqueta("PROSPECTO"), odoo.etiqueta("TIPO:EMPRESA"), odoo.etiqueta("RUBRO:prueba"), tp])],
        "description": "<p>Empresa de prueba</p>"})
    capt = [c for c in cargar_captaciones(odoo) if c["id"] != "prueba"] + [dict(PLACEHOLDER, rubro="prueba")]
    guardar_captaciones(odoo, capt)
    return (f"🧪 Prueba completa lista.\n• Empresa (tu cliente): {mail_e} (contacto {emp})\n• Cliente de esa empresa: {mail_c} (contacto {cli})\n\n"
            "Paso 1: GitHub > Actions > Agentes > Run workflow > tarea 'prueba'. Le llega a " + mail_e + " el mail de oferta de NexaPro.\n"
            f"Paso 2: respóndelo desde {mail_e} (ej. 'me interesa'). Luego tarea 'respuestas'. Recibes el cuestionario.\n"
            "Paso 3: respóndelo con datos inventados, tarea 'respuestas'. Recibes el contrato.\n"
            "Paso 4: responde ACEPTO con razón social, CUIT, domicilio y nombre ficticios, tarea 'respuestas'. La empresa queda activa.\n"
            f"Paso 5: tarea 'prueba' otra vez: ahora le escribe al cliente de la empresa ({mail_c}). Sigue desde ahí como en /prueba_rapida (pasos 2 a 5).")


def cmd_prueba_borrar(odoo):
    leads = odoo.buscar("crm.lead", [("tag_ids", "in", [odoo.etiqueta("PRUEBA")])], ["id"])
    if leads:
        odoo.call("crm.lead", "unlink", [[l["id"] for l in leads]])
    try:
        ps = odoo.buscar("res.partner", [("name", "=", "Transportes de Prueba")], ["id"])
        if ps:
            odoo.call("res.partner", "unlink", [[p["id"] for p in ps]])
    except Exception as ex:
        print("No pude borrar el contacto de prueba:", str(ex)[:100])
    odoo.set_param("empresas", json.dumps([x for x in json.loads(odoo.param("empresas", "[]")) if x != SLUG_PRUEBA]))
    odoo.set_param("empresa." + SLUG_PRUEBA, "")
    odoo.set_param("aprendido." + SLUG_PRUEBA, "")
    guardar_captaciones(odoo, [c for c in cargar_captaciones(odoo) if not c.get("prueba")])
    guardar_pendientes(odoo, {k: v for k, v in pendientes(odoo).items() if v.get("slug") != SLUG_PRUEBA})
    return f"🧹 Borré los datos de prueba ({len(leads)} contactos)."


def cmd_estado(odoo):
    salida = []
    for e in cargar_empresas(odoo):
        te = odoo.etiqueta(f"EMPRESA:{e['slug']}")
        c = [f"{n}: {odoo.contar('crm.lead', [('stage_id', '=', odoo.etapa(n)), ('tag_ids', 'in', [te])])}" for n in ETAPAS_B]
        salida.append(f"Clientes para {e['nombre']}\n  " + "\n  ".join(c))
    ta = odoo.etiqueta("TIPO:EMPRESA")
    c = [f"{n}: {odoo.contar('crm.lead', [('stage_id', '=', odoo.etapa(n)), ('tag_ids', 'in', [ta])])}" for n in ETAPAS_A]
    salida.append("Captación de empresas\n  " + "\n  ".join(c))
    return "\n\n".join(salida)


def procesar_telegram(odoo, empresas):
    desde = int(odoo.param("tg_offset", "0"))
    ultimo = desde
    for u in tg_novedades(desde):
        ultimo = u["update_id"] + 1
        m = u.get("message") or {}
        if str(m.get("chat", {}).get("id")) != str(env("TELEGRAM_CHAT_ID")):
            continue
        texto = (m.get("text") or "").strip()
        if not texto.startswith("/"):
            continue
        cmd, _, resto = texto.partition(" ")
        cmd, resto = cmd.lower().split("@")[0], resto.strip()
        try:
            resp = None
            if cmd in ("/ayuda", "/start"):
                resp = AYUDA
            elif cmd == "/pausa":
                odoo.set_param("pausa", "1"); resp = "⏸️ Mails en pausa."
            elif cmd == "/seguir":
                odoo.set_param("pausa", "0"); resp = "▶️ Mails reanudados."
            elif cmd == "/estado":
                resp = cmd_estado(odoo)
            elif cmd == "/empresas":
                resp = cmd_empresas(odoo)
            elif cmd == "/buscar":
                resp = cmd_buscar(odoo, resto)
            elif cmd == "/buscar_quitar":
                resp = cmd_buscar_quitar(odoo, resto)
            elif cmd == "/tarifa":
                resp = cmd_tarifa(odoo, resto)
            elif cmd == "/baja":
                resp = cmd_baja(odoo, resto)
            elif cmd in ("/prueba", "/prueba_rapida"):
                resp = cmd_prueba(odoo, resto, cmd == "/prueba_rapida")
            elif cmd == "/prueba_borrar":
                resp = cmd_prueba_borrar(odoo)
            elif cmd == "/captar":
                resp = cmd_captar(odoo, resto)
            elif cmd == "/empresa_nueva":
                resp = cmd_empresa_nueva(odoo, resto)
            elif cmd == "/entrevistar":
                resp = cmd_entrevistar(odoo, empresas, resto)
            elif cmd == "/oferta":
                odoo.set_param("oferta", resto); resp = "Guardado. Lo usaré al ofrecer tu servicio."
            elif cmd == "/r":
                qid, _, txt = resto.partition(" ")
                resp = "✅ Respondido y guardado." if responder_pendiente(odoo, qid, txt) else "No encontré esa consulta."
            elif cmd in ("/ok", "/no", "/activo"):
                lid = int(resto)
                lead = odoo.buscar("crm.lead", [("id", "=", lid)], ["id", "tag_ids"], 1)[0]
                if cmd == "/ok":
                    _, sl = info_tags(odoo, lead)
                    pasar(odoo, cargar_empresa(odoo, sl), lid)
                else:
                    etapa = "Perdido" if cmd == "/no" else "Activo"
                    odoo.escribir("crm.lead", [lid], {"stage_id": odoo.etapa(etapa)})
                    odoo.nota(lid, f"Marcado como {etapa} por el dueño.")
                    resp = f"Listo: cliente {lid} -> {etapa}."
            if resp:
                tg_enviar(resp)
        except Exception as ex:
            tg_enviar(f"⚠️ No pude hacer '{texto[:60]}': {ex}")
    if ultimo != desde:
        odoo.set_param("tg_offset", ultimo)


# ------------------------------------------------------------ avisos que deja el agente de WhatsApp (Cloudflare)
def aplicar_evento(odoo, empresas, ev):
    leads = odoo.buscar("crm.lead", [("id", "=", ev["lead"])], ["id", "name", "partner_name", "email_from", "phone"], 1)
    if not leads:
        return
    lead = leads[0]
    nombre = lead["partner_name"] or lead["name"]
    e = empresas.get(ev.get("slug", ""))
    if ev["tipo"] == "pedido" and e:
        enviar_mail(e["dueno_email"], f"Pedido de {nombre}",
                    f"Nuevo pedido de {nombre} (por WhatsApp, tel. {lead['phone'] or ev.get('numero', '-')}):\n\n{ev['texto']}\n\n"
                    "Por favor contáctelo y confírmele. Este cliente se atiende por el canal de " + env("EMPRESA_NOMBRE", "NexaPro") + ".", baja=False)
        odoo.escribir("crm.lead", [lead["id"]], {"stage_id": odoo.etapa("Activo")})
    elif ev["tipo"] == "pregunta":
        qid = uuid.uuid4().hex[:6]
        p = pendientes(odoo)
        p[qid] = {"lead": lead["id"], "slug": ev["slug"], "pregunta": ev["pregunta"], "mail": lead["email_from"] or "",
                  "asunto": "Consulta", "msgid": None, "numero": ev.get("numero")}
        guardar_pendientes(odoo, p)
        if e:
            enviar_mail(e["dueno_email"], f"[Q:{qid}] Consulta de un posible cliente",
                        f"Un posible cliente pregunta (por WhatsApp):\n\n{ev['pregunta']}\n\n"
                        "Responda a este mail con la respuesta (no cambie el asunto).", baja=False)
            tg_enviar(f"❓ Le pregunté a {e['nombre']}: {ev['pregunta']}")
        else:
            tg_enviar(f"❓ {nombre} pregunta por WhatsApp: {ev['pregunta']}\n\nRespóndeme con:\n/r {qid} tu respuesta")
    elif ev["tipo"] == "interesado":
        if ev.get("embudo") == "B" and e:
            if env("AUTO_PASAR") == "1":
                pasar(odoo, e, lead["id"])
            else:
                tg_enviar(f"🔥 {nombre} quiere contratar con {e['nombre']}.\nPasarlo a la empresa: /ok {lead['id']}   |  Descartar: /no {lead['id']}")
        elif ev.get("embudo") == "A":
            if env("AUTO_ENTREVISTA") != "0" and lead["email_from"]:
                iniciar_entrevista(odoo, slugify(nombre), nombre, lead["email_from"], lead["id"])
                tg_enviar(f"🔥 {nombre} está interesada. Ya le mandé el cuestionario por mail; cuando lo responda le mando el contrato.")
            elif not lead["email_from"]:
                tg_enviar(f"🔥 {nombre} está interesada pero no tiene mail en el CRM. Pídeselo por WhatsApp para mandarle el cuestionario.")
            else:
                tg_enviar(f"🔥 {nombre} está interesada. Para mandarle el cuestionario: /entrevistar {lead['id']}")


def procesar_cola_wa(odoo, empresas):
    filas = odoo.buscar("ir.config_parameter", [("key", "like", "nexapro.wa_cola.")], ["id", "value"])
    for f in filas:
        try:
            aplicar_evento(odoo, empresas, json.loads(f["value"]))
        except Exception as ex:
            tg_enviar(f"⚠️ No pude procesar un aviso de WhatsApp: {ex}")
    if filas:
        odoo.call("ir.config_parameter", "unlink", [[f["id"] for f in filas]])


# ------------------------------------------------------------ mails entrantes
def procesar_lead(odoo, empresas, m):
    leads = odoo.buscar("crm.lead", [("email_from", "ilike", m["de"])], ["id", "name", "partner_name", "tag_ids", "stage_id"], 1)
    if not leads:
        return
    lead = leads[0]
    tipo, sl = info_tags(odoo, lead)
    e = empresas.get(sl) if tipo == "B" else None
    if tipo == "B" and not e:
        return
    texto = m["texto"]
    odoo.nota(lead["id"], "Respondió: " + texto[:1500])
    etapa_actual = (lead.get("stage_id") or [0, ""])[1]
    if e and etapa_actual in (PREFIJO_ETAPA + "Pasado a la empresa", PREFIJO_ETAPA + "Activo"):
        return procesar_pedido(odoo, e, lead, m)
    if re.search(r"\bbaja\b", texto[:200], re.I):
        odoo.escribir("crm.lead", [lead["id"]], {"stage_id": odoo.etapa("No contactar")})
        enviar_mail(m["de"], asunto_re(m["asunto"]), "Listo, no le enviaremos más mensajes. Disculpe las molestias.", baja=False)
        return
    nombre = lead["partner_name"] or lead["name"]
    if e:
        quien = f"posibles clientes de {e['nombre']}"
        info = "MANUAL:\n" + manual_texto(odoo, e)
        pedir = f"Si la intención es 'interesado', pídele estos datos: {', '.join(e.get('manual', {}).get('datos_para_pedido', []))}."
    else:
        quien = "dueños de empresas a quienes les ofrecemos nuestro servicio de conseguir clientes"
        info = "OFERTA:\n" + oferta_texto(odoo)
        pedir = "Si la intención es 'interesado', dile que le enviaremos un breve cuestionario para empezar."
    sistema = (f"Eres el asistente virtual de {env('EMPRESA_NOMBRE', 'nuestra empresa')}, que atiende a {quien}. "
               "Respondes SOLO con la información dada. Nunca inventes precios, plazos ni condiciones. "
               "Si algo no está en la información, NO lo inventes: ponlo en pregunta_al_dueno. "
               "Español, breve y amable. Si te preguntan, reconoces que eres un asistente virtual.")
    prompt = (f"{info}\n\nMail recibido de {nombre}:\n{texto}\n\n"
              'Devuelve JSON: {"intencion":"interesado|duda|rechazo|otro","respuesta":"mail de respuesta","pregunta_al_dueno":null}. '
              f"Si hay pregunta_al_dueno (texto concreto), 'respuesta' debe decir que lo consultas y responderás en breve. {pedir}")
    r = gemini(prompt, sistema, True)
    intencion = r.get("intencion", "otro")
    etapa = {"interesado": "Interesado", "rechazo": "Perdido"}.get(intencion, "Respondió")
    odoo.escribir("crm.lead", [lead["id"]], {"stage_id": odoo.etapa(etapa)})
    enviar_mail(m["de"], asunto_re(m["asunto"]), r["respuesta"] + firma(), reply_to_msgid=m["msgid"], baja=False)
    odoo.nota(lead["id"], "Respuesta enviada: " + r["respuesta"])
    if r.get("pregunta_al_dueno"):
        qid = uuid.uuid4().hex[:6]
        p = pendientes(odoo)
        p[qid] = {"lead": lead["id"], "slug": sl if e else "_propio", "pregunta": r["pregunta_al_dueno"],
                  "mail": m["de"], "asunto": m["asunto"], "msgid": m["msgid"]}
        guardar_pendientes(odoo, p)
        if e:
            enviar_mail(e["dueno_email"], f"[Q:{qid}] Consulta de un posible cliente",
                        f"Un posible cliente pregunta:\n\n{r['pregunta_al_dueno']}\n\n"
                        "Responda a este mail con la respuesta (no cambie el asunto).", baja=False)
            tg_enviar(f"❓ Le pregunté a {e['nombre']}: {r['pregunta_al_dueno']}")
        else:
            tg_enviar(f"❓ {nombre} pregunta: {r['pregunta_al_dueno']}\n\nRespóndeme con:\n/r {qid} tu respuesta")
    if intencion == "interesado":
        if e and env("AUTO_PASAR") == "1":
            pasar(odoo, e, lead["id"])
        elif e:
            tg_enviar(f"🔥 {nombre} quiere contratar con {e['nombre']}.\nDijo: {texto[:300]}\n\n"
                      f"Pasarlo a la empresa: /ok {lead['id']}   |  Descartar: /no {lead['id']}")
        elif env("AUTO_ENTREVISTA") != "0":
            iniciar_entrevista(odoo, slugify(nombre), nombre, m["de"], lead["id"])
            tg_enviar(f"🔥 {nombre} está interesada. Ya le mandé el cuestionario; cuando lo responda le mando el contrato.")
        else:
            tg_enviar(f"🔥 {nombre} está interesada en que le consigas clientes.\nDijo: {texto[:300]}\n\n"
                      f"Para mandarle el cuestionario: /entrevistar {lead['id']}   |  Descartar: /no {lead['id']}")
    elif intencion == "rechazo":
        tg_enviar(f"👎 {nombre} dijo que no.")


def respuesta_dueno(odoo, e, m):
    estado = e.get("estado") or ("firmado" if e.get("activa") else "entrevista")
    if estado == "entrevista":
        return procesar_entrevista(odoo, e, m)
    if estado == "contrato":
        return procesar_contrato(odoo, e, m)
    mq = re.search(r"\[Q:(\w+)\]", m["asunto"])
    if mq and responder_pendiente(odoo, mq.group(1), m["texto"]):
        tg_enviar(f"✅ {e['nombre']} respondió. Ya se lo contesté al cliente y quedó guardado para la próxima vez.")
        return
    procesar_mensaje_dueno(odoo, e, m)


def procesar_mensaje_dueno(odoo, e, m):
    """Mail libre de una empresa ya firmada: cambios en su manual, preguntas sobre cómo funcionamos u otros temas."""
    r = gemini(f"MANUAL ACTUAL:\n{manual_texto(odoo, e)}\n\nCÓMO FUNCIONAMOS:\n{como_funciona()}\n\nCONTRATO:\n{contrato_texto(e)[:2500]}\n\n"
               f"Mail del dueño de {e['nombre']}:\n{m['texto']}\n\n"
               'Devuelve JSON: {"tipo":"cambio|pregunta|otro","cambios":{"servicios":"","zonas":"","precios":"","horarios":"",'
               '"condiciones":"","no_hace":"","datos_para_pedido":[]},"respuesta":"mail breve de respuesta"}. '
               '"cambio": informa datos nuevos de su servicio; pon en "cambios" SOLO lo que cambió, tal como lo dijo. '
               '"pregunta": pregunta cómo funcionamos o sobre el contrato; responde SOLO con esa información (si no está, usa "otro"). '
               '"otro": cualquier otra cosa.',
               "Eres el asistente virtual de NexaPro. No inventes datos ni condiciones.", True)
    tipo = r.get("tipo", "otro")
    asunto = asunto_re(m["asunto"])
    if tipo == "cambio":
        man = e.get("manual", {})
        cambiados = [k for k, v in (r.get("cambios") or {}).items() if v]
        for k in cambiados:
            man[k] = r["cambios"][k]
        e["manual"] = man
        guardar_empresa(odoo, e)
        enviar_mail(e["dueno_email"], asunto, "Anotado. Actualicé estos datos: " + ", ".join(cambiados) + ". Ya los uso con sus clientes." + firma(), baja=False)
        tg_enviar(f"📝 {e['nombre']} actualizó su manual ({', '.join(cambiados)}). Se lo confirmé por mail.")
    elif tipo == "pregunta":
        enviar_mail(e["dueno_email"], asunto, r["respuesta"] + firma(), baja=False)
    else:
        tg_enviar(f"ℹ️ {e['nombre']} escribió:\n{m['texto'][:400]}\n\nRespóndele tú por mail a {e['dueno_email']}.")


def procesar_pedido(odoo, e, lead, m):
    """Un cliente ya pasado a la empresa escribe de nuevo: es un pedido. Se lo derivamos a la empresa por nuestro canal."""
    nombre = lead["partner_name"] or lead["name"]
    cuerpo = (f"Nuevo pedido de {nombre} ({m['de']}):\n\n{m['texto']}\n\n"
              "Por favor contáctelo y confírmele. Este cliente se atiende por el canal de " + env("EMPRESA_NOMBRE", "NexaPro") + ".")
    enviar_mail(e["dueno_email"], f"Pedido de {nombre}", cuerpo, baja=False)
    enviar_mail(m["de"], asunto_re(m["asunto"]),
                f"Recibimos su pedido y se lo pasamos a {e['nombre']}, que se pondrá en contacto con usted a la brevedad." + firma(),
                reply_to_msgid=m["msgid"], baja=False)
    odoo.escribir("crm.lead", [lead["id"]], {"stage_id": odoo.etapa("Activo")})
    odoo.nota(lead["id"], "Pedido derivado a la empresa: " + m["texto"][:300])
    tg_enviar(f"📦 Pedido de {nombre} derivado a {e['nombre']}.")


def main():
    odoo = Odoo()
    empresas = {e["slug"]: e for e in cargar_empresas(odoo)}
    procesar_telegram(odoo, empresas)
    procesar_cola_wa(odoo, empresas)
    todas = cargar_empresas(odoo, False)
    M, mails = leer_mails_nuevos()
    for m in mails:
        try:
            dueno = next((e for e in todas if m["de"] == e["dueno_email"].lower()), None)
            if dueno:
                respuesta_dueno(odoo, dueno, m)
            else:
                procesar_lead(odoo, empresas, m)
        except Exception as ex:
            tg_enviar(f"⚠️ Error con un mail de {m['de']}: {ex}")
        M.store(m["imap_id"], "+FLAGS", "\\Seen")
    M.logout()
    print(f"Respuestas: {len(mails)} mails procesados.")


if __name__ == "__main__":
    main()
