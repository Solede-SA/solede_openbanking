# Copyright (c) 2026, Solede SA and contributors
# For license information, please see license.txt
"""
Client OAuth + REST per Revolut Business API.

Riferimenti documentazione Revolut:
- https://developer.revolut.com/docs/business/business-api
- https://developer.revolut.com/docs/business/get-transactions
- https://developer.revolut.com/docs/guides/manage-accounts/get-started/make-your-first-api-request
"""

from __future__ import annotations

import datetime as _dt
import urllib.parse as _urlparse
from collections.abc import Iterator

import frappe
import jwt
import requests
from frappe import _
from frappe.utils import get_datetime

from solede_openbanking import collegamenti
from solede_openbanking.collegamenti import (
	CONNECTION_STATUS_CONNECTED,
	CONNECTION_STATUS_NEEDS_REAUTH,
	CONNECTION_STATUS_NEVER,
	iban_pulito,
	stato_firmato,
	verifica_stato,
)
from solede_openbanking.solede_openbanking.parsers.base import movement
from solede_openbanking.solede_openbanking.parsers.revolut_business import (
	build_revolut_description,
)

DOCTYPE = "Revolut Connection"

REQUEST_TIMEOUT = 30
TX_PAGE_SIZE = 1000


# ---------------------------------------------------------------------------
# URL helpers
# ---------------------------------------------------------------------------

def _endpoints(environment: str) -> dict[str, str]:
	if environment == "Sandbox":
		return {
			"authorize": "https://sandbox-business.revolut.com/app-confirm",
			"token": "https://sandbox-b2b.revolut.com/api/1.0/auth/token",
			"api": "https://sandbox-b2b.revolut.com/api/1.0",
		}
	return {
		"authorize": "https://business.revolut.com/app-confirm",
		"token": "https://b2b.revolut.com/api/1.0/auth/token",
		"api": "https://b2b.revolut.com/api/1.0",
	}


# ---------------------------------------------------------------------------
# Eccezioni dedicate
# ---------------------------------------------------------------------------

class RevolutAuthRevokedError(Exception):
	"""Sollevato quando Revolut rifiuta il refresh_token (revoca / scadenza / app cancellata)."""


class RevolutAPIError(Exception):
	"""Errore generico HTTP dalla Business API."""


# ---------------------------------------------------------------------------
# JWT client_assertion (RS256)
# ---------------------------------------------------------------------------

def _build_jwt_assertion(client_id: str, private_key_pem: str, redirect_uri: str) -> str:
	"""Costruisce il JWT firmato RS256 da usare come `client_assertion` su Revolut.

	Spec Revolut:
	- iss = host del redirect_uri (senza schema)
	- sub = client_id
	- aud = "https://revolut.com"
	- exp <= 1 ora
	"""
	host = _urlparse.urlparse(redirect_uri).hostname or ""
	if not host:
		frappe.throw(_("Redirect URI senza host valido: {0}").format(redirect_uri))

	now = int(_dt.datetime.now(tz=_dt.timezone.utc).timestamp())
	payload = {
		"iss": host,
		"sub": client_id,
		"aud": "https://revolut.com",
		"iat": now,
		"exp": now + 30 * 60,  # 30 minuti
	}
	return jwt.encode(payload, private_key_pem, algorithm="RS256")


# ---------------------------------------------------------------------------
# Consent URL
# ---------------------------------------------------------------------------

def build_revolut_consent_url(connection) -> str:
	endpoints = _endpoints(connection.environment)
	state = stato_firmato(connection.name)
	query = _urlparse.urlencode(
		{
			"client_id": connection.client_id,
			"redirect_uri": connection.redirect_uri,
			"response_type": "code",
			"scope": connection.permessi,
			"state": state,
		}
	)
	return f"{endpoints['authorize']}?{query}"


COLLEGAMENTO = collegamenti.Diretto(DOCTYPE, "Revolut", "revolut_account_id", RevolutAuthRevokedError, build_revolut_consent_url)


# ---------------------------------------------------------------------------
# RevolutAPIClient
# ---------------------------------------------------------------------------

class RevolutAPIClient:
	"""Client incapsula auth + fetch transazioni per una specifica Revolut Connection.

	Ogni istanza:
	- carica credenziali (cifrate) dal record Revolut Connection
	- ottiene un access_token al primo bisogno (refresh dal refresh_token)
	- espone iter_transactions() come generatore paginato
	"""

	MODO = "bozza"  # il bonifico nasce come bozza e parte quando la si invia dall'app Revolut
	SITO = "https://business.revolut.com/"

	def __init__(self, connection_name: str):
		self.connection_name = connection_name
		self._connection = frappe.get_doc("Revolut Connection", connection_name)
		if not self._connection.is_active:
			frappe.throw(_("Revolut Connection {0} non è attiva.").format(connection_name))
		self._endpoints = _endpoints(self._connection.environment)
		self._access_token: str | None = None

	# --- credenziali ----------------------------------------------------

	def _private_key(self) -> str:
		pk = self._connection.get_password("private_key", raise_exception=True)
		if not pk:
			frappe.throw(_("Private Key mancante per {0}.").format(self.connection_name))
		return pk

	def _refresh_token(self) -> str:
		rt = self._connection.get_password("refresh_token", raise_exception=False)
		if not rt:
			raise RevolutAuthRevokedError(
				f"Refresh token assente per {self.connection_name}: bootstrap OAuth richiesto."
			)
		return rt

	# --- token exchange -------------------------------------------------

	def _post_token(self, data: dict) -> dict:
		assertion = _build_jwt_assertion(
			client_id=self._connection.client_id,
			private_key_pem=self._private_key(),
			redirect_uri=self._connection.redirect_uri,
		)
		body = {
			**data,
			"client_assertion_type": "urn:ietf:params:oauth:client-assertion-type:jwt-bearer",
			"client_assertion": assertion,
		}
		response = requests.post(
			self._endpoints["token"],
			data=body,
			headers={"Content-Type": "application/x-www-form-urlencoded"},
			timeout=REQUEST_TIMEOUT,
		)
		rifiuto = collegamenti.rifiuto_oauth(response)
		if rifiuto:
			raise RevolutAuthRevokedError(rifiuto)
		response.raise_for_status()
		return response.json()

	def exchange_code(self, code: str) -> dict:
		"""Bootstrap iniziale: scambia un authorization_code per access+refresh token."""
		return self._post_token({"grant_type": "authorization_code", "code": code})

	def refresh_access_token(self) -> str:
		tokens = self._post_token({"grant_type": "refresh_token", "refresh_token": self._refresh_token()})
		self._access_token = tokens["access_token"]
		return self._access_token

	# --- API calls ------------------------------------------------------

	def _ensure_access_token(self) -> str:
		if not self._access_token:
			self.refresh_access_token()
		return self._access_token  # type: ignore[return-value]

	def get_accounts(self) -> list[dict]:
		"""Lista degli account Revolut Business (GET /accounts)."""
		response = self._api_get("/accounts")
		return response if isinstance(response, list) else []

	def get_transactions_page(self, params: dict) -> list[dict]:
		"""Singola pagina di GET /transactions. Solitamente usata via iter_transactions()."""
		response = self._api_get("/transactions", params=params)
		return response if isinstance(response, list) else []

	def _api(self, method: str, path: str, **kwargs) -> list | dict | None:
		"""Una chiamata all'interfaccia di Revolut; `kwargs` vanno a requests (params, json). Senza contenuto (204)
		restituisce None."""
		url = f"{self._endpoints['api']}{path}"

		def chiama():
			headers = {"Authorization": f"Bearer {self._ensure_access_token()}", "Accept": "application/json"}
			return requests.request(method, url, headers=headers, timeout=REQUEST_TIMEOUT, **kwargs)

		response = chiama()
		# Token scaduto durante la chiamata: refresh + retry una sola volta
		if response.status_code == 401:
			self.refresh_access_token()
			response = chiama()
		if response.status_code >= 400:
			raise RevolutAPIError(f"{method} {path} → HTTP {response.status_code}: {response.text}")
		return response.json() if response.content else None

	def _api_get(self, path: str, params: dict | None = None) -> list | dict:
		return self._api("GET", path, params=params or {})

	# --- pagamenti (permessi READ,WRITE: controparti e bozze, che partono solo dall'app Revolut) ---------------
	# Gli IBAN arrivano già puliti (iban_pulito): li puliscono pagamenti_della_societa e l'anagrafica del fornitore.

	def conto_da_iban(self, iban: str) -> str:
		"""L'id del conto Revolut in euro con quell'IBAN."""
		for conto in self.get_accounts():
			if conto.get("currency") == "EUR" and any(
				iban_pulito(d.get("iban")) == iban for d in self._api_get(f"/accounts/{conto['id']}/bank-details")
			):
				return conto["id"]
		frappe.throw(_("Nessun conto Revolut in euro di {0} ha l'IBAN {1}.").format(self.connection_name, iban))

	def verifica_nome(self, iban: str, nome: str) -> dict:
		"""Verifica europea del beneficiario: il nome corrisponde all'IBAN? `esito` matched, close_match, not_matched,
		cannot_be_checked, temporarily_unavailable; con close_match anche il nome vero in `nome_banca`."""
		risposta = self._api(
			"POST", "/account-name-validation",
			json={"iban": iban, "recipient_country": iban[:2], "recipient_currency": "EUR", "company_name": nome},
		)
		persona = risposta.get("individual_name") or {}
		nome_banca = risposta.get("company_name") or " ".join(filter(None, (persona.get("first_name"), persona.get("last_name"))))
		return {"esito": risposta["result_code"], "nome_banca": nome_banca}

	def controparte(self, iban: str, nome: str) -> tuple[str, str]:
		"""(id della controparte, id del suo conto) per quell'IBAN; se Revolut non la conosce ancora la aggiunge."""
		for controparte in self._api_get("/counterparties", params={"iban": iban}):
			for conto in controparte.get("accounts") or []:
				if iban_pulito(conto.get("iban")) == iban:
					return controparte["id"], conto["id"]
		nuova = self._api("POST", "/counterparty", json={"company_name": nome, "bank_country": iban[:2], "currency": "EUR", "iban": iban})
		return nuova["id"], nuova["accounts"][0]["id"]

	def crea_bozza(self, titolo: str, conto: str, controparte: tuple[str, str], importo: float, riferimento: str) -> str:
		"""Una bozza di bonifico in euro: diventa pagamento solo quando la si invia dall'app Revolut."""
		pagamento = {
			"account_id": conto,
			"receiver": {"counterparty_id": controparte[0], "account_id": controparte[1]},
			"amount": importo,
			"currency": "EUR",
			"reference": riferimento,
		}
		return self._api("POST", "/payment-drafts", json={"title": titolo, "payments": [pagamento]})["id"]

	def elimina_bozza(self, bozza: str) -> None:
		self._api("DELETE", f"/payment-drafts/{bozza}")

	def bozze(self) -> list[dict]:
		"""Le bozze create dall'interfaccia e non ancora inviate dall'app (id, title, scheduled_for)."""
		return self._api_get("/payment-drafts")["payment_orders"]

	# --- le stesse quattro cose di ogni collegamento che paga (solede_openbanking.diretti) ---

	def paga(self, conto, dati: dict, titolo: str, riferimento: str) -> dict:
		"""La bozza del bonifico in euro dal conto della società (`conto.iban`) al beneficiario della proposta (`dati`)."""
		bozza = self.crea_bozza(titolo, self.conto_da_iban(conto.iban), self.controparte(dati["iban"], dati["nome"]), dati["importo"], riferimento)
		return {"bozza": bozza}

	def annulla_pagamento(self, dati: dict) -> None:
		"""La bozza si cancella finché non è stata inviata dall'app; dopo, Revolut rifiuta e l'errore lo dice."""
		self.elimina_bozza(dati["bozza"])

	def in_attesa(self) -> list[dict]:
		"""Le bozze che aspettano l'approvazione nell'app Revolut."""
		return [{"id": b["id"], "titolo": b["title"]} for b in self.bozze()]

	def iter_transactions(
		self,
		from_dt: _dt.datetime,
		to_dt: _dt.datetime,
	) -> Iterator[dict]:
		"""Yield transazioni Revolut completate nell'intervallo, ordine cronologico inverso.

		Paginazione: Revolut restituisce max 1000 risultati ordinati per `created_at` DESC.
		Per la pagina successiva si richiama con `to = created_at dell'ultimo elemento`.
		Continuiamo finché abbiamo `created_at >= from_dt`.
		"""
		current_to = to_dt
		from_iso = collegamenti.iso8601(from_dt)
		while True:
			page = self.get_transactions_page(
				{
					"from": from_iso,
					"to": collegamenti.iso8601(current_to),
					"count": TX_PAGE_SIZE,
				}
			)
			if not page:
				return
			yield from page
			if len(page) < TX_PAGE_SIZE:
				return
			# pagina successiva: usa il created_at del più vecchio elemento (ultimo dell'array DESC)
			oldest_created_at = page[-1].get("created_at")
			if not oldest_created_at:
				return
			next_to = get_datetime(oldest_created_at)
			if next_to <= from_dt:
				return
			current_to = next_to


# ---------------------------------------------------------------------------
# Normalizzazione transazioni: JSON Revolut → schema BankCSVParser
# ---------------------------------------------------------------------------

def normalize_revolut_api_tx(tx: dict) -> list[dict]:
	"""Trasforma una transazione Revolut in voci allineate a `BankCSVParser.parse()`, una per leg.

	Lista vuota se la transazione non va importata: né completata né in sospeso (che entra
	col segno `revolut_in_sospeso`: il saldo di Revolut la conta già), oppure nessuna leg.
	Le leg a importo e commissione zero sono verifiche carta: nessun movimento, Revolut non
	le stampa negli estratti. Un cambio tra conti propri ha due leg, una per conto.
	"""
	if stato_revolut(tx) not in (IN_SOSPESO, "completed"):
		return []
	return [_normalize_leg(tx, leg) for leg in tx.get("legs") or [] if leg.get("amount") or leg.get("fee")]


IN_SOSPESO = "pending"
ANNULLATI = ("declined", "failed", "reverted")  # un movimento in sospeso può finire così: non è mai avvenuto


def stato_revolut(tx: dict) -> str:
	return (tx.get("state") or "").lower()


def _normalize_leg(tx: dict, leg: dict) -> dict:
	amount = float(leg.get("amount") or 0.0)
	fee = float(leg.get("fee") or 0.0)
	currency = leg.get("currency") or ""

	# bill_amount/bill_currency: campi multi-currency (card payment in valuta diversa)
	bill_currency = (leg.get("bill_currency") or "").strip()
	bill_amount = float(leg.get("bill_amount") or 0.0)

	orig_currency = bill_currency if bill_currency and bill_currency != currency else None
	orig_amount = abs(bill_amount) if orig_currency else 0.0

	# IBAN beneficiario: cercato nel counterparty (per transfer in uscita)
	counterparty = leg.get("counterparty") or {}
	beneficiary_iban = (counterparty.get("iban") or counterparty.get("account_no") or "").strip() or None

	# Al secondo, per ordinare le tx dello stesso giorno (Frappe Datetime senza fuso né microsecondi)
	in_sospeso = stato_revolut(tx) == IN_SOSPESO
	# In sospeso vale il giorno in cui il movimento è stato fatto: l'ultimo aggiornamento cambia finché Revolut non lo completa
	momento = get_datetime(tx["created_at"] if in_sospeso else tx.get("completed_at") or tx.get("updated_at") or tx.get("created_at"))

	merchant = tx.get("merchant") or {}
	payer_name = (
		(counterparty.get("name") if counterparty else None)
		or merchant.get("name")
		or None
	)

	balance_after = leg.get("balance")

	return {
		"date": momento.date().isoformat(),
		"transaction_id": tx.get("id"),
		"description": _build_description(tx, leg),
		# La commissione esce insieme all'importo: movimento totale, commissione a parte
		**movement(amount - fee, fee),
		"currency": currency,
		"transaction_type": (tx.get("type") or "").strip(),
		"payer": payer_name,
		"solede_orig_currency": orig_currency,
		"solede_orig_amount": orig_amount,
		"solede_beneficiary_iban": beneficiary_iban,
		# In sospeso restano vuoti: li riempie il sync al completamento (BACKFILL_FIELDS)
		"revolut_balance_after": float(balance_after) if balance_after is not None and not in_sospeso else None,
		"revolut_completed_at": None if in_sospeso else momento.strftime("%Y-%m-%d %H:%M:%S"),
		"revolut_in_sospeso": int(in_sospeso),
		"_account_id": leg.get("account_id"),  # per resolve Bank Account
	}


def _build_description(tx: dict, leg: dict) -> str:
	desc = build_revolut_description(
		description=leg.get("description") or "",
		reference=tx.get("reference") or "",
		tx_type=tx.get("type") or "",
	)
	return desc or (tx.get("id") or "")


# ---------------------------------------------------------------------------
# Endpoint OAuth (whitelisted)
# ---------------------------------------------------------------------------

@frappe.whitelist()
def start_oauth_flow(connection: str) -> dict:
	"""L'indirizzo del consenso di Revolut per il collegamento indicato (pulsante «Connetti a Revolut»)."""
	return collegamenti.avvia_consenso(COLLEGAMENTO, connection)


@frappe.whitelist()
def list_accounts(connection: str) -> list[dict]:
	"""Lista gli account Revolut disponibili (GET /accounts) e indica
	quali sono già mappati a un Bank Account ERPNext."""
	frappe.has_permission("Revolut Connection", "read", doc=connection, throw=True)
	client = RevolutAPIClient(connection)
	client.refresh_access_token()
	accounts = client.get_accounts()

	# Revolut UUID → Bank Account (ERPNext) per indicare lo stato
	mapped = collegamenti.mappature(COLLEGAMENTO, [a["id"] for a in accounts if a.get("id")])

	enriched = []
	for a in accounts:
		uuid = a.get("id")
		balance_minor = a.get("balance") or 0
		# Revolut: balance numerico in unità "minor" (es. centesimi)? In realtà nei docs è già in unità
		# major. Manteniamo il valore come-is e lasciamo il display al client.
		enriched.append(
			{
				"uuid": uuid,
				"name": a.get("name") or _("(senza nome)"),
				"currency": a.get("currency"),
				"balance": balance_minor,
				"state": a.get("state"),
				"public": bool(a.get("public")),
				"created_at": a.get("created_at"),
				"mapped_to": mapped.get(uuid),
			}
		)
	return enriched


@frappe.whitelist()
def unmap_account(bank_account: str) -> str:
	"""Rimuove `revolut_account_id` dal Bank Account indicato."""
	return collegamenti.togli_conto(COLLEGAMENTO, bank_account)


@frappe.whitelist()
def map_account_to_bank_account(connection: str, conto: str, bank_account: str) -> str:
	"""Setta `revolut_account_id` sul Bank Account indicato. Idempotente."""
	return collegamenti.mappa_conto(COLLEGAMENTO, connection, conto, bank_account)


@frappe.whitelist()
def callback(code: str | None = None, state: str | None = None, **kwargs) -> None:
	"""Endpoint di redirect chiamato da Revolut dopo il consent.

	- Verifica HMAC dello state (se Revolut lo restituisce; sandbox spesso non lo fa)
	- Scambia code per access+refresh token
	- Sovrascrive il refresh_token (cifrato) e ripristina lo stato Connected
	- Redirige al form Revolut Connection
	"""
	if not code:
		frappe.throw(_("Callback senza code."))

	if state:
		connection_name = verifica_stato(state)
	else:
		# Revolut Business (almeno in sandbox) non rispedisce lo state nel redirect.
		# Fallback: identifichiamo l'unica Revolut Connection in attesa di consent.
		connection_name = _resolve_pending_connection()

	frappe.has_permission("Revolut Connection", "write", doc=connection_name, throw=True)
	conn = frappe.get_doc("Revolut Connection", connection_name)

	client = RevolutAPIClient(connection_name)
	tokens = client.exchange_code(code)

	conn.refresh_token = tokens["refresh_token"]
	conn.connection_status = CONNECTION_STATUS_CONNECTED
	conn.last_auth_error = None
	conn.reauth_notified_at = None
	conn.save(ignore_permissions=True)
	frappe.db.commit()

	frappe.local.response["type"] = "redirect"
	frappe.local.response["location"] = f"/app/revolut-connection/{connection_name}"


def saldo(bank_account: str) -> float:
	"""Il saldo vero del conto Revolut mappato sul Bank Account."""
	return collegamenti.saldo(COLLEGAMENTO, bank_account, lambda collegamento: RevolutAPIClient(collegamento).get_accounts())


def _resolve_pending_connection() -> str:
	"""Cerca l'unica Revolut Connection attiva in attesa di consent (status != Connected).

	Usato come fallback quando Revolut non restituisce lo `state` nel redirect.
	"""
	pending = frappe.get_all(
		"Revolut Connection",
		filters={
			"is_active": 1,
			"connection_status": ["in", [CONNECTION_STATUS_NEVER, CONNECTION_STATUS_NEEDS_REAUTH]],
		},
		fields=["name"],
		order_by="modified desc",
		limit_page_length=2,
	)
	if not pending:
		frappe.throw(
			_("Nessuna Revolut Connection in attesa di consent. Apri il record e clicca 'Connetti a Revolut'.")
		)
	if len(pending) > 1:
		names = ", ".join(p["name"] for p in pending)
		frappe.throw(
			_(
				"Più di una Revolut Connection in attesa di consent: {0}. "
				"Imposta a 'Disabled' quelle non interessate prima di procedere."
			).format(names)
		)
	return pending[0]["name"]


# ---------------------------------------------------------------------------
# Bank Transaction creation (riuso semantica di csv_bank_import)
# ---------------------------------------------------------------------------

def resolve_bank_account_from_revolut_account_id(revolut_account_id: str) -> str | None:
	if not revolut_account_id:
		return None
	return frappe.db.get_value(
		"Bank Account", {"revolut_account_id": revolut_account_id, "disabled": 0}, "name"
	)
