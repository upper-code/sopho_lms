# SPDX-FileCopyrightText: 2026 Egor Surov
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Context keys (course_key.py) for the courses that had placements before keys existed: the key is
the course's name as the course holds it (its canonical spelling, not a placement's stored one, which the database
may compare equal in another case) -- what the tool pinned as the course's context when those placements were made,
unless the course was renamed since (the tool then holds the old name: compare the keys with the tool's). A course
without placements gets a new key (a uuid) when it needs one.

Also reported (not changed): the active placements whose stored course is not their lesson's course now
-- left behind by a lesson moved under interface 1, which let a placement without results follow its
lesson on its next save. From interface 2 a placement keeps the course it was made in: such a
placement is switched off and the exam placed anew in the lesson's course."""

import frappe

from sopho_lms.course_key import KEY
from sopho_lms.gate import PLACEMENT


def execute():
	courses = frappe.db.sql(
		f"""select distinct c.`name` from `tab{PLACEMENT}` p join `tabLMS Course` c on c.`name` = p.`course`
		where not exists(select 1 from `tab{KEY}` k where k.`course` = c.`name`)
		order by c.`name`""",
		pluck=True,
	)
	for course in courses:
		if frappe.db.exists(KEY, {"key": course}):
			# Taken as another course's key already (a uuid never equals a course's name; a tombstone of
			# a deleted course of this name might): a new one.
			from sopho_lms.course_key import ensure_course_key

			ensure_course_key(course)
			continue
		doc = frappe.get_doc({"doctype": KEY, "course": course, "key": course})
		doc.flags.ignore_links = True
		doc.insert(ignore_permissions=True)
	report_left_behind()


def left_behind() -> list[frappe._dict]:
	"""Active placements whose stored course is not their lesson's course now, compared as
	connector.launch_context compares them (placements.lesson_course: the lesson's course field and its
	chapter's course agree; the names as Python compares them, so a stored name of another case is
	reported too) -- or whose lesson's course is not known (its two records disagree)."""
	from sopho_lms.placements import lesson_course

	found = []
	for row in frappe.get_all(
		PLACEMENT,
		filters={"active": 1, "course": ("is", "set"), "lesson": ("is", "set")},
		fields=["name", "course", "lesson", "required"],
		order_by="name asc",
	):
		current = lesson_course(row.lesson)
		if current != row.course:
			found.append(frappe._dict(placement=row.name, course=row.course, lesson_course=current, required=row.required))
	return found


def report_left_behind():
	found = left_behind()
	if not found:
		return
	text = "\n".join(
		f"placement {row.placement}{' (required)' if row.required else ''}: course {row.course}, its lesson in "
		f"{row.lesson_course or '(a course its lesson and chapter disagree on)'}"
		for row in found
	)
	print(f"sopho_lms: active placements left in another course than their lesson's (switch off, place anew):\n{text}")
	frappe.log_error(title="sopho_lms: placements left in another course than their lesson's", message=text)
