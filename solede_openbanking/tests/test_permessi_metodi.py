"""Chi non ha titolo viene rifiutato: i metodi di documento di CSV Bank Import, il conto che non è della società su cui
si ha il permesso (A-Cube non viene chiamato) e il bonifico senza permesso sulla fattura da pagare. A-Cube è simulato."""

from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from solede_openbanking.api import business_registry, payments
from solede_openbanking.tests.fixtures import ACUBE_UUID, COMPANY, acube, conto_revolut

ALTRUI = "conto-di-un-altra-societa"


class TestPermessiMetodi(IntegrationTestCase):
	def test_senza_permesso_i_metodi_di_documento_rifiutano(self):
		documento = frappe.new_doc("CSV Bank Import")
		with self.set_user("Guest"):
			for metodo in ("parse_file", "create_bank_transactions"):
				with self.subTest(metodo=metodo), self.assertRaises(frappe.PermissionError):
					getattr(documento, metodo)()

	def test_il_conto_di_un_altra_societa_non_arriva_ad_acube(self):
		acube(conto_revolut())
		ostili = (
			(business_registry.toggle_account, {"company": COMPANY, "uuid": ALTRUI, "enabled": 0}),
			(business_registry.delete_account, {"company": COMPANY, "uuid": ALTRUI}),
			(business_registry.reconnect_account, {"company": COMPANY, "account_uuid": ALTRUI}),
			(business_registry.get_transactions, {"company": COMPANY, "account_uuid": ALTRUI}),
		)
		with patch.object(business_registry, "ACubeAPIClient") as client:
			for metodo, argomenti in ostili:
				with self.subTest(metodo=metodo.__name__), self.assertRaises(frappe.PermissionError):
					metodo(**argomenti)
			client.assert_not_called()

	def test_il_conto_della_societa_arriva_ad_acube(self):
		acube(conto_revolut())
		with patch.object(business_registry, "ACubeAPIClient") as client:
			client.return_value.get.return_value = {"reconnectUrl": "https://banca.example.com"}
			business_registry.reconnect_account(COMPANY, ACUBE_UUID)
		client.return_value.get.assert_called_once()

	def test_bonifico_solo_col_permesso_sulla_fattura_di_acquisto(self):
		def senza_la_fattura(doctype, *args, **kwargs):
			if doctype == "Purchase Invoice":
				raise frappe.PermissionError
			return True

		argomenti = {"reference_name": "FATTURA-ALTRUI", "account_uuid": ACUBE_UUID, "creditor_iban": "IT60X0542811101000000123456"}
		with patch.object(payments, "ACubeAPIClient") as client, patch.object(frappe, "has_permission", side_effect=senza_la_fattura) as permesso:
			for doctype in ("Purchase Invoice", "Sales Invoice"):
				with self.subTest(doctype=doctype), self.assertRaises(frappe.PermissionError):
					payments.initiate_sepa_payment(reference_doctype=doctype, **argomenti)
		permesso.assert_any_call("Purchase Invoice", "write", doc="FATTURA-ALTRUI", throw=True)
		client.assert_not_called()

	def test_lo_stato_del_bonifico_chiede_il_permesso_su_quel_pagamento(self):
		with (
			patch.object(frappe.db, "get_value", return_value="PAGAMENTO-ALTRUI"),
			patch.object(frappe, "get_doc", side_effect=frappe.PermissionError) as leggi,
			patch.object(payments, "ACubeAPIClient") as client,
			self.assertRaises(frappe.PermissionError),
		):
			payments.get_payment_status("identificativo-di-un-altra-societa")
		leggi.assert_called_once_with("OpenBanking Payment", "PAGAMENTO-ALTRUI", check_permission="read")
		client.assert_not_called()
