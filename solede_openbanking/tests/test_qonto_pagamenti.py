"""Bonifici da Qonto: verifica del nome, poi il bonifico che parte solo con la conferma sul telefono (428, sessione di
conferma, stessa richiesta con la sessione). Rifiuto, attesa scaduta, o verifica cambiata: niente parte. Qonto finto, senza attese vere."""

from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from solede_openbanking import diretti
from solede_openbanking.api import qonto
from solede_openbanking.tests.fixtures import COMPANY, IBAN_QONTO, collegamento_qonto, conto_qonto
from solede_openbanking.tests.fixtures import CONTO_QONTO as CONTO
from solede_openbanking.tests.fixtures import risposta as _risposta

IBAN = "IT60X0542811101000000123456"
DATI = {"importo": 120.5, "iban": IBAN, "nome": "GLS ENTERPRISE SRL", "verifica": {"esito": "matched", "nome_banca": ""}}

VERIFICA = {"match_result": "MATCH_RESULT_MATCH", "matched_name": None, "proof_token": {"token": "prova-1"}}
CHIEDE_CONFERMA = ({"sca_session_token": "sessione-1"}, 428)
PARTITO = {"transfer": {"id": "bonifico-1", "status": "processing"}}


class TestBonificiQonto(IntegrationTestCase):
	def setUp(self):
		super().setUp()
		for cosa in (patch.object(frappe.db, "commit"), patch.object(qonto.time, "sleep")):
			cosa.start()
			self.addCleanup(cosa.stop)
		self.conto = conto_qonto()
		self.collegamento = collegamento_qonto(permessi="READ,WRITE")

	def _paga(self, *risposte, dati=DATI):
		"""`paga` con le risposte di Qonto in fila: (contenuto) = 200, (contenuto, stato) altrimenti."""
		fila = [_risposta(*r) if isinstance(r, tuple) else _risposta(r) for r in risposte]
		with patch.object(qonto.requests, "request", side_effect=fila) as chiamate:
			try:
				esito = qonto.QontoAPIClient(self.collegamento.name).paga(self.conto, dati, "Bonifico a GLS", "Fattura 12")
			finally:
				self.chiamate = chiamate.call_args_list
		return esito

	def _bonifici(self):
		return [c for c in self.chiamate if c.args[1].endswith("/v2/sepa/transfers")]

	def test_verifica_del_nome(self):
		vicino = {"match_result": "MATCH_RESULT_CLOSE_MATCH", "matched_name": "GLS Enterprise S.r.l.", "proof_token": {"token": "p"}}
		with patch.object(qonto.requests, "request", return_value=_risposta(vicino)) as chiamata:
			self.assertEqual(qonto.QontoAPIClient(self.collegamento.name).verifica_nome(IBAN, "GLS"), {"esito": "close_match", "nome_banca": "GLS Enterprise S.r.l."})
		self.assertEqual((chiamata.call_args.args, chiamata.call_args.kwargs["json"]), (("POST", "https://thirdparty.qonto.com/v2/sepa/verify_payee"), {"iban": IBAN, "beneficiary_name": "GLS"}))

	def test_esito_della_verifica_sconosciuto_e_un_errore(self):
		with patch.object(qonto.requests, "request", return_value=_risposta({"match_result": "MATCH_RESULT_UNSPECIFIED", "proof_token": {"token": "p"}})), \
				self.assertRaises(frappe.ValidationError):
			qonto.QontoAPIClient(self.collegamento.name).verifica_nome(IBAN, "GLS")

	def test_il_bonifico_parte_con_la_conferma_sul_telefono(self):
		esito = self._paga(VERIFICA, CHIEDE_CONFERMA, {"result": "waiting"}, {"result": "allow"}, PARTITO)
		self.assertEqual(esito, {"bonifico": "bonifico-1"})
		prima, dopo = self._bonifici()
		self.assertEqual(prima.kwargs["json"], {
			"vop_proof_token": "prova-1",
			"transfer": {"bank_account_id": CONTO, "reference": "Fattura 12", "note": "Bonifico a GLS", "amount": "120.50", "beneficiary": {"name": "GLS ENTERPRISE SRL", "iban": IBAN}},
		})
		self.assertEqual(dopo.kwargs["json"], prima.kwargs["json"])  # la stessa richiesta, con la sessione approvata
		self.assertNotIn("X-Qonto-Sca-Session-Token", prima.kwargs["headers"])
		self.assertEqual(dopo.kwargs["headers"]["X-Qonto-Sca-Session-Token"], "sessione-1")
		self.assertEqual(dopo.kwargs["headers"]["X-Qonto-Idempotency-Key"], prima.kwargs["headers"]["X-Qonto-Idempotency-Key"])
		self.assertEqual(self.chiamate[2].args, ("GET", "https://thirdparty.qonto.com/v2/sca_sessions/sessione-1"))

	def test_rifiutato_sul_telefono_niente_parte(self):
		with self.assertRaisesRegex(frappe.ValidationError, "rifiutato"):
			self._paga(VERIFICA, CHIEDE_CONFERMA, {"result": "deny"})
		self.assertEqual(len(self._bonifici()), 1)

	def test_senza_conferma_in_tempo_niente_parte(self):
		letture = qonto.ATTESA_CONFERMA // qonto.PASSO_CONFERMA
		with self.assertRaisesRegex(frappe.ValidationError, "Nessuna conferma"):
			self._paga(VERIFICA, CHIEDE_CONFERMA, *[{"result": "waiting"}] * letture)
		self.assertEqual((len(self.chiamate), len(self._bonifici())), (2 + letture, 1))

	def test_verifica_cambiata_dalla_proposta_niente_parte(self):
		cambiata = {**VERIFICA, "match_result": "MATCH_RESULT_NO_MATCH"}
		with self.assertRaisesRegex(frappe.ValidationError, "rifai la proposta"):
			self._paga(cambiata)
		self.assertFalse(self._bonifici())

	def test_senza_richiesta_di_conferma_il_bonifico_partito_si_registra(self):
		# Un beneficiario a cui Lorenzo ha dato i bonifici automatici nell'app: Qonto non chiede il telefono
		self.assertEqual(self._paga(VERIFICA, PARTITO), {"bonifico": "bonifico-1"})
		self.assertEqual(len(self._bonifici()), 1)

	def test_errore_di_qonto_si_vede(self):
		with self.assertRaises(qonto.QontoAPIError):
			self._paga(VERIFICA, ({"errors": [{"code": "insufficient_funds"}]}, 422))

	def test_in_prova_la_conferma_e_simulata(self):
		self.collegamento.db_set("environment", "Sandbox")
		frappe.utils.password.set_encrypted_password("Qonto Connection", self.collegamento.name, "chiave-di-prova", "staging_token")
		self._paga(VERIFICA, CHIEDE_CONFERMA, {"result": "allow"}, PARTITO)
		self.assertEqual(self._bonifici()[0].kwargs["headers"]["X-Qonto-2fa-Preference"], "mock")
		self.assertEqual(self.chiamate[2].args, ("GET", "https://thirdparty-sandbox.staging.qonto.co/v2/mocked_sca_sessions/sessione-1"))

	def test_annullare_un_bonifico(self):
		with patch.object(qonto.requests, "request", return_value=_risposta(None, 204)) as chiamata:
			qonto.QontoAPIClient(self.collegamento.name).annulla_pagamento({"bonifico": "bonifico-1"})
		self.assertEqual(chiamata.call_args.args, ("POST", "https://thirdparty.qonto.com/v2/sepa/transfers/bonifico-1/cancel"))


class TestDiretti(IntegrationTestCase):
	def setUp(self):
		super().setUp()
		self.conto = conto_qonto()
		self.collegamento = collegamento_qonto(permessi="READ,WRITE")

	def test_la_societa_paga_da_qonto(self):
		conto = diretti.per_pagare(COMPANY)
		self.assertEqual(
			(conto.collegamento, conto.bank_account, conto.iban, conto.banca, conto.modo, conto.sito),
			(self.collegamento.name, self.conto.bank_account, IBAN_QONTO, "Qonto", "conferma", "https://app.qonto.com/"),
		)
		self.assertIsInstance(conto.client(), qonto.QontoAPIClient)
		self.assertTrue(diretti.possono_pagare())

	def test_senza_permesso_di_scrivere_non_paga(self):
		frappe.db.set_value("Qonto Connection", self.collegamento.name, "permessi", "READ")
		conto = diretti.per_pagare(COMPANY)
		self.assertTrue(conto is None or conto.collegamento != self.collegamento.name)

	def test_la_fonte_del_conto(self):
		fonte = diretti.fonti(COMPANY)[self.conto.bank_account]
		self.assertEqual((fonte.nome, fonte.saldo.func, fonte.saldo.args, fonte.aggiorna.args), (self.collegamento.name, qonto.saldo, (self.conto.bank_account,), (self.collegamento.name,)))
