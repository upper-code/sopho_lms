# SPDX-FileCopyrightText: 2026 Egor Surov
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Recording an external result for a Sopho placement.

A result arrives from the connector through sopho_lms.connector.record_result, in
sopho_lms's own neutral form -- not as an LTI/AGS message, which the connector translates:
	score_given, score_maximum, activity_progress, grading_progress, timestamp[, comment,
	other_fields]
The caller has already resolved its own identifiers to a placement and a site user.
docs/connector-interface.md is the contract.
"""

import json
import math
from datetime import datetime, timezone
from decimal import Decimal

import frappe
from frappe import _
from frappe.utils import cint, flt, now_datetime

from sopho_lms.gate import PLACEMENT, RESULT

ACTIVITY_PROGRESS = ("Initialized", "Started", "InProgress", "Submitted", "Completed")
GRADING_PROGRESS = ("FullyGraded", "Pending", "PendingManual", "Failed", "NotReady")
# A result's origin label: External -- received from the external tool through the connector
# (which alone knows the protocol it came by) -- Manual or Test. Rows stored before as "AGS" were
# relabelled External (patches/v1/neutral_source.py).
SOURCES = ("External", "Manual", "Test")
# The keys of a result (docs/connector-interface.md). Anything else is refused: a connector that
# passes its wire format through unchanged must fail loudly, not have its fields ignored.
RESULT_FIELDS = frozenset(
	(
		"score_given",
		"score_maximum",
		"activity_progress",
		"grading_progress",
		"timestamp",
		"comment",
		"other_fields",
	)
)
COMMENT_LIMIT = 1000
OTHER_FIELDS_LIMIT = 20
OTHER_FIELD_NAME_LIMIT = 100
# Result field -> parsed score attribute: what makes two scores with one timestamp the same score.
# score_given is compared together with score_state (_same_score): the number column holds 0 for
# a result without a score as well. The comment is compared apart (_comment_differs): as it was sent,
# kept in the payload, or else as an insert stores it -- Frappe's XSS filter may change it.
SCORE_FIELDS = {
	"score_maximum": "score_maximum",
	"activity_progress": "activity_progress",
	"grading_progress": "grading_progress",
	"comment": "comment",
}
# Float fields are decimal(21,9): a value read back may differ from the one sent below that.
FLOAT_TOLERANCE = 1e-9
SAVEPOINT = "sopho_completion"
# Sopho External Result.score_state: whether the result carried a score. Frappe writes no NULL
# into a Float, so score_given holds 0 for a result without one -- which is not a score of 0.
# UNKNOWN: a row written before the field whose original message was redacted since.
SCORED, NOT_SCORED, UNKNOWN = "Scored", "Not scored", "Unknown"
REPEAT_FIELDS = ("name", "passed", "applied", "score_given", "score_state", "payload", *SCORE_FIELDS)
# Completion outcomes that a completion mark brings up to date after the commit: another required
# exam passed at the same time (seen after its commit), a completion that failed, and a quiz or
# an assignment of the lesson still open -- its own completion, running at the same time, may
# have missed this pass as this one missed it (LMS reads both without a lock), so the mark looks
# once more a little later (completion.RECHECKED_ONCE). The others are settled, or wait on LMS's
# own flows (the learner's next visit, an enrolment).
MARKED = ("other_sopho_pending", "failed", "lms_requirements_pending")


class InvalidScore(frappe.ValidationError):
	http_status_code = 400


class TransactionLost(Exception):
	"""Rolling back to the completion savepoint failed: the database had already rolled the whole
	transaction back (a deadlock does that in MariaDB), so the score row is gone as well."""


class MemberRefused(Exception):
	"""The member may have nothing recorded in their name: args[0] is the connector's status --
	restricted (their subject is restricted), disabled (the user is disabled: refuse_disabled). Decided
	after the member's User row is locked, so a restriction or a disabling committed while the
	result waited for it is seen."""


def apply_score(
	placement: str,
	member: str,
	score: dict,
	source: str = "External",
	retry_lost_transaction: bool = True,
	refuse_disabled: bool = False,
) -> dict:
	"""Store one score and, when it passes, complete the lesson.

	Returns {"status", "result", "passed", "applied", "completion"[, "payload_differs"]}:
	- accepted: newer than every score on record (applied = 1): the current result now.
	- stale: older than the last applied score; kept with applied = 0. It does not become the
	  current result, but a pass in it counts (passing is irreversible, so the outcome does not
	  depend on the order the scores arrive in).
	- duplicate: this timestamp is already stored with the same values (a re-send after a lost
	  answer): nothing changes.
	- conflict: this timestamp is already stored with other values: the first one stands.
	What each status means on the wire is the connector's business (docs/connector-interface.md).
	completion: what complete_lesson_for did (None when the score does not pass), "failed",
	"no_course" (the lesson's course is not known) or "moved" (the lesson is in another course
	than the placement's: the result completes nothing there, gate.passed_placements).

	When the database drops the whole transaction while the lesson is being completed (a
	deadlock), the score is recorded again from the start, once -- or, with
	retry_lost_transaction=False (connector.record_result: the caller may have written other
	rows in that transaction, now lost as well), TransactionLost is raised for the caller to
	retry its whole request.
	"""
	try:
		return _apply_score(placement, member, score, source, refuse_disabled)
	except TransactionLost:
		if not retry_lost_transaction:
			raise
		frappe.db.rollback()
		frappe.log_error(title=f"sopho_lms: transaction lost recording a score for {placement}; retried")
		return _apply_score(placement, member, score, source, refuse_disabled)


def _apply_score(placement: str, member: str, score: dict, source: str, refuse_disabled: bool = False) -> dict:
	if source not in SOURCES:
		frappe.throw(_("Unknown score source {0}.").format(source), InvalidScore)
	place = frappe.db.get_value(
		PLACEMENT,
		placement,
		["name", "lesson", "course", "active", "completion_rule", "pass_percent"],
		as_dict=True,
	)
	if not place:
		frappe.throw(_("Unknown Sopho placement {0}.").format(placement), frappe.DoesNotExistError)
	if not frappe.db.exists("User", member):
		frappe.throw(_("Unknown user {0}.").format(member), frappe.DoesNotExistError)

	parsed = parse_score(score)
	# One member's scores queue on their User row, as LMS queues one member's evaluations
	# (api.save_certificate_details). The reads after it are locking reads: under REPEATABLE
	# READ a plain read would answer from this transaction's snapshot, taken before the lock
	# was granted, and miss the score whose commit released it.
	locked = frappe.db.get_value("User", member, ["name", "enabled"], as_dict=True, for_update=True)
	if not locked:
		# Deleted since the check above (a concurrent delete): an answer, not a link error.
		frappe.throw(_("Unknown user {0}.").format(member), frappe.DoesNotExistError)
	# Nothing in the name of a restricted person (privacy.py), nor of a disabled one for the
	# connector: decided on the rows as they are now, after the User row's lock -- a restriction
	# takes the same lock first (privacy._locked_subject).
	from sopho_lms import privacy

	if privacy.is_restricted(member, for_update=True):
		raise MemberRefused("restricted")
	if refuse_disabled and not cint(locked.enabled):
		raise MemberRefused("disabled")
	# The placement again, under a shared lock: a save that moves it to another course
	# (SophoPlacement.validate, which locks the row) either waits for this result or is seen
	# whole, so a result is never stored with a course the placement has just left.
	place = locked_placement(placement) or place

	# One row per (placement, member, timestamp): the unique index of the doctype.
	same_instant = {"placement": placement, "member": member, "score_timestamp": parsed.timestamp}
	existing = frappe.db.get_value(RESULT, same_instant, REPEAT_FIELDS, as_dict=True, for_update=True)
	if existing:
		return _repeat(existing, parsed)

	latest = frappe.db.get_value(
		RESULT,
		{"placement": placement, "member": member, "applied": 1},
		["name", "score_timestamp"],
		order_by="score_timestamp desc",
		as_dict=True,
		for_update=True,
	)
	applied = not latest or parsed.timestamp > latest.score_timestamp
	passed = is_passing(place, parsed)
	# The result links its lesson only while the lesson row exists: one removed around LMS
	# (no on_trash, so the placement still names it) would fail the link check and refuse
	# every result of the placement. The placement keeps the name.
	lesson = place.lesson if place.lesson and frappe.db.exists("Course Lesson", place.lesson) else None

	doc = frappe.get_doc(
		{
			"doctype": RESULT,
			"member": member,
			"placement": placement,
			"lesson": lesson,
			"course": place.course,
			"score_given": parsed.score_given,
			"score_maximum": parsed.score_maximum,
			"score_percent": parsed.percent,
			"score_state": parsed.score_state,
			"activity_progress": parsed.activity_progress,
			"grading_progress": parsed.grading_progress,
			"passed": int(passed),
			"applied": int(applied),
			"score_timestamp": parsed.timestamp,
			"timestamp_raw": parsed.timestamp_raw,
			"comment": parsed.comment,
			"received_at": now_datetime(),
			"source": source,
			"payload": parsed.payload,
		}
	)
	logged = message_count()
	try:
		doc.insert(ignore_permissions=True)
	except frappe.UniqueValidationError:
		# A writer that did not queue on the User row got there first. Frappe's message about it
		# (MariaDB only, none under mute_messages) goes; the caller's own messages stay.
		drop_messages_since(logged)
		existing = frappe.db.get_value(RESULT, same_instant, REPEAT_FIELDS, as_dict=True, for_update=True)
		if existing:
			return _repeat(existing, parsed)
		raise

	completion = None
	if passed and place.lesson and is_countable(place):
		from sopho_lms.placements import locked_lesson_course
		from sopho_lms.reissue import locked_holder

		# The lesson is completed when the exam's current issue -- the holder of the placement's
		# reissue group (reissue.py; the placement itself outside a group) -- is active: a retake of
		# a replaced issue counts once its successor holds the lesson, and a result of an issue that
		# is not countable (Pending, Unconfirmed, Cancelled) completes nothing. The holder is read
		# with a shared lock after this placement's (a group's write locks every member: it waits
		# for this result or is seen whole). The placement was read as committed now
		# (locked_placement); the lesson's course is read so too, with shared locks (a rename or a
		# move in progress is waited for): from this transaction's snapshot, a course renamed since
		# would be taken for a move, and a lesson moved away since would be completed in its old
		# course (or, by a mark, in the new one with a pass that belongs to the old). A deadlock
		# there (a move or a rename holds the lesson and waits for this placement; a group's write
		# holds the holder and waits for it) lost the transaction: recorded again from the start
		# (TransactionLost), as in complete_safely; a wait past the timeout leaves the completion to
		# the mark -- under a savepoint: a database that rolls the whole transaction back on a lock
		# wait timeout (innodb_rollback_on_timeout) has lost the result as well, and the failed
		# rollback to the savepoint says so (TransactionLost).
		course = None
		holder = place
		frappe.db.savepoint(SAVEPOINT)
		try:
			if place.reissue_group:
				holder = locked_holder(place.reissue_group)
			if holder and cint(holder.active):
				course = locked_lesson_course(place.lesson, shared=True)
		except frappe.QueryDeadlockError as error:
			_lose_transaction()
			raise TransactionLost(repr(error)) from error
		except frappe.QueryTimeoutError as error:
			try:
				frappe.db.rollback(save_point=SAVEPOINT)
			except Exception as rollback_error:
				_lose_transaction()
				raise TransactionLost(repr(error)) from rollback_error
			completion = "failed"
		else:
			frappe.db.release_savepoint(SAVEPOINT)
		if completion == "failed":
			from sopho_lms.completion import add_mark

			add_mark(member, place.lesson)
		elif not holder or not cint(holder.active):
			# The exam's current issue is switched off: nothing to complete (as an inactive placement).
			completion = None
		elif not course:
			# LMS's two records of the lesson's course disagree (placements.lesson_course).
			completion = "no_course"
		elif course != place.course:
			# The lesson moved to another course since the placement was made: the result belongs
			# to the old course and completes nothing in the new one (kept as history).
			completion = "moved"
		else:
			completion = complete_safely(member, place.lesson)
			if completion in MARKED:
				# Brought up to date again after the commit, in a fresh transaction
				# (completion.run_marks) -- and by the sweep if that never runs.
				from sopho_lms.completion import add_mark

				add_mark(member, place.lesson)
	return {
		"status": "accepted" if applied else "stale",
		"result": doc.name,
		"passed": passed,
		"applied": applied,
		"completion": completion,
	}


def is_countable(place) -> bool:
	"""reissue.is_countable: a result of this placement counts for its exam (not Pending, Unconfirmed
	or Cancelled)."""
	return not place.get("reissue_state")


def share_lock() -> str:
	"""The clause of a shared locking read, in this database's dialect."""
	return "for share" if frappe.db.db_type == "postgres" else "lock in share mode"


def locked_placement(placement: str):
	"""The placement's row under a shared lock (a locking read: the latest committed version).
	Result writers of one placement do not wait for each other; a save of the placement waits
	for them, and they for it."""
	table = "`tabSopho Placement`"
	lock = share_lock()
	rows = frappe.db.sql(
		f"select name, lesson, course, active, completion_rule, pass_percent, rejudge_generation, reissue_group, "
		f"reissue_state, replaced_by from {table} "
		f"where name = %s {lock}",
		(placement,),
		as_dict=True,
	)
	return rows[0] if rows else None


def _repeat(existing, parsed) -> dict:
	differs = (
		not _same_score(existing, parsed)
		or _comment_differs(existing, parsed)
		or any(
			_differs(existing.get(field), parsed.get(attribute))
			for field, attribute in SCORE_FIELDS.items()
			if field != "comment"
		)
	)
	return {
		"status": "conflict" if differs else "duplicate",
		"result": existing.name,
		"passed": bool(existing.passed),
		"applied": bool(existing.applied),
		"payload_differs": differs,
		"completion": None,
	}


def complete_safely(member: str, lesson: str) -> str:
	"""complete_lesson_for under a savepoint. The score is the record and must survive whatever
	completing the lesson runs into (an LMS change, a lock wait timeout): on an error the
	completion is rolled back to the savepoint, its after-commit work (realtime, webhooks,
	jobs) dropped, and "failed" logged; the lesson then completes the next time the learner
	opens it (gate.py lets it). A transaction the database already rolled back is rolled back
	here too -- so that nothing queued for after the commit (realtime, jobs) runs if the caller
	commits anyway -- and raises TransactionLost for apply_score to start over."""
	from sopho_lms.completion import complete_lesson_for

	pending = _after_commit_marks()
	frappe.db.savepoint(SAVEPOINT)
	try:
		completion = complete_lesson_for(member, lesson)
	except Exception as error:
		try:
			frappe.db.rollback(save_point=SAVEPOINT)
		except Exception as rollback_error:
			_lose_transaction()
			raise TransactionLost(repr(error)) from rollback_error
		_drop_after_commit_since(pending)
		frappe.log_error(title=f"sopho_lms: completing {lesson} for a passed score failed")
		return "failed"
	frappe.db.release_savepoint(SAVEPOINT)
	return completion


def _lose_transaction():
	"""The database has rolled the whole transaction back: rolled back here too, which clears the
	before/after-commit queues and the realtime log (after_rollback), so that nothing queued runs
	if the caller commits anyway."""
	try:
		frappe.db.rollback()
	except Exception:
		frappe.log_error(title="sopho_lms: rolling back a lost transaction failed")


def _after_commit_marks() -> dict:
	"""How much after-commit work is queued now. Frappe offers no way to undo what a rolled-back
	savepoint queued (frappe/database/database.py, savepoint: "rollback watchers can not work
	with save points"), so the queues are cut back to these lengths by hand; a Frappe that
	renames them only makes the clean-up a no-op (lms_compat.FRAPPE_INTERNALS)."""
	marks = {}
	for name in ("after_commit", "before_commit"):
		functions = getattr(getattr(frappe.db, name, None), "_functions", None)
		if functions is not None:
			marks[name] = len(functions)
	log = getattr(frappe.local, "_realtime_log", None)
	marks["_realtime_log"] = None if log is None else len(log)
	return marks


def _drop_after_commit_since(marks: dict):
	for name in ("after_commit", "before_commit"):
		functions = getattr(getattr(frappe.db, name, None), "_functions", None)
		if functions is not None and name in marks:
			while len(functions) > marks[name]:
				functions.pop()
	log = getattr(frappe.local, "_realtime_log", None)
	if log is not None:
		if marks["_realtime_log"] is None:
			# Created by the rolled-back work, together with its flush in after_commit (cut above).
			del frappe.local._realtime_log
		else:
			del log[marks["_realtime_log"] :]


def message_count() -> int:
	return len(getattr(frappe.local, "message_log", None) or [])


def drop_messages_since(count: int):
	"""Drop the messages Frappe added since message_count() gave count -- only those: with
	mute_messages it adds none, and the caller's own messages stay."""
	log = getattr(frappe.local, "message_log", None)
	if log is not None:
		del log[count:]


def is_passing(place, parsed) -> bool:
	"""The external tool sends no pass flag (only the score its best/last policy chose), so
	sopho_lms decides: graded, finished, and -- under rule Passed -- at or above the placement's
	pass percentage. Rule Attempted asks only for a graded, finished attempt with a score.

	Compared in decimals, as given * 100 >= pass_percent * maximum: 57 / 100 * 100 is
	56.99999999999999 in binary floating point and would miss a 57 % threshold."""
	if parsed.grading_progress != "FullyGraded":
		return False
	if parsed.activity_progress not in ("Submitted", "Completed"):
		return False
	if parsed.score_given is None or not parsed.score_maximum:
		return False
	if place.completion_rule == "Attempted":
		return True
	return _decimal(parsed.score_given) * 100 >= _decimal(place.pass_percent) * _decimal(parsed.score_maximum)


def _decimal(value) -> Decimal:
	# repr() is the shortest decimal that reads back as the same float: 0.57, not 0.5699999...
	return Decimal(repr(flt(value)))


def parse_score(score: dict) -> frappe._dict:
	if isinstance(score, str):
		try:
			score = json.loads(score)
		except ValueError:
			frappe.throw(_("The score is not JSON."), InvalidScore)
	if not isinstance(score, dict):
		frappe.throw(_("The score must be an object."), InvalidScore)

	unknown = sorted(str(key) for key in score if key not in RESULT_FIELDS)
	if unknown:
		frappe.throw(_("Unknown result fields: {0}.").format(", ".join(unknown)[:200]), InvalidScore)

	activity = score.get("activity_progress")
	grading = score.get("grading_progress")
	if activity not in ACTIVITY_PROGRESS:
		frappe.throw(_("activity_progress {0} is not a known value.").format(activity), InvalidScore)
	if grading not in GRADING_PROGRESS:
		frappe.throw(_("grading_progress {0} is not a known value.").format(grading), InvalidScore)

	given = _number(score, "score_given")
	maximum = _number(score, "score_maximum")
	if given is not None and (maximum is None or maximum <= 0):
		frappe.throw(_("score_given needs a score_maximum above 0."), InvalidScore)

	timestamp_raw = score.get("timestamp")
	timestamp = parse_timestamp(timestamp_raw)
	comment = score.get("comment")
	if comment is not None and not isinstance(comment, str):
		frappe.throw(_("comment must be text."), InvalidScore)
	comment = (comment or "")[:COMMENT_LIMIT] or None
	other = score.get("other_fields")
	if other is None:
		other = []
	if not isinstance(other, list | tuple) or not all(isinstance(name, str) for name in other):
		frappe.throw(_("other_fields must be a list of field names."), InvalidScore)

	return frappe._dict(
		score_given=given,
		score_maximum=maximum,
		percent=(given / maximum * 100) if given is not None and maximum else None,
		score_state=SCORED if given is not None else NOT_SCORED,
		activity_progress=activity,
		grading_progress=grading,
		timestamp=timestamp,
		timestamp_raw=timestamp_raw,
		comment=comment,
		stored_comment=stored_comment(comment),
		payload=stored_payload(given, maximum, activity, grading, timestamp_raw, comment, other),
	)


def stored_payload(given, maximum, activity, grading, timestamp_raw, comment, other) -> str:
	"""What is kept of the result as sent: its fields, nothing else. The result carries no
	external user id (the connector keeps that: member already says whose result it is), and
	of the fields the connector did not map only the names it passed (other_fields), for
	debugging -- never their values, which may carry anything."""
	kept = {
		"activity_progress": activity,
		"grading_progress": grading,
		"timestamp": timestamp_raw,
	}
	if given is not None:
		kept["score_given"] = given
	if maximum is not None:
		kept["score_maximum"] = maximum
	if comment is not None:
		kept["comment"] = comment
	names = sorted({name[:OTHER_FIELD_NAME_LIMIT] for name in other})
	if names:
		kept["other_fields"] = names[:OTHER_FIELDS_LIMIT]
	return json.dumps(kept, sort_keys=True, ensure_ascii=False)


def stored_comment(comment: str | None) -> str | None:
	"""The comment as a result's insert stores it: Frappe's XSS filter (Document._sanitize_content)
	runs on the Small Text field of a value with < or > in it -- "<R1> & x" is stored as " &amp; x".
	The same rule, for finding a row by its stored comment (restore_ops.record_manual_result) and for
	comparing a repeat with a row whose payload does not keep the comment as sent (_comment_differs);
	the filter itself is kept (the comment is shown on the desk). A comment the filter empties is None,
	as an empty one."""
	if not comment or ("<" not in comment and ">" not in comment):
		return comment
	from frappe.utils.html_utils import has_html_tags, sanitize_html

	if "<!-- markdown -->" in comment and not has_html_tags(comment):
		return comment
	return sanitize_html(comment) or None


def _comment_differs(existing, parsed) -> bool:
	"""Whether a stored row's comment differs from a re-sent one's. Compared as sent -- the payload
	keeps the comment whole (stored_payload; a Code field, which Frappe's XSS filter skips): two
	comments the filter stores alike ("<R1>" and "<R2>" both dropped) still differ. Both forms of the
	payload keep it (the neutral one and the external tool's from before the connector interface, as
	state_from_payload reads them). A row whose payload does not say (redacted, unreadable) compares its
	comment column with the re-sent one as an insert would store it (stored_comment)."""
	try:
		kept = json.loads(existing.get("payload") or "")
	except ValueError:
		kept = None
	if isinstance(kept, dict) and ("activity_progress" in kept or "activityProgress" in kept):
		return _differs(kept.get("comment"), parsed.comment)
	return _differs(existing.get("comment"), parsed.stored_comment)


def parse_timestamp(value) -> datetime:
	"""ISO 8601 with a zone, stored as naive UTC with microseconds."""
	if not isinstance(value, str) or not value:
		frappe.throw(_("timestamp is required."), InvalidScore)
	try:
		parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
	except ValueError:
		frappe.throw(_("timestamp {0} is not ISO 8601.").format(value), InvalidScore)
	if parsed.tzinfo is None:
		frappe.throw(_("timestamp {0} has no time zone.").format(value), InvalidScore)
	return parsed.astimezone(timezone.utc).replace(tzinfo=None)


def _same_score(existing, parsed) -> bool:
	"""Whether a stored row and a re-sent result carry the same score: both without one, or both
	with the same number. A score of 0 and no score differ. A row of unknown state (written before
	score_state, its message redacted since) compares by the number column, as it was then."""
	state = existing.get("score_state")
	if state in (SCORED, NOT_SCORED):
		if (state == SCORED) != (parsed.score_given is not None):
			return False
		return state == NOT_SCORED or not _differs(existing.get("score_given"), parsed.score_given)
	return not _differs(existing.get("score_given"), parsed.score_given)


def _differs(stored, sent) -> bool:
	"""Numbers within the Float column's precision are equal; for text, empty and absent are
	equal. A missing number is stored as 0 (Frappe writes no NULL into a Float): where that
	matters -- score_given -- the score state decides first (_same_score)."""
	if isinstance(stored, int | float) or isinstance(sent, int | float):
		return not math.isclose(flt(stored), flt(sent), rel_tol=FLOAT_TOLERANCE, abs_tol=FLOAT_TOLERANCE)
	return (stored or None) != (sent or None)


def _number(score: dict, field: str):
	value = score.get(field)
	if value is None:
		return None
	if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
		frappe.throw(_("{0} must be a number.").format(field), InvalidScore)
	if value < 0:
		frappe.throw(_("{0} must not be negative.").format(field), InvalidScore)
	return float(value)


def stored_score(row) -> frappe._dict:
	"""A stored row as parse_score would have read it (for re-judging): score_given None for a
	result without a score. A row of unknown state (written before score_state) is read from its
	payload; when that was redacted too, a number other than 0 is a score (only a score writes
	one), and a 0 counts as no score -- re-judging never gives a new, irreversible pass on a
	score that may not have been sent."""
	given = row.score_given
	state = row.get("score_state")
	if state not in (SCORED, NOT_SCORED):
		state = state_from_payload(row.payload)
		if state == UNKNOWN:
			state = SCORED if flt(given) else NOT_SCORED
	if state == NOT_SCORED:
		given = None
	return frappe._dict(
		score_given=given,
		score_maximum=row.score_maximum,
		activity_progress=row.activity_progress,
		grading_progress=row.grading_progress,
	)


def state_from_payload(payload) -> str:
	"""The score state of a row written before score_state, from what is kept of its message
	(stored_payload): it names score_given only when one was sent. Rows from before the
	connector interface carry the external tool's names (activityProgress, scoreGiven). A
	redacted or unreadable payload gives UNKNOWN."""
	try:
		kept = json.loads(payload or "")
	except ValueError:
		return UNKNOWN
	if not isinstance(kept, dict):
		return UNKNOWN
	for activity, score in (("activity_progress", "score_given"), ("activityProgress", "scoreGiven")):
		if activity in kept:
			return SCORED if kept.get(score) is not None else NOT_SCORED
	return UNKNOWN


def summaries(
	*,
	member: str | None = None,
	members: list[str] | None = None,
	course: str | None = None,
	placements: list[str] | None = None,
	limit: int | None = None,
	offset: int = 0,
) -> list[frappe._dict]:
	"""Per (member, placement, course of the results): the results in two queries, whatever the
	number of pairs or attempts -- for the results pages, the course's gradebook (members: the
	learners of one of its pages, gradebook.py) and the certificate summary. In a stable order
	(member, placement, course); limit/offset page through it.

	Each: member, placement, course, attempts (results received), passed (any of them passed:
	irreversible), best (the highest percentage of the results that carried a score, None when
	none did; a 0 of unknown state -- 0 % or no score -- is left out), current (the applied
	result with the latest timestamp -- what a tool reading back its last score gets: {percent,
	state, at, activity_progress, grading_progress}; percent None when it carried no score or that
	is not known).

	course filters by the course stored with each result -- the course it was scored in -- not
	by the placement's course now."""
	conditions, values = [], {}
	for field, value in (("member", member), ("course", course)):
		if value:
			conditions.append(f"`{field}` = %({field})s")
			values[field] = value
	for field, given in (("member", members), ("placement", placements)):
		if given is not None:
			if not given:
				return []
			conditions.append(f"`{field}` in %({field}s)s")
			values[f"{field}s"] = tuple(given)
	if not conditions:
		return []
	page = ""
	if limit:
		page = " limit %(limit)s offset %(offset)s"
		values.update(limit=int(limit), offset=int(offset or 0))
	where = " and ".join(conditions)
	values.update(not_scored=NOT_SCORED, unknown=UNKNOWN)
	pairs = frappe.db.sql(
		f"""select `member`, `placement`, `course`, count(*) as attempts, max(`passed`) as passed,
			max(case when `score_state` = %(not_scored)s
					or (coalesce(nullif(`score_state`, ''), %(unknown)s) = %(unknown)s and `score_given` = 0)
				then null else `score_percent` end) as best,
			max(case when `applied` = 1 then `score_timestamp` end) as current_at,
			max(`score_timestamp`) as last_at
		from `tab{RESULT}`
		where {where}
		group by `member`, `placement`, `course`
		order by `member`, `placement`, `course`{page}""",
		values,
		as_dict=True,
	)
	if not pairs:
		return []
	# Each pair's current row by its exact key -- (placement, member, timestamp) is unique -- not by
	# three independent lists, which would also read every other row of these learners and
	# placements whose timestamp is another pair's current one.
	rows = frappe.db.sql(
		f"""select r.`member`, r.`placement`, r.`course`, r.`score_given`, r.`score_percent`, r.`score_state`,
			r.`score_timestamp`, r.`activity_progress`, r.`grading_progress`
		from `tab{RESULT}` r join (
			select `member`, `placement`, `course`,
				coalesce(max(case when `applied` = 1 then `score_timestamp` end), max(`score_timestamp`)) as `current_at`
			from `tab{RESULT}`
			where {where}
			group by `member`, `placement`, `course`
			order by `member`, `placement`, `course`{page}
		) p on r.`member` = p.`member` and r.`placement` = p.`placement` and r.`score_timestamp` = p.`current_at`""",
		values,
		as_dict=True,
	)
	current = {(row.member, row.placement, row.course or None, row.score_timestamp): row for row in rows}
	answer = []
	for pair in pairs:
		row = current.get((pair.member, pair.placement, pair.course or None, pair.current_at or pair.last_at))
		# A row without a state (NULL or empty: written before score_state, the patch not run yet)
		# reads as Unknown, here and in the best above.
		state = (row.score_state or UNKNOWN) if row else None
		answer.append(
			frappe._dict(
				member=pair.member,
				placement=pair.placement,
				course=pair.course or None,
				attempts=pair.attempts,
				passed=bool(pair.passed),
				best=None if pair.best is None else flt(pair.best),
				current=frappe._dict(
					percent=flt(row.score_percent)
					if state == SCORED or (state == UNKNOWN and flt(row.score_given))
					else None,
					state=state,
					at=row.score_timestamp,
					activity_progress=row.activity_progress,
					grading_progress=row.grading_progress,
				)
				if row
				else None,
			)
		)
	return answer


def summary_for(member: str, placement: str, course: str | None) -> frappe._dict:
	"""One member's summary of one placement in one course (summaries); an empty one when the
	member has no result there."""
	found = summaries(member=member, course=course, placements=[placement])
	if found:
		return found[0]
	return frappe._dict(
		member=member, placement=placement, course=course, attempts=0, passed=False, best=None, current=None
	)


def divergent_courses() -> list[frappe._dict]:
	"""Results stored with another course than their placement's: a placement saved into another
	course after results of the old one, before placements were pinned to their course (a
	pinned placement keeps its course when its lesson moves), and a placement scored while its
	lesson's course was not known that took the course once it was (SophoPlacement.set_course:
	those results stay without one). {placement, placement_course, result_course, results} per
	pair."""
	return frappe.db.sql(
		f"""select r.`placement` as placement, p.`course` as placement_course, r.`course` as result_course,
			count(*) as results
		from `tab{RESULT}` r join `tab{PLACEMENT}` p on p.`name` = r.`placement`
		where coalesce(r.`course`, '') != coalesce(p.`course`, '')
		group by r.`placement`, p.`course`, r.`course`
		order by r.`placement`, r.`course`""",
		as_dict=True,
	)


def stale_course_names() -> list[frappe._dict]:
	"""Placements and results whose course is a name no course of theirs holds any more -- stored
	before a course's rename and delete were followed (placements.follow_renamed_course,
	detach_deleted_course): "reused", the name now belongs to a course created after the row (a new
	course of a deleted or renamed one's name: its gradebook shows them), or "free", no course holds
	it (a course made or renamed to that name gives them a label first: placements.
	detach_orphaned_rows). {doctype, course, kind, rows} per name, for the operator: nothing is
	rewritten here -- which course a row belonged to is not known any more."""
	from sopho_lms.placements import DELETED_COURSE_MARK

	found = []
	for doctype in (PLACEMENT, RESULT):
		found += frappe.db.sql(
			f"""select %(doctype)s as doctype, x.`course` as course,
				case when c.`name` is null then 'free' else 'reused' end as kind, count(*) as `rows`
			from `tab{doctype}` x left join `tabLMS Course` c on c.`name` = x.`course`
			where coalesce(x.`course`, '') != '' and x.`course` not like %(mark)s
				and (c.`name` is null or c.`creation` > x.`creation`)
			group by x.`course`, c.`name`
			order by x.`course`""",
			{"doctype": doctype, "mark": DELETED_COURSE_MARK + "%"},
			as_dict=True,
		)
	return found


def merged_summary(items: list, rank: dict) -> frappe._dict | None:
	"""One summary of a reissued exam's issues (summaries' rows of one member and course, one per
	issue; None where an issue has none): passed if any passed, the attempts summed, the best the
	highest, the current the one with the latest timestamp -- at an equal timestamp, the later issue's
	(rank: placement -> (str(creation), name)). None when no issue has a result."""
	items = [item for item in items if item]
	if not items:
		return None
	if len(items) == 1:
		return items[0]
	bests = [item.best for item in items if item.best is not None]
	with_current = [item for item in items if item.current]
	current = (
		max(with_current, key=lambda item: (item.current.at, rank.get(item.placement, ("", item.placement)))).current
		if with_current
		else None
	)
	return frappe._dict(
		member=items[0].member,
		placement=items[0].placement,
		course=items[0].course,
		attempts=sum(item.attempts or 0 for item in items),
		passed=any(item.passed for item in items),
		best=max(bests) if bests else None,
		current=current,
	)
