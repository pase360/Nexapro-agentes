"""Manda el primer mail, los seguimientos (a los 3 y 7 días) y cierra a quien nunca respondió.
Sirve a los dos embudos: B (clientes para cada empresa) y A (empresas a las que ofrecerles tu servicio)."""
import sys, time
from datetime import date, timedelta
from .comun import *

HOY = date.today()
SOLO_PRUEBA = len(sys.argv) > 1 and sys.argv[1] == "prueba"   # python -m src.mensajero prueba


def redactar(odoo, e, lead, paso):
    nombre_dest = lead["partner_name"] or lead["name"]
    seg = "Es un seguimiento corto: recuerda el mail anterior sin presionar." if paso > 1 else ""
    if e:   # embudo B: se le ofrece a un posible cliente el servicio de la empresa cliente
        sistema = (f"Eres el asistente virtual de {env('EMPRESA_NOMBRE', 'nuestra empresa')}. "
                   "Escribes mails comerciales breves, respetuosos y honestos, en español. "
                   f"Aclaras que eres un asistente virtual que escribe en nombre de {e['nombre']}. "
                   "No inventas precios, plazos ni datos: usa solo el manual. Máximo 100 palabras. "
                   "Termina con una pregunta simple de sí o no. Sin exageraciones ni asuntos engañosos.")
        contexto = f"MANUAL:\n{manual_texto(odoo, e)}\nA quién le sirve: {e.get('a_quien_le_sirve', '')}"
    else:   # embudo A: se le ofrece a una empresa el servicio de captar clientes
        sistema = (f"Eres el asistente virtual de {env('EMPRESA_NOMBRE', 'nuestra empresa')}. "
                   "Escribes mails comerciales breves, respetuosos y honestos, en español, a dueños de empresas. "
                   "Aclaras que eres un asistente virtual. No prometas cantidades ni resultados garantizados, "
                   "ni inventes datos: usa solo la información de la oferta. Máximo 100 palabras. "
                   "Termina con una pregunta simple de sí o no. Sin exageraciones ni asuntos engañosos.")
        contexto = f"OFERTA:\n{oferta_texto(odoo)}"
    prompt = (f"{contexto}\n\nDestinatario: {nombre_dest}\nEs el mail número {paso} de 3. {seg}\n"
              'Devuelve JSON: {"asunto":"...","cuerpo":"..."} sin firma ni texto de baja (se agregan solos).')
    return gemini(prompt, sistema, True)


def main():
    odoo = Odoo()
    if odoo.param("pausa") == "1":
        print("En pausa (/seguir para reanudar).")
        return
    tope = int(env("MAX_MAILS_DIA", "20"))
    clave = f"enviados.{HOY}"
    enviados = int(odoo.param(clave, "0"))
    c_nuevo, c_cont, c_perd = odoo.etapa("Nuevo"), odoo.etapa("Contactado"), odoo.etapa("Perdido")
    t1, t2, t3, t_sin = (odoo.etiqueta(x) for x in ("MAIL1", "MAIL2", "MAIL3", "SIN_MAIL"))
    hoy = str(HOY)
    campanas = [(e, odoo.etiqueta(f"EMPRESA:{e['slug']}")) for e in cargar_empresas(odoo) if busquedas_de(e)]
    if cargar_captaciones(odoo):
        campanas.append((None, odoo.etiqueta("TIPO:EMPRESA")))
    for e, te in campanas:
        base = [("tag_ids", "in", [te]), ("email_from", "!=", False)]
        if SOLO_PRUEBA:
            base.append(("tag_ids", "in", [odoo.etiqueta("PRUEBA")]))
        tareas = [
            (1, base + [("stage_id", "=", c_nuevo), ("tag_ids", "not in", [t1, t_sin])], t1, 3),
            (2, base + [("stage_id", "=", c_cont), ("tag_ids", "in", [t1]), ("tag_ids", "not in", [t2]),
                        ("date_deadline", "<=", hoy)], t2, 4),
            (3, base + [("stage_id", "=", c_cont), ("tag_ids", "in", [t2]), ("tag_ids", "not in", [t3]),
                        ("date_deadline", "<=", hoy)], t3, 7),
        ]
        for paso, dominio, tag, dias in tareas:
            for lead in odoo.buscar("crm.lead", dominio, ["id", "name", "partner_name", "email_from"], 50):
                if enviados >= tope:
                    break
                try:
                    r = redactar(odoo, e, lead, paso)
                    enviar_mail(lead["email_from"], r["asunto"], r["cuerpo"] + firma())
                except Exception as ex:
                    tg_enviar(f"⚠️ No pude escribirle a {lead['name']}: {ex}")
                    continue
                odoo.escribir("crm.lead", [lead["id"]], {
                    "stage_id": c_cont, "tag_ids": [(4, tag)],
                    "date_deadline": str(HOY + timedelta(days=dias))})
                odoo.nota(lead["id"], f"Mail {paso} enviado: {r['asunto']}\n{r['cuerpo']}")
                enviados += 1
                odoo.set_param(clave, enviados)
                time.sleep(2 if SOLO_PRUEBA else 30)  # de a poco, para no parecer spam
        for lead in odoo.buscar("crm.lead", base + [("stage_id", "=", c_cont), ("tag_ids", "in", [t3]),
                                                    ("date_deadline", "<=", hoy)], ["id"], 100):
            odoo.escribir("crm.lead", [lead["id"]], {"stage_id": c_perd})
            odoo.nota(lead["id"], "Sin respuesta tras 3 mails. Cerrado.")
    tg_enviar(f"✉️ Mensajero: {enviados} mails enviados hoy (tope {tope}).")


if __name__ == "__main__":
    main()
