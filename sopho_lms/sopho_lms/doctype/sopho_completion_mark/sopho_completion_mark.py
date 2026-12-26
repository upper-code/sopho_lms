# SPDX-FileCopyrightText: 2026 Egor Surov
# SPDX-License-Identifier: AGPL-3.0-or-later

import frappe
from frappe.model.document import Document


class SophoCompletionMark(Document):
	"""A (member, lesson) pair whose LMS progress is brought up to date after a commit; written
	and removed only by sopho_lms.completion."""


def on_doctype_update():
	# One mark per pair: a second passing result before the mark is run finds it.
	frappe.db.add_unique("Sopho Completion Mark", ["member", "lesson"], constraint_name="unique_member_lesson")
