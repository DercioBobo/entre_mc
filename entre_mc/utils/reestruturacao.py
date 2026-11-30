# Copyright (c) 2026, Dércio Bobo and contributors
# For license information, please see license.txt

"""Regras partilhadas entre Reestruturacao De Credito e os documentos que
mexem nas prestações de um Pedido De Credito (Reembolso, Perdao De Multa)."""

import frappe
from frappe import _
from frappe.utils import add_days, flt, getdate

ACORDO = "Acordo de Pagamento"
ESTADOS_EM_VIGOR = ("Ativo", "Quebrado")

CAMPOS_DE_MOVIMENTO = (
	"capital_pago",
	"juros_pago",
	"multa_paga",
	"multa_perdoada",
	"juros_mora_pago",
	"juros_mora_perdoado",
)


def tem_movimentos(row):
	"""A prestação já recebeu algum pagamento ou perdão."""
	return any(flt(row.get(campo)) > 0 for campo in CAMPOS_DE_MOVIMENTO)


def impedir_cancelamento_apos_reestruturacao(pedido_de_credito, numeros):
	"""Uma Reestruturacao De Credito fecha as prestações anteriores pelo que já
	tinha sido pago/perdoado nelas e passa o resto para o novo plano. Cancelar
	depois disso um Reembolso ou Perdao De Multa dessas prestações reabriria
	nelas um valor que já está no novo plano - por isso tem de se cancelar
	primeiro a Reestruturação."""
	limite = frappe.db.sql(
		"""
		select max(ultima_prestacao_mantida) from `tabReestruturacao De Credito`
		where docstatus = 1 and pedido_de_credito = %s
		""",
		pedido_de_credito,
	)[0][0]
	if limite and any(int(numero or 0) <= int(limite) for numero in numeros):
		frappe.throw(
			_(
				"Este documento afeta prestações anteriores a uma Reestruturação do Pedido De Credito {0}. "
				"Cancele primeiro a Reestruturação."
			).format(pedido_de_credito)
		)


# ============================================================
# Acordo de Pagamento (Reestruturacao De Credito, tipo "Acordo de Pagamento")
# ============================================================
#
# Durante o acordo as prestações novas não geram Multa nem Juros de Mora: ficam
# com `encargos_a_partir_de` = dia seguinte à última data do acordo (+ a
# tolerância). Se o acordo for quebrado, essa data recua para o dia da quebra -
# os encargos passam a contar daí em diante, só sobre o que ficar por pagar,
# nunca de forma retroativa e sem repor o que foi perdoado.


def dias_de_folga(acordo, settings):
	"""Dias depois de uma data do acordo até ele quebrar: os `dias_para_quebra`
	escolhidos, ou a tolerância geral no modo "Só na última data"."""
	if acordo.modo_de_quebra == "Após dias de atraso":
		return int(acordo.dias_para_quebra or 0)
	return int(flt(settings.dias_de_tolerancia))


def inicio_dos_encargos_do_acordo(acordo, settings):
	"""Dia a partir do qual o acordo, se não for cumprido, volta a gerar encargos -
	sem quebra antecipada, é o dia seguinte à última data (+ folga)."""
	return getdate(add_days(acordo.ultima_data_do_acordo, dias_de_folga(acordo, settings) + 1))


def acordo_em_vigor(pedido_de_credito, excluir=None):
	"""O Acordo de Pagamento ainda "Ativo" do pedido, ou None."""
	nomes = frappe.get_all(
		"Reestruturacao De Credito",
		filters={
			"pedido_de_credito": pedido_de_credito,
			"docstatus": 1,
			"tipo": ACORDO,
			"estado": "Ativo",
			"name": ["!=", excluir or ""],
		},
		pluck="name",
		order_by="creation desc",
		limit=1,
	)
	return frappe.get_doc("Reestruturacao De Credito", nomes[0]) if nomes else None


def linhas_do_acordo_no_plano(acordo, pedido):
	return [row for row in pedido.plano_de_amortizacao if int(row.numero or 0) > int(acordo.ultima_prestacao_mantida or 0)]


def data_da_quebra(acordo, linhas, settings, referencia):
	"""Primeiro dia (<= `referencia`) em que o acordo ficou quebrado, ou None.

	- "Só na última data": quebra no dia seguinte à última data (+ tolerância)
	  se nessa altura ainda faltava Capital/Juros de alguma prestação do acordo.
	- "Após dias de atraso": quebra no primeiro dia em que alguma prestação do
	  acordo ficou mais de `dias_para_quebra` dias por pagar.

	Usa as datas dos Reembolsos (não o estado atual), por isso uma prestação paga
	depois de o acordo ter quebrado não "desfaz" a quebra."""
	from entre_mc.utils.reembolso import pagamentos_de_capital_e_juros

	referencia = getdate(referencia)

	def por_pagar_no_inicio_de(row, dia):
		pago = sum(flt(v) for d, v in pagamentos_de_capital_e_juros(row) if getdate(d) < dia)
		return flt(flt(row.capital_mensal) + flt(row.juros_mensais) - pago, 2) > 0

	if acordo.modo_de_quebra == "Após dias de atraso":
		folga = dias_de_folga(acordo, settings)
		candidatos = [(getdate(add_days(row.data_limite_pagamento, folga + 1)), row) for row in linhas]
	else:
		dia = inicio_dos_encargos_do_acordo(acordo, settings)
		candidatos = [(dia, row) for row in linhas]

	quebras = [dia for dia, row in candidatos if dia <= referencia and por_pagar_no_inicio_de(row, dia)]
	return min(quebras) if quebras else None


def aplicar_acordo(pedido, settings, referencia, persistir=False, excluir=None):
	"""Avalia o Acordo de Pagamento ativo de `pedido` em `referencia`:

	- quebrado: as prestações do acordo ainda por pagar passam a gerar encargos a
	  partir da data da quebra (em memória - o Pedido é gravado por quem chama);
	- todas pagas: o acordo fica "Cumprido".

	Com `persistir`, grava o novo estado no próprio acordo (tarefa diária e
	Reembolso submetido); sem ele (pré-visualizações), só mexe nas linhas em
	memória, para que a simulação dê o mesmo resultado que a gravação."""
	from entre_mc.utils.reembolso import ESTADOS_FECHADOS

	acordo = acordo_em_vigor(pedido.name, excluir)
	if not acordo:
		return None
	linhas = linhas_do_acordo_no_plano(acordo, pedido)
	if not linhas:
		return None

	quebra = data_da_quebra(acordo, linhas, settings, referencia)
	if quebra:
		for row in linhas:
			if row.status in ESTADOS_FECHADOS:
				continue
			if not row.encargos_a_partir_de or getdate(row.encargos_a_partir_de) > quebra:
				row.encargos_a_partir_de = quebra
		if persistir:
			acordo.db_set({"estado": "Quebrado", "data_da_quebra": quebra})
			acordo.add_comment(
				"Info", _("Acordo quebrado em {0}: os encargos voltam a contar a partir desta data.").format(
					frappe.utils.formatdate(quebra)
				)
			)
		return "Quebrado"

	if all(row.status == "Pago" for row in linhas):
		if persistir:
			acordo.db_set("estado", "Cumprido")
		return "Cumprido"
	return "Ativo"


def reabrir_acordo_cumprido(pedido):
	"""Um Reembolso cancelado pode deixar por pagar um acordo dado como
	"Cumprido": volta a "Ativo" (a quebra, se houver, é vista pela tarefa diária)."""
	nomes = frappe.get_all(
		"Reestruturacao De Credito",
		filters={"pedido_de_credito": pedido.name, "docstatus": 1, "tipo": ACORDO, "estado": "Cumprido"},
		pluck="name",
		order_by="creation desc",
		limit=1,
	)
	if not nomes:
		return
	acordo = frappe.get_doc("Reestruturacao De Credito", nomes[0])
	linhas = linhas_do_acordo_no_plano(acordo, pedido)
	if linhas and not all(row.status == "Pago" for row in linhas):
		acordo.db_set("estado", "Ativo")
