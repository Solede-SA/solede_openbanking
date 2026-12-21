# Copyright (c) 2026, Solede SA and contributors
# For license information, please see license.txt
"""Movimenti dal collegamento diretto a Qonto: giro ogni 20 minuti (chiave d'accesso tenuta valida, poi movimenti),
«Sync Now», recupero da una data. I movimenti in sospeso entrano subito, perché il saldo disponibile di Qonto li conta
già: il giro li completa quando Qonto li regola, o li annulla."""

from __future__ import annotations

import frappe
from frappe.utils import add_to_date, getdate, now_datetime

from solede_openbanking import collegamenti
from solede_openbanking.api.qonto import (
	COLLEGAMENTO,
	DOCTYPE,
	RINNOVA_ENTRO_MINUTI,
	QontoAPIClient,
	non_avvenuto,
	normalize_qonto_tx,
	rinnova_accesso,
)
from solede_openbanking.solede_openbanking.doctype.csv_bank_import.csv_bank_import import (
	insert_bank_transaction,
)

# Giorni riletti a ogni giro oltre a `last_sync_at`: Qonto filtra su `updated_at`, che cambia a ogni cambio di stato, e
# basta un margine per i giri saltati. Idempotente per transaction_id + bank_account.
SYNC_OVERLAP_DAYS = 1


def giro() -> None:
	"""Ogni 20 minuti, nello stesso lavoro e in quest'ordine: chiavi d'accesso rinnovate, poi movimenti. Un rinnovo brucia
	subito la chiave d'accesso vecchia: un giro dei movimenti in un altro lavoro che la stesse usando avrebbe un 401. Il
	rinnovo conferma subito, quindi i movimenti leggono la chiave nuova."""
	rinnova_accessi()
	sync_qonto_transactions()


def rinnova_accessi() -> None:
	"""La chiave d'accesso di ogni collegamento attivo e collegato resta valida, anche di quelli che
	servono solo ai bonifici. Si guardano solo i collegamenti la cui chiave sta per scadere."""
	scade_entro = add_to_date(now_datetime(), minutes=RINNOVA_ENTRO_MINUTI)
	collegamenti.giro(COLLEGAMENTO, rinnova_accesso, "accesso non rinnovato per", access_token_scade=["<=", scade_entro])


@frappe.whitelist()
def rinnova(connection_name: str) -> str:
	"""«Rinnova l'accesso»: una chiave d'accesso nuova subito, qualunque sia la scadenza di quella salvata."""
	collegamenti.dal_desk(COLLEGAMENTO, connection_name, lambda: rinnova_accesso(connection_name, entro_minuti=24 * 60))
	return str(frappe.db.get_value(DOCTYPE, connection_name, "access_token_scade"))


def sync_qonto_transactions() -> None:
	"""I movimenti di ogni Qonto Connection attiva, collegata, che importa i movimenti."""
	collegamenti.giro(COLLEGAMENTO, _sync_one_connection, "movimenti non importati da", importa_movimenti=1)


@frappe.whitelist()
def sync_now(connection_name: str) -> dict:
	"""Il giro di una sola Qonto Connection, subito: «Sync Now» sul collegamento e «Aggiorna i movimenti» del Riepilogo
	contabile."""
	return collegamenti.dal_desk(COLLEGAMENTO, connection_name, lambda: _sync_one_connection(connection_name))


def _sync_one_connection(connection_name: str) -> dict:
	client = QontoAPIClient(connection_name)
	return collegamenti.sincronizza(COLLEGAMENTO, client._connection, lambda dal, _al: _pull_transactions(client, dal), SYNC_OVERLAP_DAYS)


def _pull_transactions(client: QontoAPIClient, from_dt) -> dict:
	"""Scarica e inserisce i movimenti cambiati da `from_dt`, conto per conto, idempotente per `transaction_id` + Bank
	Account. NON tocca `last_sync_at`: la gestione del cursore è del chiamante."""
	connessione = client._connection
	partenza = collegamenti.importa_dal(connessione)

	created = skipped = updated = 0
	mismatches = []
	for conto in collegamenti.conti_mappati(COLLEGAMENTO, bank=connessione.bank):
		for tx in client.iter_movimenti(conto.conto, from_dt):
			if motivo := non_avvenuto(tx):
				mismatches += collegamenti.annulla_movimento(COLLEGAMENTO, tx["id"], motivo)
				continue
			normalized = normalize_qonto_tx(tx)
			if getdate(normalized["date"]) < partenza:
				skipped += 1
				continue
			existing = collegamenti.gia_importato(normalized, conto.name)
			if not existing:
				insert_bank_transaction(conto.name, conto.company, normalized, ignore_permissions=True)
				created += 1
				continue
			cambiato, differenze = collegamenti.aggiorna_importato(COLLEGAMENTO, existing, normalized)
			mismatches += differenze
			updated += cambiato
			skipped += not cambiato

	# Stesse voci dell'esito di Revolut, per la finestra comune del Desk: qui niente resta non mappato
	return {"created": created, "skipped": skipped, "updated": updated, "unmapped": 0, "mismatches": mismatches}


@frappe.whitelist()
def backfill_connection(connection_name: str, from_date: str) -> dict:
	"""Recupero manuale: rilegge lo storico di Qonto da `from_date` a ora. Idempotente: inserisce solo i movimenti
	mancanti, per esempio dopo aver mappato un nuovo conto su un Bank Account."""
	return collegamenti.recupera(COLLEGAMENTO, connection_name, from_date, lambda dal: _pull_transactions(QontoAPIClient(connection_name), dal))
