# Copyright (c) 2026, Solede SA and contributors
# For license information, please see license.txt
"""Le parti comuni dei collegamenti diretti alle banche (Revolut Connection, Qonto Connection): lo stato firmato del
consenso, «serve una nuova autorizzazione», i conti della banca mappati sui Bank Account, il giro dei movimenti e i
confronti con quelli già importati. Il client e la lettura dei movimenti di ogni banca stanno nei loro moduli, che
importano da qui e si descrivono con un `Diretto`."""

from __future__ import annotations

import hashlib
import hmac
import secrets
from collections.abc import Callable
from datetime import datetime, time, timedelta, timezone
from typing import NamedTuple

import frappe
from frappe import _
from frappe.utils import flt, get_datetime, get_url_to_form, getdate, now_datetime
from frappe.utils.user import get_users_with_role

from solede_openbanking import spese_bancarie

# Stati di un collegamento (campo `connection_status`)
CONNECTION_STATUS_NEVER = "Never Connected"
CONNECTION_STATUS_CONNECTED = "Connected"
CONNECTION_STATUS_NEEDS_REAUTH = "Needs Reauth"


class Diretto(NamedTuple):
	"""Un collegamento diretto a una banca, come lo descrive il suo modulo: è il primo argomento delle funzioni comuni."""

	doctype: str  # il DocType del collegamento
	banca: str  # il nome della banca nei testi
	campo: str  # il campo del Bank Account che porta il suo conto in quella banca
	rifiuto: type[Exception]  # la banca rifiuta l'accesso: serve un nuovo consenso
	consent_url: Callable  # collegamento -> indirizzo del consenso


REAUTH_NOTIFY_COOLDOWN_HOURS = 24

# Confrontati con la banca ma mai corretti qui: la riga può essere già riconciliata
COMPARED_FIELDS = ("date", "deposit", "withdrawal", "included_fee")

ANNULLATO = "{0} ha annullato questo movimento"


def iban_pulito(valore: str | None) -> str:
	return (valore or "").replace(" ", "").upper()


def iso8601(value: datetime) -> str:
	"""Il momento in tempo universale, come lo vogliono le banche (senza fuso è già universale)."""
	if value.tzinfo is None:
		value = value.replace(tzinfo=timezone.utc)
	return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def valida(collegamento) -> None:
	"""I controlli comuni al salvataggio di un collegamento."""
	if not collegamento.redirect_uri.startswith(("http://", "https://")):
		frappe.throw(_("Redirect URI deve iniziare con http:// o https://."))
	# Il consenso dato vale per i permessi di allora: cambiati i permessi, va rifatto.
	if not collegamento.is_new() and collegamento.has_value_changed("permessi") and collegamento.connection_status == CONNECTION_STATUS_CONNECTED:
		collegamento.connection_status = CONNECTION_STATUS_NEEDS_REAUTH


# ---------------------------------------------------------------------------
# Stato firmato del consenso: al ritorno dalla banca dice di quale collegamento si tratta e che la richiesta è nostra
# ---------------------------------------------------------------------------

_STATE_NONCE_BYTES = 16


def _state_secret() -> bytes:
	secret = frappe.local.conf.get("secret_key") or frappe.local.conf.get("encryption_key")
	if not secret:
		frappe.throw(_("Site config senza secret_key/encryption_key — impossibile firmare lo state OAuth."))
	return secret.encode("utf-8")


def _firma(connection_name: str, nonce: str) -> str:
	return hmac.new(_state_secret(), f"{connection_name}|{nonce}".encode(), hashlib.sha256).hexdigest()


def stato_firmato(connection_name: str) -> str:
	nonce = secrets.token_hex(_STATE_NONCE_BYTES)
	return f"{connection_name}|{nonce}|{_firma(connection_name, nonce)}"


def verifica_stato(state: str) -> str:
	"""Restituisce il connection_name se la firma è valida, altrimenti solleva."""
	parts = (state or "").split("|")
	if len(parts) != 3:
		frappe.throw(_("State OAuth malformato."))
	connection_name, nonce, mac = parts
	if not hmac.compare_digest(_firma(connection_name, nonce), mac):
		frappe.throw(_("State OAuth non verificato (HMAC mismatch)."))
	return connection_name


def avvia_consenso(diretto: Diretto, connection: str) -> dict:
	"""L'indirizzo del consenso della banca per il collegamento indicato (pulsante «Connetti a …»)."""
	frappe.has_permission(diretto.doctype, "write", doc=connection, throw=True)
	conn = frappe.get_doc(diretto.doctype, connection)
	if not conn.is_active:
		frappe.throw(_("{0} {1} non è attiva.").format(diretto.doctype, connection))
	return {"consent_url": diretto.consent_url(conn)}


# ---------------------------------------------------------------------------
# Serve una nuova autorizzazione
# ---------------------------------------------------------------------------

def rifiuto_oauth(response) -> str | None:
	"""Il motivo, se la risposta alla richiesta delle chiavi è un rifiuto dell'accesso (consenso revocato o scaduto,
	applicazione cancellata); None per ogni altra risposta."""
	if response.status_code not in (400, 401):
		return None
	try:
		err = response.json()
	except ValueError:
		return None
	if err.get("error") not in ("invalid_grant", "invalid_client", "unauthorized_client"):
		return None
	return err.get("error_description") or err["error"]


def da_autorizzare_di_nuovo(diretto: Diretto, connection_name: str, error_msg: str) -> None:
	"""Segna il collegamento «Needs Reauth», lo scrive nell'Error Log e avvisa i responsabili contabili (una volta al
	giorno al massimo)."""
	doctype, banca = diretto.doctype, diretto.banca
	conn = frappe.get_doc(doctype, connection_name)
	conn.db_set("connection_status", CONNECTION_STATUS_NEEDS_REAUTH, update_modified=False)
	conn.db_set("last_auth_error", error_msg, update_modified=False)
	frappe.log_error(
		message=f"{banca} refresh_token revocato per {connection_name}: {error_msg}",
		title=f"{banca}: serve una nuova autorizzazione",
	)

	notified_at = conn.reauth_notified_at
	if notified_at and (now_datetime() - get_datetime(notified_at)).total_seconds() / 3600 < REAUTH_NOTIFY_COOLDOWN_HOURS:
		return

	destinatari = get_users_with_role("Accounts Manager")
	if not destinatari:
		frappe.throw(f"{banca} {connection_name} va autorizzato di nuovo, ma nessun utente ha il ruolo Accounts Manager per riceverne l'avviso.")
	frappe.sendmail(
		recipients=destinatari,
		subject=f"[{banca.upper()}] Re-autorizzazione richiesta — {conn.bank}",
		message=f"""
			<p>Il refresh_token per la connessione {banca} <strong>{conn.bank}</strong>
			è stato rifiutato dalla banca (probabile revoca dal Portal o app cancellata).</p>
			<p>Errore: <code>{frappe.utils.escape_html(error_msg)}</code></p>
			<p>Il sync orario è in pausa per questa connessione. Per riattivarla:</p>
			<ol>
				<li><a href="{diretto.consent_url(conn)}">Click qui per ri-autorizzare in {banca}</a> (apre il consent screen)</li>
				<li>Approva i permessi ({conn.permessi})</li>
				<li>Verrai reindirizzato al record <a href="{get_url_to_form(doctype, connection_name)}">{connection_name}</a></li>
				<li>Il sync orario riprenderà al prossimo giro da
					<code>{conn.last_sync_at or conn.cutover_date}</code> — nessuna transazione persa</li>
			</ol>
		""",
		reference_doctype=doctype,
		reference_name=connection_name,
		now=True,
	)
	conn.db_set("reauth_notified_at", now_datetime(), update_modified=False)


def dal_desk(diretto: Diretto, connection_name: str, lavoro):
	"""Un'azione chiesta dal Desk su un collegamento (`lavoro()`), col permesso di scrittura. Se la banca rifiuta
	l'accesso, il collegamento viene segnato da autorizzare di nuovo e l'errore lo dice."""
	frappe.has_permission(diretto.doctype, "write", doc=connection_name, throw=True)
	try:
		return lavoro()
	except diretto.rifiuto as errore:
		da_autorizzare_di_nuovo(diretto, connection_name, str(errore))
		frappe.throw(
			f"Refresh token {diretto.banca} revocato: la connessione è stata marcata 'Needs Reauth'. "
			f"Apri il record e clicca 'Riconnetti'. Dettaglio: {errore}"
		)


# ---------------------------------------------------------------------------
# Conti della banca mappati sui Bank Account
# ---------------------------------------------------------------------------

def conti_mappati(diretto: Diretto, **filtri):
	"""I Bank Account collegati a un conto di quella banca (`conto` = il suo identificativo lì): dove entrano i
	movimenti, e di quali società."""
	return frappe.get_all(
		"Bank Account",
		filters={diretto.campo: ["is", "set"], "disabled": 0, **filtri},
		fields=["name", "company", "bank", f"{diretto.campo} as conto"],
	)


def mappature(diretto: Diretto, conti: list[str]) -> dict:
	"""Identificativo del conto in banca -> Bank Account e società, per i conti già mappati."""
	if not conti:
		return {}
	righe = frappe.get_all("Bank Account", filters={diretto.campo: ["in", conti]}, fields=["name", "company", f"{diretto.campo} as conto"])
	return {r.conto: {"bank_account": r.name, "company": r.company} for r in righe}


def mappa_conto(diretto: Diretto, connection: str, conto: str, bank_account: str) -> str:
	"""Scrive l'identificativo del conto in banca sul Bank Account indicato. Idempotente."""
	frappe.has_permission(diretto.doctype, "read", doc=connection, throw=True)
	frappe.has_permission("Bank Account", "write", doc=bank_account, throw=True)
	if not frappe.db.exists(diretto.doctype, connection):
		frappe.throw(_("{0} {1} non trovata.").format(diretto.doctype, connection))
	if not frappe.db.exists("Bank Account", bank_account):
		frappe.throw(_("Bank Account {0} non trovato.").format(bank_account))

	# Un conto della banca sta su un solo Bank Account
	other = frappe.get_all("Bank Account", filters={diretto.campo: conto, "name": ["!=", bank_account]}, pluck="name")
	if other:
		frappe.throw(
			_("Il {0} Account UUID {1} è già mappato al Bank Account {2}. "
			  "Rimuovi la mappatura prima di riassegnarla.").format(diretto.banca, conto, other[0])
		)

	frappe.db.set_value("Bank Account", bank_account, diretto.campo, conto)
	frappe.db.commit()
	return bank_account


def togli_conto(diretto: Diretto, bank_account: str) -> str:
	"""Toglie dal Bank Account indicato l'identificativo del conto in banca."""
	frappe.has_permission("Bank Account", "write", doc=bank_account, throw=True)
	if not frappe.db.exists("Bank Account", bank_account):
		frappe.throw(_("Bank Account {0} non trovato.").format(bank_account))
	frappe.db.set_value("Bank Account", bank_account, diretto.campo, None)
	frappe.db.commit()
	return bank_account


def saldo(diretto: Diretto, bank_account: str, conti, campo: str = "balance") -> float:
	"""Il saldo vero del conto della banca mappato sul Bank Account, in sola lettura: quello che conta già i movimenti in
	sospeso, che la banca tiene in `campo`. `conti(collegamento)` dà i conti della banca coi saldi (il collegamento ha il
	nome della banca del Bank Account)."""
	conto, banca = frappe.db.get_value("Bank Account", bank_account, [diretto.campo, "bank"])
	for c in conti(banca):
		if c["id"] == conto:
			return float(c[campo])
	frappe.throw(_("Il conto {0} {1} di {2} non c'è fra quelli del collegamento {3}.").format(diretto.banca, conto, bank_account, banca))


# ---------------------------------------------------------------------------
# Il giro dei movimenti
# ---------------------------------------------------------------------------

def giro(diretto: Diretto, uno, non_riuscito: str, **filtri) -> None:
	"""Giro pianificato: `uno(nome)` su ogni collegamento attivo e collegato (più `filtri`). Un collegamento che non va,
	anche nel segnarlo da autorizzare di nuovo, non ferma gli altri: finisce nell'Error Log con `non_riuscito`."""
	connections = frappe.get_all(
		diretto.doctype, filters={"is_active": 1, "connection_status": CONNECTION_STATUS_CONNECTED, **filtri}, pluck="name",
	)
	for connection_name in connections:
		try:
			try:
				uno(connection_name)
			except diretto.rifiuto as e:
				da_autorizzare_di_nuovo(diretto, connection_name, str(e))
		except Exception:
			frappe.log_error(title=f"{diretto.banca}: {non_riuscito} {connection_name}")


def importa_dal(conn):
	"""La data di partenza dei movimenti di un collegamento: quelli di prima sono di un'altra fonte e non entrano mai. Un
	collegamento che non importa i movimenti non ne ha."""
	if not conn.importa_movimenti:
		frappe.throw(f"{conn.name} non importa i movimenti: serve solo ai bonifici, i movimenti di quel conto arrivano da un'altra fonte.")
	return getdate(conn.cutover_date)


def sincronizza(diretto: Diretto, conn, scarica, sovrapposizione_giorni: int) -> dict:
	"""Giro di un collegamento (`conn`, il suo documento): `scarica(dal, al)` da `last_sync_at` (o dalla data di
	partenza), poi il cursore avanza e girano le regole dei movimenti per le società dei conti di quella banca (un
	movimento appena entrato non aspetta il giro di un'altra fonte). Ogni giro rilegge `sovrapposizione_giorni` indietro,
	mai sotto la data di partenza: prima i movimenti sono di un'altra fonte."""
	partenza = datetime.combine(get_datetime(conn.cutover_date).date(), time.min, tzinfo=timezone.utc)
	from_dt = (
		max(get_datetime(conn.last_sync_at).replace(tzinfo=timezone.utc) - timedelta(days=sovrapposizione_giorni), partenza)
		if conn.last_sync_at
		else partenza
	)
	to_dt = now_datetime()

	result = scarica(from_dt, to_dt)

	conn.db_set("last_sync_at", to_dt, update_modified=False)
	frappe.db.commit()
	for company in {conto.company for conto in conti_mappati(diretto)}:
		spese_bancarie.registra(company)
	return result


def recupera(diretto: Diretto, connection_name: str, from_date: str, scarica) -> dict:
	"""Recupero manuale dal Desk: `scarica(dal)` rilegge lo storico della banca da `from_date`, senza toccare
	`last_sync_at` (il cursore del giro resta dov'è, niente buchi)."""
	from_dt = get_datetime(from_date)
	if not from_dt:
		frappe.throw("Data di partenza non valida.")
	if from_dt > now_datetime():
		frappe.throw("La data di partenza non può essere nel futuro.")
	result = dal_desk(diretto, connection_name, lambda: scarica(from_dt))
	frappe.db.commit()
	return result


# ---------------------------------------------------------------------------
# Movimenti già importati
# ---------------------------------------------------------------------------

def gia_importato(normalized: dict, bank_account: str, *campi):
	"""La Bank Transaction di quel movimento della banca su quel conto, se c'è già: coi campi da confrontare e `campi`."""
	return frappe.db.get_value(
		"Bank Transaction",
		{"transaction_id": normalized["transaction_id"], "bank_account": bank_account},
		["name", "revolut_in_sospeso", *campi, *COMPARED_FIELDS],
		as_dict=True,
	)


def aggiorna_importato(diretto: Diretto, existing, normalized: dict, altri: dict | None = None) -> tuple[bool, list[dict]]:
	"""Un movimento già entrato (`existing`, da `gia_importato`) che la banca rimanda: se era in sospeso la segue, più i
	campi `altri` di quella banca. Torna se è cambiato qualcosa e le differenze rimaste, per l'esito del giro."""
	updates = {**(altri or {}), **_segui_sospeso(diretto, existing, normalized)}
	if updates:
		frappe.db.set_value("Bank Transaction", existing.name, updates, update_modified=False)
	differences = differenze(existing, normalized)
	return bool(updates), [{"bank_transaction": existing.name, "differences": differences}] if differences else []


def _segui_sospeso(diretto: Diretto, existing, normalized: dict) -> dict:
	"""I campi da aggiornare su un movimento entrato in sospeso, scritti anche su `existing` perché non sono differenze.
	Quando la banca lo completa il segno se ne va e il giorno diventa quello di completamento, come per i movimenti
	arrivati già completati. L'importo può cambiare (un pagamento in valuta): segue la banca finché il movimento non è
	abbinato; se lo è già non si tocca e, al completamento, lo dice un avviso."""
	if not existing.revolut_in_sospeso:
		return {}
	completato = not normalized["revolut_in_sospeso"]
	updates = {"revolut_in_sospeso": 0, "date": normalized["date"]} if completato else {}
	importi = {campo: valori for campo, valori in differenze(existing, normalized).items() if campo != "date"}
	if importi:
		bt = frappe.get_doc("Bank Transaction", existing.name)
		if not bt.payment_entries:
			updates.update({campo: banca for campo, (_nostro, banca) in importi.items()})
			updates["unallocated_amount"] = abs(normalized["withdrawal"] - normalized["deposit"])
		elif completato:
			dettaglio = "; ".join(f"{_(bt.meta.get_label(campo))}: {nostro} -> {banca}" for campo, (nostro, banca) in importi.items())
			_avvisa_gia_abbinato(
				bt, f"{diretto.banca} ha cambiato questo movimento", dettaglio, "corretta",
				f"{diretto.banca} ha cambiato un movimento già abbinato: {bt.name}",
			)
	existing.update(updates)
	return updates


def differenze(existing, normalized: dict) -> dict:
	"""{campo: (ERPNext, banca)} per i campi di COMPARED_FIELDS che non coincidono."""
	differences = {}
	for field in COMPARED_FIELDS:
		ours, theirs = _comparable(field, existing.get(field)), _comparable(field, normalized[field])
		if ours != theirs:
			differences[field] = (ours, theirs)
	return differences


def _comparable(field: str, value):
	"""Data in ISO, importi a due decimali."""
	return str(getdate(value)) if field == "date" else flt(value, 2)


def annulla_movimento(diretto: Diretto, transaction_id: str, stato: str, prima: str = "abbinato a {0}", **filtri) -> list[dict]:
	"""Un movimento già entrato che la banca ha annullato (`stato` è il suo, per esempio declined o reversed): non è
	avvenuto. Se non è abbinato a nulla si annulla anche qui. Se è già abbinato non si disfa niente: va fra le differenze
	dell'esito (`prima` dice com'era) e parte l'avviso, perché la registrazione va disfatta a mano. `filtri` restringe i
	movimenti che la banca può annullare."""
	banca = diretto.banca
	esito = []
	for name in frappe.get_all("Bank Transaction", filters={"transaction_id": transaction_id, "docstatus": 1, **filtri}, pluck="name"):
		bt = frappe.get_doc("Bank Transaction", name)
		if not bt.payment_entries:
			bt.cancel()
			continue
		esito.append({"bank_transaction": name, "differences": {"state": (prima.format(_abbinato(bt)), stato)}})
		_avvisa_gia_abbinato(bt, ANNULLATO.format(banca), stato, "disfatta", f"{banca} ha annullato un movimento già abbinato: {name}")
	return esito


def _abbinato(bt) -> str:
	return ", ".join(p.payment_entry for p in bt.payment_entries)


def _avvisa_gia_abbinato(bt, fatto: str, dettaglio: str, da_fare: str, titolo: str) -> None:
	"""La banca ha cambiato un movimento già abbinato: qui non si disfa niente, la registrazione la sistema una persona.
	Lo dicono un commento sul movimento e l'Error Log, una volta sola per `fatto`: il giro lo rilegge per giorni."""
	if frappe.db.exists("Comment", {"reference_doctype": "Bank Transaction", "reference_name": bt.name, "content": ["like", f"%{fatto}%"]}):
		return
	testo = f"{fatto} ({dettaglio}), ma è già abbinato a {_abbinato(bt)}: la registrazione va {da_fare} a mano."
	bt.add_comment("Comment", testo)
	frappe.log_error(title=titolo, message=testo)
