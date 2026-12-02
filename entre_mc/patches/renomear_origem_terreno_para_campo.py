# Copyright (c) 2026, Dércio Bobo and contributors
# For license information, please see license.txt

"""Renomeia a Origem De Prospecto "Terreno" para "Campo".

rename_doc atualiza também o campo `origem` de todos os Prospectos que
apontavam para "Terreno". Se "Campo" já existir (ex.: criada à mão), as duas
são fundidas em "Campo".
"""

import frappe


def execute():
	if not frappe.db.exists("Origem De Prospecto", "Terreno"):
		return

	merge = bool(frappe.db.exists("Origem De Prospecto", "Campo"))
	frappe.rename_doc("Origem De Prospecto", "Terreno", "Campo", merge=merge, force=True)
	# autoname é field:origem - manter o campo igual ao novo nome.
	frappe.db.set_value("Origem De Prospecto", "Campo", "origem", "Campo", update_modified=False)
