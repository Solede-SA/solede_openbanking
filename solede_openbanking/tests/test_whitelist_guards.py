"""Ogni funzione `@frappe.whitelist()` di solede_openbanking dichiara chi la può chiamare con una guardia in cima
al corpo. Una funzione nuova senza guardia fa fallire il test."""

import unittest

from solede_common.whitelist_guards import FRAPPE_GUARDS, unguarded

import solede_openbanking

# Le funzioni di `collegamenti` che controllano il permesso sul collegamento o sul conto, e lo stato firmato del consenso
GUARD_CALLS = FRAPPE_GUARDS | {"avvia_consenso", "mappa_conto", "togli_conto", "dal_desk", "recupera", "verifica_stato"}


class TestWhitelistGuards(unittest.TestCase):
	def test_every_whitelisted_function_declares_its_access(self):
		self.assertEqual(sorted(unguarded(solede_openbanking, GUARD_CALLS)), [], "funzioni whitelisted senza guardia")
