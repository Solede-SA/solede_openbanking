# Copyright (c) 2026, Solede SA and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document

from solede_openbanking import collegamenti


class RevolutConnection(Document):
	def validate(self):
		if self.private_key:
			pk = self.get_password("private_key", raise_exception=False)
			if pk and "BEGIN" not in pk:
				frappe.throw(_("Private Key non valida: il formato deve essere PEM (deve contenere 'BEGIN ... PRIVATE KEY')."))

		collegamenti.valida(self)
