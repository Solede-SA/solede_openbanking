"""Ogni metodo esposto (`@frappe.whitelist()`) di solede_openbanking dichiara chi lo può chiamare con una guardia in
cima al corpo (solede_common.whitelist_guards) e ha il tipo su tutti gli argomenti. Un metodo nuovo senza guardia fa
fallire la prova."""

import unittest

from solede_common.whitelist_guards import FRAPPE_GUARDS, unguarded, unguarded_doc_methods, untyped_arguments

import solede_openbanking

# Le funzioni di `collegamenti` che controllano il permesso sul collegamento o sul conto, e lo stato firmato del consenso
GUARD_CALLS = FRAPPE_GUARDS | {"avvia_consenso", "mappa_conto", "togli_conto", "dal_desk", "recupera", "verifica_stato"}


class TestWhitelistGuards(unittest.TestCase):
	def test_every_whitelisted_function_declares_its_access(self):
		self.assertEqual(sorted(unguarded(solede_openbanking, GUARD_CALLS)), [], "funzioni whitelisted senza guardia")

	def test_ogni_metodo_di_documento_chiede_il_suo_permesso(self):
		self.assertEqual(sorted(unguarded_doc_methods(solede_openbanking, GUARD_CALLS)), [])

	def test_ogni_argomento_ha_il_tipo(self):
		self.assertEqual(untyped_arguments(solede_openbanking), [])
