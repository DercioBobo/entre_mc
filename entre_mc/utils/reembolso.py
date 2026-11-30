# Copyright (c) 2026, Dércio Bobo and contributors
# For license information, please see license.txt

"""Motor de alocação de reembolsos.

Aplica um pagamento às prestações em aberto do Plano De Amortizacao, seguindo
obrigatoriamente a ordem de liquidação definida na especificação:

- Sem multa nem juros de mora: Juros -> Capital
- Apenas multa: Multa -> Juros -> Capital
- Multa e juros de mora: Juros de Mora -> Multa -> Juros -> Capital
- Apenas juros de mora: Juros de Mora -> Juros -> Capital

Multa é recalculada com base nos dias de atraso até à data em questão - tanto
aqui (no momento de um pagamento) como na tarefa diária
`entre_mc.tasks.atualizar_atrasos`, que mantém o estado "Atrasado" e os
encargos acumulados visíveis mesmo sem nenhum pagamento ser registado. Cada
dia de atraso acumula sobre o valor que estava por pagar nesse dia (ver
`calcular_multa_acumulada`), por isso um pagamento parcial só reduz a multa
dos dias seguintes, nunca a já acumulada.

Juros de Mora, ao contrário da Multa, é um encargo único: aplicado uma só vez
quando a prestação entra em atraso (Juros de Mora % × capital+juros em atraso
nesse momento) e nunca recalculado depois disso, mesmo que o atraso continue
ou a prestação seja paga parcialmente.

Perdão De Multa (ver esse doctype) pode perdoar a Multa e/ou o Juros de Mora
em aberto de uma linha: os valores perdoados ficam em `multa_perdoada` e
`juros_mora_perdoado`, sempre subtraídos do que falta pagar aqui e em
`calcular_saldos`/`atualizar_estado_da_linha` - nunca apagados de
`multa_aplicada`/`juros_mora_aplicado`, para manter o histórico de quanto foi
cobrado vs. perdoado. Se a linha ficar marcada `isento_de_multa`, este módulo
para de recalcular a multa dela (Juros de Mora não tem equivalente - é um
encargo único, uma vez perdoado não volta a ser reaplicado).

Congelamento De Divida marca todas as linhas de um Pedido com
`encargos_congelados`: `atualizar_encargos_da_linha` deixa de lhes mexer, por
isso nem a tarefa diária, nem um Reembolso, nem os relatórios voltam a
acrescentar Multa ou Juros de Mora a esse crédito. Depois de descongelada, a
Multa volta a contar a partir da data do descongelamento, mas os dias em que
esteve congelada nunca são cobrados (ver `_intervalos_com_multa`). Uma
prestação que entrou em atraso durante o congelamento só recebe o Juros de
Mora quando a dívida é descongelada.

Um Reembolso pode ser submetido com `data_de_pagamento` retroativa (o cliente
pagou num dia, mas só foi lançado no sistema mais tarde). Nesse caso, a data
de referência usada aqui recua para antes do que a tarefa diária já tinha
calculado com "hoje" - se a prestação não estava em atraso nessa data
retroativa, `multa_aplicada`/`juros_mora_aplicado` gravados (calculados para
"hoje") ficam stale e têm de ser corrigidos para trás, não só ignorados: ver
o ramo `dias_atraso <= 0` de `atualizar_encargos_da_linha`, que os repõe ao
que já foi pago/perdoado contra eles (nunca abaixo disso, para nunca deixar
"pago" maior que "aplicado"). Assim, submeter o Reembolso retroativo já
corrige sozinho os encargos indevidos, sem precisar de um Perdao De Multa à
parte - continua a existir para perdão por política, não só para este caso.
"""

import frappe
from frappe import _
from frappe.utils import add_days, date_diff, flt, getdate

# Prestações que já não têm nada a cobrar: "Pago" (liquidada) ou "Reestruturado"
# (fechada por uma Reestruturação pelo que já tinha sido pago/perdoado - o resto
# passou para o novo plano). Nenhuma delas gera encargos nem recebe pagamentos.
ESTADOS_FECHADOS = ("Pago", "Reestruturado")

COMPONENTES = ("juros_mora", "multa", "juros", "capital")
COMPONENTE_LABEL = {
	"juros_mora": "Juros de Mora",
	"multa": "Multa",
	"juros": "Juros",
	"capital": "Capital",
}


def aplicar_alocacao(rows, taxa_diaria_de_multa, juros_de_mora, settings, montante_pago, data_pagamento):
	"""Muta `rows` (linhas do Plano De Amortizacao, ordenadas por número) in place.

	`taxa_diaria_de_multa` e `juros_de_mora` devem vir do Pedido de Crédito (herdadas do
	Produto no momento da criação do pedido), não do Produto ao vivo - assim, alterar as
	taxas de um Produto não reescreve retroativamente os encargos de pedidos já criados.

	Devolve a lista de alocações efetuadas: [{"prestacao": n, "componente": x, "valor": v}, ...]
	Lança frappe.ValidationError se o montante pago exceder o total em dívida.
	"""
	precision = 2
	data_pagamento = getdate(data_pagamento)
	restante = flt(montante_pago, precision)
	alocacoes = []

	for row in sorted(rows, key=lambda r: r.numero):
		if restante <= 0:
			break
		if row.status in ESTADOS_FECHADOS:
			continue

		atualizar_encargos_da_linha(row, taxa_diaria_de_multa, juros_de_mora, settings, data_pagamento, precision)

		devido = {
			"juros_mora": flt(
				flt(row.juros_mora_aplicado) - flt(row.juros_mora_pago) - flt(row.juros_mora_perdoado), precision
			),
			"multa": flt(
				flt(row.multa_aplicada) - flt(row.multa_paga) - flt(row.multa_perdoada), precision
			),
			"juros": flt(flt(row.juros_mensais) - flt(row.juros_pago), precision),
			"capital": flt(flt(row.capital_mensal) - flt(row.capital_pago), precision),
		}
		ordem = _ordem_de_liquidacao(devido["multa"] > 0, devido["juros_mora"] > 0)

		for componente in ordem:
			if restante <= 0:
				break
			valor_devido = devido[componente]
			if valor_devido <= 0:
				continue
			valor_a_pagar = flt(min(restante, valor_devido), precision)
			if valor_a_pagar <= 0:
				continue

			_registar_pagamento(row, componente, valor_a_pagar)
			alocacoes.append(
				{
					"prestacao": row.numero,
					"componente": COMPONENTE_LABEL[componente],
					"valor": valor_a_pagar,
				}
			)
			restante = flt(restante - valor_a_pagar, precision)

		atualizar_estado_da_linha(row, data_pagamento, settings)

	if restante > 0:
		frappe.throw(
			_(
				"O montante pago excede o total em dívida em {0}. "
				"Reveja o valor ou registe primeiro as prestações em falta."
			).format(restante)
		)

	return alocacoes


def calcular_saldos(rows, settings, hoje):
	"""A partir das linhas (não pagas ou não) de um Plano De Amortizacao, devolve
	`(saldo_do_credito, divida, em_risco)`:

	- `saldo_do_credito`: tudo o que ainda falta pagar (capital + juros + multa +
	  mora), vencido ou não - é o saldo normal do crédito em curso, não uma dívida.
	- `divida`: só a parte de prestações já em atraso (data_limite_pagamento + a
	  tolerância já ultrapassada) - o termo "dívida" só se aplica aqui, nunca ao
	  saldo do crédito ainda dentro do prazo.
	- `em_risco`: `divida` + a próxima prestação ainda não vencida, se existir (0 se
	  não houver nenhuma prestação em atraso) - um cliente já atrasado numa prestação tende a
	  atrasar-se também na seguinte, por isso essa é a soma que compõe a "Carteira
	  em Risco".

	Usa `data_limite_pagamento`/`dias_de_tolerancia` para decidir o que está em
	atraso, nunca o `status` gravado na linha - esse só é atualizado pela tarefa
	diária `atualizar_atrasos` ou por um Reembolso submetido, por isso não pode
	ser a fonte de verdade aqui (ver Creditos em Atraso, que tinha o mesmo problema).
	"""
	hoje = getdate(hoje)
	saldo_do_credito = 0
	divida = 0
	proxima_numero = None
	proxima_valor = 0

	for row in rows:
		valor_em_falta = flt(
			(flt(row.capital_mensal) - flt(row.capital_pago))
			+ (flt(row.juros_mensais) - flt(row.juros_pago))
			+ (flt(row.multa_aplicada) - flt(row.multa_paga) - flt(row.multa_perdoada))
			+ (flt(row.juros_mora_aplicado) - flt(row.juros_mora_pago) - flt(row.juros_mora_perdoado))
		)
		if valor_em_falta <= 0:
			continue
		saldo_do_credito += valor_em_falta

		dias_atraso = date_diff(hoje, row.data_limite_pagamento) - flt(settings.dias_de_tolerancia)
		if dias_atraso > 0:
			divida += valor_em_falta
		elif proxima_numero is None or row.numero < proxima_numero:
			proxima_numero = row.numero
			proxima_valor = valor_em_falta

	# Sem prestação futura (crédito já todo vencido) o Em Risco é a própria
	# dívida - exigir uma "próxima" zerava precisamente os créditos mais em risco.
	em_risco = flt(divida + proxima_valor) if divida else 0
	return flt(saldo_do_credito), flt(divida), em_risco


COMPONENTES_DO_SALDO = ("capital", "juros", "multa", "mora")


def decompor_saldos(rows, settings, hoje):
	"""Decompõe o Saldo do Crédito e a Dívida de `calcular_saldos` em Capital,
	Juros, Multa e Juros de Mora. Devolve `(saldo, divida)`, dois dicionários
	com as chaves de `COMPONENTES_DO_SALDO`; a soma de cada um é igual ao total
	correspondente de `calcular_saldos`, porque segue exatamente as mesmas
	regras (mesmas linhas ignoradas, mesmo critério de atraso)."""
	hoje = getdate(hoje)
	saldo = dict.fromkeys(COMPONENTES_DO_SALDO, 0)
	divida = dict.fromkeys(COMPONENTES_DO_SALDO, 0)

	for row in rows:
		partes = {
			"capital": flt(row.capital_mensal) - flt(row.capital_pago),
			"juros": flt(row.juros_mensais) - flt(row.juros_pago),
			"multa": flt(row.multa_aplicada) - flt(row.multa_paga) - flt(row.multa_perdoada),
			"mora": flt(row.juros_mora_aplicado) - flt(row.juros_mora_pago) - flt(row.juros_mora_perdoado),
		}
		if flt(sum(partes.values())) <= 0:
			continue

		em_atraso = date_diff(hoje, row.data_limite_pagamento) - flt(settings.dias_de_tolerancia) > 0
		for chave, valor in partes.items():
			saldo[chave] += valor
			if em_atraso:
				divida[chave] += valor

	return {k: flt(v) for k, v in saldo.items()}, {k: flt(v) for k, v in divida.items()}


def calcular_indicadores_de_atraso(rows, settings, hoje):
	"""Indicadores de atraso/risco gravados no Pedido De Credito (secção "Atraso e
	Risco") para listas e mensagens que só leem campos do pedido, não o plano:

	- `divida_capital/juros/multa/mora`: a Dívida de `decompor_saldos` por componente;
	- `dias_em_atraso`: dias da prestação em atraso mais antiga (já descontada a
	  tolerância), 0 sem atraso;
	- `prestacoes_em_atraso`: n.º de prestações com valor em falta e em atraso;
	- `saldo_nao_vencido`: Capital + Juros ainda em falta das prestações não vencidas;
	- `carteira_em_risco`: Dívida + Saldo Não Vencido (todo o saldo do crédito) se
	  houver alguma prestação em atraso, 0 caso contrário - definição clássica do
	  PAR, distinta de `em_risco` (Dívida + só a próxima prestação);
	- `data_fim_do_credito`: data limite da última prestação do plano em vigor.

	Mesmo critério de atraso de `calcular_saldos` (datas, nunca o `status`)."""
	hoje = getdate(hoje)
	_saldo, divida = decompor_saldos(rows, settings, hoje)
	dias_em_atraso = 0
	prestacoes_em_atraso = 0
	saldo_nao_vencido = 0
	data_fim = None

	for row in rows:
		if row.get("status") != "Reestruturado" and row.data_limite_pagamento:
			limite = getdate(row.data_limite_pagamento)
			data_fim = max(data_fim, limite) if data_fim else limite

		capital_juros = (flt(row.capital_mensal) - flt(row.capital_pago)) + (
			flt(row.juros_mensais) - flt(row.juros_pago)
		)
		encargos = (flt(row.multa_aplicada) - flt(row.multa_paga) - flt(row.multa_perdoada)) + (
			flt(row.juros_mora_aplicado) - flt(row.juros_mora_pago) - flt(row.juros_mora_perdoado)
		)
		if flt(capital_juros + encargos) <= 0:
			continue

		atraso = date_diff(hoje, row.data_limite_pagamento) - flt(settings.dias_de_tolerancia)
		if atraso > 0:
			prestacoes_em_atraso += 1
			dias_em_atraso = max(dias_em_atraso, atraso)
		else:
			saldo_nao_vencido += capital_juros

	total_divida = flt(sum(divida.values()))
	return {
		"divida_capital": divida["capital"],
		"divida_juros": divida["juros"],
		"divida_multa": divida["multa"],
		"divida_mora": divida["mora"],
		"dias_em_atraso": int(dias_em_atraso),
		"prestacoes_em_atraso": prestacoes_em_atraso,
		"saldo_nao_vencido": flt(saldo_nao_vencido),
		"carteira_em_risco": flt(total_divida + saldo_nao_vencido) if total_divida > 0 else 0,
		"data_fim_do_credito": data_fim,
	}


def encargos_em_vigor(row, data):
	"""Falso enquanto `data` for anterior a `encargos_a_partir_de` da prestação -
	prestações de um Acordo de Pagamento (Reestruturacao De Credito) só geram
	Multa e Juros de Mora depois da última data do acordo ou da sua quebra."""
	inicio = row.get("encargos_a_partir_de")
	return not inicio or getdate(data) >= getdate(inicio)


def atualizar_encargos_da_linha(row, taxa_diaria_de_multa, juros_de_mora, settings, data_pagamento, precision):
	if row.get("encargos_congelados"):
		# Dívida congelada (ver Congelamento De Divida): a Multa e o Juros de Mora
		# ficam como estavam na data do congelamento, em qualquer data de referência.
		return

	dias_atraso = date_diff(data_pagamento, row.data_limite_pagamento) - flt(settings.dias_de_tolerancia)
	if dias_atraso <= 0 or not encargos_em_vigor(row, data_pagamento):
		# Sem encargos nesta data: a prestação não está em atraso ou ainda está
		# dentro de um Acordo de Pagamento (`encargos_a_partir_de`). Normalmente isto
		# já vem assim (nunca foi tocado); mas se `data_pagamento` for retroativa a
		# um momento anterior ao que gerou o valor gravado (Reembolso com data de
		# pagamento no passado, depois de a tarefa diária já ter avançado o encargo
		# para "hoje"), esse valor está stale e tem de recuar - nunca abaixo do que
		# já foi pago/perdoado contra ele, para não deixar "pago" maior que
		# "aplicado" nem `_ordem_de_liquidacao` a ver uma Multa/Mora fantasma.
		if taxa_diaria_de_multa and not row.isento_de_multa:
			row.multa_aplicada = flt(max(flt(row.multa_paga) + flt(row.multa_perdoada), 0), precision)
		if juros_de_mora:
			row.juros_mora_aplicado = flt(max(flt(row.juros_mora_pago) + flt(row.juros_mora_perdoado), 0), precision)
		return

	prestacao_em_atraso = flt(
		(flt(row.capital_mensal) - flt(row.capital_pago)) + (flt(row.juros_mensais) - flt(row.juros_pago)),
		precision,
	)

	if taxa_diaria_de_multa and not row.isento_de_multa:
		# Nunca abaixo do que já foi pago/perdoado - um Reembolso retroativo
		# lançado depois pode baixar a multa acumulada para menos do que isso.
		_dias, multa = calcular_multa_acumulada(row, taxa_diaria_de_multa, settings, data_pagamento, precision=precision)
		row.multa_aplicada = flt(max(multa, flt(row.multa_paga) + flt(row.multa_perdoada)), precision)
	if juros_de_mora and not row.juros_mora_aplicado:
		# Encargo único: aplicado uma só vez quando a prestação entra em atraso,
		# não volta a ser recalculado nos dias seguintes nem escala com dias_atraso.
		row.juros_mora_aplicado = flt(flt(juros_de_mora) / 100 * prestacao_em_atraso, precision)


def calcular_multa_acumulada(
	row, taxa_diaria_de_multa, settings, ate, desde=None, pagamentos=None, precision=2, periodos_congelados=None
):
	"""Devolve `(dias, valor)`: a Multa acumulada por `row` nos dias de atraso até
	`ate` (inclusive) - só a partir de `desde`, se indicado.

	Cada dia de atraso cobra taxa × capital+juros ainda por pagar no início desse
	dia; um pagamento feito no dia D só reduz a base a partir de D+1 (a multa do
	próprio dia D é calculada antes de alocar o pagamento, ver
	`aplicar_alocacao`). Assim a multa de dias já decorridos nunca encolhe
	porque o cliente pagou parte da prestação depois - recalcular tudo com
	taxa × dias × valor em atraso *atual* fazia `multa_aplicada` cair abaixo de
	`multa_paga` após um pagamento parcial, e a multa em falta ficar negativa.
	Sem pagamentos, dá o mesmo que taxa × dias × valor da prestação.

	`pagamentos`: [(data, valor), ...] de capital+juros desta prestação; por
	omissão lidos dos Reembolsos submetidos (ver `pagamentos_de_capital_e_juros`).

	`periodos_congelados`: [(congelado_em, descongelado_em ou None), ...] - os
	dias em que a dívida esteve congelada não geram Multa (ver
	`periodos_congelados_do_pedido`, de onde são lidos por omissão). `dias` só
	conta os dias que geraram Multa.
	"""
	inicio = getdate(add_days(row.data_limite_pagamento, int(flt(settings.dias_de_tolerancia)) + 1))
	if row.get("encargos_a_partir_de"):
		inicio = max(inicio, getdate(row.encargos_a_partir_de))
	if desde:
		inicio = max(inicio, getdate(desde))
	fim = getdate(ate)
	if fim < inicio or not flt(taxa_diaria_de_multa):
		return 0, 0

	if pagamentos is None:
		pagamentos = pagamentos_de_capital_e_juros(row)
	pagamentos = sorted((getdate(d), flt(v)) for d, v in pagamentos)

	if periodos_congelados is None:
		periodos_congelados = periodos_congelados_do_pedido(row.get("parent"))

	total = flt(row.capital_mensal) + flt(row.juros_mensais)
	dias = 0
	base = 0
	for de, ate_ao_dia in _intervalos_com_multa(inicio, fim, periodos_congelados):
		dias += date_diff(ate_ao_dia, de) + 1
		base += _base_da_multa(total, pagamentos, de, ate_ao_dia)

	return dias, flt(flt(taxa_diaria_de_multa) / 100 * base, precision)


def _base_da_multa(total, pagamentos, inicio, fim):
	"""Soma, para cada dia de `inicio` a `fim`, do capital+juros da prestação
	ainda por pagar no início desse dia. `pagamentos` ordenados por data."""
	em_falta = total - sum(v for d, v in pagamentos if d < inicio)
	base = 0
	dia = inicio
	for data_pagamento, valor in pagamentos:
		if data_pagamento < inicio:
			continue
		if data_pagamento > fim:
			break
		dias_ate_pagamento = date_diff(data_pagamento, dia) + 1
		if dias_ate_pagamento > 0:
			base += max(em_falta, 0) * dias_ate_pagamento
			dia = getdate(add_days(data_pagamento, 1))
		em_falta -= valor
	dias_restantes = date_diff(fim, dia) + 1
	if dias_restantes > 0:
		base += max(em_falta, 0) * dias_restantes
	return base


def _intervalos_com_multa(inicio, fim, periodos_congelados):
	"""Parte [`inicio`, `fim`] nos intervalos de dias que geram Multa, tirando os
	dias congelados de cada período: do dia seguinte ao congelamento até à
	véspera do descongelamento (o dia do congelamento ainda conta, e o do
	descongelamento já volta a contar). Sem data de descongelamento, o período
	continua em aberto."""
	intervalos = [(inicio, fim)]
	for congelado_em, descongelado_em in periodos_congelados or []:
		primeiro = getdate(add_days(congelado_em, 1))
		ultimo = getdate(add_days(descongelado_em, -1)) if descongelado_em else None
		if ultimo is not None and ultimo < primeiro:
			continue
		restantes = []
		for de, ate in intervalos:
			if primeiro > ate or (ultimo is not None and ultimo < de):
				restantes.append((de, ate))
				continue
			if de < primeiro:
				restantes.append((de, getdate(add_days(primeiro, -1))))
			if ultimo is not None and ultimo < ate:
				restantes.append((getdate(add_days(ultimo, 1)), ate))
		intervalos = restantes
	return intervalos


def periodos_congelados_do_pedido(pedido_de_credito):
	"""[(congelado_em, descongelado_em ou None), ...] dos Congelamento De Divida
	submetidos de um Pedido De Credito. Guardado em cache durante o pedido
	HTTP/tarefa (é consultado uma vez por prestação) - quem altera um
	Congelamento tem de chamar `limpar_cache_de_periodos_congelados`."""
	if not pedido_de_credito:
		return []
	cache = frappe.flags.setdefault("entre_mc_periodos_congelados", {})
	if pedido_de_credito not in cache:
		cache[pedido_de_credito] = [
			(getdate(c.data_do_congelamento), getdate(c.data_do_descongelamento) if c.data_do_descongelamento else None)
			for c in frappe.get_all(
				"Congelamento De Divida",
				filters={"pedido_de_credito": pedido_de_credito, "docstatus": 1},
				fields=["data_do_congelamento", "data_do_descongelamento"],
			)
		]
	return cache[pedido_de_credito]


def limpar_cache_de_periodos_congelados():
	frappe.flags.pop("entre_mc_periodos_congelados", None)


def pagamentos_de_capital_e_juros(row):
	"""[(data_de_pagamento, valor), ...] de Capital e Juros alocados a `row` pelos
	Reembolsos submetidos do seu Pedido De Credito.

	Uma linha sem `parent`/`numero` (ex.: lida por um relatório sem esses campos)
	não tem histórico a consultar: trata o que já está pago como pago antes do
	atraso, ou seja, a multa sobre o valor em atraso atual."""
	if not row.get("parent") or not row.get("numero"):
		return [("1900-01-01", flt(row.capital_pago) + flt(row.juros_pago))]
	return frappe.db.sql(
		"""
		select r.data_de_pagamento, a.valor
		from `tabAlocacao De Reembolso` a
		inner join `tabReembolso` r on r.name = a.parent and a.parenttype = 'Reembolso'
		where r.docstatus = 1 and r.pedido_de_credito = %s and a.prestacao = %s
			and a.componente in ('Capital', 'Juros')
		""",
		(row.parent, row.numero),
	)


def calcular_multa_no_periodo(row, taxa_diaria_de_multa, settings, hoje, periodo_de=None, periodo_ate=None, precision=2):
	"""Devolve `(dias_no_periodo, valor_no_periodo)`: a fatia da Multa já aplicada a
	`row` (chamar `atualizar_encargos_da_linha` primeiro) atribuível só aos dias de
	atraso entre `periodo_de` e `periodo_ate` (ambos inclusive) - usado pelo Perdao
	De Multa para permitir perdoar só uma janela de dias (ex.: "só dia 10 a 14"),
	não a Multa toda desde o início do atraso.

	Cada dia tem a sua própria multa (ver `calcular_multa_acumulada`), por isso a
	fatia de um intervalo é a soma dos dias desse intervalo que caem dentro da
	janela de atraso real - não depende de quando o perdão é pedido nem de
	quantos dias de atraso já lá vão no total.

	Sem `periodo_de`/`periodo_ate`, devolve a Multa toda ainda em aberto (igual a
	perdoar desde o primeiro dia de atraso até `hoje`).
	"""
	fim = min(getdate(hoje), getdate(periodo_ate)) if periodo_ate else getdate(hoje)
	dias_no_periodo, valor_no_periodo = calcular_multa_acumulada(
		row, taxa_diaria_de_multa, settings, fim, desde=periodo_de, precision=precision
	)
	if dias_no_periodo <= 0:
		return 0, 0

	disponivel = flt(flt(row.multa_aplicada) - flt(row.multa_paga) - flt(row.multa_perdoada), precision)
	return dias_no_periodo, flt(min(valor_no_periodo, disponivel), precision)


def _ordem_de_liquidacao(tem_multa, tem_mora):
	if tem_mora and tem_multa:
		return ("juros_mora", "multa", "juros", "capital")
	if tem_mora:
		return ("juros_mora", "juros", "capital")
	if tem_multa:
		return ("multa", "juros", "capital")
	return ("juros", "capital")


def _registar_pagamento(row, componente, valor):
	campo_pago = {
		"juros_mora": "juros_mora_pago",
		"multa": "multa_paga",
		"juros": "juros_pago",
		"capital": "capital_pago",
	}[componente]
	row.set(campo_pago, flt(row.get(campo_pago)) + valor)


def atualizar_estado_da_linha(row, data_pagamento, settings):
	if row.status == "Reestruturado":
		# Fechada pela Reestruturação - só o cancelamento dela a reabre.
		return
	capital_quitado = flt(row.capital_pago) >= flt(row.capital_mensal)
	juros_quitado = flt(row.juros_pago) >= flt(row.juros_mensais)
	multa_quitada = flt(row.multa_paga) + flt(row.multa_perdoada) >= flt(row.multa_aplicada)
	mora_quitada = flt(row.juros_mora_pago) + flt(row.juros_mora_perdoado) >= flt(row.juros_mora_aplicado)

	if capital_quitado and juros_quitado and multa_quitada and mora_quitada:
		row.status = "Pago"
	elif (
		row.capital_pago
		or row.juros_pago
		or row.multa_paga
		or row.multa_perdoada
		or row.juros_mora_pago
		or row.juros_mora_perdoado
	):
		row.status = "Pago Parcial"
	else:
		dias_atraso = date_diff(getdate(data_pagamento), row.data_limite_pagamento) - flt(
			settings.dias_de_tolerancia
		)
		row.status = "Atrasado" if dias_atraso > 0 else "Pendente"
