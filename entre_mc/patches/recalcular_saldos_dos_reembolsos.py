# Copyright (c) 2026, Dércio Bobo and contributors
# For license information, please see license.txt

"""(Re)calcula `saldo_antes_do_pagamento` / `saldo_apos_pagamento` de todos os
Reembolsos submetidos, para o Recibo de Reembolso.

Substitui `preencher_saldos_dos_reembolsos`, que ia buscar o saldo ao histórico
de versões do Pedido e podia apanhar a Version errada (ex.: REEM-26-16 ficou com
saldo após 0 num crédito ainda em curso). Aqui o saldo vem da mesma
reconstrução do relatório Instante T: o plano na data de pagamento, com os
Reembolsos, Perdões, Congelamentos e Execuções de Garantia até essa data.

- Saldo após = saldo do crédito no Instante T da data de pagamento. Se houver
  vários Reembolsos do mesmo pedido nesse dia, o Instante T já os desconta a
  todos; os submetidos depois deste (por `creation`) são somados de volta - um
  pagamento só reduz a base da Multa a partir do dia seguinte, por isso a ordem
  dentro do dia não muda os encargos.
- Saldo antes = saldo após + montante pago (como em `Reembolso.on_submit`).
"""

from itertools import groupby

import frappe
from frappe.utils import flt, getdate

from entre_mc.entre_mc.report.instante_t.instante_t import get_situacoes


def execute():
	reembolsos = frappe.get_all(
		"Reembolso",
		filters={"docstatus": 1},
		fields=["name", "pedido_de_credito", "montante_pago", "data_de_pagamento", "creation"],
		order_by="pedido_de_credito asc, data_de_pagamento asc, creation asc",
	)
	falhas = []
	for (pedido, data), do_dia in groupby(reembolsos, key=lambda r: (r.pedido_de_credito, r.data_de_pagamento)):
		do_dia = list(do_dia)
		try:
			situacoes = get_situacoes({"pedido_de_credito": pedido, "incluir_liquidados": 1}, getdate(data))
			if not situacoes:
				falhas.extend(r.name for r in do_dia)
				continue
			saldo_apos = flt(situacoes[0].saldo_do_credito)
			# Do último para o primeiro do dia: cada um vê o saldo antes dos seguintes.
			for reembolso in reversed(do_dia):
				frappe.db.set_value(
					"Reembolso",
					reembolso.name,
					{
						"saldo_apos_pagamento": saldo_apos,
						"saldo_antes_do_pagamento": flt(saldo_apos + flt(reembolso.montante_pago)),
					},
					update_modified=False,
				)
				saldo_apos = flt(saldo_apos + flt(reembolso.montante_pago))
		except Exception:
			falhas.extend(r.name for r in do_dia)
			frappe.log_error(
				title=f"recalcular_saldos_dos_reembolsos falhou para {pedido}",
				message=frappe.get_traceback(),
			)

	if falhas:
		frappe.log_error(
			title="recalcular_saldos_dos_reembolsos: sem saldo",
			message="Reembolsos sem saldo calculado (recibo usa o saldo atual do Pedido):\n" + "\n".join(falhas),
		)
