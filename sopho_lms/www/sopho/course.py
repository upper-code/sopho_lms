# SPDX-FileCopyrightText: 2026 Egor Surov
# SPDX-License-Identifier: AGPL-3.0-or-later

from urllib.parse import quote

import frappe
from frappe import _
from frappe.utils import cint, flt

from sopho_lms import connector, lms_compat, page_style, reissue
from sopho_lms.gate import PLACEMENT, RESULT
from sopho_lms.placements import can_manage_course, manages, unrestricted

no_cache = 1


def get_context(context):
	"""/sopho/course/<course>: the Sopho material of a course, for its authors (and Moderators):
	every lesson of the outline in order, its placements, a link to the lesson in LMS and, for an
	author of the course (lesson_context's instructor), the "Choose Sopho material" button -- the
	URL the connector gives (connector.choose_material_url; disabled without one). /sopho/course
	alone lists the courses the user is an author of (every course for a Moderator).

	It stands in for a button in LMS's own lesson editor, which an app cannot reach in LMS 16
	without a patch (docs/connector-interface.md, "How the two sides find each other"). The connector sends the author back here
	after a choice (connector.authoring_url)."""
	context.no_cache = 1
	course = frappe.form_dict.course
	if frappe.session.user == "Guest":
		target = quote("/sopho/course" + (f"/{course}" if isinstance(course, str) and course else ""), safe="/")
		frappe.local.flags.redirect_location = f"/login?redirect-to={target}"
		raise frappe.Redirect
	# The base template prints `title` through striptags, which un-escapes: a fixed text there.
	context.title = _("Sopho material")
	if not course:
		context.course = None
		context.courses = authored_courses(frappe.session.user)
		context.heading = _("Sopho material")
		page_style.lms_links(context)
		return context
	if not isinstance(course, str) or not frappe.db.exists("LMS Course", course):
		raise frappe.PageDoesNotExistError(_("Course not found."))
	if not can_manage_course(course):
		raise frappe.PermissionError(_("Only an author of the course can see its Sopho material."))
	context.course = course
	context.course_title = frappe.db.get_value("LMS Course", course, "title")
	context.heading = _("Sopho material: {0}").format(context.course_title or course)
	context.chapters = outline(course, frappe.session.user)
	page_style.lms_links(context, course)
	return context


def authored_courses(user: str) -> list:
	"""The courses the user has a Course Instructor row on, by title -- every course for a
	Moderator or a site administrator, who may open any course's page."""
	if unrestricted(user):
		return frappe.get_all("LMS Course", fields=["name", "title"], order_by="title asc")
	names = frappe.get_all(
		"Course Instructor", filters={"instructor": user, "parenttype": "LMS Course"}, pluck="parent", distinct=True
	)
	if not names:
		return []
	return frappe.get_all("LMS Course", filters={"name": ("in", names)}, fields=["name", "title"], order_by="title asc")


def outline(course: str, user: str) -> list:
	"""[{name, title, number, scorm, lessons: [{name, title, number, url, placements, choose_url,
	reason}]}] in the course's order; a placement carries its flags, its rule and pass mark, its
	`modified` and whether the user may change it (`manage`: the page's controls) -- judged by the
	write right of the user's roles on the doctype and placements.manages (placement_has_permission's
	rule); the full check of the document, If Owner and User Permissions included, is the save's
	(placements.update_placement), so after an operator's change of the permissions the controls
	shown and the saves allowed may differ. A lesson's placements are those pointing at it, whichever
	course they were saved with: moved -- saved with another course, where it stays (a placement is
	pinned to its course when it is made: SophoPlacement.set_course); scored -- with its results. A
	reissued exam's issues (reissue.py) each show their state, with the reissue's buttons (Reissue,
	Open once, Cancel) for an author of the course while the site's flag `sopho_reissue` is on.

	The button's rule is lesson_context's (an enabled user with a Course Instructor row on the
	course; the lesson's two records of its course agree; not a SCORM lesson), read for the whole
	outline in a few queries instead of lesson_context per lesson; the connector asks
	lesson_context itself when the URL is followed. reason: lesson_context's reasons, but a
	disabled user's is not_instructor here (unknown_user there): only "instructor" shows the
	button."""
	chapters = frappe.get_all(
		"Chapter Reference",
		filters={"parent": course, "parenttype": "LMS Course"},
		fields=["chapter", "idx"],
		order_by="idx asc",
	)
	if not chapters:
		return []
	chapter_names = [row.chapter for row in chapters]
	chapter_rows = {
		row.name: row
		for row in frappe.get_all(
			"Course Chapter",
			filters={"name": ("in", chapter_names)},
			fields=["name", "title", "course", "is_scorm_package"],
		)
	}
	references = frappe.get_all(
		"Lesson Reference",
		filters={"parent": ("in", chapter_names), "parenttype": "Course Chapter"},
		fields=["parent", "lesson", "idx"],
		order_by="idx asc",
	)
	lesson_names = [row.lesson for row in references]
	lesson_rows = {
		row.name: row
		for row in frappe.get_all(
			"Course Lesson",
			filters={"name": ("in", lesson_names or [""])},
			fields=["name", "title", "course", "chapter", "is_scorm_package"],
		)
	}
	# Once for the whole page: lesson_context's user, restriction and instructor checks.
	instructor = (
		connector._enabled_user(user) and not connector._restricted(user) and connector._is_course_instructor(course, user)
	)
	placements = {}
	rows = frappe.get_all(
		PLACEMENT,
		filters={"lesson": ("in", lesson_names or [""])},
		fields=[
			"name",
			"title",
			"lesson",
			"course",
			"active",
			"required",
			"completion_rule",
			"pass_percent",
			"modified",
			"replaces",
			"replaced_by",
			"reissue_state",
			"lost_at",
		],
		order_by="creation asc",
	)
	titles = {row.name: row.title or row.name for row in rows}
	# The controls (placements.update_placement), for whoever may save the placement: the write
	# right of their roles, then placements.manages per placement -- answers kept per course and
	# lesson for the page. The save decides again.
	writes = bool(frappe.has_permission(PLACEMENT, "write", user=user))
	# The lessons' courses as placements.lesson_course reads them (the lesson's own course field and
	# its chapter's course agree), from the rows read above; a lesson whose chapter is not in this
	# outline is read by manages() itself.
	rights = {
		("lesson", name): (row.course if chapter_rows[row.chapter].course == row.course else None)
		for name, row in lesson_rows.items()
		if row.chapter in chapter_rows and row.course
	}
	moved = [row.name for row in rows if row.course and row.course != course]
	scored = (
		set(frappe.get_all(RESULT, filters={"placement": ("in", moved)}, pluck="placement", distinct=True))
		if moved
		else set()
	)
	for row in rows:
		placements.setdefault(row.lesson, []).append(
			frappe._dict(
				name=row.name,
				title=row.title or row.name,
				active=bool(cint(row.active)),
				required=bool(cint(row.required)),
				rule=row.completion_rule,
				pass_percent=flt(row.pass_percent),
				moved=bool(row.course) and row.course != course,
				scored=row.name in scored,
				modified=str(row.modified),
				manage=writes and manages(row.course, row.lesson, user, cache=rights),
				# The reissue's state (reissue.py): the current issue (holder), an earlier one replaced
				# by `successor`, a reissue Pending / Unconfirmed / Cancelled, a holder marked lost.
				holder=not row.replaced_by and not row.reissue_state,
				state=row.reissue_state or None,
				successor=titles.get(row.replaced_by) or row.replaced_by,
				replaced=bool(row.replaced_by),
				lost=bool(row.lost_at),
			)
		)
	try:
		route = lms_compat.get("get_lms_route")
	except (ImportError, AttributeError):
		# LMS moved its route helper (lms_compat.check() reports it after migrate): the page still
		# lists the lessons, without links into LMS.
		frappe.log_error(title="sopho_lms: LMS's get_lms_route is not available")
		route = None
	reissuing = reissue.enabled()
	answer = []
	for chapter in chapters:
		info = chapter_rows.get(chapter.chapter) or frappe._dict()
		lessons = []
		for reference in (row for row in references if row.parent == chapter.chapter):
			number = f"{chapter.idx}-{reference.idx}"
			reason = lesson_reason(lesson_rows.get(reference.lesson), chapter_rows, course, instructor)
			choose_url = connector.choose_material_url(reference.lesson, user) if reason == "instructor" else None
			lesson = lesson_rows.get(reference.lesson) or frappe._dict()
			for place in placements.get(reference.lesson, []):
				# The connector's reissue (reissue.py), for an author of the course (the button's rule)
				# with the site's flag on: the current issue of an exam in this course gets "Reissue"
				# ("Place anew as the next issue" once it was marked lost); a Pending reissue gets "Open
				# once" -- its first launch is what the tool confirms.
				place.reissue_url = (
					connector.reissue_url(place.name, user)
					if reissuing and reason == "instructor" and place.holder and not place.moved
					else None
				)
				# With the flag off a lost holder has no next issue here: the page says what it takes.
				place.reissue_off = not reissuing
				place.lost_text = lost_text(place, reissuing) if place.lost else None
				place.open_url = (
					connector.launch_url(place.name, user)
					if reissuing and reason == "instructor" and place.state == "Pending" and not place.moved
					else None
				)
			lessons.append(
				frappe._dict(
					name=reference.lesson,
					title=lesson.title or reference.lesson,
					number=number,
					url=None
					if cint(info.is_scorm_package) or not route
					else route(f"courses/{quote(course, safe='')}/learn/{number}"),
					placements=placements.get(reference.lesson, []),
					choose_url=choose_url,
					reason=reason,
				)
			)
		answer.append(
			frappe._dict(
				name=chapter.chapter,
				title=info.title or chapter.chapter,
				number=chapter.idx,
				scorm=bool(cint(info.is_scorm_package)),
				lessons=lessons,
			)
		)
	return answer


def lesson_reason(lesson, chapters: dict, course: str, instructor: bool) -> str:
	"""lesson_context's reason for a lesson of this course's outline, from rows read in batch:
	unknown_lesson, no_course (its course field and its chapter's course do not both name this
	course), not_instructor, scorm (its own flag or its chapter's), instructor.

	The chapter's course mirrors LMS 16.6's get_lesson_course (the lesson's chapter, then that
	chapter's course: placements.lesson_course) from the rows; test_the_buttons_rule_is_lesson_contexts
	compares the two, and lms_compat.check() keeps get_lesson_course itself in sight."""
	if not lesson:
		return "unknown_lesson"
	chapter = chapters.get(lesson.chapter) if lesson.chapter else None
	if lesson.course != course or not chapter or chapter.course != course:
		return "no_course"
	if not instructor:
		return "not_instructor"
	if cint(lesson.is_scorm_package) or cint(chapter.is_scorm_package):
		return "scorm"
	return "instructor"


def lost_text(place, reissuing: bool) -> str:
	"""What the course page says of a current issue marked lost: its next issue -- with the flag
	sopho_reissue off, what that takes first, and whether the lesson keeps requiring it meanwhile (only
	while it is switched on and required: gate.HOLDER_FILTERS)."""
	if reissuing:
		return _("lost at the tool: place the exam anew as its next issue")
	text = _(
		"lost at the tool: placing the exam anew as its next issue needs reissue switched on for this site "
		"(the flag sopho_reissue, set by the site's operator)"
	)
	if place.active and place.required:
		text += "; " + _("until then the lesson keeps requiring this exam (passes of its issues still count)")
	return text
