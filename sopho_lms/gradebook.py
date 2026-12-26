# SPDX-FileCopyrightText: 2026 Egor Surov
# SPDX-License-Identifier: AGPL-3.0-or-later

"""A course's gradebook: its learners against its Sopho exams (www/sopho/gradebook.py, the page
/sopho/gradebook/<course>) and the same as CSV (export_csv).

Who: an author of the course (a Course Instructor row), a Moderator or a site administrator --
placements.can_manage_course, LMS's can_author_course through lms_compat. Anyone else -- another
course's author, a learner, a Batch Evaluator -- is refused as the other /sopho pages refuse
(PermissionError; a course that does not exist is not found).

Rows: the course's students (LMS Enrollment, member type Student) and the people with results
scored in this course who are not (marked "not enrolled"), in a stable order (full name, then the
user's name); a page is PAGE_LENGTH learners after the filters, and all their results are then read
in two queries (results.summaries with members). The person must still be a user: an erased
person has no rows (erase profile 1 deletes their enrolments and results, and the user).

Columns: the course's active placements in the order of its outline (chapter, lesson, then the
placement's creation); then the earlier ones -- every other placement with results scored in this
course (the course stored with the result): switched off, moved to another course, its lesson
deleted or out of the outline; then LMS's progress of the enrolment and whether the learner has a
certificate of the course. A cell holds two independent states: the pass (irreversible: it stays
when a later score is under the mark) and the received score (the current one, the best one, how
many were received and when the last one was) -- "no score received" when there is no result at
all, which does not say the learner never started.

Privacy (docs/gradebook.md): a restricted learner is a row
marked "data restricted" with their name only -- no score, no enrolment, no progress -- shown only
without a batch filter and without a status filter other than "restricted", and never in the CSV;
a disabled learner is marked; the CSV carries no subject (`sub`) and is audited in Frappe's Access
Log (who, when, the course, the batch and status filters, how many rows and exam columns) -- never
its content, the search text or the learners.
"""

import csv
import io
import json
import math
import re
import time

import frappe
from frappe import _
from frappe.utils import cint, flt, now_datetime
from werkzeug.wrappers import Response

from sopho_lms import lms_compat
from sopho_lms.gate import PLACEMENT, RESULT
from sopho_lms.placements import can_manage_course
from sopho_lms.results import UNKNOWN, merged_summary, summaries

PAGE_LENGTH = 100
# The CSV reads its learners in pages of this many (four queries a page).
CSV_PAGE_LENGTH = 250
# The CSV's limits: cells (rows x columns, refused before anything is read) and bytes (while it is
# built, in memory: no File row, no file on disk).
CSV_CELL_LIMIT = 1_000_000
CSV_BYTE_LIMIT = 32 * 1024 * 1024
# A spreadsheet runs a cell that starts with one of these as a formula (CSV injection) -- also after
# spaces, a no-break space, a byte order mark or a line break, which some spreadsheets skip, and in
# their fullwidth forms, which some read as the plain ones: such a cell gets a leading apostrophe.
FORMULA_STARTS = ("=", "+", "-", "@", "\t", "\r", "\n", "\uff1d", "\uff0b", "\uff0d", "\uff20")
# Skipped before the first character is looked at (besides what str.isspace() calls a space: the
# no-break space and the line breaks among them): the byte order mark and the zero-width characters.
INVISIBLE_STARTS = "\ufeff\u200b\u200c\u200d\u2060"
# Learner statuses the page filters by; any other value is no filter.
STATUSES = ("enrolled", "unenrolled", "disabled", "restricted", "passed", "not_passed")
SEARCH_LIMIT = 140
# What a cell's received score says (cell_state).
SCORED_STATE = "scored"
NOT_SCORED_STATE = "not_scored"
UNKNOWN_STATE = "unknown"
AWAITING_STATE = "awaiting_grading"
GRADING_FAILED_STATE = "grading_failed"
NONE_RECEIVED_STATE = "none_received"
# The columns of the CSV: the learner's, each exam's, the course's.
LEARNER_CSV_COLUMNS = 4
EXAM_CSV_COLUMNS = 6
COURSE_CSV_COLUMNS = 2
# The export's audit row (Frappe's Access Log, kept for its term: retention.RETENTION).
AUDIT_REPORT = "Sopho gradebook"
AUDIT_METHOD = "sopho_lms.gradebook.export_csv"
SUBJECT = "Sopho Subject"


class GradebookRefused(frappe.ValidationError):
	"""A refusal of the page or the CSV that is not a fault: Frappe's error page shows the
	exception's title and message (without them it says "Server Error"), and the CSV's form gets
	them on a page of its own (refusal_page). Fixed texts: Frappe's error page prints the message
	unescaped, so nothing a request sent goes into them (the exception's own text, which a JSON
	answer carries, may say more)."""

	http_status_code = 417
	TITLE = "The gradebook's filters were refused"
	MESSAGE = "A filter was not one the gradebook knows. Choose the filters on the gradebook's page again."

	def __init__(self, *args):
		super().__init__(*args)
		self.title = _(self.TITLE)
		self.message = _(self.MESSAGE)


class FilterRefused(GradebookRefused):
	"""A filter of another type or an unknown status, or a search sent in a URL (417)."""


class ExportTooLarge(GradebookRefused):
	http_status_code = 413
	TITLE = "Too large for one CSV"
	MESSAGE = "The gradebook is too large for one CSV: choose a batch."


class ExportChanged(GradebookRefused):
	"""What was read may not leave as it is (unchanged): a learner's data was restricted or erased
	meanwhile, or their row was held by another transaction past LOCK_WAIT_SECONDS (409)."""

	http_status_code = 409
	TITLE = "Load it again"
	MESSAGE = (
		"A learner's data was restricted or erased, or was being changed, while the gradebook was read: load it again."
	)


def check_course(course) -> str:
	"""The course, when the session's user may see its gradebook; raises otherwise."""
	if frappe.session.user == "Guest":
		raise frappe.PermissionError(_("Sign in to see a course's gradebook."))
	if not isinstance(course, str) or not course or not frappe.db.exists("LMS Course", course):
		raise frappe.PageDoesNotExistError(_("Course not found."))
	if not can_manage_course(course):
		raise frappe.PermissionError(_("Only an author of the course can see its gradebook."))
	return course


def course_batches(course: str) -> list[frappe._dict]:
	"""The batches the course is part of (LMS Batch's Batch Course rows): {name, title}, by title."""
	names = frappe.get_all(
		"Batch Course",
		filters={"course": course, "parenttype": "LMS Batch", "parentfield": "courses"},
		pluck="parent",
		distinct=True,
	)
	if not names:
		return []
	return frappe.get_all(
		"LMS Batch", filters={"name": ("in", names)}, fields=["name", "title"], order_by="title asc, name asc"
	)


def parse_filters(course: str, batch=None, status=None, search=None, batches: list | None = None) -> frappe._dict:
	"""The page's and the CSV's filters. A batch must be one of the course's (PermissionError
	otherwise); a status must be one of STATUSES; a value of another type is refused
	(ValidationError) -- a filter is never dropped silently, which would widen an export. The
	search is cut to SEARCH_LIMIT characters."""
	for name, value in (("batch", batch), ("status", status), ("search", search)):
		if value is not None and not isinstance(value, str):
			frappe.throw(_("The filter {0} is not a text.").format(name), FilterRefused)
	batch = batch or None
	if batch:
		known = batches if batches is not None else course_batches(course)
		if batch not in {row.name for row in known}:
			raise frappe.PermissionError(_("This batch is not one of the course's."))
	status = status or None
	if status and status not in STATUSES:
		frappe.throw(_("Unknown status {0}.").format(status[:40]), FilterRefused)
	search = (search or "").strip()[:SEARCH_LIMIT]
	return frappe._dict(batch=batch, status=status, search=search or None)


def columns(course: str) -> list[frappe._dict]:
	"""The gradebook's exam columns: one per exam -- a reissued exam's issues are one column (the
	group rule, reissue.py: a pass of any of its countable issues, the best of them, the latest
	result, the results summed), named by its current issue (the group's holder). First the course's
	exams whose current issue is active, its lesson in the course's outline and belonging to it (the
	lesson's course and its chapter's course: placements.lesson_course's rule), in the outline's
	order; then the earlier ones -- every other exam with results scored in this course of learners
	who are shown with their results (a restricted learner's results make no column), named by its
	current issue -- with why: lesson_deleted, moved (the placement or its lesson is in another course
	now), switched_off, not_in_outline, deleted (the placement row is gone). An issue that does not
	count for its exam (Unconfirmed, Cancelled, Pending) is an earlier column of its own when it has
	results. Each column carries `members` (the placements whose results it shows) and `rank` (which
	of them is the later issue, for a current result at an equal timestamp)."""
	from sopho_lms import reissue

	chapters = frappe.get_all(
		"Chapter Reference",
		filters={"parent": course, "parenttype": "LMS Course", "parentfield": "chapters"},
		fields=["chapter", "idx"],
		order_by="idx asc",
	)
	position = {}
	if chapters:
		chapter_order = {}
		for row in chapters:
			chapter_order.setdefault(row.chapter, row.idx)
		references = frappe.get_all(
			"Lesson Reference",
			filters={"parent": ("in", list(chapter_order)), "parenttype": "Course Chapter", "parentfield": "lessons"},
			fields=["parent", "lesson", "idx"],
		)
		for row in sorted(references, key=lambda row: (chapter_order[row.parent], row.idx)):
			position.setdefault(row.lesson, len(position))
	fields = [
		"name",
		"title",
		"lesson",
		"course",
		"active",
		"required",
		"completion_rule",
		"pass_percent",
		"creation",
		"reissue_group",
		"reissue_state",
		"replaced_by",
	]
	candidates = (
		frappe.get_all(
			PLACEMENT,
			filters={
				"course": course,
				"active": 1,
				"lesson": ("in", list(position)),
				"replaced_by": ("is", "not set"),
				"reissue_state": ("is", "not set"),
			},
			fields=fields,
		)
		if position
		else []
	)
	# The course's placements with results (the course's range of the index course_member_placement),
	# each kept when one learner who may be shown has a result of it -- looked for per placement, and
	# only until one is found (the unique index placement, member, timestamp).
	scored = frappe.db.sql(
		f"""select p.`placement` from (select distinct `placement` from `tab{RESULT}` where `course` = %(course)s) p
		where exists(
			select 1 from `tab{RESULT}` r join `tabUser` u on u.`name` = r.`member`
			where r.`placement` = p.`placement` and r.`course` = %(course)s and not exists(
				select 1 from `tab{SUBJECT}` s where s.`user` = r.`member` and s.`restricted` = 1))""",
		{"course": course},
		pluck=True,
	)
	scored_rows = frappe.get_all(PLACEMENT, filters={"name": ("in", scored)}, fields=fields) if scored else []
	# Every member of the groups seen: a group's column is named by its holder -- which may have no
	# result of its own, and be off (an earlier column) -- and shows its countable members' results.
	groups = sorted({row.reissue_group for row in candidates + scored_rows if row.reissue_group})
	group_rows = frappe.get_all(PLACEMENT, filters={"reissue_group": ("in", groups)}, fields=fields) if groups else []
	by_name = {row.name: row for row in candidates + scored_rows + group_rows}
	holders, countable = {}, {}
	for row in by_name.values():
		if row.reissue_group and reissue.is_countable(row):
			countable.setdefault(row.reissue_group, []).append(row.name)
			if reissue.is_holder(row):
				holders[row.reissue_group] = row

	def exam_of(row):
		"""(the column's key, the row naming it, its members) for a placement."""
		if row.reissue_group and reissue.is_countable(row):
			return row.reissue_group, holders.get(row.reissue_group) or row, sorted(countable[row.reissue_group])
		return row.name, row, [row.name]

	lesson_names = sorted({row.lesson for row in by_name.values() if row.lesson})
	lessons = {
		row.name: row
		for row in (
			frappe.get_all("Course Lesson", filters={"name": ("in", lesson_names)}, fields=["name", "course", "chapter"])
			if lesson_names
			else []
		)
	}
	chapter_names = sorted({row.chapter for row in lessons.values() if row.chapter})
	chapter_courses = dict(
		frappe.get_all("Course Chapter", filters={"name": ("in", chapter_names)}, fields=["name", "course"], as_list=True)
		if chapter_names
		else []
	)

	def lesson_course(lesson):
		row = lessons.get(lesson)
		if not row or not row.course or chapter_courses.get(row.chapter) != row.course:
			return None
		return row.course

	current = [row for row in candidates if lesson_course(row.lesson) == course]
	current.sort(key=lambda row: (position[row.lesson], row.creation, row.name))
	shown, current_columns = set(), []
	for row in current:
		key, head, members = exam_of(row)
		if key not in shown:
			shown.add(key)
			current_columns.append((head, members))
	historic = {}
	for name in scored:
		row = by_name.get(name)
		if not row:
			continue
		key, head, members = exam_of(row)
		if key not in shown:
			historic.setdefault(key, (head, members))
	earlier = []
	for head, members in historic.values():
		head = frappe._dict(head)
		if not head.lesson or head.lesson not in lessons:
			head.reason = "lesson_deleted"
		elif head.course != course or lesson_course(head.lesson) != course:
			head.reason = "moved"
		elif not cint(head.active):
			head.reason = "switched_off"
		else:
			head.reason = "not_in_outline"
		earlier.append((head, members))
	earlier.sort(key=lambda item: min((str(by_name[name].creation), name) for name in item[1]))
	gone = [
		(frappe._dict(name=name, title=None, reason="deleted", completion_rule=None, pass_percent=None), [name])
		for name in sorted(set(scored) - set(by_name))
	]
	several = sorted({name for _head, members in current_columns + earlier if len(members) > 1 for name in members})
	rank = reissue.ranks(several)
	return [_column(head, members, rank, historic=False) for head, members in current_columns] + [
		_column(head, members, rank, historic=True) for head, members in earlier + gone
	]


def _column(row, members: list[str], rank: dict, historic: bool) -> frappe._dict:
	return frappe._dict(
		name=row.name,
		title=row.title or row.name,
		historic=historic,
		reason=row.get("reason"),
		required=bool(cint(row.get("required"))),
		rule=row.completion_rule,
		pass_percent=flt(row.pass_percent),
		members=members,
		rank={name: rank[name] for name in members if name in rank},
	)


def current_exams(cols: list) -> list[list[str]]:
	"""The current columns' members: the exams the passed / not passed filters count (_learners_query)."""
	return [col.members for col in cols if not col.historic]


def _learners_query(course: str, f, current: list[list[str]], include_restricted: bool) -> tuple[str, dict]:
	"""The FROM and WHERE of the learners: the course's students and the people with results scored in
	it, still users of the site, after the filters. current: the current columns' members
	(current_exams)."""
	values = {"course": course, "student": lms_compat.STUDENT_MEMBER_TYPE}
	restricted = f"exists(select 1 from `tab{SUBJECT}` s where s.`user` = m.`member` and s.`restricted` = 1)"
	where = []
	# A restricted learner's row says only that they are in the course: never narrowed by what is
	# restricted (a batch, their enrolment, their account, their passes) and never in the CSV.
	if not (include_restricted and not f.batch and f.status in (None, "restricted")):
		where.append(f"not {restricted}")
	if f.batch:
		where.append(
			"m.`member` in (select be.`member` from `tabLMS Batch Enrollment` be where be.`batch` = %(batch)s)"
		)
		values["batch"] = f.batch
	if f.search:
		# A restricted learner's address is not shown: not searched either.
		where.append(f"(u.`full_name` like %(search)s or (u.`name` like %(search)s and not {restricted}))")
		values["search"] = "%" + re.sub(r"([\\%_])", r"\\\1", f.search) + "%"
	if f.status == "enrolled":
		where.append("e.`member` is not null")
	elif f.status == "unenrolled":
		where.append("e.`member` is null")
	elif f.status == "disabled":
		where.append("u.`enabled` = 0")
	elif f.status == "restricted":
		where.append(restricted)
	elif f.status in ("passed", "not_passed"):
		if current:
			# An exam passed: a pass of any of its column's members (the group rule) -- counted per
			# exam, by the group's root (a placement outside a group is its own).
			passes = (
				f"(select count(distinct coalesce(nullif(p.`reissue_group`, ''), p.`name`)) from `tab{RESULT}` r "
				f"join `tab{PLACEMENT}` p on p.`name` = r.`placement` where r.`course` = %(course)s "
				"and r.`member` = m.`member` and r.`passed` = 1 and r.`placement` in %(current)s)"
			)
			where.append(f"{passes} {'=' if f.status == 'passed' else '<'} %(current_count)s")
			values.update(current=tuple(name for members in current for name in members), current_count=len(current))
		elif f.status == "not_passed":
			where.append("1 = 0")
	sql = f"""from (
			select `member` from `tabLMS Enrollment` where `course` = %(course)s and `member_type` = %(student)s
			union
			select distinct `member` from `tab{RESULT}` where `course` = %(course)s
		) m
		join `tabUser` u on u.`name` = m.`member`
		left join (
			select `member`, max(`progress`) as progress from `tabLMS Enrollment`
			where `course` = %(course)s and `member_type` = %(student)s group by `member`
		) e on e.`member` = m.`member`
		{"where " + " and ".join(where) if where else ""}"""
	return sql, values


def learners(
	course: str, f, current: list[list[str]], limit: int, offset: int = 0, include_restricted: bool = True
) -> list[frappe._dict]:
	"""One page of learners: {member, full_name, email, enabled, enrolled, progress, restricted}."""
	sql, values = _learners_query(course, f, current, include_restricted)
	rows = frappe.db.sql(
		f"""select m.`member` as member, u.`full_name` as full_name, u.`email` as email, u.`enabled` as enabled,
			u.`creation` as creation,
			e.`member` is not null as enrolled, e.`progress` as progress,
			exists(select 1 from `tab{SUBJECT}` s where s.`user` = m.`member` and s.`restricted` = 1) as restricted
		{sql}
		order by coalesce(nullif(u.`full_name`, ''), m.`member`), m.`member`
		limit %(limit)s offset %(offset)s""",
		{**values, "limit": int(limit), "offset": int(offset)},
		as_dict=True,
	)
	for row in rows:
		row.restricted = bool(cint(row.restricted))
		row.enrolled = bool(cint(row.enrolled))
		row.enabled = bool(cint(row.enabled))
	return rows


def count_learners(course: str, f, current: list[list[str]], include_restricted: bool = True) -> int:
	sql, values = _learners_query(course, f, current, include_restricted)
	return cint(frappe.db.sql(f"select count(*) {sql}", values)[0][0])


def rows(course: str, cols: list, found: list) -> list[frappe._dict]:
	"""The learners' rows with their cells: the results of the learners who are not restricted, in
	two queries (results.summaries), and their certificates of the course in one. A restricted
	learner's row has no cells and no enrolment, progress or certificate."""
	visible = [row.member for row in found if not row.restricted]
	by_pair = {}
	certified = set()
	if visible:
		for summary in summaries(course=course, members=visible):
			by_pair[(summary.member, summary.placement)] = summary
		certified = set(
			frappe.get_all("LMS Certificate", filters={"course": course, "member": ("in", visible)}, pluck="member")
		)
	answer = []
	for learner in found:
		if learner.restricted:
			answer.append(
				frappe._dict(member=learner.member, full_name=learner.full_name, restricted=True, cells=[])
			)
			continue
		answer.append(
			frappe._dict(
				member=learner.member,
				full_name=learner.full_name,
				email=learner.email or learner.member,
				restricted=False,
				enabled=learner.enabled,
				enrolled=learner.enrolled,
				progress=flt(learner.progress, 1) if learner.enrolled else None,
				certificate=learner.member in certified,
				cells=[
					cell(merged_summary([by_pair.get((learner.member, name)) for name in col.members], col.rank))
					for col in cols
				],
			)
		)
	return answer


def cell(summary) -> frappe._dict:
	"""A cell: passed (irreversible), count (scores received), best (the highest received percentage,
	None when none carried one), current (the current result's percentage, None without one), state
	(what the current result says: cell_state), activity, at (its timestamp, UTC)."""
	if not summary or not summary.attempts:
		return frappe._dict(
			passed=False, count=0, best=None, current=None, state=NONE_RECEIVED_STATE, activity=None, at=None
		)
	current = summary.current
	return frappe._dict(
		passed=bool(summary.passed),
		count=cint(summary.attempts),
		best=None if summary.best is None else flt(summary.best, 1),
		current=None if not current or current.percent is None else flt(current.percent, 1),
		state=cell_state(current),
		activity=current.activity_progress if current else None,
		at=current.at if current else None,
	)


def cell_state(current) -> str:
	"""The current result's state: grading failed, awaiting grading (any progress but FullyGraded),
	scored, not scored, or unknown (0 or no score: a row from before score_state, redacted since)."""
	if not current:
		return UNKNOWN_STATE
	if current.grading_progress == "Failed":
		return GRADING_FAILED_STATE
	if current.grading_progress != "FullyGraded":
		# Not graded in full -- also a row without a grading progress (written past parse_score).
		return AWAITING_STATE
	if current.percent is not None:
		return SCORED_STATE
	if current.state == UNKNOWN:
		return UNKNOWN_STATE
	return NOT_SCORED_STATE


def state_label(state: str, context: str | None = None) -> str:
	"""A cell's state in words. The CSV takes them without a context (its values stay what they
	were); the page passes PAGE_CONTEXT, which the app's translations are kept under."""
	return {
		SCORED_STATE: _("graded", context=context),
		NOT_SCORED_STATE: _("no score", context=context),
		UNKNOWN_STATE: _("0 or no score", context=context),
		AWAITING_STATE: _("awaiting grading", context=context),
		GRADING_FAILED_STATE: _("grading failed", context=context),
		NONE_RECEIVED_STATE: _("no score received", context=context),
	}[state]


# The translation context of the pages' texts that the CSV export shares (translations/ru.csv):
# the page is in the site's language, the export's headers and values stay as they were.
PAGE_CONTEXT = "Sopho"


def reason_label(reason: str | None) -> str:
	return {
		"switched_off": _("switched off"),
		"moved": _("moved to another course"),
		"lesson_deleted": _("its lesson was deleted"),
		"not_in_outline": _("its lesson is not in the outline"),
		"deleted": _("deleted"),
	}.get(reason or "", "")


def rejudging(course: str) -> list:
	"""The course's placements whose results are being re-judged after a lower pass mark
	(rejudge.py): shown above the table, as the passes there are still being updated -- without the
	run's counts, which count a restricted learner's results too."""
	return frappe.get_all(
		PLACEMENT,
		filters={"course": course, "rejudge_status": ("in", ("Queued", "Running", "Failed"))},
		fields=["name", "title", "rejudge_status"],
		order_by="creation asc",
	)


def csv_width(cols: list) -> int:
	return LEARNER_CSV_COLUMNS + EXAM_CSV_COLUMNS * len(cols) + COURSE_CSV_COLUMNS


def guard(value) -> str:
	"""A CSV cell as text, a formula's first character defused with a leading apostrophe: the
	cell's own first character, or its first one after spaces and invisible characters."""
	text = "" if value is None else str(value)
	if text.startswith(FORMULA_STARTS) or _first_visible(text).startswith(FORMULA_STARTS):
		return "'" + text
	return text


def _first_visible(text: str) -> str:
	"""The first character that is not a space or an invisible one -- or a tab, CR or LF on the way
	to it (a formula's start of its own: FORMULA_STARTS)."""
	for char in text:
		if char in FORMULA_STARTS:
			return char
		if not char.isspace() and char not in INVISIBLE_STARTS:
			return char
	return ""


def csv_header(cols: list) -> list[str]:
	header = [_("Learner"), _("E-mail"), _("Enrolment"), _("Account")]
	for col in cols:
		title = col.title if not col.historic else _("{0} (earlier)").format(col.title)
		header += [
			_("{0}: current, %").format(title),
			_("{0}: best, %").format(title),
			_("{0}: score").format(title),
			_("{0}: passed").format(title),
			_("{0}: scores received").format(title),
			_("{0}: last result (UTC)").format(title),
		]
	return header + [_("LMS progress, %"), _("Certificate")]


def csv_row(row) -> list:
	line = [
		row.full_name or "",
		row.email,
		_("enrolled") if row.enrolled else _("not enrolled"),
		_("active") if row.enabled else _("disabled"),
	]
	for item in row.cells:
		line += [
			"" if item.current is None else item.current,
			"" if item.best is None else item.best,
			state_label(item.state),
			_("yes") if item.passed else _("no"),
			item.count,
			"" if item.at is None else str(item.at),
		]
	return line + ["" if row.progress is None else row.progress, _("yes") if row.certificate else _("no")]


def _encode(line: list) -> bytes:
	out = io.StringIO()
	csv.writer(out, lineterminator="\r\n").writerow([guard(value) for value in line])
	return out.getvalue().encode("utf-8")


@frappe.whitelist(methods=["POST"])
def export_csv(course=None, batch=None, status=None, search=None):
	"""The gradebook as CSV, with the page's filters, all its learners but the restricted ones:
	read CSV_PAGE_LENGTH learners at a time into encoded chunks (no File row, no file on disk),
	refused (413) past CSV_CELL_LIMIT cells or CSV_BYTE_LIMIT bytes, sent with Cache-Control:
	no-store, and audited (audit) once it is built. POST with the session's CSRF token: the export
	writes its audit row. A refusal (GradebookRefused) to the page's form -- a browser's request,
	which asks for HTML -- is a page of its own with the way back (refusal_page); to a script, the
	JSON error Frappe answers with."""
	forget_search()
	try:
		return _export_csv(course, batch, status, search)
	except GradebookRefused as error:
		if not answers_html():
			raise
		refused = error
	# Out of the except block: nothing of the traceback goes into the page.
	frappe.db.rollback()
	return refusal_page(refused, course)


def forget_search():
	"""The search taken, out of the request's form_dict: Frappe's Error Log and frappe.log record
	form_dict on a fault, and a name or an address searched for stays out of them (docs/gradebook.md)."""
	form = getattr(frappe.local, "form_dict", None)
	if form is not None:
		form.pop("search", None)


def answers_html() -> bool:
	"""Whether Frappe answers this request's error with a page rather than JSON (frappe.app.
	handle_exception's rule for /api/: an Accept that starts with "text", not an XMLHttpRequest
	and not asking for JSON) -- the CSV form's own request from a browser."""
	if not getattr(frappe.local, "request", None):
		return False
	accept = frappe.get_request_header("Accept") or ""
	return accept.startswith("text") and "application/json" not in accept and not getattr(frappe.local, "is_ajax", False)


def refusal_page(error: GradebookRefused, course) -> Response:
	"""A refusal of the CSV as a page: its title, its message (fixed texts) and a link back to the
	gradebook. Never stored (no-store); nothing written."""
	from urllib.parse import quote

	from frappe.utils import escape_html

	from sopho_lms import page_style

	back = "/sopho/gradebook/" + quote(course, safe="") if isinstance(course, str) and course else "/sopho/gradebook"
	title = escape_html(error.title)
	# The app's stylesheet and the LMS SPA's theme (page_style.py): the look of the gradebook it came
	# from.
	body = (
		'<!DOCTYPE html>\n<html><head><meta charset="utf-8"><meta name="robots" content="noindex">'
		'<meta name="viewport" content="width=device-width, initial-scale=1">'
		f'<link rel="stylesheet" href="{escape_html(page_style.stylesheet_url())}">'
		f'<script src="{escape_html(page_style.theme_script_url())}"></script>'
		f'<title>{title}</title></head>\n<body class="{page_style.BODY_CLASS}"><main class="sopho sopho-main">'
		f'<div class="sopho-empty"><h1 class="sopho-empty-title">{title}</h1>\n'
		f'<p class="sopho-empty-hint">{escape_html(error.message)}</p>\n'
		f'<p><a class="sopho-btn" href="{escape_html(back)}">{escape_html(_("Back to the gradebook"))}</a></p>'
		"</div></main></body></html>\n"
	)
	response = Response(body, status=error.http_status_code, mimetype="text/html")
	response.headers["Cache-Control"] = "no-store"
	response.headers["X-Content-Type-Options"] = "nosniff"
	return response


def _export_csv(course, batch, status, search) -> Response:
	course = check_course(course)
	if getattr(frappe, "request", None) and frappe.request.args.get("search") is not None:
		# A name or an address searched for is sent in the body, never in a URL.
		frappe.throw(_("Send the search in the request's body."), FilterRefused)
	f = parse_filters(course, batch, status, search)
	cols = columns(course)
	current = current_exams(cols)
	total = count_learners(course, f, current, include_restricted=False)
	if total * csv_width(cols) > CSV_CELL_LIMIT:
		frappe.throw(
			_("The gradebook is too large for one CSV ({0} learners): choose a batch.").format(total), ExportTooLarge
		)
	# A byte order mark: spreadsheets then read the file as UTF-8.
	chunks = []
	size = 0
	exported = []

	def add(part: bytes):
		nonlocal size
		size += len(part)
		if size > CSV_BYTE_LIMIT:
			frappe.throw(_("The gradebook is too large for one CSV: choose a batch."), ExportTooLarge)
		chunks.append(part)

	add(b"\xef\xbb\xbf" + _encode(csv_header(cols)))
	offset = 0
	while True:
		found = learners(course, f, current, limit=CSV_PAGE_LENGTH, offset=offset, include_restricted=False)
		if not found:
			break
		add(b"".join(_encode(csv_row(row)) for row in rows(course, cols, found)))
		exported += found
		offset += CSV_PAGE_LENGTH
		if len(found) < CSV_PAGE_LENGTH:
			break
	if not unchanged(course, exported, cols):
		frappe.throw(
			_("A learner's data was restricted or erased, or was being changed, while the CSV was being made: download it again."),
			ExportChanged,
		)
	audit(course, f, len(exported), len(cols))
	response = Response(chunks, mimetype="text/csv")
	response.headers["Content-Disposition"] = f'attachment; filename="{file_name(course)}"'
	response.headers["Cache-Control"] = "no-store"
	response.headers["X-Content-Type-Options"] = "nosniff"
	response.headers["Content-Length"] = str(size)
	return response


# Sources of an earlier column checked first (unchanged): the column stands when one of them does.
SOURCES_CHECKED_FIRST = 5
# How long the locking re-read (unchanged) may wait, in all, for learners' rows other transactions
# hold -- a budget for the waits of all its locking reads together (_WaitBudget), not for the
# re-read's own work: the unlocked query of the earlier columns' sources is not counted, and a
# locking read counts only what it took past READ_WORK_SECONDS. On MariaDB each locking read is cut
# short at the rest of the budget (max_statement_time: one read waiting for several rows in turn
# included). Past it the answer is refused (409, ExportChanged). Not NOWAIT: a result's writer
# holds a learner's User row for a moment (during an exam, often); an erasure holds a person's for
# as long as it rewrites the site's tables, the User table's owner and modified_by columns among
# them (docs/concurrency.md).
LOCK_WAIT_SECONDS = 2
# What a locking read of one batch (CSV_PAGE_LENGTH learners by primary key) may take without being
# counted as a wait: its own work, a few milliseconds when no row is held. A CSV of 80 000 learners
# makes 640 such reads, whose work alone would take a 2 s budget.
READ_WORK_SECONDS = 0.05


def unchanged(course: str, shown: list, cols: list) -> bool:
	"""Whether what the page or the CSV shows still may be shown: read again with locking reads (the
	rows as committed now) -- the request read a snapshot taken when it started (REPEATABLE READ), and
	a restriction or an erasure committed meanwhile must not leave in it. Every learner shown is still
	the same user (its row's creation: an address erased and given to someone new is another user),
	and one shown with their data is not restricted; every earlier column still has a learner who may
	be shown behind it -- the same user as in the snapshot (creation again), not restricted (a
	restricted learner's results make no column). Shared locks on the User rows, then on the
	subjects -- a restriction's order -- held to the request's end; their waits together take
	LOCK_WAIT_SECONDS at most (_WaitBudget), and a wait past it or a deadlock (an erasure rewrites
	the User table while it holds the person's row: MariaDB breaks the cycle) is "changed" as well.
	The results themselves are read without a lock (a result's writer takes the learner's User row
	first: a lock here on its rows would meet it the other way round)."""
	expected = {row.member: row for row in shown}
	historic = [col.members for col in cols if col.historic]
	budget = _WaitBudget()
	try:
		sources = _sources(course, sorted({name for members in historic for name in members}), first=True)
		checked = set(expected)
		for members in sources.values():
			checked.update(members)
		live, restricted = _live(sorted(checked), budget)
		for member, row in expected.items():
			if member not in live or str(live[member]) != str(row.creation):
				return False
			if not row.get("restricted") and member in restricted:
				return False
		for placements in historic:
			# A column of several issues stands when a source of any of them does.
			if any(_a_source_stands(sources.get(placement, {}), live, restricted) for placement in placements):
				continue
			rest = {}
			for found in _sources(course, placements, first=False).values():
				rest.update(found)
			if not _a_source_stands(rest, *_live(sorted(rest), budget)):
				return False
	except (frappe.QueryDeadlockError, frappe.QueryTimeoutError):
		return False
	return True


def _sources(course: str, placements: list[str], first: bool) -> dict[str, dict]:
	"""{placement: {member: the User row's creation}} of the learners behind the earlier columns, as
	the snapshot has them (users who may be shown: not restricted), by member: the first
	SOURCES_CHECKED_FIRST of each placement, or (first=False) the others -- counted in the
	database, not read whole."""
	if not placements:
		return {}
	found = {}
	for placement, member, creation in frappe.db.sql(
		f"""select `placement`, `member`, `creation` from (
			select r.`placement`, r.`member`, u.`creation`,
				row_number() over (partition by r.`placement` order by r.`member`) as `position`
			from (select distinct `placement`, `member` from `tab{RESULT}` where `course` = %(course)s
				and `placement` in %(placements)s) r
			join `tabUser` u on u.`name` = r.`member`
			where not exists(select 1 from `tab{SUBJECT}` s where s.`user` = r.`member` and s.`restricted` = 1)
		) ranked where `position` {"<=" if first else ">"} %(first)s
		order by `placement`, `position`""",
		{"course": course, "placements": tuple(placements), "first": SOURCES_CHECKED_FIRST},
	):
		found.setdefault(placement, {})[member] = creation
	return found


def _a_source_stands(members: dict, live: dict, restricted: set) -> bool:
	"""Whether one of the learners (member: creation in the snapshot) is still that user, and not
	restricted."""
	return any(
		member in live and str(live[member]) == str(creation) and member not in restricted
		for member, creation in members.items()
	)


def _live(members: list[str], budget: "_WaitBudget | None" = None) -> tuple[dict, set]:
	"""({user: creation} of the users that exist now, {user} of those restricted now): locking reads,
	the User rows first, then the subjects, in batches of CSV_PAGE_LENGTH, their waits within the
	re-read's budget (a new one without it) -- frappe.QueryTimeoutError past it. The User rows are
	read by their primary key: a read that MariaDB answers from a secondary index holding both
	columns (`creation`'s, on a small table) locks that index's entries only, not the rows, and would
	not wait for a transaction that holds a row (a restriction's, an erasure's, a result's
	writer's)."""
	live, restricted = {}, set()
	if not members:
		return live, restricted
	budget = budget or _WaitBudget()
	users = "`tabUser`" if frappe.db.db_type == "postgres" else "`tabUser` force index (primary)"
	for start in range(0, len(members), CSV_PAGE_LENGTH):
		chunk = tuple(members[start : start + CSV_PAGE_LENGTH])
		live.update(budget.read(f"select `name`, `creation` from {users} where `name` in %(members)s", {"members": chunk}))
		restricted.update(
			budget.read(
				f"select `user` from `tab{SUBJECT}` where `user` in %(members)s and `restricted` = 1",
				{"members": chunk},
				pluck=True,
			)
		)
	return live, restricted


class _WaitBudget:
	"""The re-read's LOCK_WAIT_SECONDS for the waits of its locking reads, together. A read counts
	what it took past READ_WORK_SECONDS (its own work is not a wait). On MariaDB a read is cut short
	at the rest of the budget and its work (`SET STATEMENT max_statement_time ... FOR`: the read as a
	whole, one that waits for several rows in turn included -- InnoDB's WAIT bounds each wait for a
	row) and refused (frappe.QueryTimeoutError); on Postgres each wait for a row is bounded by the
	rest (lock_timeout, to the transaction's end: what follows the re-read is the audit's insert,
	which waits for no row). A read that ends past the budget is refused after it; nothing left:
	refused before the read.

	An approximation, as neither database tells a session how long its reads waited for locks
	(MariaDB's InnoDB row lock counters are server-wide): a read's wait under READ_WORK_SECONDS is
	not counted, so the re-read may wait up to READ_WORK_SECONDS more per read in all (short holds
	by result writers across many batches); a database so loaded that a read's own work passes
	READ_WORK_SECONDS spends the budget on it (409, "load it again")."""

	def __init__(self):
		self.waited = 0.0

	def read(self, query: str, values: dict, **kwargs):
		left = LOCK_WAIT_SECONDS - self.waited
		if left <= 0:
			raise frappe.QueryTimeoutError("the re-read's time to wait for locks ran out")
		postgres = frappe.db.db_type == "postgres"
		if postgres:
			frappe.db.sql(f"set local lock_timeout = '{max(1, int(left * 1000))}ms'")
			query = f"{query} for share"
		else:
			limit = left + READ_WORK_SECONDS
			query = f"set statement max_statement_time = {limit:.3f} for {query} lock in share mode wait {math.ceil(limit)}"
		started = time.monotonic()
		try:
			rows = frappe.db.sql(query, values, **kwargs)
		except Exception as error:
			self._count(started)
			if not postgres and frappe.db.is_statement_timeout(error):
				raise frappe.QueryTimeoutError("the re-read's time to wait for locks ran out") from error
			raise
		self._count(started)
		if self.waited > LOCK_WAIT_SECONDS:
			raise frappe.QueryTimeoutError("the re-read's time to wait for locks ran out")
		return rows

	def _count(self, started: float):
		self.waited += max(0.0, time.monotonic() - started - READ_WORK_SECONDS)


def file_name(course: str) -> str:
	stamp = now_datetime().strftime("%Y%m%d-%H%M%S")
	return f"gradebook-{re.sub(r'[^A-Za-z0-9_-]+', '-', course)[:60].strip('-') or 'course'}-{stamp}.csv"


def audit(course: str, f, rows_written: int, exams: int):
	"""The export's audit row in Frappe's Access Log: who and when, the course, the batch and status
	filters, whether a name search narrowed it, the rows and exam columns written -- not the
	search text, the learners or anything the file holds, so a learner's erasure leaves it alone
	(the exporter's erasure deletes it: privacy.FRAPPE_PERSONAL)."""
	frappe.get_doc(
		{
			"doctype": "Access Log",
			"user": frappe.session.user,
			"export_from": "LMS Course",
			"reference_document": course,
			"file_type": "CSV",
			"report_name": AUDIT_REPORT,
			"method": AUDIT_METHOD,
			"timestamp": now_datetime(),
			"filters": json.dumps(
				{
					"batch": f.batch,
					"status": f.status,
					"search": bool(f.search),
					"rows": rows_written,
					"exams": exams,
				},
				sort_keys=True,
			),
		}
	).insert(ignore_permissions=True)
