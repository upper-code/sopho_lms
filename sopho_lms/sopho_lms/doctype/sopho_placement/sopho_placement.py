# SPDX-FileCopyrightText: 2026 Egor Surov
# SPDX-License-Identifier: AGPL-3.0-or-later

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint, flt

# The fields that decide what a placement asks of a learner: only the course's author changes them.
AUTHORED_FIELDS = ("lesson", "title", "required", "active", "completion_rule", "pass_percent")
# Written by the re-judging run only (rejudge.py): a save keeps what the database holds, not
# what a form loaded earlier sent back.
REJUDGE_FIELDS = (
	"rejudge_status",
	"rejudge_generation",
	"rejudge_cursor",
	"rejudge_checked",
	"rejudge_passed",
	"rejudge_updated",
)


class SophoPlacement(Document):
	"""One Sopho item placed in a lesson. The connector keys its own records on the
	placement's name (docs/connector-interface.md)."""

	def validate(self):
		from sopho_lms.course_key import ensure_course_key
		from sopho_lms.gate import is_scorm_lesson

		self.keep_group_fields()
		if self.active and not self.lesson:
			frappe.throw(_("An active placement needs a lesson."))
		self.set_course()
		if not 0 <= flt(self.pass_percent) <= 100:
			frappe.throw(_("The pass percentage must be between 0 and 100."))
		if self.lesson and is_scorm_lesson(self.lesson):
			# LMS completes a SCORM lesson from the player through a raw set_value
			# (course_lesson._save_progress), which no hook sees.
			frappe.throw(_("Sopho content cannot be placed in a SCORM lesson."))
		self.check_group()
		self.check_author()
		if self.is_new():
			# The course's context key, made with its first placement whichever path inserts it
			# (course_key.py): after the lesson's rows (set_course), the course's row, then its key.
			ensure_course_key(self.course)

	def keep_group_fields(self):
		"""The reissue fields (reissue.GROUP_FIELDS) are written only by sopho_lms.reissue's
		operations: an insert of any other path (the desk, REST, a script) clears them, and a save
		keeps what the database holds -- a locking read, so a form loaded before a confirmation
		does not write the old state back (its `modified` differs too: check_if_latest)."""
		from sopho_lms.reissue import GROUP_FIELDS

		if self.is_new():
			if not self.flags.sopho_group_write:
				for field in GROUP_FIELDS:
					self.set(field, None)
			return
		self.update(frappe.db.get_value(self.doctype, self.name, GROUP_FIELDS, as_dict=True, for_update=True) or {})

	def check_group(self):
		"""A reissue group's rules (reissue.py): a member's lesson never changes; only the group's
		holder is required; a member that is not the holder keeps its rule, pass mark, title and
		`required` as they are, and of its `active` only a replaced member's may change."""
		from sopho_lms.reissue import is_holder

		if self.is_new():
			if self.required and not is_holder(self):
				frappe.throw(_("Only the current issue of a Sopho exam can be required."))
			return
		before = self.get_doc_before_save()
		if not before:
			return
		if self.reissue_group and self.has_value_changed("lesson"):
			frappe.throw(_("A Sopho exam that was reissued stays in its lesson; place the exam anew instead."))
		if is_holder(self):
			return
		changed = [field for field in ("title", "required", "completion_rule") if self.has_value_changed(field)]
		if flt(self.pass_percent) != flt(before.pass_percent):
			changed.append("pass_percent")
		if self.reissue_state and cint(self.active) != cint(before.active):
			changed.append("active")
		if changed:
			frappe.throw(
				_("This is not the current issue of the Sopho exam: {0} cannot be changed.").format(", ".join(changed))
			)

	def set_course(self):
		"""The course the placement and its results belong to: its lesson's when it is made
		(placements.lesson_course), and that course from then on -- the course is pinned at
		creation: the tool pins the placement's course (its context) when it is
		placed, so a lesson moved to another course (LMS lets an author re-point its chapter) leaves
		the placement in the old course ("moved"), and pointing it at a lesson of another course, or
		switching it on while its lesson is in another course, is refused -- the exam is placed
		anew there, as a new placement with a new grade column. A lesson does not move through the
		ORM while an active current issue of another course holds it (placements.
		refuse_moving_held_lessons).

		A placement made without a course -- its lesson's course not known then (LMS's two records
		of it disagreed: placements.lesson_course) or no lesson yet -- is pinned to its lesson
		instead: it takes the lesson's course once that is known; once it has results (stored
		without a course, counting only while the lesson's course is not known, gate.
		passed_placements), pointing it at a lesson of a known course is refused as above.

		The course is read with shared locks (placements.locked_lesson_course): a course renamed
		after this transaction's snapshot (its placements follow it, placements.
		follow_renamed_course) is seen, and one being renamed is waited for -- the snapshot's name,
		which a new course may take once it is free, is never written back."""
		from sopho_lms.placements import locked_lesson_course

		if self.is_new():
			self.course = locked_lesson_course(self.lesson, shared=True)
			for field in REJUDGE_FIELDS:
				self.set(field, None)
			return
		scored, stored = self.pinned_course()
		# A locking read (the row is locked by pinned_course): a plain one would answer from the
		# snapshot, and the save would write back what a re-judging run has moved on since.
		self.update(frappe.db.get_value(self.doctype, self.name, REJUDGE_FIELDS, as_dict=True, for_update=True) or {})
		repointed = bool(self.has_value_changed("lesson") and self.lesson)
		if stored:
			self.course = stored
			switched = self.switched_on()
			if not (repointed or switched):
				return
			# The lesson's course as committed now (exclusive locks), read only when the lesson
			# changes or the placement is switched on.
			current = self.locked_lesson_course()
			if current == stored:
				return
			if repointed:
				frappe.throw(
					_(
						"This Sopho placement belongs to course {0} and stays there. Place the exam anew "
						"in a lesson of the other course."
					).format(stored)
				)
			# Its lesson moved to another course while it was off (placements.
			# refuse_moving_held_lessons lets that through): switched on, it would gate the lesson
			# there without a way to pass it.
			frappe.throw(
				_(
					"This Sopho placement belongs to course {0}, and its lesson is no longer in that "
					"course; it cannot be switched on. Place the exam anew in the lesson's course."
				).format(stored)
			)
		# Pinned to its lesson: the lesson's course once known; another lesson only while its course
		# is not known either.
		current = locked_lesson_course(self.lesson, shared=True)
		if scored and repointed and current:
			frappe.throw(
				_(
					"This Sopho placement has results in course {0} and stays there. Place the exam anew "
					"in a lesson of the other course."
				).format(_("(none)"))
			)
		self.course = None if scored and repointed else current

	def switched_on(self) -> bool:
		"""Whether this save switches the placement on, or makes an active one required (every
		switching on checks the lesson's course, required or not; and a placement left in its
		course when its lesson moved while it was active and not required -- which interface 1 let
		move -- does not start holding the lesson there)."""
		before = self.get_doc_before_save()
		if not self.active:
			return False
		return not (before and before.active) or bool(self.required and not (before and before.required))

	def locked_lesson_course(self) -> str | None:
		"""placements.lesson_course with locking reads of the lesson's row and its chapter's: a
		move of the lesson committed after this transaction's snapshot is seen (a move in progress
		is waited for). The order is the placement's (locked by pinned_course), then the lesson,
		then the chapter -- the other way round from a lesson's or a chapter's move, which locks
		its own row first, then the placements: should the two meet, MariaDB breaks the deadlock
		and one of the two author's saves fails, to be repeated."""
		from sopho_lms.placements import locked_lesson_course

		return locked_lesson_course(self.lesson)

	def pinned_course(self) -> tuple[bool, str | None]:
		"""(whether the placement has a result, its stored course). The placement's row first,
		under an exclusive lock, then a locking read of its results: a result being written now
		(results.apply_score holds a shared lock on this row) is either waited for and seen, or
		waits for this save and is stored with the course it leaves."""
		frappe.db.get_value(self.doctype, self.name, "name", for_update=True)
		from sopho_lms.gate import RESULT

		scored = bool(frappe.db.get_value(RESULT, {"placement": self.name}, "name", for_update=True))
		return scored, frappe.db.get_value(self.doctype, self.name, "course", for_update=True) or None

	def check_author(self):
		"""Changing what the placement asks of learners is for an author of the course -- the
		course it is in and, when it moves, the course it moves to (placements.py). Code that
		does its own check (connector.create_placement, for the Deep Linking return) saves with
		ignore_permissions."""
		from sopho_lms.placements import can_manage_course, unrestricted

		if self.flags.ignore_permissions:
			return
		from sopho_lms.placements import lesson_course

		if self.lesson and not lesson_course(self.lesson) and not unrestricted():
			# The lesson's course is not known (placements.lesson_course: LMS's two records of it
			# disagree) -- any save, authored fields or not, is for a Moderator.
			frappe.throw(
				_("The course of this lesson is not consistent; only a Moderator can change its Sopho placement."),
				frappe.PermissionError,
			)
		if not self.is_new() and not any(self.has_value_changed(field) for field in AUTHORED_FIELDS):
			return
		before = self.get_doc_before_save()
		# The course the placement is in and, when the lesson is in another one now (moved, or
		# pointed at), that course too: the placement gates the lesson there.
		courses = {
			course for course in (self.course, before.course if before else None, lesson_course(self.lesson)) if course
		}
		if not courses and not unrestricted():
			frappe.throw(_("Only a Moderator can manage a Sopho placement without a lesson."), frappe.PermissionError)
		for course in courses:
			if not can_manage_course(course):
				frappe.throw(
					_("Only an author of course {0} can change its Sopho placements.").format(course),
					frappe.PermissionError,
				)

	def on_update(self):
		"""What a change of the placement means for learners already scored or in progress."""
		from sopho_lms import rejudge
		from sopho_lms.completion import drop_stray_progress

		before = self.get_doc_before_save()
		requires = self.active and self.required and self.lesson
		required_before = before and before.active and before.required and before.lesson == self.lesson
		if requires and not required_before:
			removed = drop_stray_progress(self.lesson)
			if removed:
				self.add_comment("Info", _("Removed {0} unfinished progress rows of the lesson.").format(removed))

		if before and self.loosened(before):
			# "Passed" is irreversible: a lower bar passes more of the scores already received,
			# a higher one takes no pass back. Re-judged in the background, in chunks, after
			# this commit (rejudge.py); its state shows on the form.
			rejudge.start(self.name)

	def loosened(self, before) -> bool:
		if before.completion_rule == "Passed" and self.completion_rule == "Attempted":
			return True
		return (
			before.completion_rule == "Passed"
			and self.completion_rule == "Passed"
			and flt(self.pass_percent) < flt(before.pass_percent)
		)

	def before_rename(self, old_name, new_name, merge=False):
		"""A placement's name is the connector's key for it (its resource link and grade column) and a
		reissue group's links (reissue_group, replaces, replaced_by): never renamed or merged."""
		frappe.throw(_("A Sopho placement keeps its name: the connector and its reissues refer to it."))

	def on_trash(self):
		"""An exam's issues stay (reissue.py): a reissued exam's placements -- its history, its
		results' placements, the tool's record of the reissue -- are never deleted. A locking read: a
		first reissue committed after this transaction's snapshot (it locks this row) is seen."""
		if frappe.db.get_value(self.doctype, self.name, "reissue_group", for_update=True):
			frappe.throw(_("A Sopho exam that was reissued keeps all its issues; switch this one off instead."))
