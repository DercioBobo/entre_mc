# Copyright (c) 2026, Dércio Bobo and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import flt, getdate, nowdate

from entre_mc.entre_mc.doctype.mc_settings.mc_settings import get_settings
from entre_mc.entre_mc.doctype.simulacao_de_credito.simulacao_de_credito import (
	calcular_plano,
	check_limites,
)
from entre_mc.utils.reembolso import (
	ESTADOS_FECHADOS,
	atualizar_encargos_da_linha,
	atualizar_estado_da_linha,
	calcular_indicadores_de_atraso,
	calcular_saldos,
)
from entre_mc.utils.reestruturacao import aplicar_acordo

APROVADO = "Aprovado"


class PedidoDeCredito(Document):
	def validate(self):
		if not self.workflow_state:
			self.workflow_state = "Rascunho"

		self.validar_simulacao_do_mesmo_cliente()
		self.validar_garantias_do_mesmo_cliente()
		self.validar_garantias_obrigatorias()

		if not self.status:
			# Só enquanto é um pedido (ainda não desembolsado). Depois disso este
			# documento é o crédito em si e é regravado todos os dias pela tarefa
			# `atualizar_atrasos` e por cada Reembolso: alterar os limites do
			# Produto não pode fazer essas gravações falhar, nem alterar a Taxa
			# Administrativa em MC Settings pode reescrever a taxa já cobrada.
			check_limites(self.produto, self.capital_solicitado, self.prazo)
			self.calcular_taxa_administrativa()

		if self.workflow_state == APROVADO and not self.plano_de_amortizacao:
			# Estimativa: gerada logo após aprovação, anteriormente ao desembolso real.
			# As datas ficam ancoradas em hoje só para efeitos de pré-visualização/impressão -
			# confirmar_desembolso() volta a gerar o plano com a data real de desembolso,
			# que é a que efetivamente conta para vencimentos e mora.
			self.gerar_plano_de_amortizacao()

		self.atualizar_saldo_em_divida()

	def validar_simulacao_do_mesmo_cliente(self):
		"""A simulação de origem tem de pertencer ao mesmo cliente deste pedido -
		um Proponente só é ligado a um Cliente depois de convertido, por isso a
		comparação passa sempre por essa cadeia (simulação -> proponente -> cliente)."""
		if not self.simulacao_de_credito:
			return
		proponente = frappe.db.get_value("Simulacao De Credito", self.simulacao_de_credito, "proponente")
		cliente_da_simulacao = frappe.db.get_value("Proponente", proponente, "cliente") if proponente else None
		if cliente_da_simulacao and cliente_da_simulacao != self.cliente:
			frappe.throw(
				_("A Simulacao De Credito {0} pertence a outro cliente, não a {1}.").format(
					self.simulacao_de_credito, self.cliente
				)
			)

	def validar_garantias_do_mesmo_cliente(self):
		"""As garantias associadas têm de pertencer ao mesmo cliente deste pedido."""
		for row in self.garantias:
			garantia_cliente = frappe.db.get_value("Garantia", row.garantia, "cliente")
			if garantia_cliente and garantia_cliente != self.cliente:
				frappe.throw(
					_("A Garantia {0} pertence a outro cliente, não a {1}.").format(
						row.garantia, self.cliente
					)
				)

	def validar_garantias_obrigatorias(self):
		"""Pelo menos uma Garantia é obrigatória para sair do Rascunho - não à
		inserção, para permitir criar o Pedido pré-preenchido a partir de uma
		Simulacao De Credito (ver criar_pedido_de_credito) antes de o Oficial
		de Crédito escolher a garantia."""
		if self.workflow_state and self.workflow_state != "Rascunho" and not self.garantias:
			frappe.throw(_("É obrigatório associar pelo menos uma Garantia antes de enviar para aprovação."))

	def calcular_taxa_administrativa(self):
		"""Deduzida do Capital Solicitado no desembolso (Valor a Desembolsar) - não
		afeta o plano de amortização, que continua a ser calculado sobre o Capital
		Solicitado total: o cliente recebe menos dinheiro mas continua a dever e a
		reembolsar o valor pedido por inteiro."""
		settings = get_settings()
		if settings.tipo_de_taxa_administrativa == "Valor Fixo":
			taxa = flt(settings.taxa_administrativa_valor)
		else:
			taxa = flt(self.capital_solicitado) * flt(settings.taxa_administrativa_percentual) / 100
		self.taxa_administrativa = taxa
		self.valor_a_desembolsar = flt(self.capital_solicitado) - taxa

	def gerar_plano_de_amortizacao(self, data_inicio=None):
		linhas = calcular_plano(
			self.produto,
			self.capital_solicitado,
			self.taxa_de_juros,
			self.prazo,
			self.frequencia,
			data_inicio=data_inicio or self.data_de_inicio_prevista,
		)
		self.set("plano_de_amortizacao", [])
		for linha in linhas:
			self.append("plano_de_amortizacao", linha)

	def atualizar_saldo_em_divida(self):
		"""Recalcula Saldo do Crédito, Dívida e Em Risco - ver `calcular_saldos` para a
		definição de cada um; nome do método mantido por compatibilidade com os callers
		existentes (tasks.py, Reembolso), apesar de já não calcular só o saldo em dívida."""
		settings = get_settings()
		hoje = nowdate()
		saldo, divida, em_risco = calcular_saldos(self.plano_de_amortizacao, settings, hoje)
		self.saldo_em_divida = saldo
		self.divida = divida
		self.em_risco = em_risco
		# Secção "Atraso e Risco" - ver `calcular_indicadores_de_atraso`.
		self.update(calcular_indicadores_de_atraso(self.plano_de_amortizacao, settings, hoje))

	def marcar_como_liquidado(self, motivo=None):
		"""Chamado quando a Garantia associada é executada (dação em pagamento): o
		saldo do crédito é dado como extinto independentemente do valor da garantia
		face a esse saldo, pelo que todas as prestações pendentes são marcadas como
		pagas e o saldo do crédito zera. Não há lugar a reembolsos depois disto -
		ver o bloqueio em Reembolso.validate()."""
		for row in self.plano_de_amortizacao:
			if row.status == "Reestruturado":
				continue
			row.capital_pago = row.capital_mensal
			row.juros_pago = row.juros_mensais
			row.multa_paga = row.multa_aplicada
			row.juros_mora_pago = row.juros_mora_aplicado
			row.status = "Pago"
		self.atualizar_saldo_em_divida()
		self.status = "Liquidado"
		if motivo:
			self.observacoes_liquidacao = motivo
		self.save(ignore_permissions=True)

	def confirmar_desembolso(self, data_de_desembolso):
		"""Ancora o plano de amortização à data real de desembolso.

		O plano gerado em Aprovado era só uma estimativa (baseada na data de
		aprovação); o cliente só passa a dever a partir de quando recebe o
		dinheiro, por isso as datas de vencimento têm de partir daqui, não da
		aprovação. Seguro de regenerar por completo porque, antes do desembolso,
		não pode ainda existir nenhum Reembolso contra este pedido.
		"""
		self.gerar_plano_de_amortizacao(data_inicio=data_de_desembolso)
		self.status = "Em Curso"
		self.save(ignore_permissions=True)

	def todas_as_prestacoes_pagas(self):
		return bool(self.plano_de_amortizacao) and all(
			row.status in ESTADOS_FECHADOS for row in self.plano_de_amortizacao
		)


@frappe.whitelist()
def preview_plano(produto, capital_solicitado, taxa_de_juros, prazo, frequencia):
	"""Called by the client script to render the live amortization preview before
	Aprovado (quando ainda não existe plano gravado, ou os campos foram alterados
	sem gravar) - mesmo princípio de Simulacao De Credito.preview_plano, mas com
	permissão verificada sobre Pedido De Credito, não Simulacao De Credito, já
	que é chamado a partir do formulário de Pedido De Credito."""
	frappe.has_permission("Pedido De Credito", "write", throw=True)

	check_limites(produto, capital_solicitado, prazo)
	return calcular_plano(produto, capital_solicitado, taxa_de_juros, prazo, frequencia)


@frappe.whitelist()
def plano_com_encargos_atuais(pedido_de_credito):
	"""Plano de amortização com Multa/Juros de Mora e estado ("Atrasado" etc.)
	recalculados para hoje (em memória, sem gravar) - mesma lógica de
	Reembolso.obter_contexto e pelo mesmo motivo: os valores gravados no Pedido
	só são atualizados pela tarefa diária `atualizar_atrasos` ou por um
	Reembolso já submetido, por isso uma prestação que ficou em atraso hoje
	apareceria como "Pendente" e com encargos a 0 sem este recálculo."""
	frappe.has_permission("Pedido De Credito", "read", doc=pedido_de_credito, throw=True)

	pedido = frappe.get_doc("Pedido De Credito", pedido_de_credito)
	settings = get_settings()
	hoje = getdate(nowdate())
	aplicar_acordo(pedido, settings, hoje)

	for linha in pedido.plano_de_amortizacao:
		if linha.status not in ESTADOS_FECHADOS:
			atualizar_encargos_da_linha(
				linha, pedido.taxa_diaria_de_multa, pedido.juros_de_mora, settings, hoje, 2
			)
			atualizar_estado_da_linha(linha, hoje, settings)

	return [linha.as_dict() for linha in pedido.plano_de_amortizacao]


@frappe.whitelist()
def simulacoes_do_cliente(doctype, txt, searchfield, start, page_len, filters):
	"""Query do Link "Simulacao De Credito": só simulações cujo Proponente já foi
	convertido no Cliente escolhido - a simulação de origem tem de pertencer
	sempre ao mesmo cliente do pedido."""
	frappe.has_permission("Simulacao De Credito", "read", throw=True)

	cliente = (filters or {}).get("cliente")
	if not cliente:
		return []
	proponentes = frappe.get_all("Proponente", filters={"cliente": cliente}, pluck="name")
	if not proponentes:
		return []
	return frappe.get_all(
		"Simulacao De Credito",
		filters=[
			["proponente", "in", proponentes],
			["name", "like", f"%{txt}%"],
		],
		limit_start=start,
		limit_page_length=page_len,
		as_list=True,
	)


@frappe.whitelist()
def promotores(doctype, txt, searchfield, start, page_len, filters):
	"""Query do Link "Promotor": só utilizadores com a Role "Promotor"."""
	frappe.has_permission("User", "read", throw=True)

	utilizadores = frappe.get_all(
		"Has Role",
		filters={"role": "Promotor", "parenttype": "User"},
		pluck="parent",
	)
	if not utilizadores:
		return []
	return frappe.get_all(
		"User",
		filters=[
			["name", "in", utilizadores],
			["name", "like", f"%{txt}%"],
		],
		fields=["name", "full_name"],
		limit_start=start,
		limit_page_length=page_len,
		as_list=True,
	)


@frappe.whitelist()
def garantias_do_cliente(doctype, txt, searchfield, start, page_len, filters):
	"""Query do campo "Garantias": só garantias disponíveis pertencentes ao
	Cliente escolhido - nunca garantias de outro cliente."""
	frappe.has_permission("Garantia", "read", throw=True)

	cliente = (filters or {}).get("cliente")
	if not cliente:
		return []
	return frappe.get_all(
		"Garantia",
		filters=[
			["cliente", "=", cliente],
			["status", "=", "Disponível"],
			["name", "like", f"%{txt}%"],
		],
		limit_start=start,
		limit_page_length=page_len,
		as_list=True,
	)
