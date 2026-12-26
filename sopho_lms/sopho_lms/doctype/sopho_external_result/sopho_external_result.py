# SPDX-FileCopyrightText: 2026 Egor Surov
# SPDX-License-Identifier: AGPL-3.0-or-later

import frappe
from frappe.model.document import Document


class SophoExternalResult(Document):
	"""One score received for a member and a placement; written only by sopho_lms.results."""


def on_doctype_update():
	# A re-sent result carries the same timestamp: one row per (placement, member, timestamp).
	# Plain columns rather than a hash of them -- a hash of the member's e-mail would outlive the
	# rename a Personal Data Deletion Request makes and let anyone holding the e-mail find the rows.
	frappe.db.add_unique(
		"Sopho External Result",
		["placement", "member", "score_timestamp"],
		constraint_name="unique_placement_member_timestamp",
	)
	# Re-judging walks a placement's results by name (rejudge._chunk).
	frappe.db.add_index("Sopho External Result", ["placement", "name"], index_name="placement_name")
	# The course's results page groups a course's results by member and placement (results.summaries).
	frappe.db.add_index("Sopho External Result", ["course", "member", "placement"], index_name="course_member_placement")
