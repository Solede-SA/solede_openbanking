"""Collegamento Revolut per i bonifici: le chiamate all'interfaccia (verifica del nome, controparte, bozza), il consenso
con i permessi del collegamento e il giro notturno che salta i collegamenti senza movimenti. HTTP finto."""

from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlparse

import frappe
from frappe.tests import IntegrationTestCase

from solede_openbanking import revolut_sync
from solede_openbanking.api import revolut
from solede_openbanking.tests.fixtures import risposta as _risposta

IBAN = "IT60X0542811101000000123456"


def _client():
	client = object.__new__(revolut.RevolutAPIClient)  # senza Revolut Connection: qui conta solo cosa si spedisce
	client.connection_name = "Revolut di prova"
	client._endpoints = revolut._endpoints("Production")
	client._access_token = "token"
	return client


class TestClientPagamenti(IntegrationTestCase):
	def test_verifica_del_nome_europea(self):
		with patch.object(revolut.requests, "request", return_value=_risposta({"result_code": "matched"})) as chiamata:
			self.assertEqual(_client().verifica_nome(IBAN, "GLS ENTERPRISE SRL"), {"esito": "matched", "nome_banca": ""})
		metodo, url = chiamata.call_args.args
		self.assertEqual((metodo, url.endswith("/account-name-validation")), ("POST", True))
		self.assertEqual(chiamata.call_args.kwargs["json"], {"iban": IBAN, "recipient_country": "IT", "recipient_currency": "EUR", "company_name": "GLS ENTERPRISE SRL"})

	def test_verifica_del_nome_simile_porta_il_nome_della_banca(self):
		simile = {"result_code": "close_match", "individual_name": {"first_name": "Mario", "last_name": "Rossi"}}
		with patch.object(revolut.requests, "request", return_value=_risposta(simile)):
			self.assertEqual(_client().verifica_nome(IBAN, "Mario Rosi"), {"esito": "close_match", "nome_banca": "Mario Rossi"})

	def test_pagare_e_preparare_la_bozza(self):
		client = _client()
		conto, dati = frappe._dict(iban="LT903250000000000001"), {"iban": IBAN, "nome": "GLS ENTERPRISE SRL", "importo": 120.5}
		with patch.object(client, "conto_da_iban", return_value="conto-srl") as da_iban, patch.object(client, "controparte", return_value=("c1", "a1")) as controparte, \
				patch.object(client, "crea_bozza", return_value="bozza-1") as bozza:
			self.assertEqual(client.paga(conto, dati, "Bonifico a GLS", "Fattura 12"), {"bozza": "bozza-1"})
		da_iban.assert_called_once_with(conto.iban)
		controparte.assert_called_once_with(IBAN, "GLS ENTERPRISE SRL")
		bozza.assert_called_once_with("Bonifico a GLS", "conto-srl", ("c1", "a1"), 120.5, "Fattura 12")
		with patch.object(client, "elimina_bozza") as elimina:
			client.annulla_pagamento({**dati, "bozza": "bozza-1"})
		elimina.assert_called_once_with("bozza-1")

	def test_controparte_gia_nota(self):
		esistenti = [{"id": "c1", "accounts": [{"id": "a1", "iban": IBAN}]}]
		with patch.object(revolut.requests, "request", return_value=_risposta(esistenti)) as chiamata:
			self.assertEqual(_client().controparte(IBAN, "GLS ENTERPRISE SRL"), ("c1", "a1"))
		self.assertEqual((chiamata.call_count, chiamata.call_args.kwargs["params"]), (1, {"iban": IBAN}))  # cercata per IBAN, nessuna nuova

	def test_controparte_nuova(self):
		risposte = [_risposta([]), _risposta({"id": "c2", "accounts": [{"id": "a2"}]})]
		with patch.object(revolut.requests, "request", side_effect=risposte) as chiamata:
			self.assertEqual(_client().controparte(IBAN, "GLS ENTERPRISE SRL"), ("c2", "a2"))
		self.assertEqual(chiamata.call_args.kwargs["json"], {"company_name": "GLS ENTERPRISE SRL", "bank_country": "IT", "currency": "EUR", "iban": IBAN})

	def test_bozza_cancellata_senza_contenuto(self):
		with patch.object(revolut.requests, "request", return_value=_risposta(None, 204)) as chiamata:
			self.assertIsNone(_client().elimina_bozza("bozza-1"))
		self.assertEqual(chiamata.call_args.args[0], "DELETE")

	def test_bozze_da_approvare(self):
		with patch.object(revolut.requests, "request", return_value=_risposta({"payment_orders": [{"id": "b1", "title": "Bonifico"}]})) as chiamata:
			self.assertEqual(_client().in_attesa(), [{"id": "b1", "titolo": "Bonifico"}])
		self.assertEqual(chiamata.call_args.args, ("GET", "https://b2b.revolut.com/api/1.0/payment-drafts"))

	def test_errore_di_revolut_si_vede(self):
		with patch.object(revolut.requests, "request", return_value=_risposta({"message": "no"}, 400)), self.assertRaises(revolut.RevolutAPIError):
			_client().crea_bozza("Titolo", "conto", ("c1", "a1"), 10.0, "Fattura 1")


class TestCollegamento(IntegrationTestCase):
	def test_il_consenso_chiede_i_permessi_del_collegamento(self):
		collegamento = frappe._dict(name="Revolut di prova", client_id="id", redirect_uri="https://erp.example.com/cb", environment="Production", permessi="READ,WRITE")
		url = revolut.build_revolut_consent_url(collegamento)
		self.assertEqual(parse_qs(urlparse(url).query)["scope"], ["READ,WRITE"])

	def test_il_giro_salta_chi_non_importa_movimenti(self):
		with patch.object(frappe, "get_all", return_value=[]) as elenco:
			revolut_sync.sync_revolut_transactions()
		self.assertEqual(elenco.call_args.kwargs["filters"]["importa_movimenti"], 1)
