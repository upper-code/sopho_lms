# SPDX-FileCopyrightText: 2026 Egor Surov
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Overrides of the two whitelisted endpoints the SPA completes a lesson through, and of the
outline's lesson move, under every name Frappe would reach the original by
(hooks.override_whitelisted_methods; the list is checked by lms_compat.check()).

They answer a lesson still waiting for its Sopho result the way LMS answers one waiting for a
quiz -- no error, no row, the course progress unchanged -- so the page behaves as it already
does, and the enrolment's current_lesson is not moved on. SCORM player lessons serialize progress in scorm.py.
The paths stay under /api/method/lms.*, which LMS's block_endpoints check lets learners reach.

Other lessons in the same chapter still follow the ordinary placement gate.
"""

import frappe
from frappe import _

from sopho_lms import lms_compat, scorm
from sopho_lms.gate import has_sopho_requirement, lesson_gate_open


@frappe.whitelist(methods=["POST"])
def save_progress(lesson: str, course: str | None = None, scorm_details: dict = None):
	if not isinstance(lesson, str) or not isinstance(course, str | None):
		frappe.throw(_("Lesson and course must be strings."))

	if scorm_details or scorm.candidate(lesson):
		return scorm.save(lesson, course, scorm_details)

	sopho = has_sopho_requirement(lesson)
	if sopho and not lesson_gate_open(lesson, frappe.session.user):
		lesson_course = lms_compat.get("get_lesson_course")(lesson)
		if lesson_course and (not course or course == lesson_course):
			return declined_progress(lesson_course)

	return lms_compat.get("save_progress")(lesson=lesson, course=course, scorm_details=scorm_details)


@frappe.whitelist(methods=["POST"])
def mark_lesson_progress(course: str, chapter_number: int, lesson_number: int):
	try:
		chapter = frappe.db.get_value("Chapter Reference", {"parent": course, "idx": chapter_number}, "chapter")
		lesson = chapter and frappe.db.get_value(
			"Lesson Reference", {"parent": chapter, "idx": lesson_number}, "lesson"
		)
	except Exception:
		# LMS changed its outline tables. Its own mark_lesson_progress still runs save_progress
		# internally, and the progress row it would write still meets the gate (completion.py).
		frappe.log_error(title="sopho_lms: mark_lesson_progress could not resolve the lesson")
		lesson = None
	if lesson and scorm.candidate(lesson):
		return scorm.mark(course, chapter_number, lesson_number)
	if lesson and has_sopho_requirement(lesson) and not lesson_gate_open(lesson, frappe.session.user):
		return False
	return lms_compat.get("mark_lesson_progress")(
		course=course, chapter_number=chapter_number, lesson_number=lesson_number
	)


@frappe.whitelist(methods=["POST"])
def update_lesson_index(lesson: str, sourceChapter: str, targetChapter: str, idx: int):
	"""The outline's drag and drop. LMS moves a lesson to another chapter -- of any course its
	author may modify -- through a raw set_value of its chapter and course, which no Course
	Lesson hook sees: the checks of a save run here after LMS's own (its permission checks come
	first), and a refusal rolls the move back. The order of a lesson's save: the lesson's row
	(LMS's update), then its placements and their results (refuse_moving_held_lessons)."""
	from sopho_lms.placements import refuse_moving_held_lessons, refuse_scorm_lesson_with_placement

	moves = sourceChapter != targetChapter
	if moves:
		frappe.db.savepoint(_MOVE_SAVEPOINT)
	answer = lms_compat.get("update_lesson_index")(
		lesson=lesson, sourceChapter=sourceChapter, targetChapter=targetChapter, idx=idx
	)
	if not moves:
		return answer
	try:
		moved = frappe.db.get_value(
			"Course Lesson", lesson, ["name", "chapter", "course", "is_scorm_package"], as_dict=True
		)
		if moved:
			refuse_moving_held_lessons([moved.name], moved.course)
			refuse_scorm_lesson_with_placement(moved)
	except Exception:
		frappe.db.rollback(save_point=_MOVE_SAVEPOINT)
		raise
	frappe.db.release_savepoint(_MOVE_SAVEPOINT)
	return answer


_MOVE_SAVEPOINT = "sopho_lms_lesson_move"


def declined_progress(course: str):
	"""What save_progress returns when it records nothing: 0 without an enrolment, else the
	course progress as it stands."""
	if not frappe.db.exists("LMS Enrollment", {"course": course, "member": frappe.session.user}):
		return 0
	return lms_compat.get("get_course_progress")(course)
