# Copyright (c) 2026, Solede SA and contributors
# For license information, please see license.txt
"""
Collegamento diretto a Qonto (Business API, accesso OAuth): consenso, chiavi, conti, movimenti e bonifici.

La chiave di rinnovo di Qonto è monouso: ogni rinnovo ne dà una nuova e brucia la vecchia, chiave d'accesso compresa.
Per non perderla in una transazione annullata si rinnova solo in due punti che confermano subito: il giro `qonto_sync.giro`
e il pulsante «Rinnova l'accesso». Il client usa la chiave d'accesso salvata e, se è scaduta, lo dice. Il consenso
revocato lo dice solo il rinnovo: un 401 sui dati può essere una chiave appena bruciata da un rinnovo.

Riferimenti documentazione Qonto:
- https://docs.qonto.com/guides/authentication/oauth-flow
- https://docs.qonto.com/api-reference/business-api/transactions-statements/transactions/list-transactions
- https://docs.qonto.com/get-started/business-api/use-cases/send-sepa-transfer
- https://docs.qonto.com/guides/authentication/sca-flows
"""

from __future__ import annotations

import datetime as _dt
import time
import urllib.parse as _urlparse
import uuid
from collections.abc import Iterator

import frappe
import requests
from frappe import _
from frappe.utils import (
	add_to_date,
	convert_utc_to_system_timezone,
	flt,
	get_datetime,
	get_url_to_form,
	now_datetime,
)
from frappe.utils.password import set_encrypted_password

from solede_openbanking import collegamenti
from solede_openbanking.collegamenti import CONNECTION_STATUS_CONNECTED, stato_firmato, verifica_stato
from solede_openbanking.solede_openbanking.parsers.base import movement

DOCTYPE = "Qonto Connection"

REQUEST_TIMEOUT = 30
PER_PAGINA = 100

# Permessi del collegamento -> permessi chiesti a Qonto (offline_access dà la chiave di rinnovo)
PERMESSI = {"READ": "offline_access organization.read", "READ,WRITE": "offline_access organization.read payment.write"}

# La chiave d'accesso dura un'ora: si rinnova quando le resta meno di questo
RINNOVA_ENTRO_MINUTI = 40

# Stati di un movimento. In sospeso conta già nel saldo disponibile di Qonto (un pagamento con carta, anche per giorni), quindi
# entra subito; può finire rifiutato, e uno regolato può essere stornato: in tutti e due i casi non è avvenuto.
IN_SOSPESO, COMPLETATO = "pending", "completed"
ANNULLATI = ("declined", "reversed")

# Esito della verifica del nome sull'IBAN, nelle parole comuni ai collegamenti
ESITI_VERIFICA = {
	"MATCH_RESULT_MATCH": "matched",
	"MATCH_RESULT_CLOSE_MATCH": "close_match",
	"MATCH_RESULT_NO_MATCH": "not_matched",
	"MATCH_RESULT_NOT_POSSIBLE": "cannot_be_checked",
}

# Conferma del bonifico sul telefono: quanto si aspetta e ogni quanto si guarda
ATTESA_CONFERMA = 90
PASSO_CONFERMA = 2
RIFERIMENTO_MASSIMO = 140

# Dove sta la controparte di un movimento, secondo il suo tipo
CONTROPARTI = ("transfer", "income", "swift_income", "direct_debit", "direct_debit_collection")


def _endpoints(environment: str) -> dict[str, str]:
	if environment == "Sandbox":
		return {
			"authorize": "https://oauth-sandbox.staging.qonto.co/oauth2/auth",
			"token": "https://oauth-sandbox.staging.qonto.co/oauth2/token",
			"api": "https://thirdparty-sandbox.staging.qonto.co",
		}
	return {
		"authorize": "https://oauth.qonto.com/oauth2/auth",
		"token": "https://oauth.qonto.com/oauth2/token",
		"api": "https://thirdparty.qonto.com",
	}


class QontoAuthRevokedError(Exception):
	"""Qonto rifiuta la chiave di rinnovo (consenso revocato, scaduto, applicazione cancellata)."""


class QontoAPIError(Exception):
	"""Errore generico HTTP dalla Business API."""


def _di_prova(connection) -> bool:
	return connection.environment == "Sandbox"


def _intestazioni_di_prova(connection) -> dict:
	"""L'ambiente di prova vuole la sua chiave su ogni chiamata, chiavi OAuth comprese."""
	return {"X-Qonto-Staging-Token": connection.get_password("staging_token")} if _di_prova(connection) else {}


# ---------------------------------------------------------------------------
# Consenso e chiavi
# ---------------------------------------------------------------------------

def build_qonto_consent_url(connection) -> str:
	query = _urlparse.urlencode(
		{
			"client_id": connection.client_id,
			"redirect_uri": connection.redirect_uri,
			"response_type": "code",
			"scope": PERMESSI[connection.permessi],
			"state": stato_firmato(connection.name),
		}
	)
	return f"{_endpoints(connection.environment)['authorize']}?{query}"


COLLEGAMENTO = collegamenti.Diretto(DOCTYPE, "Qonto", "qonto_account_id", QontoAuthRevokedError, build_qonto_consent_url)


def _chiedi_chiavi(connection, dati: dict) -> dict:
	"""Una richiesta al punto delle chiavi di Qonto: identificativo e segreto dell'applicazione vanno nel corpo."""
	response = requests.post(
		_endpoints(connection.environment)["token"],
		data={**dati, "client_id": connection.client_id, "client_secret": connection.get_password("client_secret")},
		headers={"Content-Type": "application/x-www-form-urlencoded", **_intestazioni_di_prova(connection)},
		timeout=REQUEST_TIMEOUT,
	)
	rifiuto = collegamenti.rifiuto_oauth(response)
	if rifiuto:
		raise QontoAuthRevokedError(rifiuto)
	response.raise_for_status()
	return response.json()


def _salva_chiavi(connection_name: str, chiavi: dict) -> None:
	"""Chiave d'accesso con la sua scadenza e chiave di rinnovo nuova, senza passare dal salvataggio del documento (niente
	versione a ogni rinnovo). Chi chiama conferma subito."""
	for campo in ("access_token", "refresh_token"):
		set_encrypted_password(DOCTYPE, connection_name, chiavi[campo], campo)
	frappe.db.set_value(
		DOCTYPE,
		connection_name,
		{
			"access_token": "*" * 16,
			"refresh_token": "*" * 16,
			"access_token_scade": add_to_date(now_datetime(), seconds=int(chiavi["expires_in"])),
		},
		update_modified=False,
	)


def rinnova_accesso(connection_name: str, entro_minuti: int = RINNOVA_ENTRO_MINUTI) -> bool:
	"""Rinnova la chiave d'accesso se scade entro `entro_minuti` e conferma subito: la chiave di rinnovo usata non vale
	più. Un rinnovo alla volta (riga bloccata): due insieme brucerebbero la chiave. True se ha rinnovato."""
	# La lettura che blocca la riga vede l'ultima scadenza confermata; le altre letture quelle di quando questa
	# transazione è iniziata. Se non coincidono un altro ha appena rinnovato e la chiave di rinnovo che si leggerebbe
	# qui è già bruciata: l'accesso è fresco, non c'è niente da fare.
	scade = frappe.db.get_value(DOCTYPE, connection_name, "access_token_scade", for_update=True)
	connection = frappe.get_doc(DOCTYPE, connection_name)
	if get_datetime(scade) != get_datetime(connection.access_token_scade):
		return False
	if scade and get_datetime(scade) > add_to_date(now_datetime(), minutes=entro_minuti):
		return False
	rinnovo = connection.get_password("refresh_token", raise_exception=False)
	if not rinnovo:
		raise QontoAuthRevokedError(f"Chiave di rinnovo assente per {connection_name}: serve il consenso.")
	_salva_chiavi(connection_name, _chiedi_chiavi(connection, {"grant_type": "refresh_token", "refresh_token": rinnovo}))
	frappe.db.commit()
	return True


# ---------------------------------------------------------------------------
# QontoAPIClient
# ---------------------------------------------------------------------------

class QontoAPIClient:
	"""Le chiamate a Qonto per una Qonto Connection, con la chiave d'accesso salvata sul collegamento."""

	MODO = "conferma"  # il bonifico parte con la conferma sul telefono, dentro Esegui
	SITO = "https://app.qonto.com/"

	def __init__(self, connection_name: str):
		self.connection_name = connection_name
		self._connection = frappe.get_doc(DOCTYPE, connection_name)
		if not self._connection.is_active:
			frappe.throw(_("Qonto Connection {0} non è attiva.").format(connection_name))
		self._endpoints = _endpoints(self._connection.environment)

	def _intestazioni(self) -> dict:
		scade = self._connection.access_token_scade
		if not scade or get_datetime(scade) <= now_datetime():
			frappe.throw(
				_("La chiave d'accesso di Qonto per {0} è scaduta: premi «Rinnova l'accesso» sul collegamento (il rinnovo automatico gira ogni 20 minuti).").format(
					self.connection_name
				)
			)
		return {
			"Authorization": f"Bearer {self._connection.get_password('access_token')}",
			"Accept": "application/json",
			**_intestazioni_di_prova(self._connection),
		}

	def _richiesta(self, method: str, path: str, headers: dict | None = None, **kwargs) -> requests.Response:
		"""Una chiamata a Qonto, risposta com'è; `kwargs` vanno a requests (params, json). Un 401 è un errore come gli
		altri, non un consenso revocato: lo dà anche una chiave appena bruciata da un rinnovo in un altro processo."""
		return requests.request(
			method, f"{self._endpoints['api']}{path}", headers={**self._intestazioni(), **(headers or {})}, timeout=REQUEST_TIMEOUT, **kwargs
		)

	@staticmethod
	def _contenuto(response: requests.Response, method: str, path: str) -> dict | None:
		if response.status_code >= 400:
			raise QontoAPIError(f"{method} {path} → HTTP {response.status_code}: {response.text}")
		return response.json() if response.content else None

	def _api(self, method: str, path: str, **kwargs) -> dict | None:
		return self._contenuto(self._richiesta(method, path, **kwargs), method, path)

	# --- conti e movimenti ----------------------------------------------

	def conti(self) -> list[dict]:
		"""I conti dell'organizzazione coi saldi (GET /v2/organization)."""
		return self._api("GET", "/v2/organization")["organization"]["bank_accounts"]

	def iter_movimenti(self, conto: str, dal: _dt.datetime) -> Iterator[dict]:
		"""I movimenti del conto, in qualunque stato, cambiati da `dal` in poi (Qonto aggiorna `updated_at` a ogni cambio
		di stato), dal più vecchio."""
		pagina = 1
		while pagina:
			risposta = self._api(
				"GET",
				"/v2/transactions",
				params={
					"bank_account_id": conto,
					"status[]": [IN_SOSPESO, COMPLETATO, *ANNULLATI],  # senza, Qonto dà solo i regolati
					"updated_at_from": collegamenti.iso8601(dal),
					"sort_by": "updated_at:asc",
					"per_page": PER_PAGINA,
					"page": pagina,
				},
			)
			yield from risposta["transactions"]
			pagina = risposta["meta"]["next_page"]

	# --- bonifici (permessi READ,WRITE) ---------------------------------
	# Gli IBAN arrivano già puliti (collegamenti.iban_pulito).

	def _verifica(self, iban: str, nome: str) -> tuple[dict, str]:
		"""Verifica europea del beneficiario: l'esito nelle parole comuni e la prova da allegare al bonifico (vale 23 ore)."""
		risposta = self._api("POST", "/v2/sepa/verify_payee", json={"iban": iban, "beneficiary_name": nome})
		esito = ESITI_VERIFICA.get(risposta["match_result"])
		if not esito:
			frappe.throw(_("Esito della verifica del nome sconosciuto: {0}.").format(risposta["match_result"]))
		return {"esito": esito, "nome_banca": risposta.get("matched_name") or ""}, risposta["proof_token"]["token"]

	def verifica_nome(self, iban: str, nome: str) -> dict:
		"""Il nome corrisponde all'IBAN? `esito` matched, close_match, not_matched, cannot_be_checked; con close_match
		anche il nome vero in `nome_banca`."""
		return self._verifica(iban, nome)[0]

	def paga(self, conto, dati: dict, titolo: str, riferimento: str) -> dict:
		"""Il bonifico in euro dal conto della società (`conto.bank_account`) al beneficiario della proposta (`dati`).
		Qonto chiede la conferma sul telefono, che si aspetta qui per ATTESA_CONFERMA secondi: senza, niente parte e
		l'errore lo dice. Non la chiede solo per un beneficiario a cui Lorenzo, nell'app, ha dato i bonifici automatici."""
		if len(riferimento) > RIFERIMENTO_MASSIMO:
			frappe.throw(_("La causale del bonifico supera i {0} caratteri: {1}").format(RIFERIMENTO_MASSIMO, riferimento))
		verifica, prova = self._verifica(dati["iban"], dati["nome"])
		if verifica["esito"] != dati["verifica"]["esito"]:
			frappe.throw(
				_("La verifica del nome è cambiata da quando è nata la proposta (era {0}, ora {1}): rifai la proposta.").format(
					dati["verifica"]["esito"], verifica["esito"]
				)
			)
		percorso = "/v2/sepa/transfers"
		corpo = {
			"vop_proof_token": prova,
			"transfer": {
				"bank_account_id": frappe.db.get_value("Bank Account", conto.bank_account, COLLEGAMENTO.campo),
				"reference": riferimento,
				"note": titolo,
				"amount": f"{flt(dati['importo'], 2):.2f}",
				"beneficiary": {"name": dati["nome"], "iban": dati["iban"]},
			},
		}
		intestazioni = {"X-Qonto-Idempotency-Key": str(uuid.uuid4())}
		if _di_prova(self._connection):
			intestazioni["X-Qonto-2fa-Preference"] = "mock"  # la conferma si simula: POST /v2/mocked_sca_sessions/<sessione>/allow
		risposta = self._richiesta("POST", percorso, json=corpo, headers=intestazioni)
		if risposta.status_code == 428:  # Qonto chiede la conferma: la stessa richiesta si ripete con la sessione approvata
			sessione = risposta.json().get("sca_session_token")
			if not sessione:
				frappe.throw(_("Qonto chiede la conferma sul telefono ma la risposta non porta la sessione: {0}").format(risposta.text))
			self._aspetta_conferma(sessione)
			risposta = self._richiesta("POST", percorso, json=corpo, headers={**intestazioni, "X-Qonto-Sca-Session-Token": sessione})
		# Un bonifico che Qonto accetta è partito, con o senza conferma: si registra sempre
		return {"bonifico": self._contenuto(risposta, "POST", percorso)["transfer"]["id"]}

	def _aspetta_conferma(self, sessione: str) -> None:
		"""Guarda la sessione di conferma finché Lorenzo approva sul telefono; rifiuto o tempo scaduto sono errori."""
		sessioni = "mocked_sca_sessions" if _di_prova(self._connection) else "sca_sessions"
		for _volta in range(ATTESA_CONFERMA // PASSO_CONFERMA):
			esito = self._api("GET", f"/v2/{sessioni}/{sessione}")["result"]
			if esito == "allow":
				return
			if esito == "deny":
				frappe.throw(_("Il bonifico è stato rifiutato sul telefono: niente è partito."))
			if esito != "waiting":
				frappe.throw(_("Esito della conferma sul telefono sconosciuto: {0}.").format(esito))
			time.sleep(PASSO_CONFERMA)
		frappe.throw(_("Nessuna conferma sul telefono entro {0} secondi: niente è partito. Rifai la proposta e tieni il telefono a portata di mano.").format(ATTESA_CONFERMA))

	def annulla_pagamento(self, dati: dict) -> None:
		"""Il bonifico si annulla finché Qonto non l'ha lavorato; dopo rifiuta e l'errore lo dice."""
		self._api("POST", f"/v2/sepa/transfers/{dati['bonifico']}/cancel")

	def in_attesa(self) -> list[dict]:
		"""Niente resta in attesa in Qonto: il bonifico parte, o fallisce, dentro Esegui."""
		return []


# ---------------------------------------------------------------------------
# Normalizzazione dei movimenti: JSON Qonto → schema BankCSVParser
# ---------------------------------------------------------------------------

def non_avvenuto(tx: dict) -> str | None:
	"""Perché un movimento di Qonto non è avvenuto, o None: rifiutato, stornato, oppure a importo zero (la verifica di una
	carta, o una somma bloccata e poi liberata)."""
	if tx["status"] in ANNULLATI:
		return tx["status"]
	return None if float(tx["amount"]) else "importo zero"


def normalize_qonto_tx(tx: dict) -> dict:
	"""Un movimento di Qonto, regolato o in sospeso, come voce allineata a `BankCSVParser.parse()`. Le commissioni di
	Qonto sono movimenti a parte (`qonto_fee`): qui non c'è mai una commissione compresa."""
	in_sospeso = tx["status"] == IN_SOSPESO
	# Il giorno in cui Qonto lo regola o, in sospeso, quello in cui è stato fatto: all'ora del sito, Qonto scrive in tempo universale
	momento = get_datetime(tx["emitted_at"] if in_sospeso else tx["settled_at"]).replace(tzinfo=None)
	segno = {"credit": 1, "debit": -1}[tx["side"]]
	in_valuta = tx.get("local_currency") and tx["local_currency"] != tx["currency"]
	return {
		"date": convert_utc_to_system_timezone(momento).date().isoformat(),
		"transaction_id": tx["id"],
		"description": " ".join(filter(None, (tx.get("label"), tx.get("reference")))) or tx["id"],
		**movement(segno * float(tx["amount"])),
		"currency": tx["currency"],
		"transaction_type": tx.get("operation_type"),
		"payer": tx.get("clean_counterparty_name") or tx.get("label"),
		"solede_orig_currency": tx["local_currency"] if in_valuta else None,
		"solede_orig_amount": abs(float(tx["local_amount"])) if in_valuta else 0.0,
		"solede_beneficiary_iban": _iban_controparte(tx),
		"revolut_in_sospeso": int(in_sospeso),
	}


def _iban_controparte(tx: dict) -> str | None:
	for chiave in CONTROPARTI:
		controparte = tx.get(chiave)
		if controparte and controparte.get("counterparty_account_number_format") == "IBAN":
			return controparte["counterparty_account_number"]
	return None


# ---------------------------------------------------------------------------
# Indirizzi per il Desk (whitelisted)
# ---------------------------------------------------------------------------

@frappe.whitelist()
def start_oauth_flow(connection: str) -> dict:
	"""L'indirizzo del consenso di Qonto per il collegamento indicato (pulsante «Connetti a Qonto»)."""
	return collegamenti.avvia_consenso(COLLEGAMENTO, connection)


@frappe.whitelist()
def callback(code: str | None = None, state: str | None = None, error: str | None = None, error_description: str | None = None) -> None:
	"""Il ritorno da Qonto dopo il consenso: verifica lo stato firmato, scambia il codice con le chiavi, le salva e
	riporta al collegamento."""
	if error:
		frappe.throw(_("Qonto non ha dato il consenso: {0}").format(error_description or error))
	if not code:
		frappe.throw(_("Callback senza code."))
	connection_name = verifica_stato(state)
	frappe.has_permission(DOCTYPE, "write", doc=connection_name, throw=True)
	conn = frappe.get_doc(DOCTYPE, connection_name)

	chiavi = _chiedi_chiavi(conn, {"grant_type": "authorization_code", "code": code, "redirect_uri": conn.redirect_uri})
	_salva_chiavi(connection_name, chiavi)
	frappe.db.set_value(
		DOCTYPE, connection_name, {"connection_status": CONNECTION_STATUS_CONNECTED, "last_auth_error": None, "reauth_notified_at": None}
	)
	frappe.db.commit()

	frappe.local.response["type"] = "redirect"
	frappe.local.response["location"] = get_url_to_form(DOCTYPE, connection_name)


@frappe.whitelist()
def list_accounts(connection: str) -> list[dict]:
	"""I conti di Qonto, e quali sono già mappati a un Bank Account ERPNext."""
	frappe.has_permission(DOCTYPE, "read", doc=connection, throw=True)
	accounts = QontoAPIClient(connection).conti()
	mapped = collegamenti.mappature(COLLEGAMENTO, [a["id"] for a in accounts])
	return [
		{
			"uuid": a["id"],
			"name": a["name"],
			"currency": a["currency"],
			"balance": a["balance"],
			"state": a["status"],
			"mapped_to": mapped.get(a["id"]),
		}
		for a in accounts
	]


@frappe.whitelist()
def unmap_account(bank_account: str) -> str:
	"""Rimuove `qonto_account_id` dal Bank Account indicato."""
	return collegamenti.togli_conto(COLLEGAMENTO, bank_account)


@frappe.whitelist()
def map_account_to_bank_account(connection: str, conto: str, bank_account: str) -> str:
	"""Setta `qonto_account_id` sul Bank Account indicato. Idempotente."""
	return collegamenti.mappa_conto(COLLEGAMENTO, connection, conto, bank_account)


def saldo(bank_account: str) -> float:
	"""Il saldo vero del conto Qonto mappato sul Bank Account: quello disponibile, lo stesso dell'app. `balance` non conta
	i movimenti in sospeso."""
	return collegamenti.saldo(COLLEGAMENTO, bank_account, lambda collegamento: QontoAPIClient(collegamento).conti(), "authorized_balance")
