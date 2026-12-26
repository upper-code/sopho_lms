# SPDX-FileCopyrightText: 2026 Egor Surov
# SPDX-License-Identifier: AGPL-3.0-or-later

"""A course's context key (`Sopho Course Key`): the id the connector hands its tool for the course
(the LTI context.id the tool pins a placement's course by), so the tool tells courses apart by
something a rename does not change and a new course of a deleted one's name does not take.

- Made once per course: by the course's first placement (SophoPlacement.validate, any insert --
  the connector's, the desk's, REST) or reserved before a Deep Linking request
  (connector.reserve_context_key: the tool pins the context already on the request). A new key is
  a uuid4; the patch `course_keys` gave the courses that had placements before keys existed their
  name as the key -- what the tool pinned then, if the course was not renamed since.
- A rename follows it (`course` is a Link: Frappe rewrites it in the rename's transaction).
- A course's delete leaves the row without a course (forget_deleted_course, on_trash, before
  Frappe's link check): a tombstone that keeps the key, so no other course ever gets it.
- Two courses are never merged while either has a key or a placement (refuse_merging_keyed_courses):
  the tool would see two contexts for one course.

Locks (docs/concurrency.md): the course's LMS Course row with a shared lock (a rename or a delete in
progress is waited for, and the course is known to exist now), then the key row by its primary key -- no
locking read of a key that is not there, which would take a gap lock two first creators (of one course or
of two) could deadlock on with their inserts; two creators of one course meet on the unique index instead
(the second's insert waits for the first, then fails as a duplicate and reads the first's key). Taken
after the lesson's and its chapter's rows (shared, placements.locked_lesson_course), which name the course
as committed now. A merge of two courses locks both LMS Course rows exclusively, in name order, then reads
their keys and placements with locking reads (refuse_merging_keyed_courses)."""

import uuid

import frappe
from frappe import _

KEY = "Sopho Course Key"
SAVEPOINT = "sopho_course_key"


def ensure_course_key(course: str | None) -> str | None:
	"""The course's key, made when it has none; None for no course or a course that is not there
	(a deleted course's label, a course renamed or deleted meanwhile)."""
	if not locked_course(course):
		return None
	found = locked_course_key(course)
	if found:
		return found
	from sopho_lms.results import drop_messages_since, message_count, share_lock

	key = str(uuid.uuid4())
	logged = message_count()
	frappe.db.savepoint(SAVEPOINT)
	try:
		doc = frappe.get_doc({"doctype": KEY, "course": course, "key": key})
		# The course was read with a lock just now; Frappe's own link check is a plain read, which may
		# answer from a snapshot older than the course's rename.
		doc.flags.ignore_links = True
		doc.insert(ignore_permissions=True)
	except (frappe.DuplicateEntryError, frappe.UniqueValidationError):
		# Another creator of this course's key got there first (its insert committed while this one
		# waited on the unique index): its key, read with a shared lock -- the row is not changed here,
		# and two losers asking for it exclusively could deadlock on the shared locks the duplicate check
		# left them. Frappe's message about the duplicate goes; the caller's own messages stay.
		frappe.db.rollback(save_point=SAVEPOINT)
		drop_messages_since(logged)
		found = frappe.db.sql(f"select `key` from `tab{KEY}` where `course` = %s {share_lock()}", (course,))
		if not found:
			raise
		return found[0][0]
	frappe.db.release_savepoint(SAVEPOINT)
	return key


def locked_course(course: str | None) -> bool:
	"""Whether the course exists as committed now: a shared lock on its row (a rename or a delete in
	progress is waited for; the row then gone answers False)."""
	from sopho_lms.results import share_lock

	if not isinstance(course, str) or not course:
		return False
	return bool(frappe.db.sql(f"select `name` from `tabLMS Course` where `name` = %s {share_lock()}", (course,)))


def locked_course_key(course: str, read_missing: bool = False) -> str | None:
	"""The course's key as committed now, without a lock on a key that is not there: the key row found
	by a plain read is read again by its primary key with a shared lock (a rename or a delete that
	changes it is waited for, and its course checked again); none found -- None (a key committed after
	this transaction's snapshot is met by the insert's unique index, ensure_course_key). read_missing:
	none found by the plain read, a shared locking read by the course (a gap lock -- for a caller that
	inserts no key after it: connector.create_placement's check of the pinned key)."""
	from sopho_lms.results import share_lock

	name = frappe.db.get_value(KEY, {"course": course}, "name")
	if name:
		# Its course compared in the database (its collation, as the course's name was found by).
		found = frappe.db.sql(
			f"select `key` from `tab{KEY}` where `name` = %s and `course` = %s {share_lock()}", (name, course)
		)
		if found:
			return found[0][0]
	if not read_missing:
		return None
	# Not in the snapshot, or the snapshot's row no longer the course's (a rename gave the name to
	# another course since): the course's key as committed now.
	found = frappe.db.sql(f"select `key` from `tab{KEY}` where `course` = %s {share_lock()}", (course,))
	return found[0][0] if found else None


def course_key(course: str | None) -> str | None:
	"""The course's key when it has one (a plain read): what lesson_context and launch_context show."""
	if not isinstance(course, str) or not course:
		return None
	return frappe.db.get_value(KEY, {"course": course}, "key")


def forget_deleted_course(doc, method=None):
	"""LMS Course on_trash: the key stays as a tombstone, without its course (a raw update: the Link
	would otherwise block the delete, and the row is no document anyone edits)."""
	frappe.db.sql(f"update `tab{KEY}` set `course` = null where `course` = %s", (doc.name,))


def refuse_merging_keyed_courses(doc, method=None, old_name=None, new_name=None, merge=False, *args):
	"""LMS Course before_rename: a merge of two courses either of which has a context key or a
	placement is refused -- the tool pinned each by its own key, and one course would answer to
	two. Both courses' rows are locked exclusively first, in name order, then
	their keys and placements are read with locking reads: a key being reserved or a placement being
	made for either (each holds its course's row shared) is waited for and seen."""
	from sopho_lms.gate import PLACEMENT

	if not merge:
		return
	courses = sorted({course for course in (old_name, new_name) if course})
	for course in courses:
		frappe.db.sql("select `name` from `tabLMS Course` where `name` = %s for update", (course,))
	for course in courses:
		if frappe.db.sql(f"select 1 from `tab{KEY}` where `course` = %s limit 1 for update", (course,)) or frappe.db.sql(
			f"select 1 from `tab{PLACEMENT}` where `course` = %s limit 1 for update", (course,)
		):
			frappe.throw(_("Course {0} has Sopho material; it cannot be merged with another course.").format(course))
