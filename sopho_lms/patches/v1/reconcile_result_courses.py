# SPDX-FileCopyrightText: 2026 Egor Surov
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Results belong to the course they were scored in (results.summaries, gate.passed_placements).
Before placements were pinned to their course after the first result, a placement could be
saved into another course with results of the old one already stored: those rows keep their
course -- they are that course's history, and nothing about them is rewritten. This patch
reports them (results.divergent_courses), so that a site's operator sees which placements
carry results of more than one course."""

import frappe

from sopho_lms.results import divergent_courses


def execute():
	found = divergent_courses()
	if not found:
		return
	text = "\n".join(
		f"{row.placement} (course {row.placement_course or '-'}): {row.results} results of course {row.result_course or '-'}"
		for row in found
	)
	print(f"sopho_lms: placements with results of another course (kept as that course's history):\n{text}")
	frappe.log_error(title="sopho_lms: placements with results of another course", message=text)
