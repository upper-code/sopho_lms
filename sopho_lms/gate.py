# SPDX-FileCopyrightText: 2026 Egor Surov
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Which Sopho placements a lesson or a course requires, and whether a member has passed them.

Reads only sopho_lms's own doctypes (and Course Lesson rows by name), so it keeps working
whatever LMS changes internally.
"""

import frappe

PLACEMENT = "Sopho Placement"
RESULT = "Sopho External Result"


class SophoRequirementNotMet(frappe.UniqueValidationError):
	"""A lesson's progress row was refused: a Sopho result it requires is missing.

	A UniqueValidationError on purpose. LMS's own completion paths -- _save_progress and the
	completion after grading -- already read that error as "the progress row was not written"
	and carry on, so a quiz submit or a grade saved in the same request is not rolled back.
	Any other writer (REST, desk, a script) gets this error with its message.
	"""


class SophoCertificateBlocked(frappe.ValidationError):
	"""A certificate was refused: the course has a Sopho exam the member has not passed."""


# A placement that holds a requirement: active, required, and its reissue group's current issue
# (reissue.py: neither replaced nor in a reissue state). SophoPlacement.validate lets only the
# holder be required; the filter says so again for rows written past it.
HOLDER_FILTERS = {"active": 1, "required": 1, "replaced_by": ("is", "not set"), "reissue_state": ("is", "not set")}


def required_placements(lesson: str, lock: bool = False) -> list[str]:
	"""The lesson's required placements: the current issues (holders) of its required exams. lock: the
	lesson's placements read with shared locks (a completion after the member's User row and enrolment,
	completion.complete_lesson_for): an exam switched on or made required after the transaction's
	snapshot is seen, and one being saved waited for."""
	if not lesson:
		return []
	if lock:
		from sopho_lms.results import share_lock

		return frappe.db.sql(
			f"""select `name` from `tab{PLACEMENT}` where `lesson` = %s and `active` = 1 and `required` = 1
			and coalesce(`replaced_by`, '') = '' and coalesce(`reissue_state`, '') = ''
			order by `creation` asc {share_lock()}""",
			(lesson,),
			pluck=True,
		)
	return frappe.get_all(
		PLACEMENT,
		filters={"lesson": lesson, **HOLDER_FILTERS},
		pluck="name",
		order_by="creation asc",
	)


def has_sopho_requirement(lesson: str) -> bool:
	return bool(lesson) and bool(frappe.db.exists(PLACEMENT, {"lesson": lesson, **HOLDER_FILTERS}))


def any_sopho_requirement() -> bool:
	"""Whether the site requires a Sopho result anywhere: a site without one never pays for the
	certificate check (or depends on the LMS tables it reads)."""
	return bool(frappe.db.exists(PLACEMENT, HOLDER_FILTERS))


def required_placements_in_course(course: str) -> list[dict]:
	"""The required placements (holders) of the lessons whose own course field names the course
	(LMS's Course Lesson.course) -- not placements.lesson_course: a lesson whose two records of its
	course disagree still counts for the course its own field names."""
	lessons = frappe.get_all("Course Lesson", filters={"course": course}, pluck="name")
	if not lessons:
		return []
	return frappe.get_all(
		PLACEMENT,
		filters={"lesson": ("in", lessons), **HOLDER_FILTERS},
		fields=["name", "title", "lesson"],
		order_by="creation asc",
	)


def passed_requirements(member: str, required: list[str], course: str | None, lock: bool = False) -> set[str]:
	"""Of the required placements (holders), those the member has met: a pass of any countable
	member of the placement's reissue group -- the holder itself or an issue it replaced
	(reissue.countable_members) -- scored in `course` (passed_placements; lock as there, and the
	group's members then read with a shared lock too)."""
	from sopho_lms.reissue import countable_members

	if not member or not required:
		return set()
	groups = countable_members(required, lock=lock)
	names = sorted({name for members in groups.values() for name in members})
	passed = passed_placements(member, names, course, lock=lock)
	return {holder for holder in required if passed & set(groups.get(holder, [holder]))}


def passed_placements(member: str, placements: list[str], course: str | None, lock: bool = False) -> set[str]:
	"""The placements the member holds a passed result for, scored in `course`.

	"Passed" is irreversible, as a passed quiz is in LMS: a later, lower score changes the
	current result but does not take the pass back. That is also why a passed score that
	arrived out of order (stale, applied = 0) counts: had it arrived in order, it would have
	passed and stayed passed, so the outcome does not depend on the order of arrival.

	Only a result stored with `course` counts: a result belongs to the course it was scored in,
	and a lesson moved to another course is not completed there by a pass from the old one
	(results.apply_score answers such a pass "moved"). course None -- the lesson's course is
	not known (placements.lesson_course) -- counts a pass in any course, as before: sopho_lms
	completes nothing there itself, and LMS's own rules decide the rest.

	lock: a locking read, for a writer that holds the member's User row (results.apply_score,
	completion.run_marks). Under REPEATABLE READ a plain read answers from the transaction's
	snapshot, which may predate a pass of another placement committed while this one waited
	for the lock -- and the lesson would stay incomplete with every exam passed. The rows read
	are the member's own (the unique index's prefix placement, member), which only writers
	queued on the same User row change.
	"""
	if not member or not placements:
		return set()
	filters = {"member": member, "placement": ("in", placements), "passed": 1}
	if course:
		filters["course"] = course
	if lock:
		return {row[0] for row in frappe.db.get_values(RESULT, filters, "placement", for_update=True)}
	return set(frappe.get_all(RESULT, filters=filters, pluck="placement", distinct=True))


def missing_placements(lesson: str, member: str, lock: bool = False) -> list[str]:
	"""The lesson's required placements the member has not met in the lesson's course: no pass of a
	countable member of their reissue group (passed_requirements; lock: passed_placements)."""
	from sopho_lms.placements import lesson_course

	required = required_placements(lesson, lock=lock)
	if not required:
		return []
	passed = passed_requirements(member, required, lesson_course(lesson), lock=lock)
	return [placement for placement in required if placement not in passed]


def lesson_gate_open(lesson: str, member: str, lock: bool = False) -> bool:
	return not missing_placements(lesson, member, lock=lock)


def is_scorm_lesson(lesson: str) -> bool:
	"""A lesson LMS completes from the SCORM player (its own flag, or its chapter's)."""
	details = frappe.db.get_value("Course Lesson", lesson, ["chapter", "is_scorm_package"], as_dict=True)
	if not details:
		return False
	if details.is_scorm_package:
		return True
	return bool(details.chapter and frappe.db.get_value("Course Chapter", details.chapter, "is_scorm_package"))
