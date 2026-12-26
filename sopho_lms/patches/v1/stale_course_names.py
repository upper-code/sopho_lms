# SPDX-FileCopyrightText: 2026 Egor Surov
# SPDX-License-Identifier: AGPL-3.0-or-later

"""A course's placements and results are stored with its name (Data fields). Before a course's
rename and delete were followed (placements.follow_renamed_course, detach_deleted_course), a
renamed or deleted course left its rows with a name that a new course could take -- LMS names a
course by its title's slug, free again once the course is gone -- and the new course's gradebook
then showed the old one's learners. This patch reports such rows (results.stale_course_names):
"reused" -- the name belongs to a course created after them; "free" -- no course holds it (a course
made or renamed to that name labels them first, placements.detach_orphaned_rows). Nothing is
rewritten here: which course they belonged to is not known any more; the site's operator decides."""

import frappe

from sopho_lms.results import stale_course_names


def execute():
	found = stale_course_names()
	if not found:
		return
	text = "\n".join(f"{row.doctype}: course {row.course} ({row.kind}): {row.rows} rows" for row in found)
	print(f"sopho_lms: placements and results whose course name no course of theirs holds:\n{text}")
	frappe.log_error(title="sopho_lms: placements and results with a stale course name", message=text)
