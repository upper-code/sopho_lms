# SPDX-FileCopyrightText: 2026 Egor Surov
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Serialize the SCORM player's two progress endpoints before LMS takes its snapshot."""

import frappe
from frappe.utils import cint

from sopho_lms import lms_compat
from sopho_lms.placements import locked_lesson_course

PROGRESS = "LMS Course Progress"


def candidate(lesson):
	# A dispatch hint only. The chapter may have changed while the request waited.
	chapter = frappe.db.get_value("Course Lesson", lesson, "chapter")
	return bool(
		chapter
		and frappe.db.get_value("Course Chapter", chapter, "is_scorm_package")
		and lms_compat.get("get_scorm_lesson")(chapter) == lesson
	)


def _start():
	db = frappe.db
	if (
		db.transaction_writes
		or db._disable_transaction_control
		or len(db.before_commit)
		or len(db.after_commit)
		or len(db.before_rollback)
		or len(db.after_rollback)
		or getattr(frappe.local, "_realtime_log", None)
	):
		frappe.throw("SCORM progress requires a clean transaction.")
	db.rollback()
	member = frappe.session.user
	if not db.get_value("User", member, "enabled", for_update=True):
		raise frappe.PermissionError
	subject = db.get_value("Sopho Subject", {"user": member}, ["restricted", "retired"], for_update=True)
	if subject and any(subject):
		raise frappe.PermissionError


def mark(course, chapter_number, lesson_number):
	_start()
	chapter = frappe.db.get_value(
		"Chapter Reference", {"parent": course, "idx": chapter_number}, "chapter", for_update=True
	)
	lesson = chapter and frappe.db.get_value(
		"Lesson Reference", {"parent": chapter, "idx": lesson_number}, "lesson", for_update=True
	)
	if not lesson:
		raise frappe.PermissionError
	_record(lesson, course, None)
	return bool(frappe.db.exists(PROGRESS, {"member": frappe.session.user, "lesson": lesson, "status": "Complete"}))


def save(lesson, course, details):
	if details and not isinstance(details, dict):
		frappe.throw("Invalid SCORM details.")
	_start()
	return _record(lesson, course, details)


def _row(lesson):
	return frappe.db.get_value(
		PROGRESS, {"lesson": lesson, "member": frappe.session.user},
		["name", "status", "scorm_content"], as_dict=True, for_update=True,
	)


def _record(lesson, course, details):
	actual = locked_lesson_course(lesson, shared=True)
	if not actual or (course and course != actual):
		frappe.throw("Invalid lesson or course.")
	enrollment = frappe.db.get_value(
		"LMS Enrollment", {"member": frappe.session.user, "course": actual},
		["name", "progress"], as_dict=True, for_update=True,
	)
	if not candidate(lesson):
		raise frappe.PermissionError
	if not enrollment:
		return 0
	if not lms_compat.get("can_access_lesson")(lesson) or lesson in lms_compat.get("get_locked_lessons")(actual):
		raise frappe.PermissionError

	content = (details or {}).get("scorm_content")
	if content is None:
		content = ""
	if not isinstance(content, str) or len(content) > 64000:
		frappe.throw("SCORM suspend data must be a string of at most 64000 characters.")

	row = _row(lesson)
	passing = details and cint(details.get("is_complete"))
	if details:
		details = {"is_complete": passing, "scorm_content": content}
	if row and row.status == "Complete":
		if content and not passing:
			frappe.db.set_value(PROGRESS, row.name, "scorm_content", content, update_modified=False)
		return enrollment.progress

	completing = passing or (
		not details
		and not row
		and lms_compat.get("lesson_requirements_met")(
			lesson, frappe.session.user, lms_compat.get("get_completion_rules")()
		)
	)
	expected = (row and row.scorm_content) or ""
	progress = lms_compat.get("save_progress")(lesson=lesson, course=actual, scorm_details=details)
	if completing:
		completed = _row(lesson)
		if completed and completed.status == "Complete" and expected:
			frappe.db.set_value(PROGRESS, completed.name, "scorm_content", expected, update_modified=False)
			completed = _row(lesson)
		if not completed or completed.status != "Complete" or (completed.scorm_content or "") != expected:
			frappe.logger("sopho_lms").error("SCORM completion verification failed")
			frappe.throw("SCORM completion verification failed.")
	return progress
