"""«Proteggi gli avvisi» (webhook_management.protect_webhooks): A-Cube riceve, per ogni avviso configurato,
l'intestazione Authorization dell'utente degli avvisi dell'azienda, che ha solo il suo ruolo senza Desk. Il segreto
non torna mai a chi clicca, da noi non resta e a ogni clic è nuovo per tutti gli avvisi. L'avviso non accetta chiamate
senza utente né da utenti senza quel ruolo, e registra con quale utente è arrivato. A-Cube è simulato."""

from unittest.mock import patch

import frappe
import requests
from frappe.core.doctype.user.test_user import test_user
from frappe.tests import IntegrationTestCase
from frappe.utils.password import check_api_secret
from solede_common.guest_api import alert_user

from solede_openbanking.api import webhook_management, webhooks
from solede_openbanking.api.webhook_management import WEBHOOK_MAILBOX, WEBHOOK_ROLE, protect_webhooks
from solede_openbanking.tests.fixtures import COMPANY, acube, conto_revolut

EVENTS = ("connect", "reconnect", "payment")
WEBHOOK_USER = alert_user(WEBHOOK_MAILBOX, COMPANY)


class TestProtectWebhooks(IntegrationTestCase):
	def setUp(self):
		self.enterContext(patch.object(frappe.db, "commit"))
		self.put = self.enterContext(patch.object(webhook_management, "ACubeAPIClient")).return_value.put
		self.put.side_effect = lambda path, name, payload, **kwargs: {**payload, "uuid": path.split("/")[-1]}
		acube(conto_revolut())
		settings = frappe.get_doc("OpenBanking Settings", COMPANY)
		settings.webhooks = []
		for event in EVENTS:
			settings.append("webhooks", {"event": event, "webhook_uuid": f"uuid-{event}", "configured": 1})
		settings.append("webhooks", {"event": "connect", "configured": 0})
		settings.save(ignore_permissions=True)

	def _sent_headers(self):
		"""Le intestazioni mandate ad A-Cube nell'ultimo clic, una per avviso: devono aprire come l'utente degli avvisi."""
		return [call.kwargs["payload"]["authenticationToken"] for call in self.put.call_args_list[-len(EVENTS) :]]

	def test_ogni_avviso_configurato_riceve_l_intestazione_dell_utente_degli_avvisi(self):
		result = protect_webhooks(COMPANY)
		self.assertEqual([call.args[0] for call in self.put.call_args_list], [f"webhooks/uuid-{e}" for e in EVENTS])
		(header,) = set(self._sent_headers())
		for call, event in zip(self.put.call_args_list, EVENTS, strict=True):
			self.assertEqual(
				call.kwargs["payload"],
				{
					"event": event,
					"targetUrl": "https://erp.example.com",
					"authenticationType": "header",
					"authenticationKey": "Authorization",
					"authenticationToken": header,
				},
			)
		api_key, api_secret = header.removeprefix("token ").split(":")
		self.assertEqual(api_key, frappe.db.get_value("User", WEBHOOK_USER, "api_key"))
		self.assertTrue(check_api_secret(WEBHOOK_USER, api_secret))
		self.assertNotIn("token ", frappe.as_json(result))
		self.assertEqual(result["webhooks"][0], {"event": "connect", "authenticationType": "header", "authenticationKey": "Authorization"})

	def test_l_utente_degli_avvisi_ha_solo_il_suo_ruolo_senza_desk(self):
		protect_webhooks(COMPANY)
		user = frappe.get_doc("User", WEBHOOK_USER)
		self.assertEqual([row.role for row in user.roles], [WEBHOOK_ROLE])
		self.assertEqual(user.user_type, "Website User")

	def test_un_secondo_clic_manda_a_tutti_gli_avvisi_un_intestazione_nuova(self):
		protect_webhooks(COMPANY)
		(first,) = set(self._sent_headers())
		protect_webhooks(COMPANY)
		(second,) = set(self._sent_headers())
		self.assertNotEqual(second, first)
		self.assertFalse(check_api_secret(WEBHOOK_USER, first.split(":")[1]))
		self.assertTrue(check_api_secret(WEBHOOK_USER, second.split(":")[1]))

	def test_senza_avvisi_configurati_non_parte(self):
		frappe.db.set_value("OpenBanking Webhook", {"parent": COMPANY}, "configured", 0)
		with self.assertRaises(frappe.ValidationError):
			protect_webhooks(COMPANY)
		self.put.assert_not_called()

	def test_l_avviso_registra_con_quale_utente_e_arrivato(self):
		log = webhooks.create_webhook_log("connect", "IT00000000000", COMPANY, {})
		self.assertEqual(log.received_as, "Administrator")

	def test_l_avviso_non_accetta_chiamate_senza_utente(self):
		self.assertNotIn(webhooks.acube_webhook, frappe.guest_methods)

	def test_un_utente_connesso_senza_il_ruolo_degli_avvisi_non_passa(self):
		with test_user(roles=[], user_type="Website User") as user, self.set_user(user.name):
			with self.assertRaises(frappe.PermissionError):
				webhooks.acube_webhook()

	def test_la_chiave_pubblica_si_chiede_all_indirizzo_giusto_anche_con_la_barra_finale(self):
		frappe.db.set_value("OpenBanking Settings", COMPANY, "api_url", "https://acube.example.com/")
		self.enterContext(patch.object(webhooks, "_public_key_cache", None))
		self.enterContext(patch.object(webhooks, "get_company_from_fiscal_id", return_value=COMPANY))
		get = self.enterContext(patch.object(requests, "get", side_effect=requests.ConnectionError))
		with self.assertRaises(frappe.ValidationError):
			webhooks.get_acube_public_key("IT00000000000")
		get.assert_called_once_with("https://acube.example.com/signature-public-key", timeout=10)
