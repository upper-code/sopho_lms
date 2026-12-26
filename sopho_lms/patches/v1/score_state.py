# SPDX-FileCopyrightText: 2026 Egor Surov
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Sopho External Result.score_state for the rows written before it: Scored when the number is
not 0; otherwise from what is kept of the result's message (results.state_from_payload), and
Unknown when that was redacted (a Personal Data Deletion Request) -- 0 % or no score."""

import frappe

from sopho_lms.results import SCORED, state_from_payload

BATCH = 1000


def execute():
	table = "Sopho External Result"
	last = ""
	while True:
		rows = frappe.get_all(
			table,
			filters={"score_state": ("is", "not set"), "name": (">", last)},
			fields=["name", "score_given", "payload"],
			order_by="name asc",
			limit=BATCH,
		)
		if not rows:
			break
		for row in rows:
			state = SCORED if row.score_given else state_from_payload(row.payload)
			frappe.db.set_value(table, row.name, "score_state", state, update_modified=False)
		last = rows[-1].name
		frappe.db.commit()  # nosemgrep: one batch at a time; the filter makes a re-run resume
