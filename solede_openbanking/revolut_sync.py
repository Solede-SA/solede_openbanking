# Copyright (c) 2026, Solede SA and contributors
# For license information, please see license.txt
"""Movimenti dal collegamento diretto a Revolut Business: giro orario, «Sync Now», recupero da una data. Una
commissione compresa nel movimento nuovo diventa subito una spesa bancaria, se il collegamento lo chiede."""

from __future__ import annotations

import frappe
from frappe.utils import getdate, now_datetime

from solede_openbanking import collegamenti, spese_bancarie
from solede_openbanking.api.revolut import (
	ANNULLATI,
	COLLEGAMENTO,
	RevolutAPIClient,
	normalize_revolut_api_tx,
	stato_revolut,
)
from solede_openbanking.solede_openbanking.doctype.csv_bank_import.csv_bank_import import (
	insert_bank_transaction,
)

# Giorni riletti a ogni sync oltre a `last_sync_at`: Revolut filtra su created_at e una carta può restare «pending» per
# giorni; entra subito in sospeso e senza sovrapposizione non verrebbe più riletta quando Revolut la completa o la
# annulla. Idempotente per transaction_id + bank_account.
SYNC_OVERLAP_DAYS = 14

# Dati Revolut riempiti sulla tx già importata (da CSV o da un altro canale) se mancano
BACKFILL_FIELDS = ("revolut_balance_after", "revolut_completed_at", "transaction_type")


def sync_revolut_transactions() -> None:
	"""Giro orario: ogni Revolut Connection attiva, collegata, che importa i movimenti."""
	collegamenti.giro(COLLEGAMENTO, _sync_one_connection, "movimenti non importati da", importa_movimenti=1)


@frappe.whitelist()
def sync_now(connection_name: str) -> dict:
	"""Il giro di una sola Revolut Connection, subito: «Sync Now» sul collegamento e «Aggiorna i movimenti» del
	Riepilogo contabile."""
	return collegamenti.dal_desk(COLLEGAMENTO, connection_name, lambda: _sync_one_connection(connection_name))


def _sync_one_connection(connection_name: str) -> dict:
	"""Sync incrementale: pull da `last_sync_at` (o dalla data di partenza) e avanza il cursore."""
	client = RevolutAPIClient(connection_name)
	return collegamenti.sincronizza(COLLEGAMENTO, client._connection, lambda dal, al: _pull_transactions(client, dal, al), SYNC_OVERLAP_DAYS)


def _pull_transactions(client: RevolutAPIClient, from_dt, to_dt) -> dict:
	"""Scarica e inserisce le transazioni nel range, idempotente per `transaction_id` + Bank Account
	(un cambio tra conti propri ha una leg per conto, stesso id). NON tocca `last_sync_at`:
	la gestione del cursore è del chiamante."""
	connessione = client._connection
	# I movimenti prima della data di partenza sono di un'altra fonte (per esempio ACube): mai reimportati, anche
	# quando il giro rilegge SYNC_OVERLAP_DAYS indietro.
	partenza = collegamenti.importa_dal(connessione)
	# revolut_account_id → (Bank Account, company), una volta sola
	account_map = {ba.conto: (ba.name, ba.company) for ba in collegamenti.conti_mappati(COLLEGAMENTO)}
	# La commissione compresa nel movimento si registra subito come spesa bancaria, se il collegamento lo chiede.
	conto_commissioni = connessione.conto_commissioni if connessione.registra_commissioni else None

	created = skipped = updated = unmapped = 0
	mismatches = []
	for tx in client.iter_transactions(from_dt, to_dt):
		if stato_revolut(tx) in ANNULLATI:
			# Solo un movimento entrato in sospeso può finire annullato
			mismatches += collegamenti.annulla_movimento(COLLEGAMENTO, tx.get("id"), stato_revolut(tx), "in sospeso, abbinato a {0}", revolut_in_sospeso=1)
		for normalized in normalize_revolut_api_tx(tx):
			if getdate(normalized["date"]) < partenza:
				skipped += 1
				continue
			mapping = account_map.get(normalized.get("_account_id") or "")
			if not mapping:
				unmapped += 1
				continue
			bank_account, company = mapping

			existing = collegamenti.gia_importato(normalized, bank_account, "revolut_in_sospeso", *BACKFILL_FIELDS)
			if not existing:
				nuovo = insert_bank_transaction(bank_account, company, normalized, ignore_permissions=True)
				if conto_commissioni and normalized.get("included_fee"):
					spese_bancarie.registra_commissione_compresa(frappe.get_doc("Bank Transaction", nuovo), conto_commissioni)
				created += 1
				continue

			completato = existing.revolut_in_sospeso and not normalized["revolut_in_sospeso"]
			if completato:
				# Il giorno diventa quello di completamento, come per i movimenti arrivati già completati: non è una differenza
				existing.date = normalized["date"]

			differences = collegamenti.differenze(existing, normalized)
			if differences:
				mismatches.append({"bank_transaction": existing.name, "differences": differences})

			updates = _backfill_updates(existing, normalized)
			if completato:
				updates.update(revolut_in_sospeso=0, date=existing.date)
			if updates:
				frappe.db.set_value("Bank Transaction", existing.name, updates, update_modified=False)
				updated += 1
			else:
				skipped += 1

	return {
		"created": created,
		"skipped": skipped,
		"updated": updated,
		"unmapped": unmapped,
		"mismatches": mismatches,
	}


def _backfill_updates(existing, normalized: dict) -> dict:
	"""Campi di BACKFILL_FIELDS vuoti sulla tx già importata e presenti nella voce Revolut."""
	return {
		field: normalized[field]
		for field in BACKFILL_FIELDS
		if normalized.get(field) not in (None, "") and not existing.get(field)
	}


@frappe.whitelist()
def backfill_connection(connection_name: str, from_date: str) -> dict:
	"""Recupero manuale: ri-scarica lo storico Revolut da `from_date` a ora, senza toccare `last_sync_at` (il cursore
	del giro resta dov'è, niente buchi). Idempotente per `transaction_id`: inserisce solo le transazioni mancanti, per
	esempio dopo aver mappato un nuovo conto Revolut su un Bank Account."""
	return collegamenti.recupera(COLLEGAMENTO, connection_name, from_date, lambda dal: _pull_transactions(RevolutAPIClient(connection_name), dal, now_datetime()))
