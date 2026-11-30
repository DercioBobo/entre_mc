// Copyright (c) 2026, Dércio Bobo and contributors
// For license information, please see license.txt

const ACORDO = "Acordo de Pagamento";

frappe.ui.form.on("Reestruturacao De Credito", {
	setup(frm) {
		frm.set_query("pedido_de_credito", () => ({
			filters: { status: ["in", ["Em Curso", "Incumprimento"]] },
		}));
	},

	onload(frm) {
		// Criado a partir do Pedido (botão Criar): o campo já vem preenchido.
		if (frm.is_new() && frm.doc.pedido_de_credito && !frm.doc.nova_frequencia) {
			frm.trigger("pedido_de_credito");
		}
	},

	refresh(frm) {
		frm.set_intro("");
		if (frm.doc.docstatus === 0) {
			frm.set_intro(
				frm.doc.tipo === ACORDO
					? __(
							"Indique os pagamentos acordados (data e valor) e grave para ver o Saldo em Aberto, o mínimo a recuperar e o que fica incluído ou perdoado. Ao submeter, estes pagamentos substituem as prestações por pagar do Pedido."
					  )
					: __(
							"Grave para calcular o Saldo em Aberto e o Novo Plano. Ao submeter, o novo plano substitui as prestações por pagar do Pedido; o plano anterior fica guardado aqui."
					  ),
				"blue"
			);
		}
		mostrar_alerta_de_encargos(frm);
		mostrar_estado(frm);
		carregar_situacao_atual(frm, false);
	},

	data_da_reestruturacao(frm) {
		carregar_situacao_atual(frm, true);
	},

	tipo(frm) {
		frm.trigger("refresh");
	},

	incluir_multa(frm) {
		recalcular_acordo(frm);
	},

	incluir_mora(frm) {
		recalcular_acordo(frm);
	},

	// Parte das condições em vigor - o utilizador só altera o que foi acordado.
	pedido_de_credito(frm) {
		carregar_situacao_atual(frm, true);
		if (!frm.doc.pedido_de_credito) return;
		frappe.call({
			method: "entre_mc.entre_mc.doctype.reestruturacao_de_credito.reestruturacao_de_credito.condicoes_atuais",
			args: { pedido_de_credito: frm.doc.pedido_de_credito },
			callback: (r) => {
				if (!r.message) return;
				frm.set_value("nova_taxa_de_juros", r.message.taxa_de_juros);
				frm.set_value("nova_frequencia", r.message.frequencia);
				if (!frm.doc.novo_prazo) frm.set_value("novo_prazo", r.message.prazo);
			},
		});
	},

	// Antes de submeter um acordo, confirmar o que acontece à Multa e ao Juros de Mora.
	before_submit(frm) {
		if (frm.doc.tipo !== ACORDO) return;
		const mensagem = texto_dos_encargos(frm);
		if (!mensagem) return;
		return new Promise((resolve, reject) => {
			frappe.confirm(
				`${mensagem}<br><br>${__("Confirma a submissão do acordo?")}`,
				() => resolve(),
				() => {
					frappe.validated = false;
					reject();
				}
			);
		});
	},
});

frappe.ui.form.on("Linha Do Acordo", {
	// Linha nova já vem com o que falta distribuir (e a data a seguir à anterior).
	linhas_do_acordo_add(frm, cdt, cdn) {
		const linha = locals[cdt][cdn];
		const outras = (frm.doc.linhas_do_acordo || []).filter((l) => l.name !== cdn);
		const falta = flt(total_a_acordar(frm) - soma_das_linhas(outras), 2);
		if (falta > 0) frappe.model.set_value(cdt, cdn, "valor", falta);
		const datas = outras.map((l) => l.data_limite).filter(Boolean).sort();
		if (datas.length && !linha.data_limite) {
			frappe.model.set_value(cdt, cdn, "data_limite", frappe.datetime.add_months(datas[datas.length - 1], 1));
		}
		recalcular_acordo(frm);
	},
	valor(frm) {
		recalcular_acordo(frm, true);
	},
	linhas_do_acordo_remove(frm) {
		recalcular_acordo(frm);
	},
});

function soma_das_linhas(linhas) {
	return flt(
		(linhas || []).reduce((soma, linha) => soma + flt(linha.valor), 0),
		2
	);
}

function total_a_acordar(frm) {
	return flt(
		flt(frm.doc.capital_em_aberto) +
			flt(frm.doc.juros_em_aberto) +
			(frm.doc.incluir_mora ? flt(frm.doc.mora_em_aberto) : 0) +
			(frm.doc.incluir_multa ? flt(frm.doc.multa_em_aberto) : 0),
		2
	);
}

// Mesmas contas que o servidor faz ao gravar (_preparar_acordo), feitas logo no
// formulário: Total a Acordar, o que fica incluído/perdoado, e quanto falta
// distribuir pelos pagamentos (ou quanto excede).
function recalcular_acordo(frm, avisar_excesso) {
	if (frm.doc.tipo !== ACORDO || frm.doc.docstatus !== 0) return;
	const alvo = total_a_acordar(frm);
	const total = soma_das_linhas(frm.doc.linhas_do_acordo);
	const mora = frm.doc.incluir_mora ? flt(frm.doc.mora_em_aberto) : 0;
	const multa = frm.doc.incluir_multa ? flt(frm.doc.multa_em_aberto) : 0;
	frm.set_value({
		minimo_a_recuperar: flt(flt(frm.doc.capital_em_aberto) + flt(frm.doc.juros_em_aberto), 2),
		valor_por_acordar: alvo,
		total_acordado: total,
		em_falta: flt(alvo - total, 2),
		mora_incluida: mora,
		multa_incluida: multa,
		mora_perdoada: flt(flt(frm.doc.mora_em_aberto) - mora, 2),
		multa_perdoada: flt(flt(frm.doc.multa_em_aberto) - multa, 2),
	}).then(() => mostrar_alerta_de_encargos(frm));
	if (avisar_excesso && total > alvo + 0.005) {
		frappe.show_alert(
			{
				message: __("Os pagamentos excedem o Total a Acordar em {0}.", [
					format_currency(total - alvo, frappe.defaults.get_default("currency")),
				]),
				indicator: "red",
			},
			6
		);
	}
}

// Saldo em Aberto e prestações por pagar do Pedido à Data da Reestruturação,
// calculados no servidor sem gravar - para ver a situação atual logo ao escolher
// o Pedido, antes de indicar os pagamentos acordados.
function carregar_situacao_atual(frm, preencher_saldos) {
	const wrapper = frm.get_field("plano_atual_html").$wrapper;
	if (frm.doc.docstatus !== 0 || !frm.doc.pedido_de_credito) {
		wrapper.empty();
		return;
	}
	frappe.call({
		method: "entre_mc.entre_mc.doctype.reestruturacao_de_credito.reestruturacao_de_credito.situacao_atual",
		args: {
			pedido_de_credito: frm.doc.pedido_de_credito,
			data: frm.doc.data_da_reestruturacao,
			reestruturacao: frm.is_new() ? null : frm.doc.name,
		},
		callback: (r) => {
			if (!r.message) return;
			const { saldo, plano } = r.message;
			if (preencher_saldos) {
				frm.set_value({
					capital_em_aberto: saldo.capital,
					juros_em_aberto: saldo.juros,
					multa_em_aberto: saldo.multa,
					mora_em_aberto: saldo.mora,
					saldo_total: flt(saldo.capital + saldo.juros + saldo.multa + saldo.mora, 2),
				}).then(() => recalcular_acordo(frm));
			}
			wrapper.html(tabela_do_plano(plano));
		},
	});
}

function tabela_do_plano(plano) {
	const moeda = (v) => format_currency(v, frappe.defaults.get_default("currency"));
	if (!plano.length) return `<p class="text-muted">${__("Sem prestações.")}</p>`;
	const cores = { Atrasado: "red", Pago: "green", Pendente: "blue", Parcial: "orange" };
	const tot = { capital: 0, juros: 0, multa: 0, mora: 0 };
	const linhas = plano
		.map((l) => {
			const aberto = l.capital + l.juros + l.multa + l.mora;
			Object.keys(tot).forEach((k) => (tot[k] += l[k]));
			return `<tr${aberto <= 0.005 ? ' class="text-muted"' : ""}>
				<td>${l.numero}</td>
				<td>${frappe.datetime.str_to_user(l.data)}</td>
				<td class="text-right">${moeda(l.capital)}</td>
				<td class="text-right">${moeda(l.juros)}</td>
				<td class="text-right">${moeda(l.multa)}</td>
				<td class="text-right">${moeda(l.mora)}</td>
				<td class="text-right"><b>${moeda(aberto)}</b></td>
				<td class="text-right">${moeda(l.pago)}</td>
				<td><span class="indicator-pill ${cores[l.status] || "gray"}">${__(l.status || "")}</span></td>
			</tr>`;
		})
		.join("");
	const total = tot.capital + tot.juros + tot.multa + tot.mora;
	return `<div class="table-responsive"><table class="table table-bordered table-sm" style="font-size: 12px">
		<thead><tr>
			<th>#</th><th>${__("Vencimento")}</th>
			<th class="text-right">${__("Capital")}</th><th class="text-right">${__("Juros")}</th>
			<th class="text-right">${__("Multa")}</th><th class="text-right">${__("Juros de Mora")}</th>
			<th class="text-right">${__("Em Aberto")}</th><th class="text-right">${__("Já Pago")}</th>
			<th>${__("Estado")}</th>
		</tr></thead>
		<tbody>${linhas}</tbody>
		<tfoot><tr>
			<th colspan="2">${__("Total por pagar")}</th>
			<th class="text-right">${moeda(tot.capital)}</th><th class="text-right">${moeda(tot.juros)}</th>
			<th class="text-right">${moeda(tot.multa)}</th><th class="text-right">${moeda(tot.mora)}</th>
			<th class="text-right">${moeda(total)}</th><th colspan="2"></th>
		</tr></tfoot>
	</table></div>`;
}

function texto_dos_encargos(frm) {
	const moeda = (v) => format_currency(v, frappe.defaults.get_default("currency"));
	// "X de Multa e Y de Juros de Mora", só com as parcelas diferentes de 0.
	const descrever = (multa, mora) =>
		[
			flt(multa) > 0 ? __("{0} de Multa", [moeda(multa)]) : null,
			flt(mora) > 0 ? __("{0} de Juros de Mora", [moeda(mora)]) : null,
		]
			.filter(Boolean)
			.join(__(" e "));
	const partes = [];
	const perdoa = descrever(frm.doc.multa_perdoada, frm.doc.mora_perdoada);
	if (perdoa) partes.push(__("Este acordo <b>perdoa</b> {0}.", [perdoa]));
	const inclui = descrever(frm.doc.multa_incluida, frm.doc.mora_incluida);
	if (inclui) partes.push(__("Este acordo <b>inclui</b> {0} no total a pagar.", [inclui]));
	return partes.join("<br>");
}

function mostrar_alerta_de_encargos(frm) {
	// Num campo HTML próprio (substituído a cada alteração) - o headline alert do
	// Frappe acumula uma mensagem nova por cada chamada em vez de a substituir.
	const wrapper = frm.get_field("alerta_do_acordo").$wrapper;
	if (frm.doc.tipo !== ACORDO) {
		wrapper.empty();
		return;
	}
	const partes = [];
	let cor = "orange";
	if (frm.doc.docstatus === 0 && frm.doc.pedido_de_credito) {
		const moeda = (v) => format_currency(v, frappe.defaults.get_default("currency"));
		const falta = flt(frm.doc.em_falta);
		if (falta > 0.005) {
			partes.push(__("Falta distribuir <b>{0}</b> pelos pagamentos.", [moeda(falta)]));
		} else if (falta < -0.005) {
			partes.push(__("Os pagamentos <b>excedem</b> o Total a Acordar em <b>{0}</b>.", [moeda(-falta)]));
			cor = "red";
		} else if ((frm.doc.linhas_do_acordo || []).length) {
			partes.push(__("Pagamentos certos com o Total a Acordar ({0}).", [moeda(frm.doc.valor_por_acordar)]));
		}
	}
	const encargos = texto_dos_encargos(frm);
	if (encargos) partes.push(encargos);
	const estilos = {
		orange: "background: var(--bg-orange); color: var(--text-on-orange);",
		red: "background: var(--bg-red); color: var(--text-on-red);",
	};
	wrapper.html(
		partes.length
			? `<div style="${estilos[cor]} padding: 10px 14px; border-radius: var(--border-radius-md); margin-bottom: 12px; font-size: 13px;">${partes.join("<br>")}</div>`
			: ""
	);
}

function mostrar_estado(frm) {
	if (frm.doc.docstatus !== 1 || !frm.doc.estado) return;
	const cores = { Ativo: "blue", Cumprido: "green", Quebrado: "red", Terminado: "gray" };
	let texto = __("Estado: {0}", [__(frm.doc.estado)]);
	if (frm.doc.estado === "Quebrado" && frm.doc.data_da_quebra) {
		texto += " - " + __("encargos a contar desde {0}", [frappe.datetime.str_to_user(frm.doc.data_da_quebra)]);
	}
	if (frm.doc.estado === "Terminado" && frm.doc.terminada_por) {
		texto += " - " + __("terminado por {0}", [frm.doc.terminada_por]);
	}
	frm.page.set_indicator(texto, cores[frm.doc.estado] || "gray");
}
