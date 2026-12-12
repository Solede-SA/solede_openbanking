# Copyright (c) 2026, Solede SA and contributors
# For license information, please see license.txt
"""I collegamenti diretti alle banche (Revolut, Qonto) visti da fuori, cioè dal contabile: le fonti dei conti e la banca
da cui una società paga. Ogni client che paga offre le stesse cose: `MODO` («bozza» da inviare dall'app, o «conferma»
sul telefono dentro Esegui), `SITO`, `verifica_nome`, `paga`, `annulla_pagamento`, `in_attesa`."""

from functools import partial

import frappe
from frappe import _

from solede_openbanking import collegamenti, qonto_sync, revolut_sync
from solede_openbanking.api import qonto, revolut

# Ogni banca: il suo collegamento (`collegamenti.Diretto`), il client, il saldo vero di un conto e il giro di un collegamento
BANCHE = (
	frappe._dict(collegamento=revolut.COLLEGAMENTO, client=revolut.RevolutAPIClient, saldo=revolut.saldo, aggiorna=revolut_sync.sync_now),
	frappe._dict(collegamento=qonto.COLLEGAMENTO, client=qonto.QontoAPIClient, saldo=qonto.saldo, aggiorna=qonto_sync.sync_now),
)

PER_PAGARE = {"is_active": 1, "permessi": "READ,WRITE"}


def fonti(company: str) -> dict:
	"""Bank Account -> la sua fonte, per i conti della società collegati in modo diretto: `nome` (la banca, che è anche
	il nome del collegamento), `saldo` legge il saldo vero, `aggiorna` porta subito i movimenti nuovi."""
	return {
		conto.name: frappe._dict(nome=conto.bank, saldo=partial(banca.saldo, conto.name), aggiorna=partial(banca.aggiorna, conto.bank))
		for banca in BANCHE
		for conto in collegamenti.conti_mappati(banca.collegamento, company=company, is_company_account=1)
	}


def possono_pagare() -> bool:
	"""C'è un collegamento coi permessi per i bonifici, di qualunque banca."""
	return any(frappe.db.exists(banca.collegamento.doctype, PER_PAGARE) for banca in BANCHE)


def per_pagare(company: str):
	"""Il conto da cui la società può fare bonifici: un collegamento attivo coi permessi di scrittura e il conto della
	società in quella banca (il collegamento ha il nome della banca). `banca` è il nome nei testi, `sito` dove si apre,
	`modo` come parte il bonifico, `client()` il client di quella banca. None se la società non ce l'ha."""
	conti = []
	for banca in BANCHE:
		banche = frappe.get_all(banca.collegamento.doctype, filters=PER_PAGARE, pluck="bank")
		if not banche:
			continue
		for conto in frappe.get_all(
			"Bank Account",
			filters={"company": company, "is_company_account": 1, "disabled": 0, "bank": ["in", banche], "iban": ["is", "set"]},
			fields=["name", "bank", "iban"],
		):
			conti.append(frappe._dict(
				collegamento=conto.bank, bank_account=conto.name, iban=collegamenti.iban_pulito(conto.iban),
				banca=banca.collegamento.banca, sito=banca.client.SITO, modo=banca.client.MODO, client=partial(banca.client, conto.bank),
			))
	if not conti:
		return None
	if len(conti) > 1:
		frappe.throw(_("{0} ha più conti collegati per i bonifici: {1}. Ne serve uno solo.").format(company, ", ".join(c.bank_account for c in conti)))
	return conti[0]
