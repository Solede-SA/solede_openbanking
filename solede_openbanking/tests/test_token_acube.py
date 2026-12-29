"""Il token di accesso di A-Cube nelle impostazioni OpenBanking è un campo Password: chi apre le impostazioni o le
legge dal database vede asterischi, `get_valid_token` restituisce il valore vero. A-Cube è simulato."""

from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from solede_openbanking.api import authentication
from solede_openbanking.tests.fixtures import COMPANY, acube, conto_revolut, risposta

TOKEN = "intestazione.e30.firma-di-prova"  # la parte di mezzo è «{}» in base64


class TestTokenAcube(IntegrationTestCase):
	def setUp(self):
		self.enterContext(patch.object(frappe.db, "commit"))
		acube(conto_revolut())

	def test_il_campo_e_password(self):
		self.assertEqual(frappe.get_meta("OpenBanking Settings").get_field("access_token").fieldtype, "Password")

	def test_il_token_nuovo_si_salva_cifrato_e_si_rilegge_vero(self):
		with patch.object(authentication.requests, "post", return_value=risposta({"token": TOKEN})):
			self.assertEqual(authentication.nuovo_token(COMPANY), TOKEN)
		self.assertEqual(set(frappe.db.get_value("OpenBanking Settings", COMPANY, "access_token")), {"*"})

		with patch.object(authentication.requests, "post") as accesso:
			self.assertEqual(authentication.get_valid_token(COMPANY), TOKEN)
		accesso.assert_not_called()  # vale ancora: non se ne chiede un altro
