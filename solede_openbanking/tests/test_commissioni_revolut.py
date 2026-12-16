"""Pagamento in un'altra valuta e commissione di cambio Revolut: stesso `extra.id`, due movimenti. E le spese bancarie
registrate da sole con le regole di ERPNext. Dati presi da un movimento vero (Google del 22/10/2026) con un identificativo
nuovo, sul conto Revolut di prova della società (fixtures). Commit patchato."""

import copy
import json
import uuid
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import flt

from solede_openbanking import spese_bancarie
from solede_openbanking.api import business_registry
from solede_openbanking.api.business_registry import extract_unique_transaction_id, giorno_di_addebito
from solede_openbanking.patches import commissioni_revolut, versioni_acube_recuperate
from solede_openbanking.tests.fixtures import COMPANY, acube, conto_revolut

PAGAMENTO = {
	"transactionId": "1922342477802212353",
	"status": "pending",
	"madeOn": "2026-10-22T00:00:00Z",
	"amount": "-108.55",
	"currencyCode": "EUR",
	"description": "Google *ads9301552188",
	"category": "uncategorized",
	"extra": {"id": "", "postingDate": "2026-10-23", "type": "CARD_PAYMENT"},
}
COMMISSIONE = {
	"transactionId": "1922342477802212354",
	"status": "pending",
	"madeOn": "2026-10-22T00:00:00Z",
	"amount": "-0.65",
	"currencyCode": "EUR",
	"description": "Fee for Google *ads9301552188",
	"category": "uncategorized",
	"extra": {"id": "", "postingDate": "2026-10-23"},
}
# Il bonifico BCC del 20/11/2026; codice, giorno e descrizione li mette `_bcc`
BONIFICO_BCC = {
	"amount": "766.04",
	"currencyCode": "EUR",
	"category": "financials",
	"duplicated": False,
	"extra": {"accountBalanceSnapshot": 15010.35, "categorizationConfidence": 1},
}


class TestCommissioniRevolut(IntegrationTestCase):
	def setUp(self):
		super().setUp()
		p = patch.object(frappe.db, "commit")
		p.start()
		self.addCleanup(p.stop)
		self.revolut = conto_revolut()
		self.conto = acube(self.revolut)
		self.id = str(uuid.uuid4())

	def _movimento(self, modello):
		movimento = copy.deepcopy(modello)
		movimento["extra"]["id"] = self.id
		movimento["account"] = {"uuid": self.conto.uuid}
		return movimento

	def _importa(self, *movimenti):
		risposta = {"success": True, "transactions": list(movimenti)}
		with patch.object(business_registry, "get_transactions", return_value=risposta):
			business_registry.import_transactions(COMPANY, account_uuid=self.conto.uuid)
		return {
			bt.acube_transaction_id: bt
			for bt in frappe.get_all(
				"Bank Transaction",
				filters={"acube_transaction_id": ["like", f"{self.id}%"]},
				fields=["name", "acube_transaction_id", "withdrawal", "acube_booking_date", "date", "status"],
			)
		}

	def test_chiavi(self):
		self.assertEqual(extract_unique_transaction_id(self._movimento(PAGAMENTO)), self.id)
		self.assertEqual(extract_unique_transaction_id(self._movimento(COMMISSIONE)), f"{self.id}:fee")
		# BCC: il codice è solo giorno e posizione, il nome è il codice di quella lettura
		bcc = {"transactionId": "42", "description": "Addebito Canone home banking", "extra": {"id": "20261120-1", "postingDate": "2026-11-20"}}
		self.assertEqual(extract_unique_transaction_id(bcc), "42")
		with self.assertRaises(frappe.ValidationError):
			extract_unique_transaction_id({**bcc, "transactionId": None})
		with self.assertRaises(frappe.ValidationError):
			extract_unique_transaction_id({"transactionId": "1", "extra": {}})
		self.assertEqual(giorno_di_addebito(self._movimento(PAGAMENTO)), "2026-10-23")
		with self.assertRaises(frappe.ValidationError):
			giorno_di_addebito({"transactionId": "1", "extra": {"id": "x"}})

	def test_entrambi_in_qualunque_ordine(self):
		for ordine in ((PAGAMENTO, COMMISSIONE), (COMMISSIONE, PAGAMENTO)):
			with self.subTest(primo=ordine[0]["description"]):
				self.id = str(uuid.uuid4())
				importati = self._importa(*(self._movimento(m) for m in ordine))
				self.assertEqual(importati[self.id].withdrawal, 108.55)
				self.assertEqual(importati[f"{self.id}:fee"].withdrawal, 0.65)
				self.assertEqual(str(importati[self.id].acube_booking_date), "2026-10-23")
				self.assertEqual(str(importati[self.id].date), "2026-10-22")
				# il giro dopo li riceve di nuovo: nessun doppione
				self.assertEqual(len(self._importa(*(self._movimento(m) for m in ordine))), 2)

	def _bcc(self, giorno, numero, stato, importo=BONIFICO_BCC["amount"], descrizione="Bonifico a vs favore *INST 13:07 DI PROVA"):
		movimento = copy.deepcopy(BONIFICO_BCC)
		movimento.update({
			"transactionId": str(uuid.uuid4()), "status": stato, "madeOn": f"{giorno}T00:00:00Z", "amount": importo,
			"description": f"{descrizione} {self.id}", "account": {"uuid": self.conto.uuid},
		})
		movimento["extra"].update({"id": f"{giorno.replace('-', '')}-{numero}", "postingDate": giorno})
		return movimento

	def _movimenti_bcc(self):
		"""Importo (entrata meno uscita) e stato dei movimenti BCC del test, in ordine di arrivo."""
		return [
			(flt(m.deposit - m.withdrawal, 2), m.acube_status)
			for m in frappe.get_all(
				"Bank Transaction", filters={"description": ["like", f"%{self.id}%"]},
				fields=["deposit", "withdrawal", "acube_status"], order_by="creation",
			)
		]

	def test_bcc_in_attesa_poi_contabilizzato(self):
		"""La BCC rimanda il movimento contabilizzato con un codice nuovo: resta lo stesso, anche ai giri dopo."""
		giorno = "2031-11-20"  # ogni test un suo giorno: i codici BCC sono solo giorno e numero
		for numero, stato in ((0, "pending"), (0, "pending"), (1, "posted"), (1, "posted")):
			self._importa(self._bcc(giorno, numero, stato))
		self.assertEqual(self._movimenti_bcc(), [(766.04, "posted")])

	def test_bcc_due_bonifici_uguali_restano_due(self):
		"""Due bonifici uguali in attesa, anche con lo stesso codice (-0): entrano tutti e due e restano due."""
		giorno = "2031-11-21"
		self._importa(self._bcc(giorno, 0, "pending"), self._bcc(giorno, 0, "pending"))
		self.assertEqual(self._movimenti_bcc(), [(766.04, "pending"), (766.04, "pending")])
		for _giro in range(2):
			self._importa(self._bcc(giorno, 1, "posted"), self._bcc(giorno, 2, "posted"))
		self.assertEqual(self._movimenti_bcc(), [(766.04, "posted"), (766.04, "posted")])

	def test_bcc_contabilizzato_con_la_causale(self):
		"""Il 15/12/2026: la BCC contabilizza il bonifico aggiungendo la causale in coda alla descrizione. Resta lo stesso
		movimento, con la descrizione completa e un registro solo."""
		giorno = "2031-12-15"
		self._importa(self._bcc(giorno, 0, "pending", "-5000.00"))
		contabilizzato = self._bcc(giorno, 1, "posted", "-5000.00")
		contabilizzato["description"] += "Nuovo conto"
		for _giro in range(2):
			self._importa(contabilizzato)
		self.assertEqual(self._movimenti_bcc(), [(-5000.0, "posted")])
		self.assertTrue(frappe.db.exists("Bank Transaction", {"description": contabilizzato["description"]}))
		self.assertFalse(self._registro(contabilizzato["transactionId"]))

	def test_bcc_altro_bonifico_stesso_importo(self):
		"""Stesso giorno e importo ma un'altra descrizione: è un altro bonifico, quello in attesa resta in attesa."""
		giorno = "2031-12-16"
		self._importa(self._bcc(giorno, 0, "pending", descrizione="Bonifico ROSSI"))
		self._importa(self._bcc(giorno, 1, "posted", descrizione="Bonifico BIANCHI"))
		self.assertEqual(self._movimenti_bcc(), [(766.04, "pending"), (766.04, "posted")])

	def test_bcc_rinumerata_nella_giornata(self):
		"""Il 01/12/2026: il trasferimento entra primo nella giornata e la BCC rinumera gli altri. Ogni movimento resta il
		suo, anche contabilizzato con altri numeri, e ogni registro riceve solo copie del suo movimento."""
		giorno = "2031-12-01"
		bollo, incasso, trasferimento = ("-9.84", "Imposta di bollo"), ("218.87", "Bonifico PORTO"), ("42373.04", "Bonifico SOLEDE")
		self._importa(self._bcc(giorno, 0, "pending", *bollo), self._bcc(giorno, 1, "pending", *incasso))
		self._importa(self._bcc(giorno, 0, "pending", *trasferimento), self._bcc(giorno, 1, "pending", *bollo), self._bcc(giorno, 2, "pending", *incasso))
		self.assertEqual(self._movimenti_bcc(), [(-9.84, "pending"), (218.87, "pending"), (42373.04, "pending")])
		self._importa(self._bcc(giorno, 1, "posted", *trasferimento), self._bcc(giorno, 2, "posted", *bollo), self._bcc(giorno, 3, "posted", *incasso))
		self.assertEqual(self._movimenti_bcc(), [(-9.84, "posted"), (218.87, "posted"), (42373.04, "posted")])
		for bt in frappe.get_all("Bank Transaction", filters={"description": ["like", f"%{self.id}"]}, fields=["name", "description"]):
			registro = frappe.db.get_value("ACube Transaction Log", {"bank_transaction": bt.name})
			self.assertEqual({m["description"] for m in business_registry.movimenti_ricevuti(registro)}, {bt.description})

	def _contabilizzato(self, modello, **campi):
		"""La versione contabilizzata di `modello`: lo stesso `extra.id`, un `transactionId` nuovo."""
		movimento = self._movimento(modello)
		movimento.update({"transactionId": str(uuid.uuid4()), "status": "posted", **campi})
		return movimento

	def _registro(self, identificativo):
		return frappe.db.get_value(
			"ACube Transaction Log", {"acube_transaction_id": identificativo},
			["name", "transaction_status", "import_status", "error_message"], as_dict=True,
		)

	def test_revolut_in_attesa_poi_contabilizzato(self):
		self._importa(self._movimento(PAGAMENTO))
		self._importa(self._contabilizzato(PAGAMENTO))
		self.assertEqual(frappe.db.get_value("Bank Transaction", {"acube_transaction_id": self.id}, "acube_status"), "posted")
		self.assertEqual(self._registro(self.id).transaction_status, "posted")

	def test_contabilizzato_con_altro_importo_si_ferma(self):
		self._importa(self._movimento(PAGAMENTO))
		importati = self._importa(self._contabilizzato(PAGAMENTO, amount="-110.00"))
		self.assertEqual(importati[self.id].withdrawal, 108.55)
		self.assertEqual(frappe.db.get_value("Bank Transaction", {"acube_transaction_id": self.id}, "acube_status"), "pending")
		registro = self._registro(self.id)
		self.assertEqual(registro.import_status, "Failed")
		self.assertIn("Va controllato a mano", registro.error_message)

	def test_recupera_commissione_e_stato_dalle_ricezioni(self):
		"""Il registro di allora: pagamento in attesa, poi commissione e pagamento contabilizzato fra le copie."""
		self._importa(self._movimento(PAGAMENTO))
		registro = frappe.get_doc("ACube Transaction Log", self._registro(self.id).name)
		for copia in (self._movimento(COMMISSIONE), self._contabilizzato(PAGAMENTO)):
			registro.append("receptions", {"reception_date": frappe.utils.now(), "raw_data": json.dumps(copia)})
		registro.save(ignore_permissions=True)

		versioni_acube_recuperate.recupera(registro.name)
		versioni_acube_recuperate.recupera(registro.name)  # la seconda volta non aggiunge niente
		importati = self._importa()
		self.assertEqual(sorted(importati), [self.id, f"{self.id}:fee"])
		self.assertEqual(importati[f"{self.id}:fee"].withdrawal, 0.65)
		self.assertEqual(self._registro(f"{self.id}:fee").import_status, "Imported")
		self.assertEqual(frappe.db.get_value("Bank Transaction", {"acube_transaction_id": self.id}, "acube_status"), "posted")

	def test_revolut_due_pagamenti_uguali_restano_due(self):
		"""Con un codice vero il confronto per contenuto non si fa: due pagamenti uguali dello stesso giorno restano due."""
		secondo = self._movimento(PAGAMENTO)
		secondo["status"] = "posted"
		secondo["extra"]["id"] = f"{self.id}-2"
		self.assertEqual(len(self._importa(self._movimento(PAGAMENTO), secondo)), 2)

	def test_la_patch_lascia_stare_i_movimenti_annullati(self):
		vivo = frappe.get_doc("Bank Transaction", self._importa(self._movimento(PAGAMENTO))[self.id].name)
		vecchio = frappe.copy_doc(vivo)  # copia annullata di una prima importazione, con l'identificativo vecchio
		vecchio.acube_transaction_id = vecchio.transaction_id = vecchio.reference_number = PAGAMENTO["transactionId"]
		vecchio.insert().submit()
		vecchio.cancel()
		commissioni_revolut.execute()  # prima falliva: l'identificativo nuovo è già del movimento vivo
		self.assertEqual(frappe.db.get_value("Bank Transaction", vecchio.name, "acube_transaction_id"), PAGAMENTO["transactionId"])
		self.assertEqual(frappe.db.get_value("Bank Transaction", vivo.name, "acube_transaction_id"), self.id)

	def _regola(self, valore="fee for ", controllo="Starts With", **campi):
		"""Una regola di prova: una spesa bancaria a conto unico, salvo i `campi` che la cambiano."""
		frappe.get_doc({
			"doctype": "Bank Transaction Rule",
			"rule_name": f"Regola di prova {self.id}",
			"company": COMPANY,
			"transaction_type": "Withdrawal",
			"description_rules": [{"check": controllo, "value": valore}],
			"priority": -1,  # prima delle regole del sito
			"classify_as": "Bank Entry",
			"bank_entry_type": "Single Account",
			"account": self.revolut.spese,
			**campi,
		}).insert()

	def _movimento_diretto(self, descrizione, importo):
		"""Un movimento arrivato senza ACube (Revolut diretto, file della banca), ancora da abbinare."""
		bt = frappe.get_doc({
			"doctype": "Bank Transaction", "date": "2026-11-05", "bank_account": self.revolut.bank_account, "company": COMPANY,
			"currency": "EUR", "withdrawal": importo, "description": descrizione, "transaction_id": self.id, "status": "Pending",
		}).insert()
		bt.submit()
		return bt

	def test_spesa_registrata_dalla_regola(self):
		self._regola()
		importati = self._importa(self._movimento(PAGAMENTO), self._movimento(COMMISSIONE))

		spese_bancarie.registra(COMPANY)

		commissione = frappe.get_doc("Bank Transaction", importati[f"{self.id}:fee"].name)
		self.assertEqual(commissione.status, "Reconciled")
		scrittura = frappe.get_doc("Journal Entry", commissione.payment_entries[0].payment_entry)
		self.assertEqual(str(scrittura.posting_date), "2026-10-23")
		righe = {r.account: (r.debit, r.credit) for r in scrittura.accounts}
		self.assertEqual(righe[self.revolut.spese], (0.65, 0))
		self.assertEqual(righe[frappe.db.get_value("Bank Account", commissione.bank_account, "account")], (0, 0.65))
		# il pagamento non ricade nella regola: resta da abbinare
		self.assertEqual(frappe.db.get_value("Bank Transaction", importati[self.id].name, "status"), "Unreconciled")

	def test_spesa_non_registrata_non_si_riprova_ogni_ora(self):
		self._regola()
		commissione = self._importa(self._movimento(COMMISSIONE))[f"{self.id}:fee"].name
		# l'Error Log si scrive da sé, fuori dalla transazione del test: qui si guarda solo che venga chiesto
		with patch.object(spese_bancarie, "create_bank_entry_and_reconcile", side_effect=frappe.ValidationError("periodo chiuso")), \
				patch.object(frappe, "log_error") as errore:
			spese_bancarie.registra(COMPANY)
		self.assertEqual(frappe.db.get_value("Bank Transaction", commissione, ["status", "matched_transaction_rule"]), ("Unreconciled", None))
		self.assertIn(f"Movimento non registrato dalla regola: {commissione}", [c.kwargs["title"] for c in errore.call_args_list])

	def test_il_registro_copia_solo_i_cambiamenti(self):
		movimento = self._movimento(PAGAMENTO)
		for lettura, stato in (("2026-10-22T20:17:38Z", "pending"), ("2026-10-22T21:17:38Z", "pending"), ("2026-10-23T14:26:30Z", "posted")):
			self._importa({**movimento, "fetchedAt": lettura, "status": stato})
		registro = frappe.db.get_value("ACube Transaction Log", {"acube_transaction_id": self.id})
		# la seconda lettura è uguale alla prima (cambia solo fetchedAt): una copia sola, quella contabilizzata
		copie = frappe.get_all("ACube Transaction Reception", filters={"parent": registro}, pluck="raw_data")
		self.assertEqual([json.loads(c)["status"] for c in copie], ["posted"])

	def test_regola_anche_sui_movimenti_non_acube(self):
		self._regola(f"plan fee {self.id}", "Contains")
		bt = self._movimento_diretto(f"Company plan fee {self.id}", 10)
		spese_bancarie.registra(COMPANY)
		bt.reload()
		self.assertEqual(bt.status, "Reconciled")
		self.assertEqual(str(frappe.db.get_value("Journal Entry", bt.payment_entries[0].payment_entry, "posting_date")), "2026-11-05")  # la data del movimento

	def test_acconto_al_fornitore_dalla_regola(self):
		"""L'addebito della carta di un fornitore che fattura dopo (le inserzioni di Meta): un pagamento non allocato."""
		fornitore = frappe.get_doc({
			"doctype": "Supplier", "supplier_name": f"Inserzioni di prova {self.id}", "country": "Ireland",
			"supplier_group": frappe.db.get_value("Supplier Group", {"is_group": 0}),
		}).insert().name
		debiti = frappe.get_cached_value("Company", COMPANY, "default_payable_account")
		self._regola(f"facebk {self.id}", "Contains", classify_as="Payment Entry", party_type="Supplier", party=fornitore, account=debiti)
		bt = self._movimento_diretto(f"Facebk {self.id}", 2.03)
		spese_bancarie.registra(COMPANY)
		bt.reload()
		self.assertEqual(bt.status, "Reconciled")
		pagamento = frappe.get_doc("Payment Entry", bt.payment_entries[0].payment_entry)
		self.assertEqual(
			(pagamento.payment_type, pagamento.party, pagamento.paid_to, pagamento.unallocated_amount, str(pagamento.posting_date), pagamento.docstatus),
			("Pay", fornitore, debiti, 2.03, "2026-11-05", 1),
		)
