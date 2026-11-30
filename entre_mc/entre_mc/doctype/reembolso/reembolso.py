# Copyright (c) 2026, Dércio Bobo and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import flt, getdate, nowdate

from entre_mc.entre_mc.doctype.mc_settings.mc_settings import get_settings
from entre_mc.utils.reembolso import (
	ESTADOS_FECHADOS,
	aplicar_alocacao,
	atualizar_encargos_da_linha,
	atualizar_estado_da_linha,
)
from entre_mc.utils.reestruturacao import (
	aplicar_acordo,
	impedir_cancelamento_apos_reestruturacao,
	reabrir_acordo_cumprido,
)

LABEL_TO_CAMPO_PAGO = {
	"Juros de Mora": "juros_mora_pago",
	"Multa": "multa_paga",
	"Juros": "juros_pago",
	"Capital": "capital_pago",
}


class Reembolso(Document):
	def validate(self):
		"""Pré-visualização: simula a alocação sobre uma cópia em memória do plano,
		sem persistir alterações no Pedido De Credito.

		`for_update=True` bloqueia a linha do Pedido até este documento gravar -
		sem isto, dois Reembolsos para o mesmo Pedido submetidos em simultâneo
		podiam ambos ler o mesmo saldo desatualizado e alocar sobre ele antes de
		qualquer um gravar."""
		pedido = frappe.get_doc("Pedido De Credito", self.pedido_de_credito, for_update=True)
		if not pedido.status:
			frappe.throw(
				_("O Pedido De Credito {0} ainda não foi desembolsado; não é possível registar reembolsos.").format(
					pedido.name
				)
			)
		if pedido.status == "Liquidado":
			frappe.throw(
				_("O Pedido De Credito {0} já está liquidado; não é possível registar mais reembolsos.").format(
					pedido.name
				)
			)
		settings = get_settings()
		# Mesmo resultado que on_submit: um Acordo de Pagamento já quebrado nesta
		# data faz as prestações voltar a gerar encargos (só em memória aqui).
		aplicar_acordo(pedido, settings, self.data_de_pagamento)

		alocacoes = aplicar_alocacao(
			pedido.plano_de_amortizacao,
			pedido.taxa_diaria_de_multa,
			pedido.juros_de_mora,
			settings,
			self.montante_pago,
			self.data_de_pagamento,
		)

		self.set("alocacoes", [])
		for alocacao in alocacoes:
			self.append("alocacoes", alocacao)

	def on_submit(self):
		"""Aplica a alocação a sério, persistindo o Pedido De Credito.

		`validate()` já correu como parte deste submit e gravou `self.alocacoes` com
		uma simulação sobre uma cópia em memória do plano; aqui recalculamos (de
		forma determinística, com os mesmos dados) diretamente sobre as linhas reais
		do Pedido para as persistir - sem voltar a tocar em `self.alocacoes`.
		"""
		pedido = frappe.get_doc("Pedido De Credito", self.pedido_de_credito, for_update=True)
		settings = get_settings()
		aplicar_acordo(pedido, settings, self.data_de_pagamento, persistir=True)

		aplicar_alocacao(
			pedido.plano_de_amortizacao,
			pedido.taxa_diaria_de_multa,
			pedido.juros_de_mora,
			settings,
			self.montante_pago,
			self.data_de_pagamento,
		)

		pedido.atualizar_saldo_em_divida()
		# Este pagamento pode ter cumprido o acordo.
		aplicar_acordo(pedido, settings, self.data_de_pagamento, persistir=True)
		if pedido.todas_as_prestacoes_pagas():
			pedido.status = "Liquidado"
		pedido.save(ignore_permissions=True)

		# Gravado no próprio Reembolso para o recibo continuar certo mesmo depois de
		# pagamentos posteriores mudarem o saldo do Pedido. `aplicar_alocacao` já
		# atualizou Multa/Mora até à data de pagamento e falha se o montante exceder
		# o total em falta, por isso o saldo antes é exatamente o de depois + o pago.
		saldo_apos = flt(pedido.saldo_em_divida)
		self.db_set(
			{
				"saldo_apos_pagamento": saldo_apos,
				"saldo_antes_do_pagamento": flt(saldo_apos + flt(self.montante_pago)),
			}
		)

	def before_cancel(self):
		impedir_cancelamento_apos_reestruturacao(
			self.pedido_de_credito, [alocacao.prestacao for alocacao in self.alocacoes]
		)

	def on_cancel(self):
		"""Reverte exatamente os valores registados por este Reembolso."""
		pedido = frappe.get_doc("Pedido De Credito", self.pedido_de_credito, for_update=True)
		linhas_por_numero = {row.numero: row for row in pedido.plano_de_amortizacao}

		for alocacao in self.alocacoes:
			row = linhas_por_numero.get(alocacao.prestacao)
			if not row:
				continue
			campo = LABEL_TO_CAMPO_PAGO[alocacao.componente]
			row.set(campo, flt(row.get(campo)) - flt(alocacao.valor))
			row.status = "Pago Parcial" if any(
				flt(row.get(c)) > 0
				for c in ("capital_pago", "juros_pago", "multa_paga", "juros_mora_pago")
			) else "Pendente"

		pedido.atualizar_saldo_em_divida()
		reabrir_acordo_cumprido(pedido)
		if pedido.status == "Liquidado" and not pedido.todas_as_prestacoes_pagas():
			pedido.status = "Em Curso"
		pedido.save(ignore_permissions=True)


@frappe.whitelist()
def obter_contexto(pedido_de_credito):
	"""Dados para o painel "Situação do Pedido" no Reembolso: Saldo do Crédito,
	Dívida e Em Risco (ver `calcular_saldos`), a próxima prestação em falta, mais
	o plano de amortização completo para a tabela abaixo - para quem regista o
	pagamento saber quanto falta pagar sem ter de abrir o Pedido em separado.

	Multa/Juros de Mora e o estado ("Atrasado" etc.) são recalculados aqui (em
	memória, sem gravar) para a data de hoje antes de responder - os valores
	gravados na base de dados só são atualizados pela tarefa diária
	`atualizar_atrasos` ou por um Reembolso já submetido, por isso uma
	prestação que ficou em atraso hoje ainda apareceria como "Pendente" e com
	encargos a 0 sem este recálculo."""
	frappe.has_permission("Pedido De Credito", "read", doc=pedido_de_credito, throw=True)

	pedido = frappe.get_doc("Pedido De Credito", pedido_de_credito)
	linhas = pedido.plano_de_amortizacao
	settings = get_settings()
	hoje = getdate(nowdate())
	aplicar_acordo(pedido, settings, hoje)

	for linha in linhas:
		if linha.status not in ESTADOS_FECHADOS:
			atualizar_encargos_da_linha(
				linha, pedido.taxa_diaria_de_multa, pedido.juros_de_mora, settings, hoje, 2
			)
			atualizar_estado_da_linha(linha, hoje, settings)

	pedido.atualizar_saldo_em_divida()

	nao_pagas = [linha for linha in linhas if linha.status not in ESTADOS_FECHADOS]
	proxima = min(nao_pagas, key=lambda linha: linha.numero) if nao_pagas else None

	total_multa = sum(
		flt(linha.multa_aplicada) - flt(linha.multa_paga) - flt(linha.multa_perdoada) for linha in nao_pagas
	)
	total_juros_mora = sum(
		flt(linha.juros_mora_aplicado) - flt(linha.juros_mora_pago) - flt(linha.juros_mora_perdoado)
		for linha in nao_pagas
	)

	return {
		"saldo_em_divida": pedido.saldo_em_divida,
		"divida": pedido.divida,
		"em_risco": pedido.em_risco,
		"total_multa": total_multa,
		"total_juros_mora": total_juros_mora,
		"proxima_prestacao": {
			"numero": proxima.numero,
			"data_limite_pagamento": proxima.data_limite_pagamento,
			"valor_em_falta": _valor_em_falta(proxima),
			"status": proxima.status,
		}
		if proxima
		else None,
		"plano": [linha.as_dict() for linha in linhas],
	}


def _valor_em_falta(linha):
	return flt(
		(linha.capital_mensal - linha.capital_pago)
		+ (linha.juros_mensais - linha.juros_pago)
		+ (linha.multa_aplicada - linha.multa_paga - linha.multa_perdoada)
		+ (linha.juros_mora_aplicado - linha.juros_mora_pago - linha.juros_mora_perdoado)
	)
