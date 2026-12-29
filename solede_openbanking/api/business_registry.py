# Copyright (c) 2024-2025, Solede SA and contributors
# For license information, please see license.txt
# License: GNU Affero General Public License v3 or later (AGPLv3+)
# See https://www.gnu.org/licenses/agpl-3.0.html

import json
import re
from datetime import datetime

import frappe
from frappe import _
from frappe.utils import flt
from frappe.utils.caching import request_cache

from solede_openbanking.api.client import ACubeAPIClient
from solede_openbanking.solede_openbanking.parsers.base import movement


def format_currency(amount, currency="EUR"):
	"""
	Formatta un importo come valuta in formato italiano.

	Args:
	    amount: Importo da formattare (numero o stringa)
	    currency: Codice valuta (default: EUR)

	Returns:
	    Stringa formattata (es. "1.234,56 EUR")
	"""
	if amount is None:
		return "N/A"

	try:
		amount_float = float(amount)
		# Formato italiano: 1.234,56 €
		formatted = f"{amount_float:,.2f} {currency}".replace(",", "X").replace(".", ",").replace("X", ".")
		return formatted
	except (ValueError, TypeError):
		return str(amount)


def parse_iso_datetime(iso_string):
	"""
	Converte una stringa datetime ISO 8601 (con Z) in formato MySQL.

	Args:
	    iso_string: Stringa in formato ISO 8601 (es. "2026-01-11T14:51:05Z")

	Returns:
	    Stringa in formato MySQL (es. "2026-01-11 14:51:05")
	"""
	if not iso_string:
		return None

	try:
		# Rimuovi la Z e converti in datetime
		dt = datetime.fromisoformat(iso_string.replace("Z", "+00:00"))
		# Restituisci nel formato MySQL
		return dt.strftime("%Y-%m-%d %H:%M:%S")
	except Exception as e:
		frappe.log_error(f"Error parsing datetime: {iso_string}, Error: {e!s}", "DateTime Parse Error")
		return None


def format_datetime_display(iso_string):
	"""
	Converte una stringa datetime ISO 8601 in formato leggibile usando frappe.utils.

	Args:
	    iso_string: Stringa in formato ISO 8601 (es. "2026-01-11T14:51:05Z")

	Returns:
	    Stringa formattata secondo le impostazioni dell'utente
	"""
	if not iso_string:
		return "N/A"

	try:
		# Converte in formato MySQL usando la funzione esistente
		mysql_datetime = parse_iso_datetime(iso_string)
		if not mysql_datetime:
			return "N/A"

		# Usa frappe.utils.format_datetime per formattare secondo le preferenze dell'utente
		return frappe.utils.format_datetime(mysql_datetime)
	except Exception as e:
		frappe.log_error(f"Error formatting datetime: {iso_string}, Error: {e!s}", "DateTime Format Error")
		return "N/A"


def validate_password(password):
	"""
	Valida che la password rispetti i requisiti:
	- Almeno 1 carattere maiuscolo
	- Almeno 1 carattere minuscolo
	- Almeno 1 numero
	- Almeno 1 carattere speciale (!@#$%^&*()_+-=[]{}|;:,.<>?)
	"""
	pattern = r"^(?=.*[A-Z])(?=.*[a-z])(?=.*[0-9])(?=.*[!@#$%^&*()_+\-=\[\]{}|;:,.<>?])"

	if not re.search(pattern, password):
		frappe.throw(
			_(
				"Password must contain at least 1 uppercase letter, 1 lowercase letter, 1 number, and 1 special character"
			)
		)

	return True


@frappe.whitelist()
def create_business_registry(company: str, business_email: str):
	"""
	Crea un nuovo Business Registry per l'azienda specificata.
	Nota: questa operazione comporta un addebito.

	Args:
	    company: Nome della company
	    business_email: Email per il Business Registry (riceverà alert e notifiche)
	"""
	frappe.has_permission("OpenBanking Settings", "write", doc=company, throw=True)
	client = ACubeAPIClient(company)

	if not client.company_doc.company_name:
		frappe.throw(_("Company name not found in Company {0}").format(company))

	if not business_email:
		frappe.throw(_("Business email is required"))

	# Prepara il payload per creare il Business Registry
	payload = {
		"fiscalId": client.fiscal_id,
		"businessName": client.company_doc.company_name,
		"email": business_email,
		"emailAlerts": True,
		"locale": "it",
		"country": "IT",
		"enabled": True,
	}

	# Effettua la richiesta
	response_data = client.post(
		"business-registry", "Create Business Registry", payload=payload, expected_status_codes=[201]
	)

	# Segna il Business Registry come creato
	client.settings.business_registry_created = 1
	client.settings.save(ignore_permissions=True)
	frappe.db.commit()

	print("DEBUG - Business Registry marked as created")

	return {"success": True, "message": _("Business Registry created successfully"), "data": response_data}


@frappe.whitelist()
def get_business_registry_info(company: str):
	"""
	Recupera le informazioni del Business Registry per l'azienda specificata.

	Args:
	    company: Nome della company
	"""
	frappe.has_permission("OpenBanking Settings", "read", doc=company, throw=True)
	client = ACubeAPIClient(company)

	try:
		response_data = client.get(f"business-registry/{client.fiscal_id}", "Get Business Registry Info")

		return {"success": True, "data": response_data}
	except Exception as e:
		if "404" in str(e):
			frappe.throw(_("Business Registry not found. Please create it first."))
		raise


@frappe.whitelist()
def start_connect_request(
	company: str,
	return_url: str | None = None,
	bank_manager_email: str | None = None,
	days: int = 180,
	test_mode: int = 0,
):
	"""
	Avvia il processo di connessione bancaria per il Business Registry.
	Restituisce un URL dove l'utente può selezionare la banca e autorizzare l'accesso.

	Args:
	    company: Nome della company
	    return_url: URL opzionale dove tornare dopo la connessione
	    bank_manager_email: Email opzionale del manager che gestisce la connessione
	    days: Numero di giorni per il consenso (1-180, default 180)
	    test_mode: Se 1, usa banca fake per test (country code XF)
	"""
	frappe.has_permission("OpenBanking Settings", "write", doc=company, throw=True)
	client = ACubeAPIClient(company)

	# Determina il country code in base al test_mode
	# XF = Fake bank per test (solo in sandbox)
	# IT = Banche reali italiane
	country_code = "XF" if int(test_mode) == 1 else "IT"

	# Prepara il payload
	payload = {"locale": "it", "country": country_code, "days": int(days)}

	# Aggiungi parametri opzionali se forniti
	if return_url:
		payload["returnUrl"] = return_url
	if bank_manager_email:
		payload["bankManagerEmail"] = bank_manager_email

	response_data = client.post(
		f"business-registry/{client.fiscal_id}/connect",
		"Start Connect Request",
		payload=payload,
		expected_status_codes=[201],
	)

	connect_url = response_data.get("connectUrl")
	if not connect_url:
		frappe.throw(_("Connect URL not found in response"))

	return {"success": True, "connect_url": connect_url, "message": _("Connect request created successfully")}


def _conti_collegati(client):
	return client.get(f"business-registry/{client.fiscal_id}/accounts", "Get Accounts")


@request_cache
def _conti_della_societa(company):
	return _conti_collegati(ACubeAPIClient(company))


def saldo_conto(company, iban, valuta):
	"""Il saldo vero di un conto, in sola lettura: `get_accounts` invece riscrive le impostazioni. Con più conti della
	stessa banca una chiamata sola, e sullo stesso IBAN ogni valuta ha il suo saldo."""
	for conto in _conti_della_societa(company):
		if conto.get("iban") == iban and conto.get("currencyCode") == valuta:
			return flt(conto.get("balance"))
	frappe.throw(_("Il conto {0} in {1} non è fra quelli collegati.").format(iban, valuta))


@frappe.whitelist()
def get_accounts(company: str):
	"""
	Recupera tutti gli account bancari autorizzati per il Business Registry.
	Aggiorna la child table degli account nel documento OpenBanking Settings.

	Args:
	    company: Nome della company
	"""
	frappe.has_permission("Bank Account", "read", throw=True)
	frappe.has_permission("Company", "read", doc=company, throw=True)
	client = ACubeAPIClient(company)

	try:
		accounts_data = _conti_collegati(client)

		# Mappa account esistenti per uuid
		existing_by_uuid = {acc.uuid: acc for acc in client.settings.accounts}
		api_uuids = set()

		for account in accounts_data:
			uuid = account.get("uuid")
			api_uuids.add(uuid)

			values = {
				"iban": account.get("iban"),
				"bank_display": account.get("providerName"),
				"balance_display": format_currency(
					account.get("balance"), account.get("currencyCode", "EUR")
				),
				"consent_expires_display": format_datetime_display(account.get("consentExpiresAt")),
				"enabled": 1 if account.get("enabled") else 0,
				"raw_data": json.dumps(account, indent=2),
			}

			if uuid in existing_by_uuid:
				# Aggiorna solo i campi che cambiano, senza toccare il parent
				frappe.db.set_value("OpenBanking Account", existing_by_uuid[uuid].name, values)
			else:
				# Nuovo account: inserisci nella child table
				doc = frappe.new_doc("OpenBanking Account")
				doc.update(values)
				doc.uuid = uuid
				doc.parent = client.settings.name
				doc.parenttype = "OpenBanking Settings"
				doc.parentfield = "accounts"
				doc.idx = len(existing_by_uuid) + 1
				doc.insert(ignore_permissions=True)

		# Rimuovi account non più presenti nell'API
		for uuid, acc in existing_by_uuid.items():
			if uuid not in api_uuids:
				frappe.delete_doc("OpenBanking Account", acc.name, ignore_permissions=True)

		frappe.db.commit()

		return {
			"success": True,
			"message": _("Retrieved {0} accounts").format(len(accounts_data)),
			"count": len(accounts_data),
		}
	except Exception as e:
		if "404" in str(e):
			frappe.throw(_("No accounts found. Please connect a bank account first."))
		raise


def _verifica_conto(company, uuid):
	"""Il permesso si chiede sulla società: il conto deve essere fra quelli salvati nelle sue impostazioni, altrimenti
	con l'identificativo di un conto altrui si agirebbe su quello."""
	if not frappe.db.exists("OpenBanking Account", {"parenttype": "OpenBanking Settings", "parent": company, "uuid": uuid}):
		raise frappe.PermissionError


@frappe.whitelist()
def toggle_account(company: str, uuid: str, enabled: int):
	"""
	Abilita o disabilita un account bancario.
	Disabilitare un account cancella anche il saldo, i dati extra e le transazioni.

	Args:
	    company: Nome della company
	    uuid: UUID dell'account da abilitare/disabilitare
	    enabled: 1 per abilitare, 0 per disabilitare
	"""
	frappe.has_permission("OpenBanking Settings", "write", doc=company, throw=True)
	_verifica_conto(company, uuid)
	client = ACubeAPIClient(company)

	payload = {"enabled": bool(int(enabled))}

	response_data = client.put(f"accounts/{uuid}", "Toggle Account", payload=payload)

	# Aggiorna direttamente il campo enabled nella child table usando db.set_value
	# Questo evita conflitti di concorrenza quando si abilitano/disabilitano più account rapidamente
	for account in client.settings.accounts:
		if account.uuid == uuid:
			frappe.db.set_value("OpenBanking Account", account.name, "enabled", int(enabled))
			break

	frappe.db.commit()

	action = "enabled" if int(enabled) == 1 else "disabled"
	return {"success": True, "message": _("Account {0} successfully").format(action), "data": response_data}


@frappe.whitelist()
def delete_account(company: str, uuid: str):
	"""
	Elimina un account bancario e tutti gli account associati alla stessa connessione bancaria.
	Tutti gli account devono essere disabilitati e non avere pagamenti collegati.

	Args:
	    company: Nome della company
	    uuid: UUID dell'account da eliminare
	"""
	frappe.has_permission("OpenBanking Settings", "write", doc=company, throw=True)
	_verifica_conto(company, uuid)
	client = ACubeAPIClient(company)

	response_data = client.delete(f"accounts/{uuid}", "Delete Account", expected_status_codes=[202])

	removed_accounts = response_data.get("removedAccounts", [])

	# Rimuovi gli account dalla child table
	accounts_to_keep = []
	for account in client.settings.accounts:
		if account.uuid not in removed_accounts:
			accounts_to_keep.append(account)

	client.settings.accounts = []
	for account in accounts_to_keep:
		client.settings.append("accounts", account.as_dict())

	client.settings.save(ignore_permissions=True)
	frappe.db.commit()

	return {
		"success": True,
		"message": _("Account deleted successfully. {0} account(s) removed.").format(len(removed_accounts)),
		"removed_accounts": removed_accounts,
	}


@frappe.whitelist()
def reconnect_account(company: str, account_uuid: str):
	"""
	Avvia il processo di rinnovo del consenso per un account bancario.
	Restituisce un URL dove l'utente può ri-autorizzare l'accesso.
	Nota: rinnovando un account si rinnovano tutti gli account della stessa banca.

	Args:
	    company: Nome della company
	    account_uuid: UUID dell'account da riconnettere

	Returns:
	    dict: {"success": True, "reconnect_url": "..."}
	"""
	frappe.has_permission("OpenBanking Settings", "write", doc=company, throw=True)
	_verifica_conto(company, account_uuid)
	client = ACubeAPIClient(company)

	response_data = client.get(f"accounts/{account_uuid}/reconnect", "Reconnect Account")

	reconnect_url = response_data.get("reconnectUrl")
	if not reconnect_url:
		frappe.throw(_("Reconnect URL not found in response"))

	return {
		"success": True,
		"reconnect_url": reconnect_url,
		"message": _("Reconnect request created successfully"),
	}


@frappe.whitelist()
def get_transactions(
	company: str,
	account_uuid: str | None = None,
	from_date: str | None = None,
	to_date: str | None = None,
	page: int = 1,
	items_per_page: int = 30,
):
	"""
	Recupera le transazioni bancarie dal Business Registry ACube.
	Se non specificato, recupera le transazioni del mese corrente.

	Args:
		company: Nome della company
		account_uuid: UUID account specifico (opzionale, se None prende tutti gli account abilitati)
		from_date: Data inizio (formato YYYY-MM-DD)
		to_date: Data fine (formato YYYY-MM-DD)
		page: Numero pagina (default 1)
		items_per_page: Items per pagina (default 30, max 100)

	Returns:
		dict: {
			"success": True,
			"transactions": [...],
			"total": count,
			"page": page,
			"items_per_page": items_per_page
		}
	"""
	frappe.has_permission("Bank Transaction", "read", throw=True)
	frappe.has_permission("Company", "read", doc=company, throw=True)
	if account_uuid:
		_verifica_conto(company, account_uuid)
	client = ACubeAPIClient(company)

	# Prepara i parametri query
	params = {
		"page": page,
		"itemsPerPage": min(int(items_per_page), 100),  # Max 100
	}

	# Aggiungi filtro account se specificato
	if account_uuid:
		params["account.uuid"] = account_uuid

	# Aggiungi filtri data se specificati
	if from_date:
		params["madeOn[after]"] = from_date
	if to_date:
		params["madeOn[before]"] = to_date

	try:
		transactions_data = client.get(
			f"business-registry/{client.fiscal_id}/transactions", "Get Transactions", params=params
		)

		return {
			"success": True,
			"transactions": transactions_data,
			"total": len(transactions_data),
			"page": page,
			"items_per_page": items_per_page,
		}
	except Exception as e:
		if "404" in str(e):
			# Nessuna transazione trovata
			return {
				"success": True,
				"transactions": [],
				"total": 0,
				"page": page,
				"items_per_page": items_per_page,
			}
		raise


COMMISSIONE_REVOLUT = "Fee for "
SUFFISSO_COMMISSIONE = ":fee"


def extract_unique_transaction_id(transaction_data):
	"""Il codice del movimento per il registro e il Bank Transaction.
	Revolut: l'identificativo della banca (`extra.id`), stabile mentre il movimento passa da in attesa a contabilizzato
	(`transactionId` invece cambia a ogni lettura). Revolut manda il pagamento in un'altra valuta e la sua commissione di
	cambio con lo stesso `extra.id`: la commissione (senza tipo, «Fee for …») prende il suffisso, altrimenti il secondo
	dei due verrebbe scartato come doppione.
	BCC: `extra.id` è solo la posizione nel giorno (`codice_del_giorno`), quindi il codice è il `transactionId` di quella
	lettura e serve solo a dare un nome al registro e al movimento nuovi; il movimento si riconosce dal contenuto
	(`movimento_bcc`)."""
	extra = transaction_data.get("extra") or {}
	unique_id = extra.get("id")
	if not unique_id:
		frappe.throw(_("Movimento {0} senza identificativo della banca (extra.id).").format(transaction_data.get("transactionId")))
	if codice_del_giorno(transaction_data):
		if not transaction_data.get("transactionId"):
			frappe.throw(_("Movimento BCC {0} senza codice di lettura (transactionId).").format(unique_id))
		return transaction_data["transactionId"]
	if not extra.get("type") and (transaction_data.get("description") or "").startswith(COMMISSIONE_REVOLUT):
		return unique_id + SUFFISSO_COMMISSIONE
	return unique_id


def versione(transaction_data):
	"""Il movimento senza `fetchedAt`, l'ora in cui ACube ha letto la banca, che cambia a ogni lettura anche quando il
	movimento è lo stesso: due ricezioni con la stessa versione sono la stessa cosa."""
	return json.dumps({chiave: valore for chiave, valore in transaction_data.items() if chiave != "fetchedAt"}, sort_keys=True)


def movimenti_ricevuti(log_name):
	"""I movimenti nel registro, nell'ordine di arrivo: quello della prima ricezione e quelli delle copie."""
	return [
		json.loads(dati)
		for dati in [
			frappe.db.get_value("ACube Transaction Log", log_name, "raw_data"),
			*frappe.get_all(
				"ACube Transaction Reception", filters={"parent": log_name, "parenttype": "ACube Transaction Log"},
				pluck="raw_data", order_by="idx asc",
			),
		]
	]


def versioni_salvate(log_name):
	"""Le versioni già nel registro."""
	return {versione(movimento) for movimento in movimenti_ricevuti(log_name)}


def giorno_di_addebito(transaction_data):
	"""Il giorno in cui il conto cambia (`extra.postingDate`); `madeOn` è la valuta, che per la BCC può essere prima."""
	giorno = (transaction_data.get("extra") or {}).get("postingDate")
	if not giorno:
		frappe.throw(_("Movimento {0} senza giorno di addebito (extra.postingDate).").format(transaction_data.get("transactionId")))
	return giorno


def addebito_del_movimento(bt):
	"""Il giorno di addebito di un Bank Transaction già importato: per ACube sta in `acube_booking_date` (la data è la
	valuta), per le altre fonti (Revolut diretto: il giorno in cui il movimento è completato, o in cui è stato fatto
	finché è in sospeso) è la data stessa."""
	if bt.api_source != "ACube":
		return bt.date
	if not bt.acube_booking_date:
		frappe.throw(_("Movimento {0} senza giorno di addebito.").format(bt.name))
	return bt.acube_booking_date


def importo_e_descrizione(transaction_data):
	"""Entrata, uscita e descrizione del Bank Transaction, come le scrive l'importazione."""
	return {**movement(float(transaction_data.get("amount", 0))), "description": transaction_data.get("description", "")[:140]}


def stessa_descrizione(in_attesa, contabilizzata):
	"""Vero se è lo stesso movimento prima e dopo la contabilizzazione: la banca può aggiungere la causale in coda (BCC, il
	15/12/2026: «… BEN Solede srl» è diventato «… BEN Solede srlNuovo conto»)."""
	return contabilizzata.startswith(in_attesa)


def codice_del_giorno(transaction_data):
	"""Vero se `extra.id` è solo il giorno di addebito e un numero, come per la BCC (20261120-1): un codice che dice la
	posizione del movimento nel giorno, non quale movimento è."""
	giorno = giorno_di_addebito(transaction_data).replace("-", "")
	return re.fullmatch(rf"{giorno}-\d+", transaction_data["extra"]["id"]) is not None


def movimento_bcc(transaction_data, bank_account, presi):
	"""Il Bank Transaction già importato di un movimento BCC, o None. Il codice BCC è la posizione nel giorno e cambia
	quando ne entra uno nuovo (il 01/12/2026 il trasferimento da Revolut ha preso il codice del bollo ed è stato
	scartato) e quando il movimento è contabilizzato: si riconosce da conto, giorno di addebito, importo e descrizione,
	in qualunque stato; se è contabilizzato e nessuno è identico, quello in attesa con la `stessa_descrizione`. Gli
	annullati non contano; `presi` sono quelli già assegnati in questa lettura, così due bonifici uguali dello stesso
	giorno restano due. Mai con i codici veri (Revolut): unirebbe due pagamenti uguali."""
	importo = importo_e_descrizione(transaction_data)
	descrizione = importo.pop("description")
	filtri = {
		"bank_account": bank_account,
		"api_source": "ACube",
		"docstatus": 1,
		"acube_booking_date": giorno_di_addebito(transaction_data),
		"name": ["not in", presi],
		**importo,
	}
	identico = frappe.db.get_value("Bank Transaction", {**filtri, "description": descrizione}, "name", order_by="creation")
	if identico or transaction_data.get("status") != "posted":
		return identico
	in_attesa = frappe.get_all(
		"Bank Transaction", filters={**filtri, "acube_status": "pending"}, fields=["name", "description"], order_by="creation",
	)
	return next((bt.name for bt in in_attesa if stessa_descrizione(bt.description, descrizione)), None)


def gia_importato(transaction_data, bank_account, presi):
	"""(Bank Transaction, registro) del movimento già arrivato, None per quello che manca. Revolut: il registro col suo
	codice, il movimento legato al registro o con lo stesso codice. BCC: il movimento dal contenuto (`movimento_bcc`) e
	il registro legato a lui, così le copie ricevute vanno nel registro giusto."""
	if codice_del_giorno(transaction_data):
		movimento = movimento_bcc(transaction_data, bank_account, presi)
		registro = frappe.db.get_value("ACube Transaction Log", {"bank_transaction": movimento}) if movimento else None
		return movimento, registro
	unique_id = extract_unique_transaction_id(transaction_data)
	registro = frappe.db.exists("ACube Transaction Log", {"acube_transaction_id": unique_id})
	movimento = (registro and frappe.db.get_value("ACube Transaction Log", registro, "bank_transaction")) or frappe.db.exists(
		"Bank Transaction", {"acube_transaction_id": unique_id}
	)
	return movimento, registro


def contabilizza(bank_transaction, transaction_data, transaction_log):
	"""La versione contabilizzata di un movimento confermato ancora in attesa (Revolut: lo stesso codice; BCC: lo stesso
	contenuto, `movimento_bcc`): il movimento e il registro passano a contabilizzato e il movimento prende la descrizione
	completa. Se la banca lo ha contabilizzato con un altro importo o senza la `stessa_descrizione` si ferma con l'errore e
	il movimento resta com'è: va guardato, non corretto da solo."""
	if transaction_data.get("status") != "posted":
		return
	bt = frappe.db.get_value(
		"Bank Transaction", bank_transaction, ["docstatus", "acube_status", "deposit", "withdrawal", "description"], as_dict=True,
	)
	if bt.docstatus != 1 or bt.acube_status != "pending":
		return
	nuovo = importo_e_descrizione(transaction_data)
	stesso_importo = (flt(bt.deposit, 2), flt(bt.withdrawal, 2)) == (flt(nuovo["deposit"], 2), flt(nuovo["withdrawal"], 2))
	if not stesso_importo or not stessa_descrizione(bt.description, nuovo["description"]):
		frappe.throw(
			_("Movimento {0}: la banca lo ha contabilizzato come «{1}» di {2}, qui è «{3}» di {4}. Va controllato a mano.").format(
				bank_transaction, nuovo["description"], flt(nuovo["deposit"] or nuovo["withdrawal"], 2), bt.description, flt(bt.deposit or bt.withdrawal, 2),
			)
		)
	frappe.db.set_value("Bank Transaction", bank_transaction, {"acube_status": "posted", "description": nuovo["description"]})
	frappe.db.set_value("ACube Transaction Log", transaction_log, "transaction_status", "posted")


def parse_date(date_string):
	"""
	Converte una stringa data in formato MySQL date.

	Args:
		date_string: Stringa data (formato YYYY-MM-DD o ISO)

	Returns:
		Stringa in formato YYYY-MM-DD o None
	"""
	if not date_string:
		return None

	try:
		# Se è già in formato YYYY-MM-DD
		if len(date_string) == 10:
			return date_string
		# Se è ISO datetime, prendi solo la data
		dt = datetime.fromisoformat(date_string.replace("Z", "+00:00"))
		return dt.strftime("%Y-%m-%d")
	except Exception as e:
		frappe.log_error(f"Error parsing date: {date_string}, Error: {e!s}", "Date Parse Error")
		return None


@frappe.whitelist()
def import_transactions(
	company: str, account_uuid: str | None = None, from_date: str | None = None, to_date: str | None = None
):
	"""
	Importa le transazioni da ACube API in Bank Transaction.
	Crea anche log entries in ACube Transaction Log.

	Args:
		company: Nome della company
		account_uuid: UUID account specifico (opzionale)
		from_date: Data inizio (formato YYYY-MM-DD)
		to_date: Data fine (formato YYYY-MM-DD)

	Returns:
		dict: {
			"success": True,
			"imported": count,
			"skipped": count,
			"failed": count,
			"message": "..."
		}
	"""
	frappe.has_permission("Bank Transaction", "create", throw=True)
	frappe.has_permission("Company", "read", doc=company, throw=True)
	imported_count = 0
	skipped_count = 0
	failed_count = 0

	# Contatori dettagliati per i skip
	skip_reasons = {"already_imported": 0, "currency_not_found": 0, "currency_mismatch": 0}

	# Ottieni le impostazioni
	settings = frappe.get_doc("OpenBanking Settings", company)

	# Se non specificato account_uuid, prendi tutti gli account abilitati
	account_uuids = []
	if account_uuid:
		account_uuids = [account_uuid]
	else:
		# Prendi tutti gli account abilitati
		for account in settings.accounts:
			if account.enabled:
				account_uuids.append(account.uuid)

	if not account_uuids:
		frappe.throw(_("No enabled accounts found. Please enable at least one account."))

	print(f"DEBUG - Importing transactions for {len(account_uuids)} account(s)")

	# Per ogni account, recupera e importa le transazioni
	for acc_uuid in account_uuids:
		try:
			# Recupera transazioni per questo account
			result = get_transactions(
				company=company,
				account_uuid=acc_uuid,
				from_date=from_date,
				to_date=to_date,
				page=1,
				items_per_page=100,
			)

			if not result.get("success"):
				failed_count += len(account_uuids)
				continue

			transactions = result.get("transactions", [])
			print(f"DEBUG - Found {len(transactions)} transactions for account {acc_uuid}")

			# Trova l'account nella child table per ottenere info
			account_info = None
			for acc in settings.accounts:
				if acc.uuid == acc_uuid:
					account_info = acc
					break

			if not account_info:
				print(f"WARNING - Account {acc_uuid} not found in settings")
				continue

			# Trova il Bank Account ERPNext corrispondente all'IBAN
			bank_account = None
			if account_info.iban:
				bank_account = frappe.db.get_value(
					"Bank Account", {"iban": account_info.iban, "company": company}, "name"
				)

			if not bank_account:
				print(f"WARNING - No Bank Account found for IBAN {account_info.iban}")
				# Prova a trovare un bank account generico per la company
				bank_account = frappe.db.get_value(
					"Bank Account", {"company": company, "is_default": 1}, "name"
				)

			# Importa ogni transazione; `presi`: i movimenti già assegnati in questa lettura (`movimento_bcc`)
			presi = []
			for txn in transactions:
				log_name = None
				try:
					unique_id = extract_unique_transaction_id(txn)
					transaction_currency = txn.get("currencyCode")

					# 1. Verifica che la valuta esista in ERPNext
					if not frappe.db.exists("Currency", transaction_currency):
						print(
							f"WARNING - Currency {transaction_currency} not configured in ERPNext, skipping transaction {unique_id}"
						)
						skipped_count += 1
						skip_reasons["currency_not_found"] += 1
						continue

					# 2. Ottieni la valuta del Bank Account tramite il Company Account collegato
					if bank_account:
						company_account = frappe.db.get_value("Bank Account", bank_account, "account")
						if company_account:
							bank_account_currency = frappe.db.get_value(
								"Account", company_account, "account_currency"
							)

							if bank_account_currency and transaction_currency != bank_account_currency:
								print(
									f"WARNING - Transaction {unique_id} currency {transaction_currency} does not match Bank Account currency {bank_account_currency}, skipping"
								)
								skipped_count += 1
								skip_reasons["currency_mismatch"] += 1
								continue

					# 3. Il movimento già arrivato e il suo registro
					existing_bank_txn, log_name = gia_importato(txn, bank_account, presi)

					if log_name:
						# Già nel registro: una copia nuova solo per una versione che non c'è ancora (stato, importo, codice ACube)
						if versione(txn) not in versioni_salvate(log_name):
							log = frappe.get_doc("ACube Transaction Log", log_name)
							log.append(
								"receptions",
								{"reception_date": frappe.utils.now(), "raw_data": json.dumps(txn, indent=2)},
							)
							log.save(ignore_permissions=True)
						frappe.db.set_value(
							"ACube Transaction Log", log_name, {"import_status": "Duplicate", "sync_date": frappe.utils.now()}
						)
					else:
						log_name = create_transaction_log(
							company=company,
							account_uuid=acc_uuid,
							transaction_data=txn,
							bank_account=bank_account,
						).name

					# 4. Il movimento c'è già: legato al registro e, se è la versione contabilizzata, contabilizzato
					if existing_bank_txn:
						presi.append(existing_bank_txn)
						print(
							f"DEBUG - Transaction {unique_id} already exists in Bank Transaction, skipping import"
						)
						frappe.db.set_value(
							"ACube Transaction Log", log_name, "bank_transaction", existing_bank_txn
						)
						contabilizza(existing_bank_txn, txn, log_name)
						skipped_count += 1
						skip_reasons["already_imported"] += 1
						continue

					# 5. Crea Bank Transaction, legato al registro
					bank_txn = create_bank_transaction_from_acube(
						company=company,
						bank_account=bank_account,
						transaction_data=txn,
						transaction_log=log_name,
					)
					presi.append(bank_txn.name)

					imported_count += 1
					print(f"DEBUG - Imported transaction {bank_txn.name}")

				except Exception as e:
					error_msg = str(e)
					print(f"ERROR - Failed to import transaction: {error_msg}")
					frappe.log_error(f"Transaction: {txn}, Error: {error_msg}", "Import Transaction Error")

					# Aggiorna log con errore
					if log_name:
						frappe.db.set_value(
							"ACube Transaction Log", log_name, "import_status", "Failed"
						)
						frappe.db.set_value(
							"ACube Transaction Log", log_name, "error_message", error_msg[:500]
						)

					failed_count += 1
					continue

		except Exception as e:
			error_msg = str(e)
			print(f"ERROR - Failed to process account {acc_uuid}: {error_msg}")
			frappe.log_error(f"Account: {acc_uuid}, Error: {error_msg}", "Import Account Error")
			failed_count += 1
			continue

	frappe.db.commit()

	# Costruisci messaggio dettagliato
	message_parts = [
		_("Import completed: {0} imported, {1} skipped, {2} failed").format(
			imported_count, skipped_count, failed_count
		)
	]

	# Aggiungi dettagli skip se ci sono transazioni skippate
	if skipped_count > 0:
		skip_details = []
		if skip_reasons["already_imported"] > 0:
			skip_details.append(_("{0} already imported").format(skip_reasons["already_imported"]))
		if skip_reasons["currency_not_found"] > 0:
			skip_details.append(_("{0} currency not found").format(skip_reasons["currency_not_found"]))
		if skip_reasons["currency_mismatch"] > 0:
			skip_details.append(_("{0} currency mismatch").format(skip_reasons["currency_mismatch"]))

		if skip_details:
			message_parts.append("<br><br>" + _("Skip reasons:") + "<br>- " + "<br>- ".join(skip_details))

	message = "".join(message_parts)

	return {
		"success": True,
		"imported": imported_count,
		"skipped": skipped_count,
		"failed": failed_count,
		"message": message,
		"skip_reasons": skip_reasons,
	}


def create_transaction_log(company, account_uuid, transaction_data, bank_account=None):
	"""
	Crea un log entry per la transazione.

	Args:
		company: Company
		account_uuid: UUID account ACube
		transaction_data: Dati transazione da API
		bank_account: Bank Account ERPNext (opzionale)

	Returns:
		ACube Transaction Log document
	"""
	unique_id = extract_unique_transaction_id(transaction_data)

	log = frappe.get_doc(
		{
			"doctype": "ACube Transaction Log",
			"company": company,
			"bank_account": bank_account,
			"acube_account_uuid": account_uuid,
			"transaction_date": parse_date(transaction_data.get("madeOn")),
			"acube_transaction_id": unique_id,
			"transaction_status": transaction_data.get("status"),
			"amount": abs(float(transaction_data.get("amount", 0))),
			"currency": transaction_data.get("currencyCode"),
			"import_status": "Pending",
			"raw_data": json.dumps(transaction_data, indent=2),
		}
	)
	log.insert(ignore_permissions=True)
	return log


def create_bank_transaction_from_acube(company, bank_account, transaction_data, transaction_log):
	"""Il Bank Transaction confermato del movimento ACube, legato al suo registro, che passa a «Imported»."""
	unique_id = extract_unique_transaction_id(transaction_data)

	# Crea Bank Transaction
	bank_txn = frappe.get_doc(
		{
			"doctype": "Bank Transaction",
			"date": parse_date(transaction_data.get("madeOn")),
			"status": "Pending",
			"bank_account": bank_account,
			"company": company,
			**importo_e_descrizione(transaction_data),
			"currency": transaction_data.get("currencyCode"),
			"reference_number": unique_id,
			"transaction_id": unique_id,
			# Custom fields ACube
			"acube_transaction_log": transaction_log,
			"acube_transaction_id": unique_id,
			"api_source": "ACube",
			"acube_booking_date": giorno_di_addebito(transaction_data),
			"acube_value_date": parse_date(transaction_data.get("madeOn")),
			"acube_status": transaction_data.get("status"),
			"acube_category": transaction_data.get("category"),
			"acube_raw_data": json.dumps(transaction_data, indent=2),
		}
	)

	# Prova a estrarre info controparte dal campo extra
	extra = transaction_data.get("extra", {})
	if extra:
		# Cerca payer o payee
		if extra.get("payer"):
			bank_txn.bank_party_name = extra.get("payer")[:140]
		elif extra.get("payee"):
			bank_txn.bank_party_name = extra.get("payee")[:140]

	bank_txn.insert(ignore_permissions=True)
	bank_txn.submit()
	frappe.db.set_value("ACube Transaction Log", transaction_log, {"import_status": "Imported", "bank_transaction": bank_txn.name})
	return bank_txn


@frappe.whitelist()
def cancel_duplicate_transaction(bank_transaction: str):
	"""
	Annulla una Bank Transaction duplicata importata da ACube.
	La Bank Transaction viene cancellata (docstatus=2) rimanendo visibile con stato "Cancelled".
	Non può più essere riconciliata. Il log ACube viene aggiornato come "Duplicate".

	Args:
		bank_transaction: Nome del documento Bank Transaction da annullare

	Returns:
		dict: {"success": True, "message": "..."}
	"""
	frappe.has_permission("Bank Transaction", "cancel", doc=bank_transaction, throw=True)
	# Ottieni il documento Bank Transaction
	bank_txn = frappe.get_doc("Bank Transaction", bank_transaction)

	# Verifica che provenga da ACube
	if bank_txn.api_source != "ACube":
		frappe.throw(_("Solo le transazioni importate da ACube possono essere annullate con questa funzione"))

	# Verifica che sia submitted
	if bank_txn.docstatus != 1:
		frappe.throw(_("Solo le transazioni submitted possono essere annullate"))

	# Verifica che non sia già riconciliata
	if bank_txn.status == "Reconciled":
		frappe.throw(_("Non è possibile annullare una transazione già riconciliata"))

	# Ottieni il Transaction Log collegato
	transaction_log_name = bank_txn.acube_transaction_log

	try:
		# Cancel la Bank Transaction (docstatus diventa 2 = Cancelled)
		# Questo la rimuove automaticamente dalla riconciliazione
		bank_txn.cancel()
		frappe.logger().info(f"Bank Transaction {bank_transaction} cancelled as duplicate")

		# Aggiorna il Transaction Log se esiste
		if transaction_log_name:
			frappe.db.set_value(
				"ACube Transaction Log",
				transaction_log_name,
				{
					"import_status": "Duplicate",
					"error_message": "Transazione annullata manualmente come duplicato",
				},
			)
			frappe.logger().info(f"ACube Transaction Log {transaction_log_name} marked as duplicate")

		frappe.db.commit()

		return {
			"success": True,
			"message": _(
				"Transazione annullata come duplicato. Rimane visibile con stato Cancelled e non può più essere riconciliata."
			),
		}

	except Exception as e:
		frappe.db.rollback()
		error_msg = str(e)
		frappe.log_error(
			f"Error cancelling transaction {bank_transaction}: {error_msg}", "Cancel Transaction Error"
		)
		frappe.throw(_("Errore durante l'annullamento della transazione: {0}").format(error_msg))
