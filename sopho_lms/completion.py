# SPDX-FileCopyrightText: 2026 Egor Surov
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The lesson completion rule: a lesson that places a required Sopho exam is complete only once
the member has passed it, whichever path writes the progress row."""

from contextlib import contextmanager

import frappe
from frappe import _
from frappe.utils import add_to_date, now_datetime

from sopho_lms import lms_compat
from sopho_lms.gate import (
	PLACEMENT,
	RESULT,
	SophoRequirementNotMet,
	lesson_gate_open,
	missing_placements,
)


def guard_course_progress(doc, method=None):
	"""LMS Course Progress before_validate (insert and save).

	A new row of any status is refused while a required Sopho result is missing: no row means
	the SCORM branch of save_progress, which turns an existing row Complete with a raw
	set_value, has nothing to turn. An existing row may not become Complete, or be moved onto
	such a lesson or member, either. A row already Complete and left so is not touched.
	Reads only sopho_lms's own tables: a lesson without a placement costs one query.
	"""
	if not doc.lesson or not doc.member:
		return
	if getattr(frappe.local, "sopho_gate_checked", None) == (doc.member, doc.lesson):
		# complete_lesson_for checked this row's gate just now with locking reads; a plain read
		# here would answer from an older snapshot and refuse a pass committed meanwhile.
		return
	if not doc.is_new():
		if doc.status != "Complete":
			return
		before = doc.get_doc_before_save()
		if (
			before
			and before.status == "Complete"
			and before.lesson == doc.lesson
			and before.member == doc.member
		):
			return

	missing = missing_placements(doc.lesson, doc.member)
	if missing:
		# Raised, not frappe.throw(): the LMS paths that swallow it must not leave a message
		# behind for the page to show.
		raise SophoRequirementNotMet(
			_("This lesson is completed by passing its Sopho exam ({0}).").format(", ".join(missing))
		)


@contextmanager
def _gate_checked(member: str, lesson: str):
	"""Tell guard_course_progress that the gate of (member, lesson) was checked with locking
	reads in this transaction (complete_lesson_for)."""
	before = getattr(frappe.local, "sopho_gate_checked", None)
	frappe.local.sopho_gate_checked = (member, lesson)
	try:
		yield
	finally:
		frappe.local.sopho_gate_checked = before


@contextmanager
def as_member(member: str):
	"""Act as another user for a write: the learner's progress as the learner, as save_progress
	does (LMS lets a non-privileged session write only its own progress:
	LMSCourseProgress.enforce_member_ownership), so no role has to be borrowed; and
	connector.create_placement's placement as its author (owner and modified_by, whoever the
	session is). The connector's request runs as a technical user without roles, or
	as Guest on the tool's cross-site return.

	Only the session's user is swapped, as LMS's own can_author_course does, with the cached
	UserPermissions of the caller put aside and back. frappe.set_user is not used: it also
	empties form_dict and session.data (the caller's CSRF token, which the request would then
	save into the session) and is not undone by setting the user back.
	"""
	session = frappe.local.session
	caller = session.user
	if caller == member:
		yield
		return
	caller_perms = getattr(frappe.local, "user_perms", None)
	session.user = member
	frappe.local.user_perms = None
	try:
		yield
	finally:
		session.user = caller
		frappe.local.user_perms = caller_perms


def _course_changed_since_snapshot(lesson: str, course: str) -> bool:
	"""Whether the lesson's course as committed now is not the snapshot's: its course was renamed
	(perhaps with a new course of the old name made since) or the lesson moved to another course
	after this transaction's snapshot was taken. Shared locking reads after the member's User row:
	the lesson's row, then its chapter's (placements.locked_lesson_course)."""
	from sopho_lms.placements import locked_lesson_course

	return locked_lesson_course(lesson, shared=True) != course


def complete_lesson_for(member: str, lesson: str) -> str:
	"""Complete the lesson for the member now that a Sopho result was passed, if nothing else
	holds it back. Mirrors LMS's completion after grading. Returns what happened."""
	from sopho_lms.placements import lesson_course

	# The lesson's course as every check of sopho_lms reads it: none when LMS's two records of
	# it disagree (compared with the course as committed now below, after the member's lock).
	course = lesson_course(lesson)
	# The member's queue: every writer of a member's results and completion marks holds their
	# User row first (results.apply_score, run_marks, rejudge), so the locking reads below see
	# every pass committed before, and no other order of locks meets this one. Taken again here
	# for callers that do not hold it yet (connector.recompute_completion); a no-op otherwise.
	if not frappe.db.get_value("User", member, "name", for_update=True):
		return "not_enrolled"
	if _course_changed_since_snapshot(lesson, course):
		# What is read here (the enrolment, the gate's passes by course, LMS's outline, the progress
		# row's fetched course) would be the snapshot's: a renamed course's enrolments not found, a
		# new course of its old name taken for it, a lesson moved away completed in its old course.
		# Completed in a transaction of its own: "failed" keeps the mark (results.MARKED; completion.
		# run_marks puts it off and runs it again).
		return "failed"
	if not course:
		return "no_course"
	# The enrolment lock first, as LMS's _save_progress takes it before any progress row, so a
	# learner's own save_progress and this completion run one after the other and the reads
	# below see what the other committed.
	enrollment = frappe.db.get_value(
		"LMS Enrollment",
		{"course": course, "member": member},
		["name", "current_lesson"],
		as_dict=True,
		for_update=True,
	)
	if not enrollment:
		return "not_enrolled"
	# Locking reads after the member's lock: every pass committed before it is seen
	# (gate.passed_placements).
	if not lesson_gate_open(lesson, member, lock=True):
		return "other_sopho_pending"

	existing = frappe.db.get_value(
		"LMS Course Progress",
		{"lesson": lesson, "member": member},
		["name", "status"],
		as_dict=True,
		for_update=True,
	)
	if existing and existing.status == "Complete":
		return "already_complete"
	if lms_compat.get("is_lesson_locked_for")(course, lesson, member):
		return "locked"
	if lms_compat.get("video_holds_completion")(lesson):
		# Only the browser sees an enforced video end; the learner's next visit completes it.
		return "video_hold"
	rules = lms_compat.get("get_completion_rules")()
	if not lms_compat.get("lesson_requirements_met")(lesson, member, rules):
		# A quiz or an assignment of the lesson is still open; its own completion will see
		# the Sopho requirement met.
		return "lms_requirements_pending"

	with as_member(member), lms_compat.get("batched_enrollment_updates")(), _gate_checked(member, lesson):
		try:
			if existing:
				# A row that was not Complete when the placement was activated is removed then
				# (drop_stray_progress); one left here was written by staff since.
				row = frappe.get_doc("LMS Course Progress", existing.name)
				row.status = "Complete"
				row.scorm_content = ""
				row.save(ignore_permissions=True)
			else:
				frappe.get_doc(
					{"doctype": "LMS Course Progress", "lesson": lesson, "status": "Complete", "member": member}
				).insert(ignore_permissions=True)
		except SophoRequirementNotMet:
			# A result was withdrawn or a placement added between the check above and the write.
			return "other_sopho_pending"
		except frappe.UniqueValidationError:
			return "already_complete"
		if enrollment.current_lesson == lesson:
			next_lesson = lms_compat.get("get_next_lesson")(course, lesson)
			lms_compat.get("update_enrollment")(enrollment.name, {"current_lesson": next_lesson or lesson})

	frappe.publish_realtime(
		event="update_lesson_progress",
		user=member,
		message={
			"course": course,
			"lesson": lesson,
			"progress": lms_compat.get("get_course_progress")(course, member),
		},
		after_commit=True,
	)
	return "completed"


def drop_stray_progress(lesson: str) -> int:
	"""When a placement starts requiring a Sopho result on the lesson: remove the lesson's
	progress rows that are not Complete.

	The lesson is not a SCORM one (SophoPlacement.validate), and LMS writes a non-SCORM lesson's
	row only as Complete; a Partially Complete or Incomplete row there came from the SCORM
	branch misused before the placement existed, or from staff. Left in place it is the one thing
	LMS's raw set_value in that branch could still turn Complete. Removed through the ORM, so
	LMS recounts the course progress (a row that was not Complete does not change it).
	Returns how many were removed."""
	rows = frappe.get_all(
		"LMS Course Progress",
		filters={"lesson": lesson, "status": ("!=", "Complete")},
		pluck="name",
	)
	for name in rows:
		frappe.delete_doc("LMS Course Progress", name, ignore_permissions=True, force=True)
	return len(rows)


# --- Completion marks ----------------------------------------------------------------------
#
# A passing result writes a mark "bring (member, lesson) up to date" in its own transaction when
# completing the lesson there left it waiting on another exam or a quiz, or failed
# (results.MARKED). After the commit a fresh transaction runs the mark (run_marks, queued in
# after_commit); the scheduler's sweep runs the marks that commit never got to (a crash, a
# callback that failed) and those put off. Running a mark is idempotent: it completes the lesson
# if everything is met now, and is removed once the lesson's progress is settled one way or the
# other.

MARK = "Sopho Completion Mark"
MARK_SAVEPOINT = "sopho_completion_mark"
# The sweep leaves a new mark to the after-commit run of its own request for this long.
MARK_FIRST_SWEEP_SECONDS = 120
# After a failed run the mark waits MARK_RETRY_SECONDS * 2 ** (attempts - 1), at most
# MARK_RETRY_MAX_SECONDS: it is never dropped for failing -- it is the only record that the
# lesson still has to be brought up to date.
MARK_RETRY_SECONDS = 300
MARK_RETRY_MAX_SECONDS = 24 * 3600
MARK_SWEEP_BATCH = 200
# Outcomes a mark's first run does not settle: it is put off once and run again by the sweep,
# then settled whatever it finds (a run before the time it was put off to leaves it alone). A
# quiz or an assignment submitted while the pass was being recorded completes nothing on its own
# (the Sopho gate it read had not seen the pass yet), and this mark's first run, right after the
# pass's commit, may still not see the submission.
RECHECKED_ONCE = ("lms_requirements_pending",)


def add_mark(member: str, lesson: str):
	"""Mark (member, lesson) in the current transaction and run the mark after its commit. The
	caller holds the member's User row: every writer of a member's marks does, so the check
	below is not raced -- the savepoint only keeps a transaction usable (Postgres) should one
	that does not ever meet the unique index."""
	from sopho_lms.results import drop_messages_since, message_count

	if not frappe.db.get_value(MARK, {"member": member, "lesson": lesson}, "name", for_update=True):
		logged = message_count()
		frappe.db.savepoint(MARK_SAVEPOINT)
		try:
			frappe.get_doc(
				{
					"doctype": MARK,
					"member": member,
					"lesson": lesson,
					"attempts": 0,
					"next_attempt": add_to_date(now_datetime(), seconds=MARK_FIRST_SWEEP_SECONDS),
				}
			).insert(ignore_permissions=True)
		except frappe.UniqueValidationError:
			frappe.db.rollback(save_point=MARK_SAVEPOINT)
			drop_messages_since(logged)
		else:
			frappe.db.release_savepoint(MARK_SAVEPOINT)
	frappe.db.after_commit.add(lambda: run_marks([(member, lesson)]))


def run_marks(pairs: list[tuple[str, str]] | None = None, commit: bool = True) -> dict:
	"""Run the marks of the pairs given (or, for the sweep, the marks whose next_attempt has
	come), each in its own transaction: complete the lesson if every required placement is
	passed and LMS allows it now. Returns (member, lesson) -> what happened.

	commit=False (tests): runs in the current transaction and neither commits nor rolls back."""
	from sopho_lms.results import TransactionLost, complete_safely

	if pairs is None:
		pairs = [
			(row.member, row.lesson)
			for row in frappe.get_all(
				MARK,
				or_filters=[["next_attempt", "<=", now_datetime()], ["next_attempt", "is", "not set"]],
				fields=["member", "lesson"],
				order_by="next_attempt asc",
				limit=MARK_SWEEP_BATCH,
			)
		]
	outcomes = {}
	for member, lesson in pairs:
		try:
			outcomes[(member, lesson)] = _run_mark(member, lesson, complete_safely)
			if commit:
				frappe.db.commit()  # nosemgrep: one fresh transaction per mark, after the result's commit
		except TransactionLost:
			# complete_safely rolled the transaction back; the mark is put off like any failure.
			outcomes[(member, lesson)] = "failed"
			if commit:
				_defer_mark(member, lesson)
		except Exception:
			if not commit:
				raise
			frappe.db.rollback()
			frappe.log_error(title="sopho_lms: running a completion mark failed")
			outcomes[(member, lesson)] = "failed"
			_defer_mark(member, lesson)
	return outcomes


def _run_mark(member: str, lesson: str, complete_safely) -> str | None:
	# The member's queue first, as every writer of their results and marks takes it: the
	# locking reads after it see every result committed before.
	if not frappe.db.get_value("User", member, "name", for_update=True):
		frappe.db.delete(MARK, {"member": member, "lesson": lesson})
		return None
	mark = frappe.db.get_value(
		MARK, {"member": member, "lesson": lesson}, ["name", "attempts", "next_attempt"], as_dict=True, for_update=True
	)
	if not mark:
		# Already run (by the other path: the after-commit run or the sweep).
		return None
	if not frappe.db.exists("Course Lesson", lesson):
		frappe.db.delete(MARK, {"name": mark.name})
		return None
	settled = _nothing_to_complete(member, lesson)
	if settled:
		# A mark follows a pass; one scored in another course than the lesson's now (the lesson moved
		# since the mark was made) completes nothing here, as the result's writer answers "moved" --
		# nor one whose exam's current issue was switched off since (the writer completes nothing then).
		frappe.db.delete(MARK, {"name": mark.name})
		return settled
	outcome = complete_safely(member, lesson)
	if outcome == "failed" or (outcome in RECHECKED_ONCE and not mark.attempts):
		_put_off(mark)
		return outcome
	if outcome in RECHECKED_ONCE and mark.next_attempt and mark.next_attempt > now_datetime():
		# Put off already, and its time has not come: another after-commit run of the same pair
		# (two results in one transaction, or close together) leaves the look later to the sweep.
		return outcome
	# Anything else is settled for this mark: completed, or waiting on something LMS's own
	# flows complete later (the learner's next visit, a quiz, the enrolment).
	frappe.db.delete(MARK, {"name": mark.name})
	return outcome


def _nothing_to_complete(member: str, lesson: str) -> str | None:
	"""Why the mark completes nothing, or None: "moved" -- the member has no passed result of a
	countable issue (reissue.py: not Pending, Unconfirmed or Cancelled) for the lesson scored in its
	course as committed now (placements.locked_lesson_course, shared; the lesson's course not known is
	complete_lesson_for's to answer); "inactive" -- the current issue of every such pass's exam is
	switched off (the result's writer completes nothing then either). After the member's User row and
	the mark: the lesson's and its chapter's rows (shared), the lesson's placements -- every issue of an
	exam is in its lesson, its holder among them -- with shared locks (a switching off or on committed
	after this transaction's snapshot is seen, and one in progress waited for), then the member's passed
	results (locking reads): a placement's save takes the placement, then its results -- the same order."""
	from sopho_lms.gate import RESULT
	from sopho_lms.placements import locked_lesson_course
	from sopho_lms.reissue import is_countable, is_holder, root_of
	from sopho_lms.results import share_lock

	course = locked_lesson_course(lesson, shared=True)
	if not course:
		return None
	issues = {
		row.name: row
		for row in frappe.db.sql(
			f"select `name`, `active`, `reissue_group`, `reissue_state`, `replaced_by` from `tab{PLACEMENT}` "
			f"where `lesson` = %s {share_lock()}",
			(lesson,),
			as_dict=True,
		)
	}
	placements = {
		row[0]
		for row in frappe.db.get_values(
			RESULT, {"member": member, "lesson": lesson, "passed": 1, "course": course}, "placement", for_update=True
		)
	}
	countable = [issues[name] for name in placements if name in issues and is_countable(issues[name])]
	if not countable:
		return "moved"
	active_roots = {root_of(row) for row in issues.values() if is_holder(row) and row.active}
	if any(root_of(row) in active_roots for row in countable):
		return None
	return "inactive"


def _put_off(mark):
	attempts = (mark.attempts or 0) + 1
	wait = min(MARK_RETRY_SECONDS * 2 ** (attempts - 1), MARK_RETRY_MAX_SECONDS)
	frappe.db.set_value(
		MARK,
		mark.name,
		{"attempts": attempts, "next_attempt": add_to_date(now_datetime(), seconds=wait)},
		update_modified=False,
	)


def _defer_mark(member: str, lesson: str):
	"""After a run that lost its transaction or failed outside the completion: put the mark off in
	a transaction of its own, so that one failing mark does not come back on every sweep."""
	try:
		if not frappe.db.get_value("User", member, "name", for_update=True):
			return
		mark = frappe.db.get_value(
			MARK, {"member": member, "lesson": lesson}, ["name", "attempts"], as_dict=True, for_update=True
		)
		if mark:
			_put_off(mark)
		frappe.db.commit()  # nosemgrep
	except Exception:
		frappe.db.rollback()
		log_error_after_commit("sopho_lms: putting a completion mark off failed")


def log_error_after_commit(title: str):
	"""frappe.log_error for work that runs after a commit (an after-commit callback): nothing
	commits the transaction an Error Log would be inserted in, so it goes through Frappe's
	deferred insert (the Redis cache). The traceback also goes to the app's log file; the two are
	tried apart, and a failure of either does not leave this function -- the caller has promised
	not to raise."""
	try:
		frappe.logger("sopho_lms").exception(title)
	except Exception:
		pass
	try:
		frappe.log_error(title=title, defer_insert=True)
	except Exception:
		pass


def sweep():
	"""Scheduler: the completion marks no after-commit run took care of, and the re-judging
	runs that stopped (rejudge.resume)."""
	from sopho_lms import rejudge

	run_marks()
	rejudge.resume()


def unlink_deleted_lesson(doc, method=None):
	"""Course Lesson on_trash: keep placements and results (they are the record of what was
	launched and scored) but let the lesson go, as LMS does for its own graded work."""
	frappe.db.set_value(PLACEMENT, {"lesson": doc.name}, {"lesson": None, "active": 0})
	frappe.db.set_value(RESULT, {"lesson": doc.name}, "lesson", None)
	# A pending mark of the lesson has nothing left to complete (and its link would block the
	# delete).
	frappe.db.delete(MARK, {"lesson": doc.name})
