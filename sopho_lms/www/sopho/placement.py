# SPDX-FileCopyrightText: 2026 Egor Surov
# SPDX-License-Identifier: AGPL-3.0-or-later

from urllib.parse import quote

import frappe
from frappe import _
from frappe.utils import flt

from sopho_lms import connector, lms_compat, page_style, reissue
from sopho_lms.gate import PLACEMENT
from sopho_lms.placements import can_manage_course, lesson_course
from sopho_lms.results import UNKNOWN, summary_for

no_cache = 1


def get_context(context):
	"""/sopho/p/<placement>: what the lesson's "Sopho" link opens (in a new tab, as the SPA
	opens every lesson link). Shows the learner's status and score; its button starts the
	launch at the URL the connector gives (connector.launch_url; disabled without one). Readable by whoever may read the lesson (LMS's own rule)."""
	context.no_cache = 1
	placement = frappe.form_dict.placement
	if frappe.session.user == "Guest":
		target = quote(f"/sopho/p/{placement if isinstance(placement, str) else ''}", safe="/")
		frappe.local.flags.redirect_location = f"/login?redirect-to={target}"
		raise frappe.Redirect
	place = (
		frappe.db.get_value(
			PLACEMENT,
			placement,
			[
				"name",
				"title",
				"lesson",
				"course",
				"active",
				"completion_rule",
				"pass_percent",
				"reissue_group",
				"replaced_by",
				"reissue_state",
				"lost_at",
				"lost_reason",
			],
			as_dict=True,
		)
		if isinstance(placement, str)
		else None
	)
	if not place or not place.lesson:
		raise frappe.PageDoesNotExistError(_("Sopho item not found."))
	if not lms_compat.get("can_access_lesson")(place.lesson):
		raise frappe.PermissionError(_("You cannot open this lesson."))

	# The learner's results scored in the placement's course (a result belongs to its course).
	result = summary_for(frappe.session.user, place.name, place.course)
	current = result.current
	context.place = place
	# The base template prints `title` through striptags, which un-escapes: a fixed text there,
	# the placement's own title as `heading`, escaped by the page.
	context.title = _("Sopho")
	context.heading = place.title
	context.lesson_title = frappe.db.get_value("Course Lesson", place.lesson, "title")
	context.course_title = frappe.db.get_value("LMS Course", place.course, "title")
	context.result = result
	context.current = flt(current.percent, 1) if current and current.percent is not None else None
	# "none": the current result carried no score (not 0 %); "unknown": 0 % or no score (a row
	# written before that was recorded, its message redacted since).
	context.current_state = (
		""
		if not current or current.percent is not None
		else "unknown"
		if current.state == UNKNOWN
		else "none"
	)
	context.best = flt(result.best, 1) if result.best is not None else None
	# "Exam passed" shows from the result at once; "lesson completed" only from LMS's own
	# progress row, which other requirements of the lesson (another exam, a quiz, a video) may
	# still hold back.
	context.lesson_complete = bool(
		frappe.db.exists(
			"LMS Course Progress", {"lesson": place.lesson, "member": frappe.session.user, "status": "Complete"}
		)
	)
	context.pass_percent = flt(place.pass_percent)
	# A reissued exam (reissue.py): no redirect -- the lesson's link to an
	# earlier issue stays. Its page names the current issue (the holder) and, for a replaced issue,
	# keeps the launch: the tool decides who may still continue an attempt started before the
	# reissue. An Unconfirmed or a Cancelled reissue, and a current issue marked lost at the tool,
	# launch no one (launch_context); a Pending reissue is opened by an author from the course page.
	context.holder = None
	if place.reissue_group and (place.replaced_by or place.reissue_state):
		context.holder = reissue.holder_of(place.name)
	gone_at_tool = place.lost_reason == reissue.LOST_AT_TOOL
	context.issue = (
		"lost"
		if gone_at_tool and not place.replaced_by
		else "replaced"
		if place.replaced_by and not place.reissue_state
		else (place.reissue_state or "").lower() or None
	)
	# A placement the tool no longer has launches no one (launch_context: lost); one whose successor
	# this site lost is still the tool's to launch.
	launches = context.issue in (None, "replaced") and not gone_at_tool
	context.launch_url = connector.launch_url(place.name, frappe.session.user) if launches else None
	context.launch_closed = not launches
	# An author is pointed at the Sopho material page of the course the lesson is in now (where
	# the placement shows, also when it stayed with its results in the course it was made in), or
	# else of the placement's own course -- where it shows only while its lesson is there (an
	# author of the old course alone, the lesson moved on: its results page lists it).
	context.authoring_course = next(
		(course for course in (lesson_course(place.lesson), place.course) if course and can_manage_course(course)),
		None,
	)
	# The header's way back into LMS: the course the lesson is in now (else the placement's own --
	# a lesson moved since keeps its results in the course they were scored in).
	header_course = lesson_course(place.lesson) or place.course
	context.header_course_title = (
		context.course_title
		if header_course == place.course
		else frappe.db.get_value("LMS Course", header_course, "title")
	)
	page_style.lms_links(context, header_course)
	return context
