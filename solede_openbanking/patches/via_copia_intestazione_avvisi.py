"""L'intestazione di accesso degli avvisi di A-Cube non si conserva più: nasce a ogni «Proteggi gli avvisi» e
va solo ad A-Cube. Qui si toglie la copia cifrata rimasta sulle righe degli avvisi."""

import frappe


def execute():
	frappe.db.delete("__Auth", {"doctype": "OpenBanking Webhook", "fieldname": "authentication_token"})
