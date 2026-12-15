"""Dati di prova dei collegamenti bancari: conto Revolut, conto Qonto, conto spese e impostazioni ACube della società, creati dal test
stesso (nessun dato vero richiesto). Idempotenti: i test fanno rollback e possono richiamarle."""

from unittest.mock import MagicMock

import frappe

COMPANY = "Solede SRL"
BANCA = "Revolut Ltd"
IBAN = "LT903250000000000001"
BANCA_QONTO = "Qonto di prova"
CONTO_QONTO = "conto-qonto-di-prova"
IBAN_QONTO = "LT633250000000000002"
ACUBE_UUID = "acube-conto-di-prova"


def _conto(company, nome, **filtri):
	"""Conto di prova nello stesso gruppo di un conto esistente della società (`filtri`), qualunque sia il piano dei conti."""
	esistente = frappe.db.get_value("Account", {"company": company, "account_name": nome})
	if esistente:
		return esistente
	modello = frappe.db.get_value("Account", {"company": company, "is_group": 0, **filtri}, ["parent_account", "account_type"], as_dict=True)
	if not modello:
		frappe.throw(f"La società {company} non ha un conto {filtri} accanto a cui creare «{nome}»")
	return frappe.get_doc({
		"doctype": "Account", "account_name": nome, "company": company, "parent_account": modello.parent_account,
		"account_type": modello.account_type, "account_currency": "EUR",
	}).insert(ignore_permissions=True).name


def _conto_bancario(company, banca, nome, iban):
	"""Conto aziendale in quella banca, con IBAN e conto delle spese bancarie."""
	if not frappe.db.exists("Bank", banca):
		frappe.get_doc({"doctype": "Bank", "bank_name": banca}).insert(ignore_permissions=True)
	account = _conto(company, nome, account_type="Bank")
	spese = _conto(company, "Spese bancarie di prova", root_type="Expense", account_type="")
	bank_account = frappe.db.get_value("Bank Account", {"account": account})
	if not bank_account:
		bank_account = frappe.get_doc({
			"doctype": "Bank Account", "account_name": nome, "bank": banca, "company": company,
			"is_company_account": 1, "account": account, "iban": iban,
		}).insert(ignore_permissions=True).name
	return frappe._dict(bank_account=bank_account, account=account, spese=spese, iban=iban, bank=banca)


def conto_revolut(company=COMPANY):
	return _conto_bancario(company, BANCA, "Revolut EUR di prova", IBAN)


def conto_qonto(company=COMPANY):
	"""Conto Qonto aziendale, già mappato sul conto `CONTO_QONTO` della banca."""
	conto = _conto_bancario(company, BANCA_QONTO, "Qonto di prova", IBAN_QONTO)
	frappe.db.set_value("Bank Account", conto.bank_account, "qonto_account_id", CONTO_QONTO)
	return conto


def risposta(dati, stato=200):
	"""Una risposta HTTP finta di una banca: `dati` None = senza contenuto."""
	return MagicMock(status_code=stato, content=b"x" if dati is not None else b"", text=str(dati), json=MagicMock(return_value=dati))


def collegamento_qonto(**campi):
	"""La Qonto Connection del conto di `conto_qonto`, collegata e con una chiave d'accesso valida un'ora. Rifatta a ogni
	chiamata: i test di una classe condividono la transazione e uno non deve vedere i cambi dell'altro. È la sola attiva:
	un collegamento vero presente sul sito non deve entrare nei test."""
	frappe.delete_doc("Qonto Connection", BANCA_QONTO, force=True, ignore_missing=True)
	frappe.db.set_value("Qonto Connection", {"is_active": 1}, "is_active", 0)
	return frappe.get_doc({
		"doctype": "Qonto Connection", "bank": BANCA_QONTO, "client_id": "applicazione", "client_secret": "segreto",
		"redirect_uri": "https://erp.example.com/ritorno", "connection_status": "Connected", "cutover_date": "2026-12-01",
		"refresh_token": "rinnovo-1", "access_token": "accesso-1", "access_token_scade": frappe.utils.add_to_date(None, hours=1), **campi,
	}).insert(ignore_permissions=True)


def acube(conto, company=COMPANY):
	"""Il conto di `conto_revolut` abilitato nelle impostazioni ACube della società (create se mancano): la riga del conto."""
	if frappe.db.exists("OpenBanking Settings", company):
		settings = frappe.get_doc("OpenBanking Settings", company)
	else:
		settings = frappe.get_doc({
			"doctype": "OpenBanking Settings", "company": company, "api_url": "https://acube.example.com",
			"openbanking_api_url": "https://ob.acube.example.com", "callback_base_url": "https://erp.example.com",
			"webhook_base_url": "https://erp.example.com", "email": "prova@example.com", "password": "prova",
			"payment_mode_of_payment": frappe.db.get_value("Mode of Payment", {}, "name"),
		})
	riga = next((r for r in settings.accounts if r.uuid == ACUBE_UUID), None)
	if not riga:
		riga = settings.append("accounts", {"uuid": ACUBE_UUID, "iban": conto.iban, "enabled": 1})
		settings.save(ignore_permissions=True)
	return riga
