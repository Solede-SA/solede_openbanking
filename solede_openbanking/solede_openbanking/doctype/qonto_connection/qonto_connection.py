# Copyright (c) 2026, Solede SA and contributors
# For license information, please see license.txt

from frappe.model.document import Document

from solede_openbanking import collegamenti


class QontoConnection(Document):
	def validate(self):
		collegamenti.valida(self)
