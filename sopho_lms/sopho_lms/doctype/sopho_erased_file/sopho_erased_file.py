# SPDX-FileCopyrightText: 2026 Egor Surov
# SPDX-License-Identifier: AGPL-3.0-or-later

import frappe
from frappe.model.document import Document


class SophoErasedFile(Document):
	"""A file still to be deleted from the disk; written and removed only by sopho_lms.erased_files, by
	plain statements. A save or a delete through the desk or the API is refused."""

	def validate(self):
		frappe.throw("A file to delete is recorded by the site's privacy functions only.", frappe.PermissionError)

	def on_trash(self):
		frappe.throw("A file to delete is forgotten once it is deleted.", frappe.PermissionError)
