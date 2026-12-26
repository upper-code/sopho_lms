# SPDX-FileCopyrightText: 2026 Egor Surov
# SPDX-License-Identifier: AGPL-3.0-or-later

import frappe
from frappe.model.document import Document


class SophoArchivedPayment(Document):
	"""A paid LMS Payment of an erased person, cut to what bookkeeping needs (privacy.py, erase
	profile 1). Blocked (the Georgian law's art. 17, GDPR's art. 18): written only by the erasure
	(its insert under the flag below) and deleted only by the daily clean-up after retain_until
	(privacy.expire_archived_payments, a raw delete) -- a save or a delete through the desk or the
	API is refused, whoever asks."""

	def validate(self):
		if not frappe.flags.get("sopho_archive_write"):
			frappe.throw("An archived payment is read-only: written by an erasure only.", frappe.PermissionError)

	def on_trash(self):
		frappe.throw("An archived payment is deleted by its retention term only.", frappe.PermissionError)
