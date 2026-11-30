# Copyright (c) 2026, Dércio Bobo and contributors
# For license information, please see license.txt

"""Preenche `saldo_antes_do_pagamento` / `saldo_apos_pagamento` dos Reembolsos
submetidos antes de esses campos existirem, para o Recibo de Reembolso antigo
também os mostrar.

Não reconstrói o saldo a partir do plano (Multa, perdões, congelamentos e
reestruturações tornariam isso frágil): usa o histórico de versões do Pedido De
Credito (`track_changes`). O `on_submit` de cada Reembolso grava o Pedido logo a
seguir a alocar o pagamento, por isso a Version criada nesse momento tem em
`saldo_em_divida` o novo valor - exatamente o "saldo após" que `on_submit` grava
agora. O "saldo antes" é esse valor + o montante pago, como em `on_submit`.

Reembolsos sem Version correspondente (ex.: anteriores ao track_changes) ficam
por preencher e o recibo mantém o comportamento antigo; são listados no Error Log.
"""

import json

import frappe
from frappe.utils import flt, get_datetime

# Janela entre o submit do Reembolso e a gravação do Pedido no mesmo pedido HTTP.
JANELA_SEGUNDOS = 120


def execute():
	reembolsos = frappe.get_all(
		"Reembolso",
		filters={"docstatus": 1},
		or_filters=[["saldo_antes_do_pagamento", "is", "not set"], ["saldo_antes_do_pagamento", "=", 0]],
		fields=["name", "pedido_de_credito", "montante_pago", "modified"],
	)
	sem_versao = []
	for reembolso in reembolsos:
		saldo_apos = _saldo_apos_pelo_historico(reembolso)
		if saldo_apos is None:
			sem_versao.append(reembolso.name)
			continue
		frappe.db.set_value(
			"Reembolso",
			reembolso.name,
			{
				"saldo_apos_pagamento": saldo_apos,
				"saldo_antes_do_pagamento": flt(saldo_apos + flt(reembolso.montante_pago)),
			},
			update_modified=False,
		)

	if sem_versao:
		frappe.log_error(
			title="preencher_saldos_dos_reembolsos: sem histórico",
			message="Reembolsos sem Version do Pedido correspondente (recibo mantém o formato antigo):\n"
			+ "\n".join(sem_versao),
		)


def _momento_do_submit(reembolso):
	"""Data/hora do submit: a Version do próprio Reembolso com docstatus 0 -> 1;
	sem ela (submetido diretamente na criação), o `modified` do Reembolso."""
	for versao in frappe.get_all(
		"Version",
		filters={"ref_doctype": "Reembolso", "docname": reembolso.name},
		fields=["creation", "data"],
		order_by="creation asc",
	):
		for campo, antes, depois in _alteracoes(versao.data):
			if campo == "docstatus" and antes == 0 and depois == 1:
				return get_datetime(versao.creation)
	return get_datetime(reembolso.modified)


def _saldo_apos_pelo_historico(reembolso):
	momento = _momento_do_submit(reembolso)
	for versao in frappe.get_all(
		"Version",
		filters={
			"ref_doctype": "Pedido De Credito",
			"docname": reembolso.pedido_de_credito,
			"creation": [">=", frappe.utils.add_to_date(momento, seconds=-5)],
		},
		fields=["creation", "data"],
		order_by="creation asc",
		limit=10,
	):
		if (get_datetime(versao.creation) - momento).total_seconds() > JANELA_SEGUNDOS:
			break
		for campo, _antes, depois in _alteracoes(versao.data):
			if campo == "saldo_em_divida":
				return flt(depois)
	return None


def _alteracoes(data):
	try:
		changed = json.loads(data or "{}").get("changed") or []
	except ValueError:
		return []
	return [tuple(c) for c in changed if isinstance(c, (list, tuple)) and len(c) == 3]
