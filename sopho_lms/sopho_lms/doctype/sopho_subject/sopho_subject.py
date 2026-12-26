# SPDX-FileCopyrightText: 2026 Egor Surov
# SPDX-License-Identifier: AGPL-3.0-or-later

import frappe
from frappe.model.document import Document


class SophoSubject(Document):
	"""The site's pseudonymous id of a person; written only by sopho_lms.privacy (its inserts under
	the flag below, every other write a plain one). A save or a delete through the desk or the API
	-- which would change a subject, its user or its flags, or drop a tombstone -- is refused."""

	def validate(self):
		if not frappe.flags.get("sopho_subject_write"):
			frappe.throw("A subject is written by the site's privacy functions only.", frappe.PermissionError)

	def on_trash(self):
		frappe.throw("A subject is never deleted (a retired one is the tombstone).", frappe.PermissionError)
