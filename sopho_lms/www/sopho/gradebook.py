# SPDX-FileCopyrightText: 2026 Egor Surov
# SPDX-License-Identifier: AGPL-3.0-or-later

from urllib.parse import quote

import frappe
from frappe import _
from frappe.utils import cint

from sopho_lms import gradebook, page_style
from sopho_lms.www.sopho.course import authored_courses

no_cache = 1


def get_context(context):
	"""/sopho/gradebook/<course>: the course's gradebook (gradebook.py) for its authors and
	Moderators, PAGE_LENGTH learners a page with the filters batch, status and search; the CSV
	button sends the same filters to gradebook.export_csv. /sopho/gradebook alone lists the user's
	courses. The filters and the page come in a POST's body (the page's forms; a
	search only so, never in a URL), the batch, the status and the page also in the query. Never
	stored by a browser or a proxy (Cache-Control: no-store)."""
	context.no_cache = 1
	frappe.local.response_headers["Cache-Control"] = "no-store"
	# A search only from a POST's own body -- a form's or a JSON one (Frappe reads the latter into
	# form_dict only) -- and none at all when the URL carries one, the query of a POST's included
	# (form_dict merges the two): gradebook.html, the filters' form. Then out of form_dict before
	# anything else runs: Frappe's Error Log and frappe.log record it on a fault.
	request = frappe.request
	search = None
	if request and request.method == "POST" and "search" not in request.args:
		search = request.form.get("search")
		if search is None:
			search = frappe.form_dict.get("search")
	gradebook.forget_search()
	course = frappe.form_dict.course
	if frappe.session.user == "Guest":
		target = quote("/sopho/gradebook" + (f"/{course}" if isinstance(course, str) and course else ""), safe="/")
		frappe.local.flags.redirect_location = f"/login?redirect-to={target}"
		raise frappe.Redirect(302)
	# The base template prints `title` through striptags, which un-escapes: a fixed text there.
	context.title = _("Gradebook")
	if not course:
		context.course = None
		context.courses = authored_courses(frappe.session.user)
		context.heading = _("Gradebooks")
		page_style.lms_links(context)
		return context
	course = gradebook.check_course(course)
	form = frappe.form_dict
	page = max(cint(form.page), 1) if isinstance(form.page, str | int | None) else 1
	batches = gradebook.course_batches(course)
	f = gradebook.parse_filters(course, form.batch, form.status, search, batches=batches)
	cols = gradebook.columns(course)
	current = gradebook.current_exams(cols)
	found = gradebook.learners(course, f, current, limit=gradebook.PAGE_LENGTH + 1, offset=(page - 1) * gradebook.PAGE_LENGTH)
	context.course = course
	context.course_title = frappe.db.get_value("LMS Course", course, "title")
	context.heading = _("Gradebook: {0}").format(context.course_title or course)
	page_style.lms_links(context, course)
	context.columns = cols
	context.rows = gradebook.rows(course, cols, found[: gradebook.PAGE_LENGTH])
	context.rejudging = gradebook.rejudging(course)
	# Refused by the export before anything is read: said here, the button left out.
	exported = gradebook.count_learners(course, f, current, include_restricted=False)
	context.csv_too_large = exported * gradebook.csv_width(cols) > gradebook.CSV_CELL_LIMIT
	# The last of the page's reads: the User rows it locks are held for the rest of the request.
	if not gradebook.unchanged(course, found[: gradebook.PAGE_LENGTH], cols):
		raise gradebook.ExportChanged(
			_("A learner's data was restricted or erased, or was being changed, meanwhile: load the page again.")
		)
	context.page = page
	context.has_next = len(found) > gradebook.PAGE_LENGTH
	context.filters = f
	context.batches = batches
	context.statuses = [(status, status_label(status)) for status in gradebook.STATUSES]
	context.state_label = lambda state: gradebook.state_label(state, gradebook.PAGE_CONTEXT)
	context.reason_label = gradebook.reason_label
	context.pages = [(page - 1, _("Previous"))] * (page > 1) + [(page + 1, _("Next"))] * bool(context.has_next)
	return context


def status_label(status: str) -> str:
	return {
		"enrolled": _("enrolled", context="Sopho"),
		"unenrolled": _("not enrolled, with results"),
		"disabled": _("disabled", context="Sopho"),
		"restricted": _("data restricted"),
		"passed": _("passed every current exam"),
		"not_passed": _("not passed every current exam"),
	}[status]
