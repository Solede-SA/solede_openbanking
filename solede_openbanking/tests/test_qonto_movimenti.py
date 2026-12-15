"""Movimenti dal collegamento diretto a Qonto: mai prima della data di partenza, senza doppioni; quelli in sospeso entrano
subito e poi si completano; uno che Qonto rifiuta o storna si annulla. Qonto finto, conto Qonto di prova della società (fixtures). Commit patchato."""

import uuid
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from solede_openbanking import qonto_sync, spese_bancarie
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
		return frappe.get_all("Bank Transaction", filters={"transaction_id": movimento["id"], "bank_account": self.conto.bank_account}, fields=["name", "docstatus", "withdrawal", "unallocated_amount", "date", "revolut_in_sospeso"])

	def _in_sospeso(self, importo):
		"""Un pagamento con carta che Qonto non ha ancora regolato, e lo stesso una volta regolato."""
		regolato = _movimento("2026-12-08", importo, emitted_at="2026-12-05T10:00:00.000Z")
		return {**regolato, "status": "pending", "settled_at": None}, regolato

	def _abbina(self, movimento):
		"""Il movimento già registrato, come farebbe una regola."""
		bt = frappe.get_doc("Bank Transaction", self._nomi(movimento)[0].name)
		spese_bancarie.registra_su_conto(bt, self.conto.spese, bt.date, "Spesa di prova")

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

	def test_in_sospeso_entra_e_poi_si_completa(self):
		sospeso, regolato = self._in_sospeso(62.78)
		self.assertEqual(self._giro(sospeso)["created"], 1)
		(bt,) = self._nomi(sospeso)
		self.assertEqual((bt.revolut_in_sospeso, bt.withdrawal, str(bt.date)), (1, 62.78, "2026-12-05"))  # il giorno in cui è stato fatto
		self.assertEqual(self._giro(sospeso)["updated"], 0)  # riletto ancora in sospeso: niente cambia
		esito = self._giro(regolato)
		self.assertEqual((esito["created"], esito["updated"], esito["mismatches"]), (0, 1, []))
		(bt,) = self._nomi(sospeso)
		self.assertEqual((bt.revolut_in_sospeso, bt.withdrawal, str(bt.date)), (0, 62.78, "2026-12-08"))

	def test_importo_cambiato_di_un_sospeso_non_abbinato_segue_la_banca(self):
		sospeso, regolato = self._in_sospeso(20.0)
		self._giro(sospeso)
		self.assertEqual(self._giro({**sospeso, "amount": 20.5})["updated"], 1)  # anche prima che sia regolato
		self.assertEqual(self._nomi(sospeso)[0].withdrawal, 20.5)
		self.assertEqual(self._giro({**regolato, "amount": 21.1})["mismatches"], [])
		(bt,) = self._nomi(sospeso)
		self.assertEqual((bt.withdrawal, bt.unallocated_amount, bt.revolut_in_sospeso), (21.1, 21.1, 0))

	def test_importo_cambiato_di_un_sospeso_abbinato_si_segnala(self):
		sospeso, regolato = self._in_sospeso(20.0)
		self._giro(sospeso)
		self._abbina(sospeso)
		with patch.object(frappe, "log_error") as errore:
			esito = self._giro({**regolato, "amount": 21.1})
			self._giro({**regolato, "amount": 21.1})  # riletto: si dice una volta sola
		(bt,) = self._nomi(sospeso)
		self.assertEqual((bt.withdrawal, bt.revolut_in_sospeso, str(bt.date)), (20.0, 0, "2026-12-08"))  # la registrazione non si tocca
		self.assertEqual(esito["mismatches"], [{"bank_transaction": bt.name, "differences": {"withdrawal": (20.0, 21.1)}}])
		self.assertEqual([c.kwargs["title"] for c in errore.call_args_list], [f"Qonto ha cambiato un movimento già abbinato: {bt.name}"])
		self.assertIn("20.0 -> 21.1", errore.call_args.kwargs["message"])

	def test_rifiutato_si_annulla_e_mai_entrato_resta_fuori(self):
		sospeso, _regolato = self._in_sospeso(9.9)
		self._giro(sospeso)
		self._giro({**sospeso, "status": "declined"})
		self.assertEqual(self._nomi(sospeso)[0].docstatus, 2)
		mai_entrato, _regolato = self._in_sospeso(9.9)
		self.assertEqual(self._giro({**mai_entrato, "status": "declined"})["created"], 0)
		self.assertFalse(self._nomi(mai_entrato))

	def test_a_importo_zero_non_e_un_movimento(self):
		"""La verifica di una carta non entra; una somma bloccata che Qonto poi libera, a zero, si annulla."""
		verifica, _regolato = self._in_sospeso(0.0)
		self.assertEqual(self._giro(verifica)["created"], 0)
		self.assertFalse(self._nomi(verifica))
		bloccata, _regolato = self._in_sospeso(1.0)
		self._giro(bloccata)
		self.assertEqual(self._giro({**bloccata, "amount": 0.0})["mismatches"], [])
		self.assertEqual(self._nomi(bloccata)[0].docstatus, 2)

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

	def test_i_movimenti_si_chiedono_in_ogni_stato_dal_piu_vecchio(self):
		pagine = [{"transactions": [{"id": "a"}], "meta": {"next_page": 2}}, {"transactions": [{"id": "b"}], "meta": {"next_page": None}}]
		with patch.object(qonto.QontoAPIClient, "_api", side_effect=pagine) as chiamata:
			letti = list(qonto.QontoAPIClient(self.collegamento.name).iter_movimenti(CONTO, frappe.utils.get_datetime("2026-12-01")))
		self.assertEqual([m["id"] for m in letti], ["a", "b"])
		parametri = chiamata.call_args_list[1].kwargs["params"]
		self.assertEqual((parametri["bank_account_id"], parametri["status[]"], parametri["sort_by"], parametri["page"]), (CONTO, ["pending", "completed", "declined", "reversed"], "updated_at:asc", 2))
		self.assertEqual(parametri["updated_at_from"], "2026-12-01T00:00:00.000000Z")

	def test_saldo_disponibile_del_conto_mappato(self):
		conti = [{"id": "altro", "balance": 1.0, "authorized_balance": 1.0}, {"id": CONTO, "balance": 6000.0, "authorized_balance": 5820.4}]
		with patch.object(qonto.QontoAPIClient, "conti", return_value=conti):
			self.assertEqual(qonto.saldo(self.conto.bank_account), 5820.4)
