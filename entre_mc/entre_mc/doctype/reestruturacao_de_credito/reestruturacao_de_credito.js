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
	valor(frm) {
		atualizar_total(frm);
	},
	linhas_do_acordo_remove(frm) {
		atualizar_total(frm);
	},
});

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
					minimo_a_recuperar: flt(saldo.capital + saldo.juros, 2),
				});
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

function atualizar_total(frm) {
	const total = (frm.doc.linhas_do_acordo || []).reduce((soma, linha) => soma + flt(linha.valor), 0);
	frm.set_value("total_acordado", total);
}

function texto_dos_encargos(frm) {
	const moeda = (v) => format_currency(v, frappe.defaults.get_default("currency"));
	const partes = [];
	if (flt(frm.doc.multa_perdoada) > 0 || flt(frm.doc.mora_perdoada) > 0) {
		partes.push(
			__("Este acordo <b>perdoa</b> {0} de Multa e {1} de Juros de Mora.", [
				moeda(frm.doc.multa_perdoada),
				moeda(frm.doc.mora_perdoada),
			])
		);
	}
	if (flt(frm.doc.multa_incluida) > 0 || flt(frm.doc.mora_incluida) > 0) {
		partes.push(
			__("Este acordo <b>inclui</b> {0} de Multa e {1} de Juros de Mora no total a pagar.", [
				moeda(frm.doc.multa_incluida),
				moeda(frm.doc.mora_incluida),
			])
		);
	}
	return partes.join("<br>");
}

function mostrar_alerta_de_encargos(frm) {
	if (frm.doc.tipo !== ACORDO || frm.is_new()) return;
	const mensagem = texto_dos_encargos(frm);
	if (mensagem) frm.dashboard.set_headline_alert(mensagem, "orange");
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
