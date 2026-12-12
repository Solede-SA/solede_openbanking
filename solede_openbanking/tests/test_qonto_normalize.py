"""Da movimento di Qonto a voce comune dei movimenti: segno, giorno all'ora italiana, valuta originale, controparte."""

from frappe.tests import IntegrationTestCase

from solede_openbanking.api.qonto import normalize_qonto_tx


def _tx(**campi):
	return {
		"id": "7b7a5ed6-3903-4782-889d-b4f64bd7bef9", "transaction_id": "solede-1-transaction-12", "amount": 120.5, "side": "debit",
		"operation_type": "transfer", "currency": "EUR", "local_amount": 120.5, "local_currency": "EUR", "label": "GLS Enterprise",
		"clean_counterparty_name": "GLS Enterprise Srl", "settled_at": "2026-12-10T09:15:00.000Z", "status": "completed",
		"reference": "Fattura 12", **campi,
	}


class TestNormalizzaQonto(IntegrationTestCase):
	def test_bonifico_in_uscita(self):
		voce = normalize_qonto_tx(_tx(transfer={"counterparty_account_number": "IT60X0542811101000000123456", "counterparty_account_number_format": "IBAN"}))
		self.assertEqual((voce["withdrawal"], voce["deposit"], voce["included_fee"]), (120.5, 0.0, 0.0))
		self.assertEqual((voce["date"], voce["transaction_id"], voce["currency"]), ("2026-12-10", "7b7a5ed6-3903-4782-889d-b4f64bd7bef9", "EUR"))
		self.assertEqual((voce["description"], voce["payer"], voce["transaction_type"]), ("GLS Enterprise Fattura 12", "GLS Enterprise Srl", "transfer"))
		self.assertEqual((voce["solede_beneficiary_iban"], voce["solede_orig_currency"], voce["solede_orig_amount"]), ("IT60X0542811101000000123456", None, 0.0))

	def test_incasso(self):
		voce = normalize_qonto_tx(_tx(side="credit", operation_type="income", reference=None, clean_counterparty_name=None))
		self.assertEqual((voce["deposit"], voce["withdrawal"], voce["description"], voce["payer"]), (120.5, 0.0, "GLS Enterprise", "GLS Enterprise"))

	def test_il_giorno_e_quello_italiano(self):
		# Regolato alle 23:30 del 10 in tempo universale: in Italia è già l'11
		self.assertEqual(normalize_qonto_tx(_tx(settled_at="2026-12-10T23:30:00.000Z"))["date"], "2026-12-11")

	def test_carta_in_valuta(self):
		voce = normalize_qonto_tx(_tx(operation_type="card", amount=92.31, local_amount=100.0, local_currency="USD"))
		self.assertEqual((voce["withdrawal"], voce["currency"], voce["solede_orig_currency"], voce["solede_orig_amount"]), (92.31, "EUR", "USD", 100.0))

	def test_conto_non_iban_non_e_un_iban(self):
		voce = normalize_qonto_tx(_tx(transfer={"counterparty_account_number": "12345678", "counterparty_account_number_format": "ACCOUNT_NUMBER"}))
		self.assertIsNone(voce["solede_beneficiary_iban"])
