# Copyright (c) 2026, Dércio Bobo and contributors
# For license information, please see license.txt

"""Reestruturação de um Pedido De Credito: novas prestações acordadas com o
cliente devedor, sem perder o plano anterior. Dois tipos:

- **Novo Plano**: um crédito novo sobre o saldo, calculado com taxa, prazo e
  frequência (modelo de juros do Produto).
- **Acordo de Pagamento**: datas e valores livres ("até dia X paga Y"), com um
  total fixo sem juros novos. Nunca inferior ao Capital + Juros em aberto
  (lucro da instituição); a Multa e o Juros de Mora em aberto podem ser
  incluídos (caixas Incluir Multa / Incluir Juros de Mora) ou perdoados. Durante o acordo não há
  encargos; se quebrar (na última data ou após X dias de atraso numa data
  intermédia - ver `entre_mc.utils.reestruturacao`), os encargos voltam a contar
  a partir da quebra, só sobre o que ficar por pagar.

Ao submeter (ambos os tipos):

- o plano em vigor é copiado na íntegra para `plano_anterior` (o histórico);
- as prestações já pagas ficam como estão; as pagas em parte (ou com perdão)
  são fechadas pelo que já foi pago/perdoado nelas, com o estado
  "Reestruturado"; as que não têm qualquer movimento saem do plano;
- tudo o que ficou por pagar à Data da Reestruturação é substituído pelo
  `novo_plano`. As novas prestações continuam a numeração das que ficaram;
- só pode haver um acordo/reestruturação e um congelamento em vigor: o
  Acordo/Reestruturação anterior ainda "Ativo"/"Quebrado" fica "Terminado" e um
  Congelamento ativo é descongelado na Data da Reestruturação.

As prestações mantidas nunca são renumeradas, por isso os Reembolsos e
Perdões anteriores continuam a apontar para as prestações certas. Em
contrapartida, deixam de poder ser cancelados enquanto a Reestruturação
estiver submetida (ver `entre_mc.utils.reestruturacao`).

Cancelar repõe o plano anterior - e o acordo e o congelamento que este tinha
terminado -, desde que o novo plano ainda não tenha pagamentos nem perdões e
que não exista uma Reestruturação ou Congelamento posterior.
"""

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import flt, fmt_money, formatdate, getdate, nowdate

from entre_mc.entre_mc.doctype.mc_settings.mc_settings import get_settings
from entre_mc.entre_mc.doctype.simulacao_de_credito.simulacao_de_credito import calcular_plano
from entre_mc.utils.reembolso import (
	ESTADOS_FECHADOS,
	atualizar_encargos_da_linha,
	atualizar_estado_da_linha,
	decompor_saldos,
	limpar_cache_de_periodos_congelados,
)
from entre_mc.utils.reestruturacao import (
	ACORDO,
	ESTADOS_EM_VIGOR,
	aplicar_acordo,
	inicio_dos_encargos_do_acordo,
	tem_movimentos,
)

ESTADOS_ATIVOS = ("Em Curso", "Incumprimento")
CAMPOS_NAO_COPIADOS = ("Section Break", "Column Break", "Tab Break", "HTML", "Button")


class ReestruturacaoDeCredito(Document):
	def validate(self):
		pedido = frappe.get_doc("Pedido De Credito", self.pedido_de_credito, for_update=True)
		if pedido.status not in ESTADOS_ATIVOS:
			frappe.throw(
				_("Só é possível reestruturar um crédito em curso ou em incumprimento ({0}: {1}).").format(
					pedido.name, pedido.status or _("não desembolsado")
				)
			)
		if getdate(self.data_da_reestruturacao) > getdate(nowdate()):
			frappe.throw(_("A Data da Reestruturação não pode ser futura."))
		self.tipo = self.tipo or ACORDO

		congelamento = _congelamento_ativo(pedido)
		if congelamento and getdate(self.data_da_reestruturacao) < getdate(congelamento.data_do_congelamento):
			frappe.throw(
				_(
					"A dívida está congelada desde {0} ({1}): a Data da Reestruturação não pode ser anterior a essa data."
				).format(formatdate(congelamento.data_do_congelamento), congelamento.name)
			)

		# Tudo em memória - o Pedido só é alterado em on_submit.
		settings = get_settings()
		saldo = _encargos_na_data(pedido, self.data_da_reestruturacao, settings, self.name)
		self.capital_em_aberto = saldo["capital"]
		self.juros_em_aberto = saldo["juros"]
		self.multa_em_aberto = saldo["multa"]
		self.mora_em_aberto = saldo["mora"]
		self.saldo_total = flt(sum(saldo.values()), 2)
		if self.saldo_total <= 0:
			frappe.throw(_("O Pedido De Credito {0} não tem saldo em aberto a reestruturar.").format(pedido.name))

		mantidas = [row for row in pedido.plano_de_amortizacao if _fica_no_plano(row)]
		self.ultima_prestacao_mantida = max((row.numero for row in mantidas), default=0)

		if self.tipo == ACORDO:
			self._preparar_acordo(settings)
		else:
			self._preparar_novo_plano(pedido)

	def _preparar_novo_plano(self, pedido):
		if flt(self.novo_prazo) <= 0:
			frappe.throw(_("Indique o Prazo (meses) do novo plano."))
		if flt(self.nova_taxa_de_juros) < 0:
			frappe.throw(_("A Taxa de Juros não pode ser negativa."))
		if not flt(self.valor_a_reestruturar):
			self.valor_a_reestruturar = self.saldo_total
		if flt(self.valor_a_reestruturar) <= 0:
			frappe.throw(_("O Valor a Reestruturar tem de ser positivo."))
		self.diferenca = flt(flt(self.valor_a_reestruturar) - self.saldo_total, 2)

		if not self.nova_frequencia:
			self.nova_frequencia = pedido.frequencia
		if not self.data_de_inicio:
			self.data_de_inicio = self.data_da_reestruturacao

		linhas = calcular_plano(
			pedido.produto,
			self.valor_a_reestruturar,
			self.nova_taxa_de_juros,
			self.novo_prazo,
			self.nova_frequencia,
			data_inicio=self.data_de_inicio,
		)
		self.set("novo_plano", [])
		for linha in linhas:
			linha["numero"] = self.ultima_prestacao_mantida + linha["numero"]
			linha["status"] = "Pendente"
			self.append("novo_plano", linha)

	def _preparar_acordo(self, settings):
		"""Valida os pagamentos acordados e gera deles o `novo_plano`.

		O Total Acordado tem de ser exatamente o Total a Acordar: o Capital + Juros
		em aberto (todo, vencido ou não), que nunca se perdoam, mais a Multa e/ou o
		Juros de Mora em aberto se estiverem marcados para incluir - o que não for
		marcado é perdoado (ver o alerta no formulário). Cada pagamento é dividido em Capital e "Juros" na proporção do
		Capital no total - a Multa e a Mora incluídas entram na parte de Juros, que é
		o rendimento da instituição, e não voltam a ser contadas como Multa/Mora."""
		linhas = sorted(self.linhas_do_acordo, key=lambda l: (getdate(l.data_limite) if l.data_limite else None, l.idx))
		minimo = flt(flt(self.capital_em_aberto) + flt(self.juros_em_aberto), 2)
		self.minimo_a_recuperar = minimo
		self.mora_incluida = flt(self.mora_em_aberto, 2) if self.incluir_mora else 0
		self.multa_incluida = flt(self.multa_em_aberto, 2) if self.incluir_multa else 0
		self.mora_perdoada = flt(flt(self.mora_em_aberto) - self.mora_incluida, 2)
		self.multa_perdoada = flt(flt(self.multa_em_aberto) - self.multa_incluida, 2)
		alvo = flt(minimo + self.mora_incluida + self.multa_incluida, 2)
		self.valor_por_acordar = alvo
		total = flt(sum(flt(linha.valor) for linha in linhas), 2)
		self.total_acordado = total
		self.em_falta = flt(alvo - total, 2)
		if not linhas:
			# Rascunho ainda sem pagamentos: grava na mesma, para mostrar o Saldo em
			# Aberto e o Total a Acordar - os pagamentos só são exigidos ao submeter.
			self.valor_a_reestruturar = 0
			self.diferenca = 0
			self.ultima_data_do_acordo = None
			self.set("novo_plano", [])
			return
		for linha in linhas:
			if not linha.data_limite or flt(linha.valor) <= 0:
				frappe.throw(_("Linha {0} dos Pagamentos Acordados: indique a data e um valor positivo.").format(linha.idx))
			if getdate(linha.data_limite) < getdate(self.data_da_reestruturacao):
				frappe.throw(
					_("Linha {0} dos Pagamentos Acordados: a data não pode ser anterior à Data da Reestruturação.").format(
						linha.idx
					)
				)
		for idx, linha in enumerate(linhas, start=1):
			linha.idx = idx
		self.set("linhas_do_acordo", linhas)

		if self.modo_de_quebra == "Após dias de atraso" and int(self.dias_para_quebra or 0) < 0:
			frappe.throw(_("Os Dias de atraso para quebrar não podem ser negativos."))
		self.modo_de_quebra = self.modo_de_quebra or "Só na última data"

		moeda = frappe.db.get_default("currency")
		if total < alvo - 0.005:
			frappe.throw(
				_("O Total Acordado ({0}) é inferior ao Total a Acordar ({1}). Faltam {2}.").format(
					fmt_money(total, currency=moeda), fmt_money(alvo, currency=moeda), fmt_money(alvo - total, currency=moeda)
				),
				title=_("Valor abaixo do Total a Acordar"),
			)
		if total > alvo + 0.005:
			frappe.throw(
				_("O Total Acordado ({0}) excede o Total a Acordar ({1}) em {2}.").format(
					fmt_money(total, currency=moeda), fmt_money(alvo, currency=moeda), fmt_money(total - alvo, currency=moeda)
				),
				title=_("Valor acima do Total a Acordar"),
			)
		self.valor_a_reestruturar = total
		self.diferenca = flt(total - flt(self.saldo_total), 2)
		self.ultima_data_do_acordo = max(getdate(linha.data_limite) for linha in linhas)
		self.data_da_quebra = None
		inicio_encargos = inicio_dos_encargos_do_acordo(self, settings)

		capital_restante = flt(self.capital_em_aberto, 2)
		por_pagar = total
		self.set("novo_plano", [])
		for posicao, linha in enumerate(linhas):
			valor = flt(linha.valor, 2)
			if posicao == len(linhas) - 1:
				capital = capital_restante
			else:
				capital = min(flt(valor * flt(self.capital_em_aberto) / total, 2), capital_restante)
			capital = min(capital, valor)
			capital_restante = flt(capital_restante - capital, 2)
			por_pagar = flt(por_pagar - valor, 2)
			self.append(
				"novo_plano",
				{
					"numero": int(self.ultima_prestacao_mantida or 0) + posicao + 1,
					"data_limite_pagamento": linha.data_limite,
					"capital_mensal": capital,
					"juros_mensais": flt(valor - capital, 2),
					"prestacao_total": valor,
					"saldo": por_pagar,
					"saldo_capital": capital_restante,
					"status": "Pendente",
					"encargos_a_partir_de": inicio_encargos,
				},
			)

	def before_submit(self):
		"""Guarda o plano em vigor (já com os encargos à Data da Reestruturação)
		como histórico, antes de on_submit o alterar, e regista o que este
		documento vai terminar (para o repor se for cancelado)."""
		if self.tipo == ACORDO and not self.linhas_do_acordo:
			frappe.throw(_("Indique os Pagamentos Acordados (data e valor de cada pagamento) antes de submeter."))
		if not self.novo_plano:
			frappe.throw(_("O Novo Plano está vazio - grave o documento antes de submeter."))
		pedido = frappe.get_doc("Pedido De Credito", self.pedido_de_credito, for_update=True)
		_encargos_na_data(pedido, self.data_da_reestruturacao, get_settings(), self.name)
		self.set("plano_anterior", [])
		for row in sorted(pedido.plano_de_amortizacao, key=lambda r: r.numero):
			self.append("plano_anterior", _copiar_linha(row))

		self.estado = "Ativo"
		self.terminada_por = None
		em_vigor = _reestruturacoes_em_vigor(self.pedido_de_credito, self.name)
		self.reestruturacao_substituida = em_vigor[0].name if em_vigor else None
		self.estado_da_substituida = em_vigor[0].estado if em_vigor else None
		congelamento = _congelamento_ativo(pedido)
		self.congelamento_terminado = congelamento.name if congelamento else None

	def on_submit(self):
		pedido = frappe.get_doc("Pedido De Credito", self.pedido_de_credito, for_update=True)
		_encargos_na_data(pedido, self.data_da_reestruturacao, get_settings(), self.name)

		for row in list(pedido.plano_de_amortizacao):
			if row.status in ESTADOS_FECHADOS:
				continue
			if tem_movimentos(row):
				_fechar_pelo_que_foi_pago(row)
			else:
				pedido.remove(row)

		for linha in self.novo_plano:
			pedido.append("plano_de_amortizacao", _copiar_linha(linha))

		terminados = self._terminar_anteriores(pedido)

		pedido.reestruturado = 1
		# O novo plano ainda não tem atrasos; se voltar a ter, a tarefa diária
		# repõe o Incumprimento.
		pedido.status = "Em Curso"
		pedido.atualizar_saldo_em_divida()
		pedido.save(ignore_permissions=True)

		if terminados:
			frappe.msgprint(
				_("Este documento terminou: {0}. Só pode haver um acordo e um congelamento em vigor.").format(
					", ".join(terminados)
				),
				title=_("Acordos e congelamentos terminados"),
				indicator="orange",
			)

	def _terminar_anteriores(self, pedido):
		"""Termina o Acordo/Reestruturação e o Congelamento em vigor - o novo
		documento substitui-os. Devolve a lista do que foi terminado, para avisar."""
		terminados = []
		for anterior in _reestruturacoes_em_vigor(self.pedido_de_credito, self.name):
			frappe.db.set_value(
				"Reestruturacao De Credito", anterior.name, {"estado": "Terminado", "terminada_por": self.name}
			)
			frappe.get_doc("Reestruturacao De Credito", anterior.name).add_comment(
				"Info", _("Terminado por {0} ({1}).").format(self.name, self.tipo)
			)
			terminados.append(_("{0} {1}").format(anterior.tipo or _("Reestruturação"), anterior.name))

		if self.congelamento_terminado:
			frappe.db.set_value(
				"Congelamento De Divida",
				self.congelamento_terminado,
				{
					"estado": "Terminado",
					"data_do_descongelamento": self.data_da_reestruturacao,
					"motivo_do_descongelamento": _("Terminado por {0} ({1}).").format(self.name, self.tipo),
				},
			)
			frappe.get_doc("Congelamento De Divida", self.congelamento_terminado).add_comment(
				"Info", _("Descongelado por {0} ({1}).").format(self.name, self.tipo)
			)
			pedido.congelado = 0
			pedido.data_de_congelamento = None
			for row in pedido.plano_de_amortizacao:
				row.encargos_congelados = 0
			limpar_cache_de_periodos_congelados()
			terminados.append(_("Congelamento {0}").format(self.congelamento_terminado))
		return terminados

	def on_cancel(self):
		pedido = frappe.get_doc("Pedido De Credito", self.pedido_de_credito, for_update=True)

		posterior = frappe.db.exists(
			"Reestruturacao De Credito",
			{
				"pedido_de_credito": self.pedido_de_credito,
				"docstatus": 1,
				"name": ["!=", self.name],
				"creation": [">", self.creation],
			},
		)
		if posterior:
			frappe.throw(
				_("Existe uma Reestruturação posterior ({0}) deste Pedido De Credito. Cancele-a primeiro.").format(
					posterior
				)
			)
		congelamento_posterior = frappe.db.exists(
			"Congelamento De Divida",
			{"pedido_de_credito": self.pedido_de_credito, "docstatus": 1, "creation": [">", self.creation]},
		)
		if congelamento_posterior:
			frappe.throw(
				_("Existe um Congelamento posterior ({0}) deste Pedido De Credito. Cancele-o primeiro.").format(
					congelamento_posterior
				)
			)

		limite = int(self.ultima_prestacao_mantida or 0)
		for row in pedido.plano_de_amortizacao:
			if row.numero > limite and tem_movimentos(row):
				frappe.throw(
					_(
						"A prestação {0} do novo plano já tem pagamentos ou perdões. "
						"Cancele primeiro esses Reembolsos/Perdões."
					).format(row.numero)
				)

		congelado = 1 if self.congelamento_terminado else 0
		pedido.set("plano_de_amortizacao", [])
		for linha in self.plano_anterior:
			antiga = _copiar_linha(linha)
			antiga["encargos_congelados"] = congelado
			pedido.append("plano_de_amortizacao", antiga)

		if self.congelamento_terminado:
			frappe.db.set_value(
				"Congelamento De Divida",
				self.congelamento_terminado,
				{"estado": "Ativo", "data_do_descongelamento": None, "motivo_do_descongelamento": None},
			)
			pedido.congelado = 1
			pedido.data_de_congelamento = frappe.db.get_value(
				"Congelamento De Divida", self.congelamento_terminado, "data_do_congelamento"
			)
			limpar_cache_de_periodos_congelados()
		if self.reestruturacao_substituida:
			frappe.db.set_value(
				"Reestruturacao De Credito",
				self.reestruturacao_substituida,
				{"estado": self.estado_da_substituida or "Ativo", "terminada_por": None},
			)
		self.db_set("estado", "")

		pedido.reestruturado = (
			1
			if frappe.db.exists(
				"Reestruturacao De Credito",
				{"pedido_de_credito": self.pedido_de_credito, "docstatus": 1, "name": ["!=", self.name]},
			)
			else 0
		)
		pedido.status = "Em Curso"
		_encargos_na_data(pedido, nowdate(), get_settings(), self.name)
		pedido.atualizar_saldo_em_divida()
		pedido.save(ignore_permissions=True)


def _reestruturacoes_em_vigor(pedido_de_credito, excluir):
	return frappe.get_all(
		"Reestruturacao De Credito",
		filters={
			"pedido_de_credito": pedido_de_credito,
			"docstatus": 1,
			"estado": ["in", ESTADOS_EM_VIGOR],
			"name": ["!=", excluir or ""],
		},
		fields=["name", "estado", "tipo"],
		order_by="creation desc",
	)


def _congelamento_ativo(pedido):
	if not pedido.congelado:
		return None
	nomes = frappe.get_all(
		"Congelamento De Divida",
		filters={"pedido_de_credito": pedido.name, "docstatus": 1, "estado": "Ativo"},
		fields=["name", "data_do_congelamento"],
		order_by="data_do_congelamento desc",
		limit=1,
	)
	return nomes[0] if nomes else None


def _fica_no_plano(row):
	return row.status in ESTADOS_FECHADOS or tem_movimentos(row)


def _fechar_pelo_que_foi_pago(row):
	"""O que faltava pagar nesta prestação passa para o novo plano; aqui fica só
	o que já foi efetivamente pago ou perdoado."""
	row.capital_mensal = flt(row.capital_pago)
	row.juros_mensais = flt(row.juros_pago)
	row.prestacao_total = flt(row.capital_mensal + row.juros_mensais, 2)
	row.multa_aplicada = flt(flt(row.multa_paga) + flt(row.multa_perdoada), 2)
	row.juros_mora_aplicado = flt(flt(row.juros_mora_pago) + flt(row.juros_mora_perdoado), 2)
	row.status = "Reestruturado"


def _copiar_linha(row):
	campos = [
		df.fieldname
		for df in frappe.get_meta("Plano De Amortizacao").fields
		if df.fieldtype not in CAMPOS_NAO_COPIADOS
	]
	return {campo: row.get(campo) for campo in campos}


def _encargos_na_data(pedido, data, settings, este_documento=None):
	"""Atualiza (em memória) Multa/Juros de Mora e o estado das prestações por
	pagar de `pedido` para `data`, e devolve o saldo em aberto decomposto.
	Um Acordo de Pagamento em vigor que já tenha quebrado nessa data faz as suas
	prestações voltar a gerar encargos a partir da quebra - nunca este próprio
	documento (`este_documento`), que em on_submit já está "Ativo" na base de dados."""
	data = getdate(data)
	aplicar_acordo(pedido, settings, data, excluir=este_documento)
	for row in pedido.plano_de_amortizacao:
		if row.status in ESTADOS_FECHADOS:
			continue
		atualizar_encargos_da_linha(row, pedido.taxa_diaria_de_multa, pedido.juros_de_mora, settings, data, 2)
		atualizar_estado_da_linha(row, data, settings)
	saldo, _divida = decompor_saldos(pedido.plano_de_amortizacao, settings, data)
	return saldo


@frappe.whitelist()
def situacao_atual(pedido_de_credito, data=None, reestruturacao=None):
	"""Saldo em Aberto e plano em vigor do Pedido na data indicada (em memória,
	sem gravar) - para o formulário mostrar a situação atual logo ao escolher o
	Pedido, antes de haver pagamentos acordados ou de gravar."""
	frappe.has_permission("Pedido De Credito", "read", doc=pedido_de_credito, throw=True)
	pedido = frappe.get_doc("Pedido De Credito", pedido_de_credito)
	data = getdate(data or nowdate())
	saldo = _encargos_na_data(pedido, data, get_settings(), reestruturacao)
	linhas = []
	for row in sorted(pedido.plano_de_amortizacao, key=lambda r: r.numero):
		if row.status == "Reestruturado":
			continue
		linhas.append(
			{
				"numero": row.numero,
				"data": row.data_limite_pagamento,
				"capital": flt(row.capital_mensal) - flt(row.capital_pago),
				"juros": flt(row.juros_mensais) - flt(row.juros_pago),
				"multa": flt(row.multa_aplicada) - flt(row.multa_paga) - flt(row.multa_perdoada),
				"mora": flt(row.juros_mora_aplicado) - flt(row.juros_mora_pago) - flt(row.juros_mora_perdoado),
				"pago": flt(row.capital_pago) + flt(row.juros_pago) + flt(row.multa_paga) + flt(row.juros_mora_pago),
				"status": row.status,
			}
		)
	return {"saldo": saldo, "plano": linhas}


@frappe.whitelist()
def condicoes_atuais(pedido_de_credito):
	"""Condições em vigor do Pedido, para pré-preencher as Novas Condições."""
	frappe.has_permission("Pedido De Credito", "read", doc=pedido_de_credito, throw=True)
	return frappe.db.get_value(
		"Pedido De Credito", pedido_de_credito, ["taxa_de_juros", "frequencia", "prazo"], as_dict=True
	)
