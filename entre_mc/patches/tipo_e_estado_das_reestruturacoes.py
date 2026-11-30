# Copyright (c) 2026, Dércio Bobo and contributors
# For license information, please see license.txt

"""Reestruturacao De Credito passou a ter `tipo` (Novo Plano / Acordo de
Pagamento) e `estado`. As existentes são todas do tipo antigo, "Novo Plano" -
a coluna nova vem com o valor por omissão "Acordo de Pagamento", por isso tem de
ser corrigida aqui. Estado: a mais recente submetida de cada pedido fica
"Ativo", as anteriores "Terminado" (substituídas pela seguinte)."""

import frappe


def execute():
	frappe.db.sql("update `tabReestruturacao De Credito` set tipo = 'Novo Plano'")
	frappe.db.sql("update `tabReestruturacao De Credito` set estado = '' where docstatus != 1")

	por_pedido = {}
	for r in frappe.get_all(
		"Reestruturacao De Credito",
		filters={"docstatus": 1},
		fields=["name", "pedido_de_credito"],
		order_by="pedido_de_credito asc, creation asc",
	):
		por_pedido.setdefault(r.pedido_de_credito, []).append(r.name)

	for nomes in por_pedido.values():
		for anterior, seguinte in zip(nomes, nomes[1:]):
			frappe.db.set_value(
				"Reestruturacao De Credito",
				anterior,
				{"estado": "Terminado", "terminada_por": seguinte},
				update_modified=False,
			)
		frappe.db.set_value("Reestruturacao De Credito", nomes[-1], "estado", "Ativo", update_modified=False)
