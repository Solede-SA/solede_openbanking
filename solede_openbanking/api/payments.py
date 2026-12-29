# Copyright (c) 2024-2025, Solede SA and contributors
# For license information, please see license.txt
# License: GNU Affero General Public License v3 or later (AGPLv3+)
# See https://www.gnu.org/licenses/agpl-3.0.html

import json

import frappe
from frappe import _

from solede_openbanking.api.client import ACubeAPIClient
from solede_openbanking.api.iban_enrichment import create_bank_and_account_from_iban

# Lista paesi SEPA (Single Euro Payments Area)
SEPA_COUNTRIES = {
	"AT",
	"BE",
	"BG",
	"CY",
	"CZ",
	"DE",
	"DK",
	"EE",
	"ES",
	"FI",
	"FR",
	"GB",
	"GR",
	"HR",
	"HU",
	"IE",
	"IS",
	"IT",
	"LI",
	"LT",
	"LU",
	"LV",
	"MC",
	"MT",
	"NL",
	"NO",
	"PL",
	"PT",
	"RO",
	"SE",
	"SI",
	"SK",
	"SM",
}


def is_sepa_country(iban):
	"""
	Verifica se un IBAN appartiene a un paese dell'area SEPA.

	Args:
		iban: IBAN da verificare (es. "IT60X0542811101000000123456")

	Returns:
		bool: True se il paese è SEPA, False altrimenti
	"""
	if not iban or len(iban) < 2:
		return False

	country_code = iban[:2].upper()
	return country_code in SEPA_COUNTRIES


def parse_payment_systems(systems_array):
	"""
	Analizza l'array systems dall'API e determina le capabilities di pagamento.
	DRY: Funzione riutilizzabile per evitare duplicazione.

	Args:
		systems_array: Array di stringhe systems dall'API (es. ["sepa", "sepa_instant"])

	Returns:
		dict: {
			"has_sepa": bool,
			"has_sepa_instant": bool
		}
	"""
	has_sepa = False
	has_sepa_instant = False

	for system in systems_array:
		if not isinstance(system, str):
			continue

		# Normalizza underscore e trattini per gestire sia "sepa_instant" che "sepa-instant"
		system_normalized = system.lower().replace("_", "-")

		# Verifica SEPA Instant
		if "instant" in system_normalized or "sepa-instant" in system_normalized:
			has_sepa_instant = True

		# Verifica SEPA standard
		if "sepa" in system_normalized:
			has_sepa = True

	return {"has_sepa": has_sepa, "has_sepa_instant": has_sepa_instant}


@frappe.whitelist()
def get_supplier_bank_accounts(supplier_name: str):
	"""
	Recupera tutti i Bank Account del fornitore.

	Args:
		supplier_name: Nome del fornitore

	Returns:
		list: Lista di dict con bank account info
	"""
	frappe.has_permission("Bank Account", "read", throw=True)
	if not supplier_name:
		frappe.throw(_("Supplier name is required"))

	accounts = frappe.get_all(
		"Bank Account",
		filters={"party_type": "Supplier", "party": supplier_name, "disabled": 0},
		fields=["name", "account_name", "iban", "bank", "is_default"],
	)

	# Arricchisci con nome banca
	for account in accounts:
		if account.bank:
			account.bank_name = frappe.db.get_value("Bank", account.bank, "bank_name")

	return accounts


@frappe.whitelist()
def get_company_openbanking_accounts(company: str):
	"""
	Recupera gli account OpenBanking della company con capabilities.

	Args:
		company: Nome della company

	Returns:
		list: Lista di dict con account OpenBanking e capabilities
	"""
	frappe.has_permission("Bank Account", "read", throw=True)
	frappe.has_permission("Company", "read", doc=company, throw=True)
	if not company:
		frappe.throw(_("Company is required"))

	# Recupera OpenBanking Settings
	if not frappe.db.exists("OpenBanking Settings", company):
		frappe.throw(_("OpenBanking Settings not found for company: {0}").format(company))

	settings = frappe.get_doc("OpenBanking Settings", company)

	# Ritorna TUTTI gli accounts abilitati con info su supporto pagamenti
	accounts = []
	for acc in settings.accounts:
		if acc.enabled:
			# Parse raw_data per ottenere capabilities
			capabilities = {"sepa": False, "sepa_instant": False}
			has_payment_support = False

			if acc.raw_data:
				try:
					raw_data = json.loads(acc.raw_data)

					# Verifica campo "systems" per capabilities pagamenti
					if "systems" in raw_data:
						systems = raw_data.get("systems", [])
						if systems:
							# DRY: Usa funzione centralizzata
							parsed = parse_payment_systems(systems)
							capabilities["sepa"] = parsed["has_sepa"]
							capabilities["sepa_instant"] = parsed["has_sepa_instant"]
							has_payment_support = parsed["has_sepa"] or parsed["has_sepa_instant"]

				except Exception as e:
					frappe.log_error(
						f"Error parsing account capabilities: {e!s}", "Account Capabilities Error"
					)

			# Aggiungi TUTTI gli account, anche quelli senza supporto pagamenti
			accounts.append(
				{
					"uuid": acc.uuid,
					"iban": acc.iban,
					"bank_display": acc.bank_display,
					"balance_display": acc.balance_display,
					"capabilities": capabilities,
					"has_payment_support": has_payment_support,
				}
			)

	return accounts


@frappe.whitelist()
def initiate_sepa_payment(
	reference_doctype: str, reference_name: str, account_uuid: str, creditor_iban: str,
	creditor_name: str | None = None, use_instant: bool = False
):
	"""
	Avvia un pagamento SEPA tramite Open Banking API.
	DRY: Riutilizza ACubeAPIClient e la logica esistente.

	Args:
		reference_doctype: DocType di riferimento (es. "Purchase Invoice")
		reference_name: Nome del documento di riferimento
		account_uuid: UUID dell'account OpenBanking da cui pagare
		creditor_iban: IBAN del beneficiario
		creditor_name: Nome del beneficiario (opzionale)
		use_instant: Se usare SEPA Instant (default: False)

	Returns:
		dict: {
			"payment_name": nome del documento OpenBanking Payment creato,
			"connect_url": URL per autorizzare il pagamento,
			"uuid": UUID del pagamento
		}
	"""
	frappe.has_permission("OpenBanking Payment", "create", throw=True)
	# Converti use_instant a booleano: Frappe passa "0"/"1" come stringhe che sono sempre truthy
	use_instant = frappe.parse_json(use_instant) if isinstance(use_instant, str) else bool(use_instant)

	# Valida input
	if not frappe.db.exists(reference_doctype, reference_name):
		frappe.throw(_("{0} {1} not found").format(reference_doctype, reference_name))

	# Recupera documento di riferimento
	ref_doc = frappe.get_doc(reference_doctype, reference_name)

	# Valida che sia submitted
	if ref_doc.docstatus != 1:
		frappe.throw(_("{0} must be submitted before initiating payment").format(reference_doctype))

	# Valida campi necessari
	if not hasattr(ref_doc, "company"):
		frappe.throw(_("{0} does not have a company field").format(reference_doctype))

	if not hasattr(ref_doc, "grand_total"):
		frappe.throw(_("{0} does not have a grand_total field").format(reference_doctype))

	company = ref_doc.company
	amount = ref_doc.grand_total

	# Valida amount
	if amount <= 0:
		frappe.throw(_("Amount must be greater than 0"))

	if use_instant and amount > 100000:
		frappe.throw(_("SEPA Instant payments cannot exceed 100,000 EUR"))

	# Valida creditor_name
	if not creditor_name:
		frappe.throw(_("Creditor name is required"))

	# Pulisci IBAN
	creditor_iban_clean = creditor_iban.replace(" ", "").upper()

	# Valida che l'IBAN sia di un paese SEPA
	if not is_sepa_country(creditor_iban_clean):
		country_code = creditor_iban_clean[:2] if len(creditor_iban_clean) >= 2 else "??"
		frappe.throw(
			_(
				"L'IBAN fornito ({0}) appartiene al paese {1} che non fa parte dell'area SEPA. "
				"I bonifici SEPA sono supportati solo per i seguenti paesi: "
				"Austria, Belgio, Bulgaria, Cipro, Croazia, Danimarca, Estonia, Finlandia, Francia, "
				"Germania, Grecia, Irlanda, Islanda, Italia, Lettonia, Liechtenstein, Lituania, "
				"Lussemburgo, Malta, Monaco, Norvegia, Paesi Bassi, Polonia, Portogallo, "
				"Repubblica Ceca, Romania, San Marino, Slovacchia, Slovenia, Spagna, Svezia, Ungheria, UK. "
				"Per pagamenti internazionali verso altri paesi, utilizza un bonifico SWIFT."
			).format(creditor_iban_clean[:10] + "...", country_code)
		)

	# Determina sistema
	system = "sepa-instant" if use_instant else "sepa"

	# Valida capabilities dell'account PRIMA di chiamare API
	if not frappe.db.exists("OpenBanking Settings", company):
		frappe.throw(_("OpenBanking Settings not found for company: {0}").format(company))

	settings = frappe.get_doc("OpenBanking Settings", company)
	account_found = False
	account_iban = None

	for acc in settings.accounts:
		if acc.uuid == account_uuid:
			account_found = True
			account_iban = acc.iban
			# Parse capabilities
			if acc.raw_data:
				try:
					raw_data = json.loads(acc.raw_data)

					# Verifica campo "systems" per capabilities pagamenti
					if "systems" in raw_data:
						systems = raw_data.get("systems", [])

						# Log systems disponibili
						frappe.log_error(
							f"Account UUID: {account_uuid}\nSystems: {systems}", "Payment Systems Check"
						)

						# Verifica se array vuoto
						if not systems:
							frappe.throw(
								_(
									"L'account selezionato non supporta pagamenti. "
									"Questo account è configurato solo per la lettura delle transazioni. "
									"Seleziona un account con supporto pagamenti abilitato."
								)
							)

						# DRY: Usa funzione centralizzata
						parsed = parse_payment_systems(systems)
						has_sepa = parsed["has_sepa"]
						has_sepa_instant = parsed["has_sepa_instant"]

						# Verifica se l'account supporta il sistema richiesto
						if use_instant and not has_sepa_instant:
							frappe.throw(
								_(
									"L'account selezionato non supporta bonifici SEPA Instant. "
									"Sistemi disponibili: {0}. "
									"Seleziona un altro account oppure deseleziona l'opzione Bonifico Istantaneo."
								).format(", ".join(systems))
							)
						elif not use_instant and not has_sepa:
							frappe.throw(
								_(
									"L'account selezionato non supporta bonifici SEPA standard. "
									"Sistemi disponibili: {0}. "
									"Seleziona un altro account."
								).format(", ".join(systems))
							)
					else:
						# Campo systems non trovato
						frappe.throw(
							_(
								"Impossibile verificare le capabilities di pagamento per questo account. "
								"Il campo 'systems' non è presente nei dati dell'account."
							)
						)

				except json.JSONDecodeError as e:
					frappe.log_error(f"Error parsing account raw_data: {e!s}", "Account Validation Error")
					frappe.throw(_("Errore nella validazione capabilities dell'account"))
			else:
				frappe.log_error(f"WARNING: No raw_data found for account {account_uuid}", "No Raw Data")
			break

	if not account_found:
		frappe.throw(_("Account OpenBanking non trovato: {0}").format(account_uuid))

	# Valida callback_base_url (DRY: riutilizzo settings già caricato)
	if not settings.callback_base_url:
		frappe.throw(_("Callback Base URL non configurato in OpenBanking Settings"))

	# Prepara descrizione
	description = f"{reference_doctype} {reference_name}"
	if hasattr(ref_doc, "title"):
		description = f"{ref_doc.title}"

	# Crea client API
	client = ACubeAPIClient(company)

	# Prepara return URL e error URL da settings (DRY: riutilizzo settings già caricato).
	# ACube non appende l'UUID al returnUrl e l'UUID è noto solo DOPO questa chiamata,
	# quindi generiamo un token nostro prima della chiamata, lo passiamo nel returnUrl
	# e lo salviamo sul record: la pagina di callback ritrova il pagamento da lì.
	callback_base_url = settings.callback_base_url.rstrip("/")
	callback_token = frappe.generate_hash(length=32)
	return_url = f"{callback_base_url}/payment_callback?token={callback_token}"
	error_url = return_url

	# Prepara payload
	payload = {
		"amount": str(amount),
		"currencyCode": "EUR",
		"description": description[:1000],  # Max 1000 chars
		"accountUuid": account_uuid,
		"creditorIban": creditor_iban_clean,
		"creditorName": creditor_name,
		"returnUrl": return_url,
		"errorUrl": error_url,
	}

	# Chiama API
	endpoint = f"payments/send/{system}"
	response = client.post(endpoint, f"Initiate {system.upper()} Payment", payload=payload)

	if not response or "uuid" not in response:
		frappe.throw(_("API did not return payment UUID"))

	# Cerca il Bank Account ERPNext dall'IBAN dell'account usato
	bank_account = None
	if account_iban:
		bank_account = frappe.db.get_value(
			"Bank Account",
			{"iban": account_iban, "company": company, "disabled": 0},
			"name",
		)

	# Crea record OpenBanking Payment
	payment_doc = frappe.get_doc(
		{
			"doctype": "OpenBanking Payment",
			"uuid": response.get("uuid"),
			"callback_token": callback_token,
			"payment_direction": "outbound",
			"status": "pending",
			"system": system,
			"amount": amount,
			"currency_code": "EUR",
			"description": description,
			"reference_doctype": reference_doctype,
			"reference_name": reference_name,
			"company": company,
			"supplier": ref_doc.get("supplier"),
			"creditor_name": creditor_name,
			"creditor_iban": creditor_iban_clean,
			"account_uuid": account_uuid,
			"bank_account": bank_account,
			"connect_url": response.get("connectUrl"),
			"raw_response": json.dumps(response, indent=2),
		}
	)

	payment_doc.insert(ignore_permissions=True)
	frappe.db.commit()

	return {
		"payment_name": payment_doc.name,
		"connect_url": response.get("connectUrl"),
		"uuid": response.get("uuid"),
	}


@frappe.whitelist()
def get_payment_status(payment_uuid: str):
	"""
	Recupera lo status di un pagamento dall'API e aggiorna il record locale.
	DRY: Riutilizza ACubeAPIClient.

	Args:
		payment_uuid: UUID del pagamento

	Returns:
		dict: Status aggiornato del pagamento
	"""
	frappe.has_permission("OpenBanking Payment", "read", throw=True)
	if not payment_uuid:
		frappe.throw(_("Payment UUID is required"))

	# Trova OpenBanking Payment
	payment_name = frappe.db.get_value("OpenBanking Payment", {"uuid": payment_uuid}, "name")
	if not payment_name:
		frappe.throw(_("OpenBanking Payment not found for UUID: {0}").format(payment_uuid))

	payment_doc = frappe.get_doc("OpenBanking Payment", payment_name)

	# Crea client API
	client = ACubeAPIClient(payment_doc.company)

	# Chiama API
	endpoint = f"payments/{payment_uuid}"
	response = client.get(endpoint, "Get Payment Status")

	if not response:
		frappe.throw(_("API did not return payment status"))

	# Aggiorna record
	old_status = payment_doc.status
	new_status = response.get("status", "pending")

	payment_doc.status = new_status
	payment_doc.end_to_end_id = response.get("endToEndId")
	payment_doc.raw_response = json.dumps(response, indent=2)

	payment_doc.save(ignore_permissions=True)
	frappe.db.commit()

	return {
		"payment_name": payment_doc.name,
		"old_status": old_status,
		"new_status": new_status,
		"response": response,
	}


@frappe.whitelist()
def create_or_get_supplier_bank_account(supplier_name: str, iban: str, account_name: str | None = None):
	"""
	Crea o recupera un Bank Account per il fornitore.
	DRY: Riutilizza completamente la funzione esistente da iban_enrichment.

	Args:
		supplier_name: Nome del fornitore
		iban: IBAN del fornitore
		account_name: Nome dell'account (opzionale)

	Returns:
		dict: Bank Account info
	"""
	frappe.has_permission("Bank Account", "create", throw=True)
	# DRY: Riutilizzo totale della funzione esistente
	bank_account = create_bank_and_account_from_iban(
		iban=iban, party_type="Supplier", party=supplier_name, account_name=account_name
	)

	return {
		"name": bank_account.name,
		"account_name": bank_account.account_name,
		"iban": bank_account.iban,
		"bank": bank_account.bank,
	}


@frappe.whitelist()
def cancel_payment(payment_name: str):
	"""
	Annulla un pagamento OpenBanking cambiando il suo stato a 'cancelled'.
	Permette di sbloccare la fattura per creare un nuovo pagamento.

	Args:
		payment_name: Nome del documento OpenBanking Payment

	Returns:
		dict: Risultato dell'operazione
	"""
	frappe.has_permission("OpenBanking Payment", "write", doc=payment_name, throw=True)
	if not payment_name:
		frappe.throw(_("Payment name is required"))

	if not frappe.db.exists("OpenBanking Payment", payment_name):
		frappe.throw(_("OpenBanking Payment {0} not found").format(payment_name))

	payment_doc = frappe.get_doc("OpenBanking Payment", payment_name)

	# Valida che il pagamento sia in uno stato annullabile: "submitted" e' un
	# bonifico gia' eseguito dalla banca, non si annulla lato sistema
	if payment_doc.status not in ["pending", "requested", "failed"]:
		frappe.throw(
			_("Cannot cancel payment in status {0}. Only pending, requested, or failed payments can be cancelled.").format(
				payment_doc.status
			)
		)

	# Cambia status a cancelled
	old_status = payment_doc.status
	payment_doc.status = "cancelled"
	payment_doc.save(ignore_permissions=True)
	frappe.db.commit()

	return {
		"success": True,
		"payment_name": payment_doc.name,
		"old_status": old_status,
		"new_status": "cancelled",
		"message": _("Payment cancelled successfully. You can now create a new payment."),
	}


@frappe.whitelist()
def create_missing_payment_entry(payment_name: str):
	"""Crea la Payment Entry per un OpenBanking Payment submitted il cui webhook
	e' andato perso (es. firma invalida prima del fix domini del 25/08/2026).

	Riusa create_payment_entry_from_payment: se la Purchase Invoice e' gia'
	saldata non crea nulla.
	"""
	frappe.has_permission("Payment Entry", "create", throw=True)
	payment_doc = frappe.get_doc("OpenBanking Payment", payment_name)
	if payment_doc.status != "submitted":
		frappe.throw(
			_("Consentito solo per pagamenti submitted (stato attuale: {0}).").format(payment_doc.status)
		)

	from solede_openbanking.api.webhooks import create_payment_entry_from_payment

	create_payment_entry_from_payment(payment_doc)

	payment_entry = frappe.db.get_value(
		"Payment Entry", {"custom_openbanking_payment": payment_name, "docstatus": 1}, "name"
	)
	return {"payment_name": payment_name, "payment_entry": payment_entry}
