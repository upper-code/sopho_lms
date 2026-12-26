# SPDX-FileCopyrightText: 2026 Egor Surov
# SPDX-License-Identifier: AGPL-3.0-or-later
# Additional permission under AGPL section 7: docs/integrating-tools.md

"""The interface sopho_lms offers its connector (for example an LTI 1.3 platform) -- the whole of it.

docs/connector-interface.md is the contract; its interface-spec block is checked against this
module by tests/test_connector.py, and the connector checks its copy of it against the installed
sopho_lms.

Rules of the boundary, so that the connector can later move out of the Frappe process and call
these functions over HTTP without a change here:
- every argument and every return value is JSON: str, int, float, bool, None, lists and dicts
  of those. No documents, no frappe._dict, no datetimes (timestamps are ISO 8601 strings in UTC
  with a "Z");
- an expected refusal is an answer ({"status": "<reason>"}), not an exception; an exception
  means a fault the caller retries or reports;
- nothing here trusts the caller with LMS decisions: who may launch as what, whether a result
  passes and whether the lesson is complete are decided here, from LMS data;
- the connector never reads or writes LMS doctypes itself, and sopho_lms never sees LTI: no
  client_id, deployment_id, line item or token crosses the boundary. The connector maps its
  identifiers to a placement name and a site user before calling. The person's id the connector
  hands its tool is the site's own subject (privacy.py: subject_for, subject_user) -- a
  pseudonymous uuid sopho_lms keeps for the site's privacy functions, not an LTI concept; the
  LTI connector sends it as its `sub`.

The functions run in the caller's transaction and do not commit: the caller (the connector's
request handler) commits or rolls back, as for any Frappe request. A deadlock that took the
whole transaction (in MariaDB) is answered, by every function, as {"status": "transaction_lost"}
after a rollback here (_provided) -- data, not an exception type the caller would have to share;
any other exception is a fault.

How the two sides find each other -- data only, no code of the connector is called from here:
- this app's hook lms_tool_connector = "sopho_lms.connector" names this module: the connector
  calls the functions of PROVIDED in it;
- the connector's hook lms_tool_interface = "<INTERFACE_VERSION>" is the version it was written
  for: check_connectors() reports a mismatch after every migrate (and for the readiness card);
- the site config keys sopho_connector_launch_url, sopho_connector_choose_material_url and
  sopho_connector_reissue_url (URL templates) give the URLs of the pages' buttons, and
  sopho_connector_cross_site_paths (a list) the connector's paths cross_site.py lets through. The
  connector writes them into the site config (in process: on its install and migrate).
"""

import functools
import inspect
from datetime import datetime, timezone

import frappe
from frappe.utils import cint, flt

from sopho_lms import lms_compat
from sopho_lms.gate import PLACEMENT, RESULT
from sopho_lms import results as _results

INTERFACE_VERSION = 3

# This app's hook naming this module (hooks.py), and the hook a connector declares its version in.
CONNECTOR_HOOK = "lms_tool_connector"
INTERFACE_HOOK = "lms_tool_interface"
# The hooks of interface 2 and before, by which a connector registered its URL functions and
# paths: no longer read -- an app still declaring one is a connector of an older interface
# (check_connectors reports it).
OLD_HOOKS = (
	"sopho_lms_connector_interface",
	"sopho_lms_launch_url",
	"sopho_lms_choose_material_url",
	"sopho_lms_reissue_url",
	"sopho_lms_cross_site_paths",
)
# Site config: the URL templates of the connector's pages, and each template's placeholder.
LAUNCH_URL_CONFIG = "sopho_connector_launch_url"
CHOOSE_URL_CONFIG = "sopho_connector_choose_material_url"
REISSUE_URL_CONFIG = "sopho_connector_reissue_url"
URL_CONFIGS = {
	LAUNCH_URL_CONFIG: "placement",
	CHOOSE_URL_CONFIG: "lesson",
	REISSUE_URL_CONFIG: "placement",
}
# A function's answer when the database rolled the whole transaction back (a deadlock).
TRANSACTION_LOST = {"status": "transaction_lost"}

# The functions of the interface (the spec block's provides lines), filled by _provided.
PROVIDED: dict = {}
# How deep in calls of the interface's functions this thread is (frappe.local: per request and thread).
_DEPTH = "sopho_interface_depth"


def _provided(function):
	"""A function of the interface: registered in PROVIDED, and a lost transaction answered as data.
	results.TransactionLost (a completion's savepoint found the transaction gone: record_result,
	recompute_completion) and a deadlock the function let through (confirm_replacement's group
	locks, any locking read) both mean MariaDB rolled the whole transaction back; the framework's
	own state of it (what is queued for after a commit) is rolled back here too, so nothing of the
	transaction is left whatever the caller does next. Only the outermost call answers it: a function
	of the interface another one calls (create_placement's lesson_context and get_placement, ...)
	lets the loss through to it, so no caller goes on past a lost transaction with a marker taken for
	an answer."""

	@functools.wraps(function)
	def call(*args, **kwargs):
		depth = getattr(frappe.local, _DEPTH, 0)
		setattr(frappe.local, _DEPTH, depth + 1)
		try:
			return function(*args, **kwargs)
		except (_results.TransactionLost, frappe.QueryDeadlockError):
			if depth:
				raise
			frappe.db.rollback()
			return dict(TRANSACTION_LOST)
		finally:
			setattr(frappe.local, _DEPTH, depth)

	PROVIDED[function.__name__] = call
	return call


PLACEMENT_FIELDS = (
	"name",
	"title",
	"lesson",
	"course",
	"active",
	"required",
	"completion_rule",
	"pass_percent",
	"score_maximum",
	"reissue_group",
	"replaces",
	"replaced_by",
	"replaced_at",
	"reissue_state",
	"lost_at",
	"lost_reason",
	"lost_note",
)
TITLE_LIMIT = 140
CREATE_SAVEPOINT = "sopho_create_placement"
# The page where the authors of a course see its lessons' Sopho material (www/sopho/course.py).
COURSE_PAGE = "/sopho/course/"


@_provided
def interface_version() -> int:
	return INTERFACE_VERSION


@_provided
def interface_functions() -> dict:
	"""Every function of the interface and its parameters, as the spec block's provides lines write
	them ({"record_result": "record_result(placement, member, result, source='External')", ...}): what
	the connector compares with its own calls, as data."""
	return {name: _signature(name, function) for name, function in PROVIDED.items()}


def _signature(name: str, function) -> str:
	"""name(a, b=None): the parameters as Python writes them, without annotations. Their kinds show
	too (/, *, *args, **kwargs): a parameter the connector cannot pass by keyword is a mismatch."""
	signature = inspect.signature(function)
	bare = [param.replace(annotation=inspect.Parameter.empty) for param in signature.parameters.values()]
	return name + str(signature.replace(parameters=bare, return_annotation=inspect.Signature.empty))


# --- Subjects (privacy.py) ----------------------------------------------------------------


@_provided
def subject_for(user: str) -> dict:
	"""The user's subject: the site's pseudonymous id of the person (a uuid4, the canonical string),
	made with the user, never changed for the user and never reused -- the id the connector hands
	its tool for the person (the LTI `sub`) and the site's privacy functions are addressed by.
	{"status": "ok", "subject": "<uuid>"} or a refusal: {"status": "unknown_user"} (no such user,
	Administrator or Guest, a disabled user) | {"status": "restricted"} (the person's data is
	restricted on the company's request: nothing may be issued in their name). Writes the subject
	row only for a user inserted past the ORM that has none yet."""
	from sopho_lms import privacy

	return privacy.subject_for(user)


@_provided
def subject_user(subject: str) -> dict:
	"""The user of a subject (any spelling of the uuid is accepted). {"status": "ok", "user"} or a
	refusal: {"status": "unknown_subject"} (not a uuid, not known, retired: the user was deleted
	or erased) | {"status": "restricted"} | {"status": "disabled"} (the user is disabled). Nothing
	is accepted in the name of a refused subject (a score, a choice)."""
	from sopho_lms import privacy

	return privacy.subject_user(subject)


# --- Placements ---------------------------------------------------------------------------


@_provided
def get_placement(placement: str) -> dict | None:
	"""One placement, or None when there is none by that name."""
	if not _name(placement):
		return None
	row = frappe.db.get_value(PLACEMENT, placement, PLACEMENT_FIELDS, as_dict=True)
	return _placement(row) if row else None


@_provided
def placements_for(lesson: str | None = None, course: str | None = None) -> list[dict]:
	"""The placements of one lesson or of one course (exactly one of the two), oldest first,
	active or not: the connector decides what an inactive one means for its own records."""
	for value in (lesson, course):
		if value is not None and not isinstance(value, str):
			# A caller's bug, not "not given": an answer for the other argument would be wrong data.
			raise ValueError("lesson and course must be names or None")
	if bool(lesson) == bool(course):
		return []
	filters = {"lesson": lesson} if lesson else {"course": course}
	rows = frappe.get_all(PLACEMENT, filters=filters, fields=list(PLACEMENT_FIELDS), order_by="creation asc")
	return [_placement(row) for row in rows]


@_provided
def create_placement(
	lesson: str,
	title: str,
	author: str,
	required: bool = True,
	replaces: str | None = None,
	context_key: str | None = None,
	next_issue: bool | None = None,
) -> dict:
	"""A new active placement in the lesson, for the content an instructor chose (the connector's
	Deep Linking return). The author must be an enabled user with a Course Instructor row on the
	lesson's course (the instructor rule of lesson_context and launch_context); the connector has
	checked its own side (the signed response, its one-time intent) before. The placement is the
	author's: its owner and modified_by are the author, not the session's user (the tool's
	cross-site return comes without a session, as Guest).

	required=False makes a placement that holds back neither the lesson nor the certificate (a
	live lesson that sends no score); it must be a bool.

	replaces: the placement this one reissues (reissue.py) -- the current issue (holder) of its
	exam, in the same lesson and course; with the site's flag `sopho_reissue` on only. The new
	placement is Pending (active, not required, the replaced one's rule and pass mark) until the
	tool confirms it (confirm_replacement); `required` is then the replaced one's. A replaced
	placement marked lost (reissue.mark_lost) is replaced at once: the new one is its next issue,
	which the tool is not asked to confirm (the connector's Deep Linking request then names no
	replaced placement to the tool). next_issue: with `replaces`, required -- what reissue_context
	answered when the connector made its intent (whether its Deep Linking request named the replaced
	placement to the tool); the placement's lost mark changed since (an operator's mark between the
	request and the return) is refused (reissue_changed), so the site and the tool never take one
	choice two ways.

	context_key: the course's key the connector's intent pinned (reserve_context_key, before the
	Deep Linking request): checked against the lesson's course's key under the course's lock -- a
	lesson moved to another course, or a course deleted and made anew, since the request is
	refused (context_changed). None skips the check (not for the connector's Deep Linking return).

	Not idempotent: each call creates a placement. The connector keeps its own record of what it
	created (its resource link) and must not call again for the same Deep Linking response.

	Locks (docs/concurrency.md): the author's User row (shared), their subject; with
	`replaces` the group's rows (exclusive: reissue.members); the lesson's and its chapter's rows
	(shared) and the author's Course Instructor rows (shared); the course's row (shared) and its
	key (course_key.ensure_course_key); the insert.

	{"status": "created", "placement": {...}} or {"status": <refusal>}: unknown_lesson (also a
	lesson without a course, lesson_context's no_course), forbidden, invalid (with "error"),
	reissue_disabled, unknown_placement (`replaces` is not a placement), not_holder (`replaces` is
	not its exam's current issue any more: replaced or in a reissue state), moved (`replaces` belongs
	to another course than the lesson's now), reissue_changed, context_changed. A refusal writes
	nothing."""
	from sopho_lms import reissue
	from sopho_lms.course_key import locked_course, locked_course_key

	if replaces is not None and not _name(replaces):
		return {"status": "invalid", "error": "replaces must be a placement's name or null"}
	if replaces is not None and not isinstance(next_issue, bool):
		return {"status": "invalid", "error": "next_issue must be true or false with replaces"}
	if context_key is not None and not _name(context_key):
		return {"status": "invalid", "error": "context_key must be a text or null"}
	context = lesson_context(lesson, author)
	if context["reason"] in ("unknown_lesson", "no_course"):
		return {"status": "unknown_lesson"}
	if context["reason"] == "scorm":
		return {"status": "invalid", "error": "Sopho content cannot be placed in a SCORM lesson."}
	if context["role"] != "instructor":
		return {"status": "forbidden"}
	if replaces is not None and not reissue.enabled():
		return {"status": "reissue_disabled"}
	# Decided again as committed now: the author's User row (shared), then their subject (the order
	# a restriction takes) -- a restriction committed since the caller's read is seen.
	if not _enabled_user_locked(author) or _restricted(author, for_update=True):
		return {"status": "forbidden"}
	target, group = None, []
	if replaces is not None:
		# The group's rows (exclusive), before the lesson's: the order of every placement's making
		# (docs/concurrency.md). The replaced placement must be its exam's current issue now.
		try:
			target, group = reissue.lock_for_reissue(replaces)
		except reissue.GroupRefused as refused:
			return {"status": refused.args[0]}
		if target.lesson != lesson:
			return {"status": "invalid", "error": "replaces is a placement of another lesson"}
		if bool(target.lost_at) != next_issue:
			return {"status": "reissue_changed"}
	# The lesson's course as committed now (shared locks, held to the insert, which takes the
	# placement's course from the same read: SophoPlacement.set_course) and the author's right on
	# it (their Course Instructor row, shared): a lesson moved to a course the author does not teach
	# since the read above, or a right taken away, is refused; a lesson deleted is unknown.
	from sopho_lms.placements import locked_lesson_course

	current = locked_lesson_course(lesson, shared=True)
	if not current:
		return {"status": "unknown_lesson"}
	if not _is_course_instructor_locked(current, author):
		return {"status": "forbidden"}
	if target is not None and target.course != current:
		# One course per group: the replaced placement stayed in its course when its lesson moved.
		return {"status": "moved"}
	if not isinstance(title, str) or not title.strip():
		return {"status": "invalid", "error": "title is required"}
	if not isinstance(required, bool):
		return {"status": "invalid", "error": "required must be true or false"}
	# The pinned key against the course's key as committed now, without making one: a lesson moved to
	# a course without a key answers context_changed and leaves no key behind (the insert makes it).
	if context_key is not None and (
		not locked_course(current) or locked_course_key(current, read_missing=True) != context_key
	):
		return {"status": "context_changed"}
	values = {
		"doctype": PLACEMENT,
		"title": title.strip()[:TITLE_LIMIT],
		"lesson": lesson,
		"active": 1,
		"required": 1 if required else 0,
	}
	if target is not None:
		values.update(reissue.successor_fields(target))
	doc = frappe.get_doc(values)
	doc.flags.sopho_group_write = target is not None
	from sopho_lms.results import _after_commit_marks, _drop_after_commit_since

	logged = _message_count()
	pending = _after_commit_marks()
	# A refusal raised after the row was written (on_update) must not leave it behind: the
	# answer "invalid" means nothing was written.
	from sopho_lms.completion import as_member

	frappe.db.savepoint(CREATE_SAVEPOINT)
	try:
		# Written as the author (Frappe stamps owner and modified_by -- and the comment on_update
		# may add -- with the session's user, Guest on the tool's cross-site return); validate()
		# still runs (a SCORM lesson is refused there too).
		with as_member(author):
			doc.insert(ignore_permissions=True)
			if target is not None:
				reissue.after_successor_insert(target, group, doc.name, modified_by=author)
	except frappe.ValidationError as error:
		frappe.db.rollback(save_point=CREATE_SAVEPOINT)
		_drop_after_commit_since(pending)
		_drop_messages_since(logged)
		return {"status": "invalid", "error": str(error)}
	frappe.db.release_savepoint(CREATE_SAVEPOINT)
	return {"status": "created", "placement": get_placement(doc.name)}


@_provided
def confirm_replacement(placement: str, replaces: str) -> dict:
	"""The tool confirmed that `placement` replaces `replaces` -- its first launch (the connector
	turns the tool's notice into this call). One transaction of placement rows (reissue.confirm):
	`replaces` gets replaced_by and is required no more (its `active` stays: a retake in an open
	window still counts); `placement` becomes its exam's current issue with the replaced one's
	active, required, rule and pass mark as they are now; other Pending reissues of `replaces` become
	Unconfirmed. A Cancelled `placement` is confirmed all the same (the tool decides who launches).

	{"status": "confirmed" | "already", "placement": {...}} or {"status": "predecessor_pending" (the
	replaced placement waits for its own confirmation: a temporary refusal, the connector's caller
	sends it again later) | "mismatch" (this site's history of the exam differs: final, an operator
	looks at it) | "unknown_placement"}. "already": this very edge is on record (checked first,
	whatever the exam's current issue is now) -- a repeat is harmless."""
	from sopho_lms import reissue

	status = reissue.confirm(placement, replaces)
	if status in ("confirmed", "already"):
		# Read by a locking read: the group's rows are held, and a plain read could answer from a
		# snapshot older than the confirmation another transaction committed ("already").
		row = frappe.db.get_value(PLACEMENT, placement, PLACEMENT_FIELDS, as_dict=True, for_update=True)
		return {"status": status, "placement": _placement(row)}
	return {"status": status}


@_provided
def reissue_context(placement: str, user: str) -> dict:
	"""Before a reissue's Deep Linking request (the connector's intent with `replaces`): whether the
	user may reissue the placement now -- the site's flag `sopho_reissue` on, the placement its exam's
	current issue (holder) in a lesson of its own course, the user an enabled, unrestricted user with
	a Course Instructor row on that course. Read-only.

	{"status": "ok", "placement": {...}, "lesson": {"name", "title"}, "course": {"name", "title",
	"context_key"}, "next_issue": bool} or {"status": "reissue_disabled" | "unknown_placement" |
	"no_lesson" | "moved" | "unknown_user" | "restricted" | "forbidden" | "not_holder"}. next_issue:
	the placement was marked lost at the tool (reissue.mark_lost) -- the new choice is its next
	issue, which the tool is not told replaces anything (an ordinary Deep Linking request; the
	connector still passes `replaces` to create_placement)."""
	from sopho_lms import reissue

	if not reissue.enabled():
		return {"status": "reissue_disabled"}
	place = get_placement(placement)
	if not place:
		return {"status": "unknown_placement"}
	lesson = place["lesson"]
	course = _lesson_course(lesson) if lesson and frappe.db.exists("Course Lesson", lesson) else None
	if not course:
		return {"status": "no_lesson"}
	if course != place["course"]:
		return {"status": "moved"}
	refused = _user_refusal(user)
	if refused:
		return {"status": refused}
	if not _is_course_instructor(course, user):
		return {"status": "forbidden"}
	if not place["holder"]:
		return {"status": "not_holder"}
	return {
		"status": "ok",
		"placement": place,
		"lesson": {"name": lesson, "title": frappe.db.get_value("Course Lesson", lesson, "title")},
		"course": _course(course),
		"next_issue": bool(place["lost_at"]),
	}


@_provided
def reserve_context_key(lesson: str) -> dict:
	"""The context key of the lesson's course, made now if the course has none (course_key.py) --
	the connector asks before a Deep Linking request and before it issues a launch, so the tool
	pins the course by its key. A write (the key's row); idempotent. Locks: the lesson's and its
	chapter's rows (shared), the course's row (shared), its key (course_key.py: no locking read of a missing one).

	{"status": "ok", "course": "<name>", "context_key": "<key>"} or {"status": "unknown_lesson"}
	(no such lesson, or its course is not known: lesson_context's no_course)."""
	from sopho_lms.course_key import ensure_course_key
	from sopho_lms.placements import locked_lesson_course

	if not _name(lesson):
		return {"status": "unknown_lesson"}
	course = locked_lesson_course(lesson, shared=True)
	key = ensure_course_key(course) if course else None
	if not key:
		return {"status": "unknown_lesson"}
	return {"status": "ok", "course": course, "context_key": key}


@_provided
def authoring_url(lesson: str, placement: str | None = None) -> str | None:
	"""Where an author goes back to after choosing Sopho material for the lesson (the connector's
	answer to the Deep Linking return): a site-relative URL, ASCII with the names percent-encoded,
	of the page of the lesson's course
	that lists its lessons' Sopho material (www/sopho/course.py), at the lesson -- or at the
	placement, when one of that lesson is given. The page links on to the lesson in LMS and to
	the placement's own page. None when the lesson or its course is not known (lesson_course).
	The page checks who may see it; the URL carries no user."""
	from urllib.parse import quote

	if placement is not None and not _name(placement):
		# A caller's bug, not "not given": checked before anything else.
		raise ValueError("placement must be a name or None")
	if not _name(lesson) or not frappe.db.exists("Course Lesson", lesson):
		return None
	course = _lesson_course(lesson)
	if not course:
		return None
	anchor = f"lesson-{lesson}"
	if placement is not None and frappe.db.get_value(PLACEMENT, placement, "lesson") == lesson:
		anchor = f"placement-{placement}"
	return COURSE_PAGE + quote(course, safe="") + "#" + quote(anchor, safe="-")


# --- Launch authorization -----------------------------------------------------------------


@_provided
def lesson_context(lesson: str, user: str) -> dict:
	"""Before a placement exists (the connector's Deep Linking request): the lesson, its course,
	and whether the user may place Sopho content in it -- an enabled user with a Course
	Instructor row on the lesson's course (placements.lesson_course), and a lesson that is not a
	SCORM one.

	{"lesson": {"name", "title"} | None, "course": {"name", "title", "context_key"} | None,
	 "user": str | None, "role": "instructor" | None, "reason"}. reason: instructor, unknown_lesson,
	no_course, unknown_user, restricted, not_instructor, scorm.

	The lesson and the course are answered before the user is checked, and nothing is written: with
	user None the answer for a lesson in a course carries the course (name, title, context_key --
	None while the course has none; no key is made here) and reason unknown_user. A connector
	may rely on it, for example in a patch that runs without a user."""
	from sopho_lms.gate import is_scorm_lesson

	answer = {"lesson": None, "course": None, "user": None, "role": None}
	if not _name(lesson) or not frappe.db.exists("Course Lesson", lesson):
		return {**answer, "reason": "unknown_lesson"}
	answer["lesson"] = {"name": lesson, "title": frappe.db.get_value("Course Lesson", lesson, "title")}
	course = _lesson_course(lesson)
	if not course:
		return {**answer, "reason": "no_course"}
	answer["course"] = _course(course)
	refused = _user_refusal(user)
	if refused:
		return {**answer, "user": user if refused == "restricted" else None, "reason": refused}
	answer["user"] = user
	if not _is_course_instructor(course, user):
		return {**answer, "reason": "not_instructor"}
	if is_scorm_lesson(lesson):
		return {**answer, "reason": "scorm"}
	return {**answer, "role": "instructor", "reason": "instructor"}


@_provided
def launch_context(placement: str, user: str) -> dict:
	"""What the connector needs to decide a launch: the placement, its lesson and course, and the
	role the user may launch in -- decided here, from LMS data, never from the request.

	The course is the lesson's (placements.lesson_course: none when LMS's two records of it
	disagree -- reason no_lesson). A placement whose stored course differs -- the lesson moved to
	another course since -- launches in no role (reason "moved"): a placement with results stays
	in their course, and the exam is placed anew in the new one (a new placement and grade
	column); one without results follows its lesson when it is saved again.

	role:
	- "instructor": an enabled user with a Course Instructor row on the course. Moderators and
	  System Managers without such a row get no role (the tool reads Instructor as the right to
	  place content). An instructor who is also enrolled is an instructor only.
	- "learner": an active placement, an enrolment of member_type Student on the course, the
	  lesson readable by the user under LMS's rules and not locked by the course's sequence.
	- None otherwise; "reason" says why.

	A reissue's states (reissue.py): a Pending reissue launches only an instructor (with the site's
	flag `sopho_reissue` on) -- reason reissue_pending for everyone else; an Unconfirmed or a
	Cancelled one, and a placement marked lost at the tool (lost_reason lost_at_tool), launch no one
	(reissue_unconfirmed, reissue_cancelled, lost). A replaced issue launches as before: the tool decides who may still
	launch it (a retake in an open window).

	{"placement", "lesson": {"name", "title"} | None, "course": {"name", "title", "context_key"} |
	 None, "user": str | None, "role", "reason"}. reason: instructor, learner, unknown_placement,
	no_lesson, moved, unknown_user, restricted, reissue_cancelled, reissue_unconfirmed, lost,
	reissue_pending, inactive, not_enrolled, no_access, locked.
	"""
	answer = {"placement": None, "lesson": None, "course": None, "user": None, "role": None}
	place = get_placement(placement)
	if not place:
		return {**answer, "reason": "unknown_placement"}
	answer["placement"] = place
	lesson = place["lesson"]
	title = frappe.db.get_value("Course Lesson", lesson, "title") if lesson else None
	course = _lesson_course(lesson) if lesson and frappe.db.exists("Course Lesson", lesson) else None
	if not course:
		return {**answer, "reason": "no_lesson"}
	answer["lesson"] = {"name": lesson, "title": title}
	answer["course"] = _course(course)
	refused = _user_refusal(user)
	if refused:
		return {**answer, "user": user if refused == "restricted" else None, "reason": refused}
	answer["user"] = user
	if course != place["course"]:
		return {**answer, "reason": "moved"}
	# A reissue's states (reissue.py): the tool decides who launches a replaced issue; these launch
	# in no role, but a Pending reissue for an instructor (its first launch is what the tool confirms).
	from sopho_lms import reissue

	state = place["reissue_state"]
	if state == reissue.CANCELLED:
		return {**answer, "reason": "reissue_cancelled"}
	if state == reissue.UNCONFIRMED:
		return {**answer, "reason": "reissue_unconfirmed"}
	if place["lost_reason"] == reissue.LOST_AT_TOOL:
		# The tool no longer has it. A placement whose successor this site lost (successor_lost) is
		# still the tool's: the tool decides who may launch it (a retake in an open window).
		return {**answer, "reason": "lost"}
	if state == reissue.PENDING:
		if reissue.enabled() and _is_course_instructor(course, user):
			return {**answer, "role": "instructor", "reason": "instructor"}
		return {**answer, "reason": "reissue_pending"}

	if _is_course_instructor(course, user):
		return {**answer, "role": "instructor", "reason": "instructor"}
	if not place["active"]:
		return {**answer, "reason": "inactive"}
	if not frappe.db.exists("LMS Enrollment", {"course": course, "member": user, "member_type": "Student"}):
		return {**answer, "reason": "not_enrolled"}
	if not lms_compat.get("can_access_lesson")(lesson, user=user):
		return {**answer, "reason": "no_access"}
	if lms_compat.get("is_lesson_locked_for")(course, lesson, user):
		return {**answer, "reason": "locked"}
	return {**answer, "role": "learner", "reason": "learner"}


# --- Results and completion ---------------------------------------------------------------


@_provided
def record_result(placement: str, member: str, result: dict, source: str = "External") -> dict:
	"""Store one external result and, when it passes, complete the lesson (results.apply_score).
	source is the result's origin label (results.SOURCES): External for a result the connector
	received from the external tool; the protocol it came by is the connector's.

	result: {"score_given": number | None, "score_maximum": number | None,
	         "activity_progress": str, "grading_progress": str, "timestamp": ISO 8601 with a zone,
	         "comment": str | None, "other_fields": [names]} -- docs/connector-interface.md.

	{"status": accepted | stale | duplicate | conflict, "result", "passed", "applied",
	 "completion"[, "payload_differs"]} or a refusal {"status": invalid (with "error") |
	unknown_placement | unknown_member (no such user, or Guest) | disabled (the user is disabled) |
	restricted (the member's data is restricted)} with nothing written.

	A database that rolled the whole transaction back while the lesson was being completed (a
	deadlock in MariaDB) answers {"status": "transaction_lost"} (_provided): the caller's own writes
	in that transaction are gone too, so the caller retries its whole request; nothing is retried
	here."""
	from sopho_lms.results import SOURCES, InvalidScore, MemberRefused, apply_score

	if not _name(placement) or not frappe.db.exists(PLACEMENT, placement):
		return {"status": "unknown_placement"}
	if not _name(member) or member == "Guest" or not frappe.db.exists("User", member):
		return {"status": "unknown_member"}
	refused = _user_refusal(member)
	if refused:
		# Checked again after the member's User row is locked (results.MemberRefused).
		return {"status": "restricted" if refused == "restricted" else "disabled"}
	if source not in SOURCES:
		return {"status": "invalid", "error": f"unknown source {source!r}"}
	if not isinstance(result, dict):
		return {"status": "invalid", "error": "the result must be an object"}
	logged = _message_count()
	try:
		return apply_score(placement, member, result, source, retry_lost_transaction=False, refuse_disabled=True)
	except MemberRefused as refused:
		_drop_messages_since(logged)
		return {"status": refused.args[0]}
	except InvalidScore as error:
		_drop_messages_since(logged)
		return {"status": "invalid", "error": str(error)}
	except (frappe.DoesNotExistError, frappe.LinkValidationError):
		# apply_score's own checks of the placement and the member, or the result's links to
		# them (a delete committed between the checks above and its writes). Anything else
		# missing is a fault: re-raised.
		# Locking reads: a plain one answers from this transaction's snapshot, which may predate
		# the delete.
		placement_gone = not frappe.db.get_value(PLACEMENT, placement, "name", for_update=True)
		member_gone = not frappe.db.get_value("User", member, "name", for_update=True)
		if not placement_gone and not member_gone:
			raise
		_drop_messages_since(logged)
		return {"status": "unknown_placement" if placement_gone else "unknown_member"}


@_provided
def current_results(placement: str, members: list[str] | None = None) -> list[dict]:
	"""The current result of each member who has one for the placement (or of the members
	listed): the applied result with the latest timestamp -- not the best one, so that a
	tool reading back what it sent finds its own last score.

	[{"member", "score_given", "score_maximum", "comment", "timestamp", "passed", "score_given_present"}], where
	passed is whether any result of the member passed the placement (passing is irreversible).
	score_given is the stored number: 0 also for a result without a score. score_given_present
	(added to v1 as an optional field) tells the two apart: True when the current result carried
	a score, False when it did not (a score of 0 is not "no score"), None when that is not known
	(a row written before it was recorded, its message redacted since)."""
	from sopho_lms.results import NOT_SCORED, SCORED

	if not _name(placement):
		return []
	filters = {"placement": placement, "applied": 1}
	if members is not None:
		if not isinstance(members, list | tuple) or not all(isinstance(member, str) for member in members):
			# A caller's bug, not a refusal: an answer of "no results" would read as lost scores.
			raise ValueError("members must be a list of user names")
		members = [member for member in members if member]
		if not members:
			return []
		filters["member"] = ("in", members)
	rows = frappe.get_all(
		RESULT,
		filters=filters,
		fields=["member", "score_given", "score_state", "score_maximum", "comment", "score_timestamp"],
		order_by="score_timestamp desc",
	)
	passed_filters = {key: value for key, value in filters.items() if key != "applied"}
	passed = set(
		frappe.get_all(
			RESULT,
			filters={**passed_filters, "passed": 1},
			pluck="member",
			distinct=True,
		)
	)
	answer, seen = [], set()
	for row in rows:
		if row.member in seen:
			continue
		seen.add(row.member)
		answer.append(
			{
				"member": row.member,
				"score_given": flt(row.score_given),
				"score_maximum": flt(row.score_maximum),
				"comment": row.comment or None,
				"timestamp": _utc(row.score_timestamp),
				"passed": row.member in passed,
				"score_given_present": True if row.score_state == SCORED else False if row.score_state == NOT_SCORED else None,
			}
		)
	answer.sort(key=lambda item: item["member"])
	return answer


@_provided
def recompute_completion(member: str, lesson: str) -> str:
	"""Complete the lesson for the member if every required placement of it is passed and LMS's
	own rules allow it (completion.complete_lesson_for, under a savepoint). Idempotent: what
	happened -- completed, already_complete, other_sopho_pending, not_enrolled, locked,
	video_hold, lms_requirements_pending, no_course, failed -- or unknown_member /
	unknown_lesson."""
	from sopho_lms.results import complete_safely

	if not _name(member) or member == "Guest" or not frappe.db.exists("User", member):
		return "unknown_member"
	if not _name(lesson) or not frappe.db.exists("Course Lesson", lesson):
		return "unknown_lesson"
	return complete_safely(member, lesson)


# --- The connector's pages: URLs from the site config ------------------------------------


def launch_url(placement: str, user: str) -> str | None:
	"""The URL that starts the launch of a placement; None when there is none (the placement page
	then shows the launch button disabled). From the site config key sopho_connector_launch_url: a
	template with {placement} (URL-quoted), which the connector writes -- no code of it is called.
	Shown only where this app's own data lets the placement launch (the page decides: its reissue
	state, a mark lost at the tool); whether the connector still has the placement is the
	connector's to answer when the URL is followed. Only a site-relative path or an https URL with
	a host is accepted: anything else is logged and dropped."""
	return _config_url(LAUNCH_URL_CONFIG, placement)


def choose_material_url(lesson: str, user: str) -> str | None:
	"""The URL where the user, an author of the lesson's course, chooses Sopho material for the
	lesson (the connector's Deep Linking request); None when there is none (the course's Sopho
	page then shows the button disabled). Asked only for a user lesson_context names an
	instructor of the lesson; the connector asks again when the URL is followed. From the site
	config key sopho_connector_choose_material_url (a template with {lesson}, URL-quoted); the
	same rules as launch_url."""
	return _config_url(CHOOSE_URL_CONFIG, lesson)


def reissue_url(placement: str, user: str) -> str | None:
	"""The URL where the user, an author of the placement's course, reissues it -- chooses the exam
	anew as its next issue (the connector's Deep Linking request with the placement to replace);
	None when there is none (the course page then shows no "Reissue" button). Asked only with the
	site's flag `sopho_reissue` on, for its exam's current issue and a user lesson_context names an
	instructor of its lesson; the connector asks reissue_context when the URL is followed. From
	the site config key sopho_connector_reissue_url (a template with {placement}, URL-quoted); the
	same rules as launch_url."""
	return _config_url(REISSUE_URL_CONFIG, placement)


def status_card() -> dict:
	"""For the readiness card (factory.info): the interface version this sopho_lms offers, how
	many problems check_connectors finds on this site (None when the check fails), and the installed
	apps that declare a connector interface (connector_apps)."""
	from sopho_lms.factory import _count_problems

	return {
		"interface": INTERFACE_VERSION,
		"problems": _count_problems("connector", "sopho_lms.connector.check_connectors"),
		"connectors": connector_apps(),
	}


def connector_apps() -> list[str]:
	"""The installed apps that declare a connector interface: the hook lms_tool_interface, or one of
	the hooks of interface 2 and before (OLD_HOOKS) -- a connector of an older interface is still a
	connector, reported by check_connectors rather than taken for an unknown app (egress,
	public_access)."""
	return [app for app in frappe.get_installed_apps() if declares_interface(app)]


def declares_interface(app: str) -> bool:
	try:
		return any(frappe.get_hooks(hook, app_name=app) for hook in (INTERFACE_HOOK, *OLD_HOOKS))
	except Exception:
		return False


def _log_once(key: str, title: str, message: str | None = None):
	"""One Error Log per site config key and request: a course page asks for every lesson."""
	logged = frappe.local.flags.setdefault("sopho_logged_url_hooks", set())
	if key in logged:
		return
	logged.add(key)
	frappe.log_error(title=title, message=message)


def _config_url(key: str, value) -> str | None:
	from urllib.parse import quote

	placeholder = URL_CONFIGS[key]
	template = frappe.conf.get(key)
	if not template or not _name(value):
		return None
	url = str(template).replace("{" + placeholder + "}", quote(value, safe=""))
	if not _safe_url(url):
		_log_once(key, f"sopho_lms: the site config {key} gives an unusable URL", repr(url)[:200])
		return None
	return url


def check_connectors(config: bool = True) -> list[str]:
	"""Problems with the installed connectors, per app: a version other than this one, a hook of
	interface 2 and before (OLD_HOOKS: the app is a connector of an older interface, whose URL
	functions and paths are no longer read), an app other than this one naming a connector module
	(CONNECTOR_HOOK), more than one app declaring a connector interface (the site config keys are one
	set for the site), a site config URL template that is not usable or lacks its placeholder, a
	cross-site paths entry that is not a page's path (cross_site.paths_problems), and with config:
	with a connector installed, a key of the four missing from the site config, or a paths list
	with no usable path (the connector writes them on its install and migrate: without them its
	buttons are disabled and the tool's posts refused); with none installed, a key of the four set
	to a non-empty value (such as one left behind by a removal that ran no uninstall hook: a usable
	one still shows buttons of pages nobody serves, or lets paths through). This app's migrate asks
	without config: it may run before the connector's migrate has written its keys (the first
	migrate to interface 3); the readiness card (status_card) asks with it."""
	from sopho_lms import cross_site

	problems = []
	connectors = []
	for app in frappe.get_installed_apps():
		declared = frappe.get_hooks(INTERFACE_HOOK, app_name=app) or []
		if declared:
			connectors.append(app)
		for version in declared:
			if str(version) != str(INTERFACE_VERSION):
				problems.append(
					f"{app} was written for connector interface {version}; this sopho_lms offers {INTERFACE_VERSION}"
				)
		for hook in OLD_HOOKS:
			if frappe.get_hooks(hook, app_name=app):
				problems.append(
					f"{app} declares {hook}, a hook of connector interface 2 or before (not read); "
					f"this sopho_lms offers {INTERFACE_VERSION}"
				)
		if app != "sopho_lms" and frappe.get_hooks(CONNECTOR_HOOK, app_name=app):
			problems.append(f"{app} declares {CONNECTOR_HOOK}: a connector would call it instead of sopho_lms.connector")
	for key, placeholder in URL_CONFIGS.items():
		template = frappe.conf.get(key)
		if not template:
			continue
		if not _safe_url(str(template).replace("{" + placeholder + "}", "x")):
			problems.append(f"site config {key} is not a usable URL template (ignored)")
		elif "{" + placeholder + "}" not in str(template):
			problems.append(f"site config {key} has no {{{placeholder}}}: every {placeholder} gets the same URL")
	# Counted once per app, an older connector (OLD_HOOKS) included: one set of keys for the site.
	declaring = connector_apps()
	if len(declaring) > 1:
		problems.append(f"more than one app declares a connector interface ({', '.join(declaring)}): the site config keys are one set")
	problems += cross_site.paths_problems()
	if config and connectors:
		for key in URL_CONFIGS:
			if not frappe.conf.get(key):
				problems.append(
					f"site config {key} is not set, with {', '.join(connectors)} installed (the connector writes it on migrate)"
				)
		if not cross_site.exempt_paths():
			problems.append(
				f"site config {cross_site.PATHS_CONFIG} has no usable path, with {', '.join(connectors)} installed "
				"(the connector writes it on migrate)"
			)
	if config and not declaring:
		for key in (*URL_CONFIGS, cross_site.PATHS_CONFIG):
			if frappe.conf.get(key):
				problems.append(
					f"site config {key} is set, but no connector is installed on this site: remove it "
					"if a removal left it behind (a value in common_site_config.json is shared with other sites)"
				)
	return problems


# --- Helpers ------------------------------------------------------------------------------


def _is_course_instructor(course: str | None, user: str | None) -> bool:
	"""A Course Instructor row: LMS's own authoring rule (can_author_course) is wider -- it also
	lets in Moderators and site administrators -- and is not what the connector's roles mean."""
	if not _name(course) or not _name(user):
		return False
	return bool(
		frappe.db.exists(
			"Course Instructor", {"parent": course, "parenttype": "LMS Course", "instructor": user}
		)
	)


def _enabled_user_locked(user) -> bool:
	"""_enabled_user with a locking read (shared) of the User row: the latest committed state."""
	from sopho_lms.results import share_lock

	if not _name(user) or user == "Guest":
		return False
	rows = frappe.db.sql(f"select `enabled` from `tabUser` where `name` = %s {share_lock()}", (user,))
	return bool(rows and rows[0][0])


def _is_course_instructor_locked(course: str | None, user: str | None) -> bool:
	"""_is_course_instructor with a locking read (shared) of the Course Instructor rows."""
	from sopho_lms.results import share_lock

	if not _name(course) or not _name(user):
		return False
	return bool(
		frappe.db.sql(
			"select `name` from `tabCourse Instructor` where `parent` = %s and `parenttype` = 'LMS Course' "
			f"and `instructor` = %s {share_lock()}",
			(course, user),
		)
	)


def _message_count() -> int:
	from sopho_lms.results import message_count

	return message_count()


def _drop_messages_since(count: int):
	"""Drop the messages frappe.throw added for a refusal answered here -- only those: with
	mute_messages it adds none, and the caller's own messages stay."""
	from sopho_lms.results import drop_messages_since

	drop_messages_since(count)


def _restricted(user, for_update: bool = False) -> bool:
	from sopho_lms import privacy

	return privacy.is_restricted(user, for_update=for_update)


def _user_refusal(user) -> str | None:
	"""Why nothing may be done in the user's name: unknown_user (missing, Guest, disabled),
	restricted (the subject is restricted -- before disabled: a restricted user is disabled too), or
	None."""
	if not _name(user) or user == "Guest" or not frappe.db.exists("User", user):
		return "unknown_user"
	if _restricted(user):
		return "restricted"
	if not _enabled_user(user):
		return "unknown_user"
	return None


def _enabled_user(user) -> bool:
	return _name(user) and user != "Guest" and bool(frappe.db.get_value("User", user, "enabled"))


def _lesson_course(lesson: str | None) -> str | None:
	"""The lesson's course (placements.lesson_course: the same one a placement is saved with,
	so a placement made now never launches as "moved")."""
	from sopho_lms.placements import lesson_course

	return lesson_course(lesson)


def _safe_url(url) -> bool:
	"""A site-relative path (one leading slash, no backslash) or an https URL with a host; no
	control characters or spaces in either."""
	from urllib.parse import urlsplit

	if not isinstance(url, str) or not url or "\\" in url or any(ord(c) < 33 or ord(c) == 127 for c in url):
		return False
	if url.startswith("/"):
		return not url.startswith("//")
	try:
		parts = urlsplit(url)
		parts.port  # noqa: B018 -- a port that is no number, or out of range, raises here
	except ValueError:
		return False
	return parts.scheme == "https" and bool(parts.hostname)


def _placement(row) -> dict:
	return {
		"name": row.name,
		"title": row.title,
		"lesson": row.lesson or None,
		"course": row.course or None,
		"active": bool(cint(row.active)),
		"required": bool(cint(row.required)),
		"completion_rule": row.completion_rule,
		"pass_percent": flt(row.pass_percent),
		"score_maximum": flt(row.score_maximum) or None,
		"reissue_group": row.reissue_group or None,
		"replaces": row.replaces or None,
		"replaced_by": row.replaced_by or None,
		"replaced_at": _utc(_system_time(row.replaced_at)),
		"reissue_state": row.reissue_state or None,
		"holder": not row.replaced_by and not row.reissue_state,
		"lost_at": _utc(_system_time(row.lost_at)),
		"lost_reason": row.lost_reason or None,
		"lost_note": row.lost_note or None,
	}


def _course(course: str) -> dict:
	from sopho_lms.course_key import course_key

	return {
		"name": course,
		"title": frappe.db.get_value("LMS Course", course, "title"),
		"context_key": course_key(course),
	}


def _system_time(value):
	"""A Datetime field Frappe wrote (now_datetime: the system's time zone, naive) as an aware time."""
	from zoneinfo import ZoneInfo

	from frappe.utils import get_datetime, get_system_timezone

	if not value:
		return None
	return get_datetime(value).replace(tzinfo=ZoneInfo(get_system_timezone()))


def _utc(value) -> str | None:
	if not value:
		return None
	if isinstance(value, str):
		value = datetime.fromisoformat(value)
	if value.tzinfo is not None:
		value = value.astimezone(timezone.utc)
	return value.replace(tzinfo=None).isoformat(timespec="microseconds") + "Z"


def _name(value) -> bool:
	return isinstance(value, str) and bool(value)
