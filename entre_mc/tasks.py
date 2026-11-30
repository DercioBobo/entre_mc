# Copyright (c) 2026, Dércio Bobo and contributors
# For license information, please see license.txt

"""Tarefas agendadas do entre_mc (ver hooks.py -> scheduler_events)."""

import frappe
from frappe.utils import date_diff, flt, getdate, nowdate

from entre_mc.entre_mc.doctype.mc_settings.mc_settings import get_settings
from entre_mc.utils.reembolso import ESTADOS_FECHADOS, atualizar_encargos_da_linha, atualizar_estado_da_linha
from entre_mc.utils.reestruturacao import aplicar_acordo

ESTADOS_EM_ABERTO = ("Em Curso", "Incumprimento")


def atualizar_atrasos():
	"""Corre diariamente. Para cada Pedido De Credito em aberto ("Em Curso" ou
	"Incumprimento" - um crédito em incumprimento continua a acumular encargos
	e o seu saldo tem de se manter atualizado):

	- recalcula Multa/Juros de Mora acumulados e o estado ("Atrasado", etc.) de
	  cada prestação ainda não paga, sem tocar em valores já pagos;
	- atualiza o Saldo do Crédito, a Dívida (só prestações em atraso) e o
	  valor Em Risco;
	- marca o Pedido como "Incumprimento" se a prestação mais antiga em dívida
	  ultrapassar `MC Settings.dias_para_incumprimento`.

	A alocação real de um pagamento continua a ser feita apenas no Reembolso -
	esta tarefa serve só para que o atraso fique visível em listas e relatórios
	mesmo quando ninguém tentou pagar.
	"""
	settings = get_settings()
	hoje = getdate(nowdate())

	for nome_pedido in frappe.get_all(
		"Pedido De Credito", filters={"status": ["in", ESTADOS_EM_ABERTO]}, pluck="name"
	):
		try:
			_atualizar_pedido(nome_pedido, settings, hoje)
			frappe.db.commit()
		except Exception:
			# Um Pedido com dados inconsistentes não pode travar a atualização de
			# atrasos de todos os outros clientes processados a seguir nesta
			# mesma corrida diária.
			frappe.db.rollback()
			frappe.log_error(
				title=f"atualizar_atrasos falhou para {nome_pedido}",
				message=frappe.get_traceback(),
			)


def _atualizar_pedido(nome_pedido, settings, hoje):
	pedido = frappe.get_doc("Pedido De Credito", nome_pedido)
	# Acordo de Pagamento: quebrado -> os encargos voltam a contar; todo pago -> Cumprido.
	aplicar_acordo(pedido, settings, hoje, persistir=True)

	maior_atraso = 0
	for row in pedido.plano_de_amortizacao:
		if row.status in ESTADOS_FECHADOS:
			continue
		atualizar_encargos_da_linha(
			row, pedido.taxa_diaria_de_multa, pedido.juros_de_mora, settings, hoje, 2
		)
		atualizar_estado_da_linha(row, hoje, settings)

		dias_atraso = date_diff(hoje, row.data_limite_pagamento) - flt(settings.dias_de_tolerancia)
		maior_atraso = max(maior_atraso, dias_atraso)

	pedido.atualizar_saldo_em_divida()

	if settings.dias_para_incumprimento and maior_atraso > settings.dias_para_incumprimento:
		pedido.status = "Incumprimento"

	pedido.save(ignore_permissions=True)
