# SPDX-FileCopyrightText: 2026 Egor Surov
# SPDX-License-Identifier: AGPL-3.0-or-later

from urllib.parse import quote

import frappe
from frappe import _
from frappe.utils import cint, flt

from sopho_lms import page_style
from sopho_lms.gate import PLACEMENT
from sopho_lms.placements import is_deleted_course, unrestricted
from sopho_lms.results import UNKNOWN, summaries

no_cache = 1
PAGE_LENGTH = 100


def get_context(context):
	"""/sopho/results: the learner's own Sopho results. ?page=<n> pages through the rows
	(PAGE_LENGTH each, in a stable order: exam, course). A course's results are its gradebook:
	?course=<name> is sent there (/sopho/gradebook/<course>, which decides who may see it)."""
	context.no_cache = 1
	course = frappe.form_dict.course
	if isinstance(course, str) and course:
		frappe.local.flags.redirect_location = "/sopho/gradebook/" + quote(course, safe="")
		raise frappe.Redirect(302)
	if frappe.session.user == "Guest":
		frappe.local.flags.redirect_location = "/login?redirect-to=/sopho/results"
		raise frappe.Redirect

	page = max(cint(frappe.form_dict.page), 1) if isinstance(frappe.form_dict.page, str | int | None) else 1
	found = summaries(member=frappe.session.user, limit=PAGE_LENGTH + 1, offset=(page - 1) * PAGE_LENGTH)
	context.heading = _("My Sopho results")
	# The way to the authors' course pages and gradebooks from LMS's sidebar item
	# (install.add_sidebar_link), also for a course with no placement yet.
	context.authors_courses = authors_courses(frappe.session.user)
	context.page = page
	context.has_next = len(found) > PAGE_LENGTH
	context.rows = rows(found[:PAGE_LENGTH])
	# The base template prints `title` through striptags, which un-escapes: a fixed text there.
	context.title = _("Sopho results")
	page_style.lms_links(context)
	return context


def authors_courses(user: str) -> bool:
	"""Whether the user may open some course's page of Sopho material (www/sopho/course.py): a
	Course Instructor row on a course, or a Moderator or a site administrator."""
	return unrestricted(user) or bool(
		frappe.db.exists("Course Instructor", {"instructor": user, "parenttype": "LMS Course"})
	)


def rows(found: list) -> list:
	"""The page's rows, with the names of their exams, learners and courses read in one query
	each."""
	if not found:
		return []
	placements = {
		row.name: row
		for row in frappe.get_all(
			PLACEMENT,
			filters={"name": ("in", sorted({row.placement for row in found}) or [""])},
			fields=["name", "title", "completion_rule", "pass_percent"],
		)
	}
	names = dict(
		frappe.get_all(
			"User", filters={"name": ("in", sorted({row.member for row in found}) or [""])}, fields=["name", "full_name"], as_list=True
		)
	)
	courses = dict(
		frappe.get_all(
			"LMS Course",
			filters={"name": ("in", sorted({row.course for row in found if row.course}) or [""])},
			fields=["name", "title"],
			as_list=True,
		)
	)
	answer = []
	for row in found:
		place = placements.get(row.placement) or frappe._dict()
		current = row.current
		answer.append(
			frappe._dict(
				member=row.member,
				member_name=names.get(row.member),
				placement=row.placement,
				title=place.title or row.placement,
				course_title=courses.get(row.course)
				or (_("a deleted course") if is_deleted_course(row.course) else row.course),
				rule=place.completion_rule,
				pass_percent=flt(place.pass_percent),
				count=row.attempts,
				current=flt(current.percent, 1) if current and current.percent is not None else None,
				# "none": the current result carried no score (not 0 %); "unknown": a row written
				# before that was recorded, its message redacted since -- 0 % or no score.
				current_state=""
				if not current or current.percent is not None
				else "unknown"
				if current.state == UNKNOWN
				else "none",
				best=flt(row.best, 1) if row.best is not None else None,
				passed=row.passed,
				when=current.at if current else None,
			)
		)
	return answer
