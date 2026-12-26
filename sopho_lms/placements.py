# SPDX-FileCopyrightText: 2026 Egor Surov
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Who may see and change a Sopho Placement, and the LMS changes a placement forbids.

A placement belongs to its course: an author of that course (a Course Instructor row), a
Moderator or a site administrator manages it -- the rule LMS applies to the course's own rows
(lms.lms.permissions.can_author_course). The Course Creator role alone is not enough: it is
site-wide, and would let any teacher lower another course's pass mark or switch its exam off.
"""

import frappe
from frappe import _

from sopho_lms import lms_compat
from sopho_lms.gate import PLACEMENT, RESULT

UNRESTRICTED_ROLES = ("System Manager", "Moderator")


def unrestricted(user: str | None = None) -> bool:
	user = user or frappe.session.user
	return user == "Administrator" or bool(set(UNRESTRICTED_ROLES) & set(frappe.get_roles(user)))


def can_manage_course(course: str | None, user: str | None = None) -> bool:
	user = user or frappe.session.user
	if unrestricted(user):
		return True
	return bool(course) and lms_compat.get("can_author_course")(course, user=user)


def lesson_course(lesson: str | None) -> str | None:
	"""The lesson's course as sopho_lms reads it for placement rights, the course a placement is
	saved with, the connector's launch roles and the course a pass must be scored in to count
	(gate.missing_placements). The certificate's lessons are LMS's own course field instead
	(gate.required_placements_in_course).

	LMS reads a lesson's course two ways: its own course field (lesson access,
	permissions.can_access_lesson; a fetch_from copy of the chapter's course, refreshed only
	when the lesson is saved) and its chapter's course (progress, get_lesson_course). They
	disagree after a chapter is re-pointed at another course (Course Chapter.course is
	editable) until each lesson is saved again, or after a change around LMS; then there is no
	answer here (None), and what needs a course fails closed: no placement rights but a
	moderator's, no launch role."""
	if not isinstance(lesson, str) or not lesson:
		return None
	course = frappe.db.get_value("Course Lesson", lesson, "course")
	if not course or lms_compat.get("get_lesson_course")(lesson) != course:
		return None
	return course


def locked_lesson_course(lesson: str | None, shared: bool = False) -> str | None:
	"""lesson_course with locking reads of the lesson's row and its chapter's: a move of the
	lesson committed after the transaction's snapshot is seen (a move in progress is waited for).
	Taken after the placement's row (SophoPlacement.locked_lesson_course) or a reissue group's rows
	(connector.create_placement) -- the other way round from a lesson's or a chapter's move, which locks
	its own row first, then the placements: should the two meet, MariaDB breaks the deadlock and
	one of the two fails, to be repeated."""
	if not isinstance(lesson, str) or not lesson:
		return None
	if shared:
		# Shared locks: the rows as committed now, a move or a rename in progress waited for --
		# for the readers that write neither row (a placement's save, a result's writer).
		from sopho_lms.results import share_lock

		lock = share_lock()
		found = frappe.db.sql(
			f"select `course`, `chapter` from `tabCourse Lesson` where `name` = %s {lock}", (lesson,), as_dict=True
		)
		row = found[0] if found else None
		if not row or not row.course or not row.chapter:
			return None
		chapter = frappe.db.sql(f"select `course` from `tabCourse Chapter` where `name` = %s {lock}", (row.chapter,))
		return row.course if chapter and chapter[0][0] == row.course else None
	row = frappe.db.get_value("Course Lesson", lesson, ["course", "chapter"], as_dict=True, for_update=True)
	if not row or not row.course or not row.chapter:
		return None
	chapter_course = frappe.db.get_value("Course Chapter", row.chapter, "course", for_update=True)
	return row.course if chapter_course == row.course else None


def placement_has_permission(doc, ptype="read", user=None, debug=False) -> bool:
	"""has_permission hook: the stored course and, when the lesson is being moved, the new one."""
	user = user or frappe.session.user
	stored = None if doc.is_new() else frappe.db.get_value(PLACEMENT, doc.name, "course")
	return manages(stored, doc.get("lesson"), user, new=doc.is_new())


def manages(stored: str | None, lesson: str | None, user: str, new: bool = False, cache: dict | None = None) -> bool:
	"""Whether the user manages a placement saved with course `stored` and pointing at `lesson`
	(placement_has_permission's rule). `cache`: answers kept across the placements of one page."""
	cache = {} if cache is None else cache
	if ("unrestricted", user) not in cache:
		cache[("unrestricted", user)] = unrestricted(user)
	if cache[("unrestricted", user)]:
		return True
	if lesson and ("lesson", lesson) not in cache:
		cache[("lesson", lesson)] = lesson_course(lesson)
	current = cache[("lesson", lesson)] if lesson else None
	if lesson and not current:
		# The lesson's course is not known (lesson_course): moderators only.
		return False
	courses = {course for course in (stored, current) if course}
	if not courses:
		# A new placement without a lesson yet: validate() decides. A saved one without a
		# course (its lesson was deleted) stays with Moderators and administrators.
		return new
	for course in courses:
		if ("course", course) not in cache:
			cache[("course", course)] = can_manage_course(course, user)
	return all(cache[("course", course)] for course in courses)


def placement_query_conditions(user=None, doctype=None) -> str:
	"""permission_query_conditions hook: the placements of courses the user authors."""
	user = user or frappe.session.user
	if unrestricted(user):
		return ""
	return (
		"`tabSopho Placement`.`course` in (select `parent` from `tabCourse Instructor` "
		"where `parenttype` = 'LMS Course' and `instructor` = {0})"
	).format(frappe.db.escape(user))


def refuse_scorm_lesson_with_placement(doc, method=None):
	"""Course Lesson validate: a lesson with a Sopho placement does not become a SCORM lesson
	(see SophoPlacement.validate)."""
	if not doc.get("is_scorm_package") and not _chapter_is_scorm(doc.get("chapter")):
		return
	if frappe.db.exists(PLACEMENT, {"lesson": doc.name, "active": 1}):
		frappe.throw(_("This lesson places Sopho content and cannot be a SCORM package."))


def refuse_scorm_chapter_with_placement(doc, method=None):
	"""Course Chapter validate: the same, for a chapter turned into a SCORM package."""
	if not doc.get("is_scorm_package") or doc.is_new():
		return
	lessons = frappe.get_all("Course Lesson", filters={"chapter": doc.name}, pluck="name")
	if lessons and frappe.db.exists(PLACEMENT, {"lesson": ("in", lessons), "active": 1}):
		frappe.throw(_("A lesson of this chapter places Sopho content; the chapter cannot be a SCORM package."))


def _chapter_is_scorm(chapter: str | None) -> bool:
	return bool(chapter) and bool(frappe.db.get_value("Course Chapter", chapter, "is_scorm_package"))


def refuse_moving_a_lesson_with_a_pinned_placement(doc, method=None):
	"""Course Lesson validate: a lesson moved to a chapter of another course
	(refuse_moving_held_lessons)."""
	if doc.is_new() or not (doc.has_value_changed("chapter") or doc.has_value_changed("course")):
		return
	course = frappe.db.get_value("Course Chapter", doc.chapter, "course") if doc.get("chapter") else doc.get("course")
	# The chapter unchanged: the lesson was in another course than its chapter (the chapter was
	# re-pointed around these checks), and this save takes the chapter's course (fetch_from).
	refuse_moving_held_lessons([doc.name], course, stale=not doc.has_value_changed("chapter"))


def refuse_moving_a_chapter_with_a_pinned_placement(doc, method=None):
	"""Course Chapter validate: a chapter re-pointed at another course
	(refuse_moving_held_lessons)."""
	if doc.is_new() or not doc.has_value_changed("course"):
		return
	lessons = frappe.get_all("Course Lesson", filters={"chapter": doc.name}, pluck="name")
	refuse_moving_held_lessons(lessons, doc.get("course"))


def refuse_moving_held_lessons(lessons: list[str], course: str | None, stale: bool = False):
	"""A lesson held by an active current issue of a Sopho exam of another course does not move to
	`course`: a placement is pinned to its course when it is made
	(SophoPlacement.set_course), so in the new course it would launch in no role ("moved") and
	could not be passed -- yet, required, hold the lesson and the course's certificate. Required or
	not: the tool pinned the placement's course when it was placed. Only the holders of their groups
	hold (reissue.py): a replaced issue keeps its `active` for a retake, an Unconfirmed or a
	Cancelled one is off -- none of them would ever let the lesson move. Its author switches the
	current issue off first (and places the exam anew in the new course)."""
	from sopho_lms.reissue import HOLDER_SQL

	if not lessons or not course:
		return
	# Locking reads of the placements (exclusive), in the order of a placement's save: a result being
	# written now holds its placement under a shared lock (results.apply_score), and a placement being
	# made reads the lesson under a shared lock -- the move waits for them and sees them.
	rows = frappe.db.sql(
		f"""select `name`, `title`, `course` from `tab{PLACEMENT}`
		where `lesson` in %(lessons)s and `active` = 1 and {HOLDER_SQL}
		order by `name` asc for update""",
		{"lessons": tuple(sorted(lessons))},
		as_dict=True,
	)
	# A placement without a course is pinned to its lesson and takes the course the lesson moves to
	# (SophoPlacement.set_course): it holds nothing here.
	held = [row for row in rows if row.course and row.course != course]
	if not held:
		return
	exams = ", ".join(row.title or row.name for row in held)
	if stale:
		frappe.throw(
			_(
				"This lesson is recorded in another course than its chapter, which is in course {1}; saving it "
				"moves it there. The Sopho exams {0} belong to their course and would hold the lesson in "
				"course {1} without a way to pass them. Switch them off first, then place the exams anew in "
				"course {1}."
			).format(exams, course)
		)
	frappe.throw(
		_(
			"The Sopho exams {0} belong to their course and would hold the lesson in the new one "
			"without a way to pass them. Switch them off first, then place the exams anew in the new course."
		).format(exams)
	)


def refuse_merging_lessons_with_placements(doc, method=None, old_name=None, new_name=None, merge=False, *args):
	"""Course Lesson before_rename: two lessons either of which has Sopho placements are not merged -- Frappe
	rewrites the placements' links (and the merged lesson's progress rows) past their validate (a reissued exam's
	lesson never changes, a placement is pinned to its course, and a lesson with a required exam gets no progress
	row the exam did not allow). Both lessons' rows are locked exclusively first, in name order, then their
	placements read with locking reads: a placement being made (it holds its lesson's row shared,
	locked_lesson_course) is waited for and seen. A plain rename keeps the lesson (its placements follow the new
	name)."""
	if not merge:
		return
	lessons = sorted({lesson for lesson in (old_name, new_name) if lesson})
	for lesson in lessons:
		frappe.db.sql("select `name` from `tabCourse Lesson` where `name` = %s for update", (lesson,))
	if _placements_of(lessons):
		frappe.throw(_("A lesson placing Sopho content cannot be merged with another lesson."))


def refuse_merging_chapters_with_placements(doc, method=None, old_name=None, new_name=None, merge=False, *args):
	"""Course Chapter before_rename: two chapters either of which has a lesson placing Sopho content are
	not merged -- the lessons would move with no lesson's save to check them (refuse_moving_held_lessons).
	Both chapters' rows exclusively first, in name order (a placement being made holds its lesson's
	chapter shared), then their lessons and those lessons' placements with locking reads."""
	if not merge:
		return
	chapters = sorted({chapter for chapter in (old_name, new_name) if chapter})
	for chapter in chapters:
		frappe.db.sql("select `name` from `tabCourse Chapter` where `name` = %s for update", (chapter,))
	# No index on `chapter` (LMS's schema): this read locks every lesson row until the merge's end -- as
	# Frappe's own rewrite of the lessons' chapter links in this rename does (unindexed too). A rare
	# author action; a known limit (docs/concurrency.md).
	lessons = frappe.db.sql(
		"select `name` from `tabCourse Lesson` where `chapter` in %(chapters)s order by `name` for update",
		{"chapters": tuple(chapters)},
		pluck=True,
	)
	if _placements_of(lessons):
		frappe.throw(_("A lesson of these chapters places Sopho content; the chapters cannot be merged."))


def _placements_of(lessons: list[str]) -> bool:
	from sopho_lms.results import share_lock

	return bool(
		lessons
		and frappe.db.sql(
			f"select 1 from `tab{PLACEMENT}` where `lesson` in %(lessons)s limit 1 {share_lock()}",
			{"lessons": tuple(lessons)},
		)
	)


# --- A course renamed or deleted ---------------------------------------------------------------

# A deleted course's placements and results keep its name behind this mark: LMS names a new course
# by its title's slug, and a slug is free again once its course is deleted -- the new course would
# otherwise take the old one's results (its gradebook, its CSV). No "<" or ">": Frappe's ORM runs a
# Data field holding them through its HTML sanitizer (Document._sanitize_content), which would strip
# the mark from a late result's or a placement's save -- the bare name again. A course's name and a
# label never meet, as the database compares names (its collation: a fullwidth "＃" is a "#" there):
# a new or a renamed course whose name starts with the mark, or equals a stored label, is refused
# (refuse_deleted_course_names, follow_renamed_course) -- so a name with the mark is a label
# (is_deleted_course) -- and a delete picks a label no course's name equals (detach_deleted_course).
DELETED_COURSE_MARK = "#deleted "
# The column's length (a Data field).
COURSE_FIELD_LENGTH = 140
NAME_KEPT = "This name is kept for a deleted course's results. Choose another."


def deleted_course_label(course: str, creation, salt: str = "") -> str:
	"""What a deleted course's placements and results keep instead of its name: the mark, the
	course's creation ("unknown" without one; two courses of one name deleted one after the other
	stay apart; `salt` when a course is named as the label already, and for rows whose course is
	not known) and its name, cut to the column's length."""
	from frappe.utils import get_datetime

	stamp = get_datetime(creation).strftime("%Y%m%d%H%M%S%f") if creation else "unknown"
	return f"{DELETED_COURSE_MARK}{stamp}{'-' + salt if salt else ''} {course}"[:COURSE_FIELD_LENGTH]


def is_deleted_course(course) -> bool:
	"""Whether a course stored with a placement or a result is a deleted course's label: no course
	is named with the mark (refuse_deleted_course_names)."""
	return isinstance(course, str) and course.startswith(DELETED_COURSE_MARK)


def names_a_deleted_course(name) -> bool:
	"""Whether the database takes the name for a deleted course's label: it starts with the mark, or
	it compares equal to a label stored with a placement or a result -- in the database's own
	collation, which a check in Python would not match (case, fullwidth forms, ignorable
	characters). The stored labels by shared locking reads (by the `course` indexes): a label
	committed after this transaction's snapshot is seen, and a delete writing one now is waited
	for."""
	if not isinstance(name, str) or not name:
		return False
	from sopho_lms.results import share_lock

	if _starts_with_the_mark(name):
		return True
	return any(
		frappe.db.sql(
			f"select 1 from `tab{doctype}` where `course` = %s and `course` like %s limit 1 {share_lock()}",
			(name, DELETED_COURSE_MARK + "%"),
		)
		for doctype in (PLACEMENT, RESULT)
	)


def _starts_with_the_mark(name: str) -> bool:
	"""`name like '#deleted %'` as the database compares the `course` column (its collation on
	MariaDB, read from information_schema: a literal alone would be compared in the connection's)."""
	pattern = DELETED_COURSE_MARK + "%"
	if frappe.db.db_type == "postgres":
		return bool(frappe.db.sql("select %s like %s", (name, pattern))[0][0])
	collation = frappe.db.sql(
		"select `collation_name` from information_schema.columns where `table_schema` = database() "
		"and `table_name` = %s and `column_name` = 'course'",
		(f"tab{PLACEMENT}",),
	)
	collation = collation[0][0] if collation else None
	clause = f" collate {collation}" if collation and collation.replace("_", "").isalnum() else ""
	return bool(frappe.db.sql(f"select %s like %s{clause}", (name, pattern))[0][0])


def refuse_deleted_course_names(doc, method=None):
	"""LMS Course validate: a new course is not named so the database takes it for a deleted
	course's label (its rows would be the new course's gradebook; names_a_deleted_course). LMS
	names a course by its title's slug, which never is one; a name given by hand may be. Then
	placements and results left with its name by a course no longer there get a label
	(detach_orphaned_rows)."""
	if not doc.is_new():
		return
	if names_a_deleted_course(doc.name):
		frappe.throw(_(NAME_KEPT), frappe.NameError)
	detach_orphaned_rows(doc.name, creating=True)


def follow_renamed_course(doc, method=None, old_name=None, new_name=None, merge=False, *args):
	"""LMS Course after_rename: the course's placements and results take its new name -- they
	are its history and its gradebook, and the lessons' gates count a pass scored in the lesson's
	course (gate.passed_placements), which Frappe has just renamed in LMS's rows. Merged into
	another course, they go with it. Run after Frappe's own update of LMS's rows linking the course
	(its enrolments, progress, lessons, chapters): the placements, then their results, under
	exclusive locks to the end of the rename's transaction (docs/concurrency.md)."""
	if not old_name or not new_name or old_name == new_name:
		return
	if not merge:
		# The final name (Frappe's validate_rename has run): one the database takes for a deleted
		# course's label is refused -- the rename is rolled back whole. A merge's target is a course
		# already, named before (its own rows hold its name).
		if names_a_deleted_course(new_name):
			frappe.throw(_(NAME_KEPT), frappe.NameError)
		detach_orphaned_rows(new_name, keep=old_name)
	_move_course_rows(old_name, new_name)


def detach_deleted_course(doc, method=None):
	"""LMS Course on_trash, after LMS's own (its enrolments, certificates and outline go; the
	lessons' delete has cleared the placements' lessons, completion.unlink_deleted_lesson): the
	course's placements and results keep its name only behind deleted_course_label, so a new
	course of the same name sees none of them. They stay as history -- a learner's own results page
	shows them under a deleted course, and erasure finds them by the learner, not by the course."""
	_move_course_rows(doc.name, _free_label(doc.name, doc.get("creation")))


def detach_orphaned_rows(name: str, keep: str | None = None, creating: bool = False):
	"""A course being made or renamed to `name`: placements and results stored with that name (as
	the database compares names) belong to no course -- left by a course renamed or deleted before
	this app followed renames and deletes (results.stale_course_names, "free") -- and get a
	deleted course's label first, so the new course sees none of them (its gradebook, its CSV). Their
	course's creation is not known: the label says "unknown", with a salt of its own. `keep`: the
	renamed course's old name, whose own rows are left alone (a rename that changes only the case).
	`creating`: a course being inserted, whose name a course may hold already -- its insert then
	fails as a duplicate, or (insert(ignore_if_duplicate=True): an import, fixtures) is skipped while
	the transaction goes on, and those rows are that course's own: left alone. Exclusive locks: the
	placements, then their results (_move_course_rows' order); only when there are such rows, the
	course's name (a locking read, so one committed after this transaction's snapshot is seen) and
	the label."""
	where = "where `course` = %(name)s" + (" and not (`course` = %(keep)s)" if keep else "")
	values = {"name": name, "keep": keep}
	if not any(
		frappe.db.sql(f"select 1 from `tab{doctype}` {where} limit 1 for update", values) for doctype in (PLACEMENT, RESULT)
	):
		return
	if creating and frappe.db.sql("select 1 from `tabLMS Course` where `name` = %s for update", (name,)):
		return
	values["label"] = _free_label(name, None, salt=frappe.generate_hash(length=8))
	for doctype in (PLACEMENT, RESULT):
		frappe.db.sql(f"update `tab{doctype}` set `course` = %(label)s {where}", values)


def _free_label(course: str, creation, salt: str = "") -> str:
	"""deleted_course_label, salted again while a course is named as it (as the database compares
	names): a locking read of the course's name, so a course being named so meanwhile waits."""
	from sopho_lms.results import share_lock

	label = deleted_course_label(course, creation, salt=salt)
	while frappe.db.sql(f"select 1 from `tabLMS Course` where `name` = %s {share_lock()}", (label,)):
		label = deleted_course_label(course, creation, salt=frappe.generate_hash(length=8))
	return label


def _move_course_rows(old: str, new: str):
	"""The placements, then the results stored with course `old`, given course `new`: the order of
	a placement's save (the placement, then its results). The results' `modified` is left alone (a
	result is history, never edited: only the name of its course changes)."""
	frappe.db.sql(f"update `tab{PLACEMENT}` set `course` = %s where `course` = %s", (new, old))
	frappe.db.sql(f"update `tab{RESULT}` set `course` = %s where `course` = %s", (new, old))


# --- Managing a placement from the course page ----------------------------------------------

# What the course page lets an author change: whether the placement holds its lesson, and how it
# is passed. The rest (its lesson, its title) comes from the connector's choice.
MANAGED_FIELDS = ("active", "required", "completion_rule", "pass_percent")
COMPLETION_RULES = ("Passed", "Attempted")


class PlacementChangeRefused(frappe.ValidationError):
	pass


@frappe.whitelist(methods=["POST"])
def update_placement(
	placement: str,
	modified: str,
	active=None,
	required=None,
	completion_rule: str | None = None,
	pass_percent=None,
) -> dict:
	"""The course page's controls of a placement (www/sopho/course): loads the placement and saves
	it as a document, so the same rules decide as for any save -- the write permission
	(placement_has_permission: an author of every course it is in, a Moderator, a site
	administrator), SophoPlacement.validate (check_author, the pass percentage, a pinned course, a
	lesson moved while it was off) and what a save does after (on_update: unfinished progress rows
	of a lesson it starts holding, re-judging after a lower bar). POST only, so Frappe's CSRF check
	applies (the page sends the session's token). `modified` is the placement's timestamp the page
	showed: a placement changed since is not overwritten (Frappe's TimestampMismatchError). A value
	left out (None) is not changed. Answers the placement's managed fields after the save."""
	# A placement that does not exist and one the user may not save get the same answer: the
	# answer tells no one which placements exist.
	try:
		doc = frappe.get_doc(PLACEMENT, placement) if isinstance(placement, str) and placement else None
	except frappe.DoesNotExistError:
		doc = None
	if doc is None or not doc.has_permission("write"):
		frappe.clear_messages()
		raise frappe.DoesNotExistError(_("Sopho placement not found."))
	if not _timestamp(modified):
		frappe.throw(_("The page is out of date; reload it."), PlacementChangeRefused)
	values = {}
	for field, value in (("active", active), ("required", required)):
		if value is not None:
			values[field] = _flag(field, value)
	if completion_rule is not None:
		if completion_rule not in COMPLETION_RULES:
			frappe.throw(_("Unknown completion rule."), PlacementChangeRefused)
		values["completion_rule"] = completion_rule
	if pass_percent is not None:
		values["pass_percent"] = _percent(pass_percent)
	doc.update(values)
	# Frappe compares it with the stored one under the row's lock (check_if_latest).
	doc.modified = modified
	doc.save()
	return {"name": doc.name, "modified": str(doc.modified), **{field: doc.get(field) for field in MANAGED_FIELDS}}


def _timestamp(value) -> bool:
	from frappe.utils import get_datetime

	if not isinstance(value, str) or not value or len(value) > 40:
		return False
	try:
		parsed = get_datetime(value)
	except Exception:
		return False
	# As the database keeps it: no time zone (an aware one would not compare with it).
	return parsed is not None and parsed.tzinfo is None


def _flag(field: str, value) -> int:
	if isinstance(value, bool):
		return int(value)
	if value in (0, 1, "0", "1") and not isinstance(value, float):
		return int(value)
	frappe.throw(_("{0} must be 0 or 1.").format(field), PlacementChangeRefused)


def _percent(value) -> float:
	if isinstance(value, bool):
		frappe.throw(_("The pass percentage must be a number."), PlacementChangeRefused)
	try:
		number = float(value)
	except (TypeError, ValueError):
		frappe.throw(_("The pass percentage must be a number."), PlacementChangeRefused)
	if number != number or number in (float("inf"), float("-inf")):
		frappe.throw(_("The pass percentage must be a number."), PlacementChangeRefused)
	return number


@frappe.whitelist(methods=["POST"])
def cancel_reissue(placement: str) -> dict:
	"""The course page's "Cancel" of a reissue the tool has not confirmed (reissue.cancel): for
	whoever may save the placement (placement_has_permission). POST only (Frappe's CSRF check). A
	placement that does not exist and one the user may not change get the same answer. {"name",
	"status": "cancelled" | "not_pending"}."""
	from sopho_lms import reissue

	try:
		doc = frappe.get_doc(PLACEMENT, placement) if isinstance(placement, str) and placement else None
	except frappe.DoesNotExistError:
		doc = None
	if doc is None or not doc.has_permission("write"):
		frappe.clear_messages()
		raise frappe.DoesNotExistError(_("Sopho placement not found."))
	status = reissue.cancel(doc.name)
	if status == "unknown_placement":
		raise frappe.DoesNotExistError(_("Sopho placement not found."))
	return {"name": doc.name, "status": status}
