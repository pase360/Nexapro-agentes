"""El día 1 de cada mes, para cada empresa cliente, te cuenta cuánto corresponde cobrar:
 - ABONO: clientes vigentes (los que ya fueron pasados a la empresa y no se dieron de baja) x el abono de esa empresa,
   hayan hecho pedidos o no.
 - PEDIDOS (opcional): pedidos derivados el mes anterior x el monto por pedido, si la empresa tiene uno distinto de cero.
Por ahora solo INFORMA. La facturación (circuito ARCA de Pase 360) y el cobro con dLocal se agregan en la etapa de facturación."""
from datetime import date
from .comun import *


def mes_anterior():
    hoy = date.today()
    fin = hoy.replace(day=1)
    ini = date(fin.year - 1, 12, 1) if fin.month == 1 else date(fin.year, fin.month - 1, 1)
    return ini, fin


def main():
    odoo = Odoo()
    hoy = date.today()
    ini, fin = mes_anterior()
    vigentes = [odoo.etapa("Pasado a la empresa"), odoo.etapa("Activo")]
    lineas = []
    for e in cargar_empresas(odoo):
        te = odoo.etiqueta(f"EMPRESA:{e['slug']}")
        n = odoo.contar("crm.lead", [("stage_id", "in", vigentes), ("tag_ids", "in", [te])])
        ids = [l["id"] for l in odoo.buscar("crm.lead", [("tag_ids", "in", [te])], ["id"])]
        pedidos = 0
        if ids:
            pedidos = len(odoo.buscar("mail.message", [("model", "=", "crm.lead"), ("res_id", "in", ids), ("body", "ilike", "Pedido derivado"),
                                                       ("date", ">=", str(ini)), ("date", "<", str(fin))], ["id"]))
        cuota, cp = int(e.get("cuota_mensual", 0)), int(e.get("cuota_pedido", 0) or 0)
        total = n * cuota + (pedidos * cp if cp > 0 else 0)
        resumen = f"{e['nombre']}: {n} clientes x {pesos(cuota)}" + (f" + {pedidos} pedidos x {pesos(cp)}" if cp > 0 else f" ({pedidos} pedidos, sin cargo)") + f" = {pesos(total)}"
        if e.get("prueba"):
            resumen += " (empresa de prueba)"
        lineas.append(resumen)
    tg_enviar(f"💰 Cuánto cobrar en {hoy.strftime('%m/%Y')} (abono por clientes vigentes; pedidos de {ini.strftime('%m/%Y')} si tienen cargo):\n" +
              ("\n".join(lineas) or "Todavía no hay empresas activas.") +
              "\n\nPor ahora solo informo: la facturación automática se agrega después.")


if __name__ == "__main__":
    main()
