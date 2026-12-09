"""Prepara tu Odoo: crea los dos embudos (equipos de ventas), sus etapas y las etiquetas. Se puede correr varias veces.
Las etapas llevan el prefijo 'CL - ' para no tocar las de tus otras empresas."""
from .comun import *

# A = embudo "Captación de empresas" (tus clientes) | B = embudo "Clientes para empresas" (clientes de tus clientes)
ETAPAS = [("Nuevo", "AB"), ("Contactado", "AB"), ("Respondió", "AB"), ("Interesado", "AB"),
          ("Pasado a la empresa", "B"), ("Activo", "B"), ("Entrevista", "A"), ("Contrato", "A"), ("Empresa activa", "A"),
          ("Perdido", "AB"), ("No contactar", "AB")]
EQUIPOS = {"A": "Captación de empresas", "B": "Clientes para empresas"}
ETIQUETAS = ["PROSPECTO", "TIPO:EMPRESA", "TIPO:CLIENTE", "MAIL1", "MAIL2", "MAIL3", "SIN_MAIL", "SIN_WEB", "PRUEBA"]


def main():
    odoo = Odoo()
    equipos = {}
    for k, nombre in EQUIPOS.items():
        r = odoo.buscar("crm.team", [("name", "=", nombre)], ["id"], 1)
        equipos[k] = r[0]["id"] if r else odoo.crear("crm.team", {"name": nombre})
        odoo.set_param("team." + k, equipos[k])
    for i, (n, donde) in enumerate(ETAPAS, 1):
        nombre = PREFIJO_ETAPA + n
        if odoo.buscar("crm.stage", [("name", "=", nombre)], ["id"], 1):
            continue
        try:
            odoo.crear("crm.stage", {"name": nombre, "sequence": i, "team_ids": [(6, 0, [equipos[x] for x in donde])]})
        except Exception as ex:
            print("Aviso: no pude asignar la etapa a un embudo, queda visible en todos:", str(ex)[:120])
            odoo.crear("crm.stage", {"name": nombre, "sequence": i})
        print("Etapa creada:", nombre)
    for n in ETIQUETAS + [f"EMPRESA:{e['slug']}" for e in cargar_empresas(odoo, False)]:
        odoo.etiqueta(n)
    print("Odoo listo.")
    tg_enviar("✅ Odoo preparado: dos embudos, etapas y etiquetas creados. Escribe /ayuda para ver las órdenes.")


if __name__ == "__main__":
    main()
