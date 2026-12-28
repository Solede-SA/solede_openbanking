"""Ogni funzione `@frappe.whitelist()` di solede_openbanking dichiara chi la può chiamare: una guardia in cima
al corpo, oppure la presenza in ACCESS_BY_DESIGN col motivo. Una funzione nuova senza guardia fa fallire il test."""

import unittest

from solede_common.whitelist_guards import FRAPPE_GUARDS, unguarded

import solede_openbanking

# Le funzioni di `collegamenti` che controllano il permesso sul collegamento o sul conto, e lo stato firmato del consenso
GUARD_CALLS = FRAPPE_GUARDS | {"avvia_consenso", "mappa_conto", "togli_conto", "dal_desk", "recupera", "verifica_stato"}

ACCESS_BY_DESIGN = {
	"solede_openbanking.api.webhooks.acube_webhook": "avviso di A-Cube senza sessione: vale la firma della richiesta",
}


class TestWhitelistGuards(unittest.TestCase):
	def test_every_whitelisted_function_declares_its_access(self):
		senza = unguarded(solede_openbanking, GUARD_CALLS)
		self.assertEqual(sorted(senza - set(ACCESS_BY_DESIGN)), [], "funzioni whitelisted senza guardia né motivo in ACCESS_BY_DESIGN")
		self.assertEqual(sorted(set(ACCESS_BY_DESIGN) - senza), [], "voci di ACCESS_BY_DESIGN non più necessarie")
