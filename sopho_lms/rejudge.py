# SPDX-FileCopyrightText: 2026 Egor Surov
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Re-judging a placement's results after its rule was loosened (a lower pass percentage, or
Passed -> Attempted), in the background.

"Passed" is irreversible: a looser rule passes more of the results already received, a stricter
one takes no pass back -- so only a loosening starts a run. The run goes through the results
that have not passed, in chunks of CHUNK rows ordered by name -- each member's results in a
transaction of their own, then the cursor in one more (_chunk) -- and keeps its state on the
placement (rejudge_* fields, shown on its form and on the course's results page): Queued,
Running, Done or Failed, the cursor, how many results were checked and how many now pass
(progress figures: a run interrupted between a member's commit and the cursor's may count a few
results short). It is enqueued after the commit of the save that loosened the rule
(enqueue_now); a run past its time budget queues the next one itself; the scheduler's sweep
(completion.sweep) re-enqueues a run that stopped (a worker that died, a queue that was down)
and, an hour later, one that failed. Each loosening starts a new generation from the first
result: a run of an older one notices at its next chunk, or when it finishes, and starts over
with the current rule.

A member who now passes in the placement's course gets a completion mark
(completion.add_mark) in their transaction; the mark runs after its commit.
"""

import time

import frappe
from frappe.utils import add_to_date, cint, now_datetime

from sopho_lms.gate import PLACEMENT, RESULT

CHUNK = 200
JOB_TIMEOUT = 1500
# A run stops taking new members after this long and leaves the rest to the next run, which it
# queues itself (enqueue_now; the sweep is the fallback): RQ's timeout is no stop for a worker
# that does not fork, and a timeout raised inside a lesson's completion is caught there as a
# failed completion.
RUN_BUDGET_SECONDS = JOB_TIMEOUT // 2
# A Queued or Running state without progress for this long is re-enqueued by the sweep; a
# Failed one is tried again after FAILED_RETRY_MINUTES.
STALE_MINUTES = 10
FAILED_RETRY_MINUTES = 60
QUEUED, RUNNING, DONE, FAILED = "Queued", "Running", "Done", "Failed"
DEADLOCK_RETRIES = 3


def job_id(placement: str) -> str:
	return f"sopho_lms_rejudge::{placement}"


def job_ids(placement: str) -> tuple[str, str]:
	"""The run's two RQ job ids: a run being worked on may already be past its last look at
	the state, so a new one is queued under the other id next to it (enqueue_now)."""
	return job_id(placement), f"{job_id(placement)}::next"


def start(placement: str):
	"""A new run (generation) from the first result, enqueued after the commit. Called from
	SophoPlacement.on_update in the transaction that loosened the rule."""
	generation = (frappe.db.get_value(PLACEMENT, placement, "rejudge_generation", for_update=True) or 0) + 1
	frappe.db.set_value(
		PLACEMENT,
		placement,
		{
			"rejudge_status": QUEUED,
			"rejudge_generation": generation,
			"rejudge_cursor": "",
			"rejudge_checked": 0,
			"rejudge_passed": 0,
			"rejudge_updated": now_datetime(),
		},
		update_modified=False,
	)
	enqueue(placement)


def enqueue(placement: str):
	"""enqueue_now after the commit: the run's jobs are looked at once the new generation is
	visible to a run, not while the save that made it is still open."""
	frappe.db.after_commit.add(lambda: enqueue_now(placement))


def enqueue_now(placement: str) -> bool:
	"""Queue a run of the placement unless one is waiting in the queue (it reads the current
	generation when it starts). A run being worked on is not counted: it may have read the state
	for the last time already -- a run under the other job id goes next to it (a second run of
	one generation is harmless, _chunk). Never raises: with Redis unreachable the state stays
	Queued and the sweep enqueues the run later (resume) -- the author's save is committed
	already and does not fail for it. Returns whether a run is waiting or was queued."""
	from frappe.utils.background_jobs import get_job
	from rq.job import JobStatus

	try:
		statuses = {}
		for name in job_ids(placement):
			job = get_job(name)
			statuses[name] = job.get_status(refresh=True) if job else None
		if JobStatus.QUEUED in statuses.values():
			return True
		free = [name for name, status in statuses.items() if status != JobStatus.STARTED]
		if not free:
			# Both being worked on. Either may still read the state again (each does at its next
			# chunk, and once more when it finishes); if both already read it for the last time
			# and are only ending, the new generation waits for the sweep (resume: STALE_MINUTES
			# after its last progress) -- accepted: a third job id would only move the same race.
			return False
		frappe.enqueue(
			"sopho_lms.rejudge.run",
			queue="long",
			timeout=JOB_TIMEOUT,
			job_id=free[0],
			deduplicate=True,
			placement=placement,
		)
		return True
	except Exception:
		from sopho_lms.completion import log_error_after_commit

		# Run after a web request's commit (start): nothing commits a transaction after it.
		log_error_after_commit(f"sopho_lms: could not enqueue re-judging the results of {placement}")
		return False


def run(placement: str, commit: bool = True, chunk: int = CHUNK) -> str | None:
	"""The background job: chunks until no result of the current generation is left. Returns the
	final state. commit=False (tests): in the current transaction, without commits.

	A run that finishes looks at the state once more (a newer generation committed meanwhile is
	taken on here); a run past its budget queues the next one under the other job id before it
	ends (enqueue_now) -- the sweep is only the fallback."""
	deadlocks = 0
	deadline = time.monotonic() + RUN_BUDGET_SECONDS
	while True:
		state = frappe.db.get_value(
			PLACEMENT, placement, ["rejudge_status", "rejudge_generation", "rejudge_cursor"], as_dict=True
		)
		if not state or state.rejudge_status not in (QUEUED, RUNNING):
			return state.rejudge_status if state else None
		if commit and time.monotonic() > deadline:
			frappe.db.rollback()
			enqueue_now(placement)
			return RUNNING
		try:
			_chunk(placement, state, chunk, commit, deadline if commit else None)
		except (frappe.QueryDeadlockError, frappe.QueryTimeoutError):
			# A deadlock or a lock wait timeout on one member: the chunk is tried again.
			if not commit:
				raise
			frappe.db.rollback()
			deadlocks += 1
			if deadlocks > DEADLOCK_RETRIES:
				frappe.log_error(title=f"sopho_lms: re-judging the results of {placement} kept meeting locks")
				return _fail(placement, state.rejudge_generation)
			time.sleep(deadlocks)
			continue
		except Exception:
			if not commit:
				raise
			frappe.db.rollback()
			frappe.log_error(title=f"sopho_lms: re-judging the results of {placement} failed")
			return _fail(placement, state.rejudge_generation)
		deadlocks = 0
		# True: this generation is done -- the next loop reads the state again and returns Done
		# unless a newer generation came meanwhile; False: more is left, or another run advanced
		# the cursor; None: a newer generation replaced this one.


def _chunk(placement: str, state, chunk: int, commit: bool, deadline: float | None = None) -> bool | None:
	"""One chunk: the next `chunk` results that have not passed, judged member by member, then
	the cursor. Returns True when the generation is done, False when more is left (or another
	run moved the cursor meanwhile), None when a newer generation replaced this one.

	Each member's results are judged in their own transaction, in the order of locks every
	writer of a member's results and completion marks keeps (docs/concurrency.md). The
	cursor moves in a transaction of its own, under the placement's lock, only from where this
	chunk started -- a second run of the same generation (a resumed job next to one that was
	only slow) judges the same rows again, harmlessly, and moves nothing twice. When the run's
	deadline passes between members, the cursor moves past the rows judged so far (the longest
	run of rows, in name order, whose members were all judged) and the rest is left to the next
	run."""
	filters = {"placement": placement, "passed": 0}
	if state.rejudge_cursor:
		filters["name"] = (">", state.rejudge_cursor)
	rows = frappe.get_all(RESULT, filters=filters, fields=["name", "member"], order_by="name asc", limit=chunk)
	members = {}
	for row in rows:
		members.setdefault(row.member, []).append(row.name)
	passed, judged_members, stopped = 0, set(), False
	for member, names in members.items():
		if deadline is not None and time.monotonic() > deadline:
			stopped = True
			break
		judged = _judge_member(placement, state.rejudge_generation, member, names, commit)
		if judged is None:
			if commit:
				frappe.db.rollback()
			return None
		passed += judged
		judged_members.add(member)
		if commit:
			# The member's marks run right after this commit (completion.add_mark queues them).
			frappe.db.commit()  # nosemgrep: one transaction per member
	done = rows
	if stopped:
		# Members are judged in the order of their first row, so the rows judged form a prefix.
		count = 0
		while count < len(rows) and rows[count].member in judged_members:
			count += 1
		done = rows[:count]
	return _advance(placement, state, done, passed, finished=not stopped and len(rows) < chunk, commit=commit)


def _advance(placement: str, state, done: list, passed: int, finished: bool, commit: bool) -> bool | None:
	"""Move the cursor past `done` under the placement's lock, from where the chunk started
	only (_chunk). Returns `finished`, False when another run moved the cursor meanwhile, None
	when a newer generation replaced this one."""
	locked = frappe.db.get_value(
		PLACEMENT,
		placement,
		["rejudge_generation", "rejudge_cursor", "rejudge_checked", "rejudge_passed"],
		as_dict=True,
		for_update=True,
	)
	if not locked or locked.rejudge_generation != state.rejudge_generation or (locked.rejudge_cursor or "") != (
		state.rejudge_cursor or ""
	):
		# A newer generation, or another run of this one moved the cursor: nothing to write.
		# The transaction ends here, so the next round starts with no lock held and a fresh
		# snapshot.
		if commit:
			frappe.db.rollback()
		return None if not locked or locked.rejudge_generation != state.rejudge_generation else False
	frappe.db.set_value(
		PLACEMENT,
		placement,
		{
			"rejudge_status": DONE if finished else RUNNING,
			"rejudge_cursor": done[-1].name if done else locked.rejudge_cursor,
			"rejudge_checked": (locked.rejudge_checked or 0) + len(done),
			"rejudge_passed": (locked.rejudge_passed or 0) + passed,
			"rejudge_updated": now_datetime(),
		},
		update_modified=False,
	)
	if commit:
		frappe.db.commit()  # nosemgrep: the cursor
	return finished


def _judge_member(placement: str, generation: int, member: str, names: list[str], commit: bool = True) -> int | None:
	"""Judge one member's results of the chunk under the current rule. Returns how many now
	pass, or None when a newer generation replaced this one."""
	from sopho_lms.completion import add_mark
	from sopho_lms.placements import lesson_course, locked_lesson_course
	from sopho_lms.results import is_countable, is_passing, locked_placement, stored_score

	if not frappe.db.get_value("User", member, "name", for_update=True):
		# Renamed since the candidates were read (a Personal Data Deletion Request renames the
		# user, and the results follow): judge them under their member now. A deleted user's
		# results are gone with them. Who owns the rows is read in a fresh transaction: a plain
		# read in this one could answer from a snapshot older than the rename.
		if commit:
			frappe.db.rollback()
		renamed = {}
		for row in frappe.get_all(RESULT, filters={"name": ("in", names), "passed": 0}, fields=["name", "member"]):
			if row.member != member:
				renamed.setdefault(row.member, []).append(row.name)
		passed = 0
		for other, rows in renamed.items():
			judged = _judge_member(placement, generation, other, rows, commit)
			if judged is None:
				return None
			passed += judged
		return passed
	place = locked_placement(placement)
	if not place or place.rejudge_generation != generation:
		return None
	rows = frappe.db.get_values(
		RESULT,
		{"name": ("in", names), "passed": 0, "member": member},
		[
			"name",
			"course",
			"score_given",
			"score_maximum",
			"score_state",
			"activity_progress",
			"grading_progress",
			"payload",
		],
		as_dict=True,
		for_update=True,
	)
	# A pass completes the lesson while the exam's current issue is active -- the holder of the
	# placement's reissue group (reissue.py), read with a shared lock after the placement's, as the
	# result's writer reads it -- and only a countable issue's (not Pending, Unconfirmed, Cancelled).
	holder = place
	if place.reissue_group:
		from sopho_lms.reissue import locked_holder

		holder = locked_holder(place.reissue_group)
	completes = bool(
		is_countable(place) and holder and cint(holder.active) and place.lesson and place.course
	)
	if completes and lesson_course(place.lesson) != place.course:
		# The snapshot's lesson against the placement as committed now: a course renamed since is
		# read again with shared locks (results._apply_score) -- a rename is no move.
		completes = locked_lesson_course(place.lesson, shared=True) == place.course
	passed, mark = 0, False
	for row in rows:
		if not is_passing(place, stored_score(row)):
			continue
		frappe.db.set_value(RESULT, row.name, "passed", 1, update_modified=False)
		passed += 1
		# Only a pass scored in the placement's course completes its lesson (gate.passed_placements).
		mark = mark or (completes and row.course == place.course)
	if mark:
		add_mark(member, place.lesson)
	return passed


def _fail(placement: str, generation: int) -> str:
	"""Failed, for this generation only and only while it is still under way: a late failure of
	a second run does not undo another run's Done. The sweep tries it again later (resume)."""
	locked = frappe.db.get_value(
		PLACEMENT, placement, ["rejudge_generation", "rejudge_status"], as_dict=True, for_update=True
	)
	if locked and locked.rejudge_generation == generation and locked.rejudge_status in (QUEUED, RUNNING):
		frappe.db.set_value(
			PLACEMENT, placement, {"rejudge_status": FAILED, "rejudge_updated": now_datetime()}, update_modified=False
		)
	frappe.db.commit()  # nosemgrep: the state is what the author sees
	return FAILED


def resume(commit: bool = True):
	"""Sweep: re-enqueue the runs that stopped without finishing, and the failed ones an hour
	later. The run's RQ jobs decide: one still waiting in the queue keeps its place, one being
	worked on is left alone; one left behind by a worker that died would block its job id, so it
	is removed first (a second run of the same generation is harmless, _chunk). A started job
	counts as left behind only past its own timeout (_abandoned). Each placement's state is
	committed before Redis is asked (no row lock held through it), and Redis failing for one
	placement leaves the others to be resumed. commit=False (tests): no commits."""
	from frappe.utils.background_jobs import get_job
	from rq.job import JobStatus

	now = now_datetime()
	stale = add_to_date(now, minutes=-STALE_MINUTES)
	retry = add_to_date(now, minutes=-FAILED_RETRY_MINUTES)
	for placement in frappe.get_all(
		PLACEMENT, filters={"rejudge_status": ("in", (QUEUED, RUNNING, FAILED)), "rejudge_updated": ("<", stale)}, pluck="name"
	):
		state = frappe.db.get_value(
			PLACEMENT, placement, ["rejudge_status", "rejudge_updated"], as_dict=True, for_update=True
		)
		due = bool(
			state
			and state.rejudge_status in (QUEUED, RUNNING, FAILED)
			and state.rejudge_updated
			and state.rejudge_updated < stale
			and (state.rejudge_status != FAILED or state.rejudge_updated < retry)
		)
		if due and state.rejudge_status == FAILED:
			# Back to Queued, keeping the cursor: the run resumes where it failed.
			frappe.db.set_value(PLACEMENT, placement, {"rejudge_status": QUEUED, "rejudge_updated": now}, update_modified=False)
		if commit:
			frappe.db.commit()  # nosemgrep: the placement's lock is not held while Redis is asked
		if not due:
			continue
		try:
			live = False
			for name in job_ids(placement):
				job = get_job(name)
				if not job:
					continue
				status = job.get_status(refresh=True)
				if status == JobStatus.QUEUED or (status == JobStatus.STARTED and not _abandoned(job)):
					live = True
					break
				if status == JobStatus.STARTED:
					job.delete()
			if not live:
				enqueue_now(placement)
		except Exception:
			frappe.log_error(title=f"sopho_lms: could not resume re-judging the results of {placement}")


def _abandoned(job) -> bool:
	"""A started job with no sign of life for longer than the job may run (JOB_TIMEOUT, and a
	margin): a forking worker beats the heartbeat while it works, but a worker that does not fork
	(Frappe's FrappeWorkerNoFork) beats none until the job ends, so a recent heartbeat alone
	cannot be asked for. Past its timeout the job is dead either way."""
	from datetime import datetime, timedelta, timezone

	beat = getattr(job, "last_heartbeat", None) or getattr(job, "started_at", None)
	if not beat:
		return True
	if beat.tzinfo is None:
		beat = beat.replace(tzinfo=timezone.utc)
	return datetime.now(timezone.utc) - beat > timedelta(seconds=JOB_TIMEOUT, minutes=STALE_MINUTES)
