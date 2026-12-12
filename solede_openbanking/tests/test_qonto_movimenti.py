"""Movimenti dal collegamento diretto a Qonto: solo i regolati, mai prima della data di partenza, senza doppioni; uno che
Qonto storna si annulla. Qonto finto, conto Qonto di prova della società (fixtures). Commit patchato."""

import uuid
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from solede_openbanking import qonto_sync
from solede_openbanking.api import qonto
from solede_openbanking.tests.fixtures import CONTO_QONTO as CONTO
from solede_openbanking.tests.fixtures import collegamento_qonto, conto_qonto


def _movimento(giorno, importo, **campi):
	return {
		"id": str(uuid.uuid4()), "amount": importo, "side": "debit", "operation_type": "card", "currency": "EUR", "local_amount": importo,
		"local_currency": "EUR", "label": "Google", "settled_at": f"{giorno}T15:00:00.000Z", "status": "completed", **campi,
	}


class TestMovimentiQonto(IntegrationTestCase):
	def setUp(self):
		super().setUp()
		p = patch.object(frappe.db, "commit")
		p.start()
		self.addCleanup(p.stop)
		self.conto = conto_qonto()
		self.collegamento = collegamento_qonto()

	def _giro(self, *movimenti):
		with patch.object(qonto.QontoAPIClient, "iter_movimenti", return_value=list(movimenti)) as letti:
			esito = qonto_sync._pull_transactions(qonto.QontoAPIClient(self.collegamento.name), None)
		self.assertEqual(letti.call_args.args[0], CONTO)  # letto il conto mappato
		return esito

	def _nomi(self, movimento):
		return frappe.get_all("Bank Transaction", filters={"transaction_id": movimento["id"], "bank_account": self.conto.bank_account}, fields=["name", "docstatus", "withdrawal", "date"])

	def test_prima_della_partenza_non_entra(self):
		vecchio = _movimento("2026-11-20", 62.78)
		self.assertEqual(self._giro(vecchio)["created"], 0)
		self.assertFalse(self._nomi(vecchio))

	def test_entra_una_volta_sola(self):
		pagamento = _movimento("2026-12-05", 108.55)
		self.assertEqual(self._giro(pagamento)["created"], 1)
		esito = self._giro(pagamento)  # il giro dopo lo rilegge: nessun doppione, nessuna differenza
		self.assertEqual((esito["created"], esito["skipped"], esito["mismatches"]), (0, 1, []))
		(bt,) = self._nomi(pagamento)
		self.assertEqual((bt.docstatus, bt.withdrawal, str(bt.date)), (1, 108.55, "2026-12-05"))

	def test_importo_diverso_si_segnala_e_non_si_corregge(self):
		pagamento = _movimento("2026-12-05", 108.55)
		self._giro(pagamento)
		esito = self._giro({**pagamento, "amount": 110.0})
		self.assertEqual(esito["mismatches"], [{"bank_transaction": self._nomi(pagamento)[0].name, "differences": {"withdrawal": (108.55, 110.0)}}])
		self.assertEqual(self._nomi(pagamento)[0].withdrawal, 108.55)

	def test_stornato_si_annulla(self):
		pagamento = _movimento("2026-12-05", 30.0)
		self._giro(pagamento)
		self.assertEqual(self._giro({**pagamento, "status": "reversed"})["mismatches"], [])
		self.assertEqual(self._nomi(pagamento)[0].docstatus, 2)

	def test_stornato_mai_entrato_resta_fuori(self):
		stornato = _movimento("2026-12-05", 30.0, status="reversed")
		self.assertEqual(self._giro(stornato)["created"], 0)
		self.assertFalse(self._nomi(stornato))

	def test_senza_importare_i_movimenti_e_un_errore(self):
		self.collegamento.db_set("importa_movimenti", 0)
		with self.assertRaises(frappe.ValidationError):
			self._giro(_movimento("2026-12-05", 30.0))

	def test_i_movimenti_si_chiedono_regolati_o_stornati_dal_piu_vecchio(self):
		pagine = [{"transactions": [{"id": "a"}], "meta": {"next_page": 2}}, {"transactions": [{"id": "b"}], "meta": {"next_page": None}}]
		with patch.object(qonto.QontoAPIClient, "_api", side_effect=pagine) as chiamata:
			letti = list(qonto.QontoAPIClient(self.collegamento.name).iter_movimenti(CONTO, frappe.utils.get_datetime("2026-12-01")))
		self.assertEqual([m["id"] for m in letti], ["a", "b"])
		parametri = chiamata.call_args_list[1].kwargs["params"]
		self.assertEqual((parametri["bank_account_id"], parametri["status[]"], parametri["sort_by"], parametri["page"]), (CONTO, ["completed", "reversed"], "updated_at:asc", 2))
		self.assertEqual(parametri["updated_at_from"], "2026-12-01T00:00:00.000000Z")

	def test_saldo_del_conto_mappato(self):
		conti = [{"id": "altro", "balance": 1.0}, {"id": CONTO, "balance": 5820.4}]
		with patch.object(qonto.QontoAPIClient, "conti", return_value=conti):
			self.assertEqual(qonto.saldo(self.conto.bank_account), 5820.4)
