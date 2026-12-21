"""L'accesso a Qonto: la chiave di rinnovo è monouso, quindi si rinnova solo nel giro e nel pulsante, che salvano subito
la coppia nuova; una chiave d'accesso scaduta è un errore, non un rinnovo al volo; un rifiuto chiede il consenso. Qonto
finto, commit patchato."""

from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import add_to_date, get_datetime, now_datetime

from solede_openbanking import collegamenti, qonto_sync
from solede_openbanking.api import qonto
from solede_openbanking.tests.fixtures import collegamento_qonto, conto_qonto
from solede_openbanking.tests.fixtures import risposta as _risposta

CHIAVI_NUOVE = {"access_token": "accesso-2", "refresh_token": "rinnovo-2", "expires_in": 3600, "token_type": "bearer"}


class TestAccessoQonto(IntegrationTestCase):
	def setUp(self):
		super().setUp()
		p = patch.object(frappe.db, "commit")
		p.start()
		self.addCleanup(p.stop)
		conto_qonto()
		self.nome = collegamento_qonto().name

	def _scade_fra(self, minuti):
		frappe.db.set_value("Qonto Connection", self.nome, "access_token_scade", add_to_date(now_datetime(), minutes=minuti))

	def _chiavi(self):
		c = frappe.get_doc("Qonto Connection", self.nome)
		return c.get_password("access_token"), c.get_password("refresh_token")

	def test_chiave_ancora_buona_non_si_rinnova(self):
		self._scade_fra(55)
		with patch.object(qonto.requests, "post") as chiamata:
			self.assertFalse(qonto.rinnova_accesso(self.nome))
		chiamata.assert_not_called()

	def test_rinnovo_appena_fatto_da_un_altro_non_si_ripete(self):
		"""La lettura che blocca la riga vede una scadenza più nuova di quella della transazione: un altro ha rinnovato,
		la chiave di rinnovo che si leggerebbe qui è bruciata e non va usata."""
		self._scade_fra(5)
		vera = frappe.db.get_value

		def get_value(*args, **kwargs):
			if kwargs.get("for_update"):
				return add_to_date(now_datetime(), minutes=59)
			return vera(*args, **kwargs)

		with patch.object(frappe.db, "get_value", side_effect=get_value), patch.object(qonto.requests, "post") as chiamata:
			self.assertFalse(qonto.rinnova_accesso(self.nome))
		chiamata.assert_not_called()

	def test_rinnovo_salva_la_coppia_nuova(self):
		self._scade_fra(30)
		with patch.object(qonto.requests, "post", return_value=_risposta(CHIAVI_NUOVE)) as chiamata:
			self.assertTrue(qonto.rinnova_accesso(self.nome))
		self.assertEqual((chiamata.call_args.args[0], chiamata.call_args.kwargs["data"]), (
			"https://oauth.qonto.com/oauth2/token",
			{"grant_type": "refresh_token", "refresh_token": "rinnovo-1", "client_id": "applicazione", "client_secret": "segreto"},
		))
		self.assertEqual(self._chiavi(), ("accesso-2", "rinnovo-2"))
		self.assertGreater(get_datetime(frappe.db.get_value("Qonto Connection", self.nome, "access_token_scade")), add_to_date(now_datetime(), minutes=55))

	def test_chiave_scaduta_e_un_errore_non_un_rinnovo(self):
		self._scade_fra(-1)
		with patch.object(qonto.requests, "request") as api, patch.object(qonto.requests, "post") as chiavi, self.assertRaises(frappe.ValidationError):
			qonto.QontoAPIClient(self.nome).conti()
		api.assert_not_called()
		chiavi.assert_not_called()

	def test_la_chiave_salvata_va_su_ogni_chiamata(self):
		with patch.object(qonto.requests, "request", return_value=_risposta({"organization": {"bank_accounts": [{"id": "c1"}]}})) as chiamata:
			self.assertEqual(qonto.QontoAPIClient(self.nome).conti(), [{"id": "c1"}])
		self.assertEqual(chiamata.call_args.args, ("GET", "https://thirdparty.qonto.com/v2/organization"))
		intestazioni = chiamata.call_args.kwargs["headers"]
		self.assertEqual(intestazioni["Authorization"], "Bearer accesso-1")
		self.assertNotIn("X-Qonto-Staging-Token", intestazioni)

	def test_in_prova_la_chiave_di_prova_va_ovunque(self):
		frappe.db.set_value("Qonto Connection", self.nome, "environment", "Sandbox")
		frappe.utils.password.set_encrypted_password("Qonto Connection", self.nome, "chiave-di-prova", "staging_token")
		with patch.object(qonto.requests, "request", return_value=_risposta({"organization": {"bank_accounts": []}})) as chiamata:
			qonto.QontoAPIClient(self.nome).conti()
		self.assertEqual(chiamata.call_args.args[1], "https://thirdparty-sandbox.staging.qonto.co/v2/organization")
		self.assertEqual(chiamata.call_args.kwargs["headers"]["X-Qonto-Staging-Token"], "chiave-di-prova")

	def test_rifiuto_del_rinnovo_chiede_il_consenso(self):
		self._scade_fra(10)
		rifiuto = _risposta({"error": "invalid_grant", "error_description": "Token is inactive"}, 400)
		with patch.object(qonto.requests, "post", return_value=rifiuto), patch.object(collegamenti.frappe, "sendmail") as email, \
				patch.object(collegamenti, "get_users_with_role", return_value=["contabile@example.com"]):
			qonto_sync.rinnova_accessi()
		stato, errore = frappe.db.get_value("Qonto Connection", self.nome, ["connection_status", "last_auth_error"])
		self.assertEqual((stato, errore), ("Needs Reauth", "Token is inactive"))
		self.assertIn("https://oauth.qonto.com/oauth2/auth?", email.call_args.kwargs["message"])
		self.assertEqual(self._chiavi(), ("accesso-1", "rinnovo-1"))

	def test_chiave_d_accesso_rifiutata_e_un_errore_non_un_consenso_revocato(self):
		"""Il 401 del 21/12/2026 alle 03:00: la chiave appena bruciata da un rinnovo in un altro lavoro. Si vede l'errore,
		il collegamento resta collegato e nessuno riceve l'email del consenso."""
		with patch.object(qonto.requests, "request", return_value=_risposta({"errors": [{"code": "unauthorized"}]}, 401)), \
				patch.object(collegamenti.frappe, "sendmail") as email, patch.object(frappe, "log_error") as errore:
			qonto_sync.sync_qonto_transactions()
		self.assertEqual(frappe.db.get_value("Qonto Connection", self.nome, "connection_status"), "Connected")
		email.assert_not_called()
		self.assertEqual(errore.call_args.kwargs["title"], f"Qonto: movimenti non importati da {self.nome}")

	def test_il_giro_rinnova_prima_dei_movimenti(self):
		chiamate = []
		with patch.object(qonto_sync, "rinnova_accessi", side_effect=lambda: chiamate.append("rinnovo")), \
				patch.object(qonto_sync, "sync_qonto_transactions", side_effect=lambda: chiamate.append("movimenti")):
			qonto_sync.giro()
		self.assertEqual(chiamate, ["rinnovo", "movimenti"])

	def test_il_consenso_chiede_i_permessi_del_collegamento(self):
		collegamento = frappe._dict(name=self.nome, client_id="applicazione", redirect_uri="https://erp.example.com/ritorno", environment="Production", permessi="READ,WRITE")
		parti = parse_qs(urlparse(qonto.build_qonto_consent_url(collegamento)).query)
		self.assertEqual(parti["scope"], ["offline_access organization.read payment.write"])
		self.assertEqual(collegamenti.verifica_stato(parti["state"][0]), self.nome)
		collegamento.permessi = "READ"
		self.assertEqual(parse_qs(urlparse(qonto.build_qonto_consent_url(collegamento)).query)["scope"], ["offline_access organization.read"])

	def test_il_ritorno_salva_le_chiavi_e_collega(self):
		frappe.db.set_value("Qonto Connection", self.nome, {"connection_status": "Needs Reauth", "last_auth_error": "vecchio"})
		with patch.object(qonto.requests, "post", return_value=_risposta(CHIAVI_NUOVE)) as chiamata:
			qonto.callback(code="codice", state=collegamenti.stato_firmato(self.nome))
		self.assertEqual({k: chiamata.call_args.kwargs["data"][k] for k in ("grant_type", "code", "redirect_uri")}, {"grant_type": "authorization_code", "code": "codice", "redirect_uri": "https://erp.example.com/ritorno"})
		self.assertEqual(frappe.db.get_value("Qonto Connection", self.nome, ["connection_status", "last_auth_error"]), ("Connected", None))
		self.assertEqual(self._chiavi(), ("accesso-2", "rinnovo-2"))

	def test_il_ritorno_con_stato_falso_non_passa(self):
		with patch.object(qonto.requests, "post") as chiamata, self.assertRaises(frappe.ValidationError):
			qonto.callback(code="codice", state=f"{self.nome}|abc|firma-falsa")
		chiamata.assert_not_called()

	def test_cambiare_i_permessi_chiede_di_ricollegare(self):
		collegamento = frappe.get_doc("Qonto Connection", self.nome)
		collegamento.permessi = "READ,WRITE"
		collegamento.save()
		self.assertEqual(collegamento.connection_status, "Needs Reauth")
