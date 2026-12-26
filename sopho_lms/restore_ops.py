# SPDX-FileCopyrightText: 2026 Egor Surov
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The operator's commands after a restore of the site or of the tool: for a placement one of the
two lost, and for a pass lost because a later, lower "last" score was replayed
(docs/reissue-and-restore.md). Run through the operator's command, as the bench's user (commands.py:
`bench --site <site> sopho-lms <function> --input <args.json>`); JSON in and out, committed
after the function.

- mark_lost(placement, restore): the tool no longer has the placement (its database was rolled back
  past it). mark_successor_lost(placement, restore): the tool replaced the placement with an issue
  this site lost in a restore (the tool's replay of the reissue answers "unknown placement"), so the
  tool launches it no more for new learners (an open window's retake is the tool's call). Either way
  the placement -- its exam's current issue -- keeps the lesson's requirement and its passes (the
  first launches no one: launch_context `lost`), and its author places the exam anew as its
  next issue (the course page's button; reissue.py). `restore` (free text, the restore's id) is
  kept with the mark: the operator's record of which restore lost it.
- dangling_placement_links(course): links /sopho/p/<name> in the course's lessons to placements
  this site does not have (lost in a restore): the author edits them.
- record_manual_result(...): a result written by hand with the source Manual -- a pass the restore
  lost (a later, lower "last" score was the one replayed) is kept: stored as history (stale), it still
  counts (passing is irreversible). Its time starts from the tool's suggestion and is decided against
  this site's history: strictly below the site's current result, equal to no stored result's.
"""

import re
from datetime import timedelta, timezone
from urllib.parse import unquote

import frappe

from sopho_lms.gate import PLACEMENT

# /sopho/p/<placement> in a lesson's text (Markdown, Editor.js JSON, HTML): the placement's name as a
# link carries it (URL-quoted where needed).
LINK = re.compile(r"/sopho/p/([A-Za-z0-9%._~-]+)")
# The lesson's text fields that may carry a link (LMS 16: lms_compat.FIELDS_READ).
LESSON_TEXT_FIELDS = ("content", "body", "instructor_content", "instructor_notes")
# The stored results a manual result's search for a free instant reads at a time.
INSTANT_BATCH = 100


def mark_lost(placement: str, restore: str | None = None) -> dict:
	"""{"status": "marked" | "already" | "not_holder" | "unknown_placement"} (reissue.mark_lost,
	reason lost_at_tool)."""
	from sopho_lms import reissue

	return {"status": reissue.mark_lost(placement, reissue.LOST_AT_TOOL, _note(restore))}


def mark_successor_lost(placement: str, restore: str | None = None) -> dict:
	"""{"status": ...} as mark_lost, reason successor_lost: the placement's successor at the tool is
	what this site lost."""
	from sopho_lms import reissue

	return {"status": reissue.mark_lost(placement, reissue.SUCCESSOR_LOST, _note(restore))}


def dangling_placement_links(course: str) -> dict:
	"""{"status": "ok", "links": [{"lesson", "placement"}]} -- the links to placements this site does
	not have, in the lessons whose course is `course` -- or {"status": "unknown_course"}. Read-only."""
	if not isinstance(course, str) or not course or not frappe.db.exists("LMS Course", course):
		return {"status": "unknown_course"}
	lessons = frappe.get_all(
		"Course Lesson", filters={"course": course}, fields=["name", *LESSON_TEXT_FIELDS], order_by="name asc"
	)
	found = []
	for lesson in lessons:
		names = set()
		for field in LESSON_TEXT_FIELDS:
			names.update(unquote(match) for match in LINK.findall(lesson.get(field) or ""))
		if not names:
			continue
		known = set(frappe.get_all(PLACEMENT, filters={"name": ("in", sorted(names))}, pluck="name"))
		found += [{"lesson": lesson.name, "placement": name} for name in sorted(names - known)]
	return {"status": "ok", "links": found}


def record_manual_result(
	placement: str,
	member: str,
	timestamp: str,
	score_given: float | None = None,
	score_maximum: float | None = None,
	comment: str | None = None,
) -> dict:
	"""A graded, completed result written by an operator with the source Manual (results.SOURCES),
	through the result's writer (connector.record_result: the same checks, the same pass rule, the
	completion of the lesson) -- a pass a restore lost.

	`timestamp` (ISO 8601 with a zone) is the tool's suggestion (in its report of the
	restore, if it makes one: just before the evidence and below the replayed score's time), not taken on
	trust: the time written is decided against this site's own history of the member and placement --
	strictly below the site's current result (the applied one with the latest time), so the manual
	result never becomes the current score and is kept as history ("stale"), its pass counting (passing
	is irreversible); with no result at all, the suggestion as it is (then it is the current one,
	"accepted"); and equal to no stored result's (the writer would answer "conflict"): the latest free
	instant at or below the suggestion and below the current result.

	`comment` names the operation (the restore and the reason, say) and is required -- at most
	results.COMMENT_LIMIT characters, kept whole: a Manual result of the member and placement with the
	same values and comment (looked up as stored -- results.stored_comment, Frappe's XSS filter; one it
	leaves blank is refused -- and compared as sent, kept in the payload) at or below the suggested time is this command's own earlier run -- the writer is asked
	again at its time and answers "duplicate" (its checks of the member included), nothing written; a
	result of another source never counts as one.

	A placement that is not countable (a Pending, Unconfirmed or Cancelled issue of a reissue group:
	its passes complete and count for nothing) answers {"status": "not_countable"}, read under the
	placement's shared lock, before anything is written.

	Locks: the member's User row, their subject, the placement (shared), then their results -- the
	writer's own order.

	connector.record_result's answer, with "timestamp" (the instant asked for, UTC), or its refusal."""
	from sopho_lms import connector, privacy
	from sopho_lms.gate import RESULT
	from sopho_lms.results import InvalidScore, TransactionLost, locked_placement, parse_score, parse_timestamp

	try:
		instant = parse_timestamp(timestamp)
	except InvalidScore as error:
		return {"status": "invalid", "error": str(error)}

	def sent(stamp) -> dict:
		return {
			"score_given": score_given,
			"score_maximum": score_maximum,
			"activity_progress": "Completed",
			"grading_progress": "FullyGraded",
			"timestamp": stamp.replace(tzinfo=timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z"),
			"comment": comment,
		}

	def write(stamp) -> dict:
		answer = connector.record_result(placement, member, sent(stamp), source="Manual")
		if answer == connector.TRANSACTION_LOST:
			# The interface answers a lost transaction as data (already rolled back); the operator's
			# command fails as it did before interface 3, and is run again.
			raise TransactionLost(f"recording a manual result for {placement}")
		if answer.get("status") not in ("accepted", "stale", "duplicate", "conflict"):
			# A refusal says nothing of the history it was decided on.
			return answer
		return {**answer, "timestamp": sent(stamp)["timestamp"]}

	from sopho_lms.results import COMMENT_LIMIT, is_countable, stored_comment

	if not isinstance(comment, str) or not comment.strip() or len(comment) > COMMENT_LIMIT:
		return {"status": "invalid", "error": f"comment must name the operation (1 to {COMMENT_LIMIT} characters)"}
	# The comment as the insert stores it (Frappe's XSS filter: "<R1>" is dropped, "&" becomes "&amp;"):
	# the repeat is looked up by that, then compared as sent (results._comment_differs: the payload).
	# One the filter leaves blank names nothing.
	kept = stored_comment(comment)
	if not kept or not kept.strip():
		return {"status": "invalid", "error": "comment must name the operation (it is blank once stored)"}
	if not isinstance(member, str) or not member or not isinstance(placement, str) or not placement:
		return write(instant)
	try:
		wanted = parse_score(sent(instant))
	except InvalidScore as error:
		return {"status": "invalid", "error": str(error)}
	# The writer's order: the member's queue, their subject, the placement (shared), then their results
	# -- so the history read below is every result committed before, and nothing writes it meanwhile.
	if not frappe.db.get_value("User", member, "name", for_update=True):
		return write(instant)
	if privacy.is_restricted(member, for_update=True):
		return write(instant)
	place = locked_placement(placement)
	if not place:
		return write(instant)
	if not is_countable(place):
		# A Pending, Unconfirmed or Cancelled issue (reissue.py): its pass completes nothing and counts
		# for no requirement -- a manual result there would fix no loss. Refused before any write.
		return {"status": "not_countable"}
	fields = (
		"`name`, `source`, `score_given`, `score_state`, `score_maximum`, `activity_progress`, "
		"`grading_progress`, `comment`, `payload`, `score_timestamp`"
	)
	# This command's own earlier run: the writer is asked again at its time (its checks, its answer).
	for row in frappe.db.sql(
		f"""select {fields} from `tab{RESULT}` where `placement` = %s and `member` = %s and `source` = 'Manual'
		and `comment` = %s and `score_timestamp` <= %s order by `score_timestamp` desc for update""",
		(placement, member, kept, instant),
		as_dict=True,
	):
		if _same(row, wanted):
			return write(row.score_timestamp)
	current = frappe.db.get_value(
		RESULT,
		{"placement": placement, "member": member, "applied": 1},
		"score_timestamp",
		order_by="score_timestamp desc",
		for_update=True,
	)
	stamp = instant if not current or instant < current else current - timedelta(microseconds=1)
	while True:
		# The stored results at and below the candidate, newest first (locking reads, a batch at a time):
		# the latest instant none holds.
		rows = frappe.db.sql(
			f"""select `score_timestamp` from `tab{RESULT}` where `placement` = %s and `member` = %s
			and `score_timestamp` <= %s order by `score_timestamp` desc limit {INSTANT_BATCH} for update""",
			(placement, member, stamp),
			pluck=True,
		)
		taken = set(rows)
		# Below the batch's oldest row of a full batch, more stored results may follow: read again.
		floor = rows[-1] if len(rows) == INSTANT_BATCH else None
		while floor is None or stamp >= floor:
			if stamp not in taken:
				return write(stamp)
			stamp -= timedelta(microseconds=1)


def _same(row, wanted) -> bool:
	"""Whether a stored result carries the values the command would write (results._repeat's rule)."""
	from sopho_lms.results import _repeat

	return _repeat(row, wanted)["status"] == "duplicate"


def _note(restore) -> str | None:
	if restore is None:
		return None
	if not isinstance(restore, str):
		raise ValueError("restore must be a text or null")
	return restore
