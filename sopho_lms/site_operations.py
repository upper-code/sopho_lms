# SPDX-FileCopyrightText: 2026 Egor Surov
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Operations on a whole site for whoever runs it: LMS's demo content removed, a new site set up,
scheduled jobs stopped, the background work quieted and resumed, the site checked after a restore or
an update. Run through the command (commands.py: `bench --site <site> sopho-lms <function> --input
<args.json>`), or called from Python in an open connection.

- Arguments and answers are JSON values. An answer has a `status`; a refusal is an answer
  ({"status": "refused", "reason": ...}), decided before anything is written; a fault is an exception.
- No answer names a person: counts, reasons and names of methods and apps only.
- Nothing here commits. The command commits after the function and rolls a fault back; a caller from
  Python does both itself, and runs each function in a transaction of its own (a failed setup wizard
  rolls the whole transaction back, the caller's earlier writes with it).
- Every function may be run again: a repeat finds what is done and says so.

What this module leaves to its caller: the site's users and their passwords and letters, and what an
app beside this one needs after a restore (a connector's keys and registration: after_restore)."""

import contextlib
import re
import time
from collections import Counter
from datetime import datetime, timedelta, timezone

import frappe

CAPABILITY = "siteOps.v1"


def _refused(reason: str, **facts) -> dict:
	return {"status": "refused", "reason": reason, **facts}


@contextlib.contextmanager
def _as_administrator():
	"""LMS's and the framework's setup functions ask for a role; the caller's user is put back."""
	user = frappe.session.user
	if user == "Administrator":
		yield
		return
	frappe.set_user("Administrator")
	try:
		yield
	finally:
		frappe.set_user(user)


def _reported(step) -> tuple:
	"""(the step's answer, None), or (None, the exception's class) with the step undone to its savepoint:
	for a step whose failure is reported beside the others'. A savepoint the database lost with the
	transaction (a deadlock) is a fault of the whole function."""
	savepoint = "sopho_site_operation"
	frappe.db.savepoint(savepoint)
	try:
		answer = step()
	except Exception as error:
		try:
			frappe.db.rollback(save_point=savepoint)
		except Exception as lost:
			raise error from lost
		return None, type(error).__name__
	frappe.db.release_savepoint(savepoint)
	return answer, None


def _card() -> dict:
	"""factory.info(), or {"error": the exception's class}: a card that cannot be made is reported."""
	from sopho_lms import factory

	card, error = _reported(factory.info)
	return card if error is None else {"error": error}


# --- LMS's demo content -----------------------------------------------------------------------

# The people LMS's setup makes for its demo course (lms/demo/demo_data.py), as its own cleaner names them.
DEMO_INSTRUCTOR = "jannat@example.com"
# ... each with what tells them from a person of the site who has the same address: the photo LMS gives them.
DEMO_USERS = {
	"ash@ipp.com": "/assets/lms/images/student.jpg",
	"jane.smith@example.com": "/assets/lms/images/student2.jpeg",
	DEMO_INSTRUCTOR: "/assets/lms/images/instructor.png",
	"john.doe@example.com": "/assets/lms/images/student1.jpeg",
}
DEMO_QUIZ_TITLE = "Do you know Frappe Learning?"
DEMO_BATCH_TITLE = "Course Builders Cohort"
# The global default under which LMS keeps the batch's name.
DEMO_BATCH_KEY = "lms_demo_batch"
# LMS makes its demo content in one run of some seconds. A row that refers to it and was made or changed
# later is somebody's work.
DEMO_RUN = timedelta(minutes=3)
# A mail in one of these states is still to be sent.
UNSENT = ("Not Sent", "Partially Sent")
# Rows about a demo person that the site itself may make later, from no act of a person.
_MADE_BY_THE_SITE = {"Sopho Subject", "LMS Badge Assignment"}


def clean_demo(dry_run: bool = False) -> dict:
	"""LMS's demo content removed by LMS's own cleaner (clear_demo_data), which goes by titles and
	addresses alone: it would delete a real course, quiz or person that has one of them. So first, before any
	write, everything it would delete is told from the site's own; any doubt is a refusal and deletes nothing.

	{"status": "absent"}: none of LMS's demo people are here -- a repeat, or a site without a demo.
	{"status": "cleaned"} or, with dry_run, {"status": "wouldClean"}, each with "counts": {"users",
	"courses", "batches", "quizzes", "questions", "contacts", "mails"} -- what goes -- and "left":
	{"questions", "contacts", "mails"} -- what stays and is no reason to refuse (below).
	{"status": "refused", "reason": "notDemoOnly", "problems": {...}}: counts by what was found --
	  peopleAtDemoAddresses: a user at a demo address who is not LMS's (without the photo LMS gives
	  that address, or not made in LMS's run);
	  demoUsersSignedIn: a demo user someone signed in as;
	  incompleteDemo: neither the demo's course nor all of its people are here, so what is left may be
	  anybody's;
	  coursesOfTheTitle, quizzesOfTheTitle, batches: more than one, or one that is not as the demo's is;
	  editedSinceTheSetup: a course, chapter, lesson, quiz or batch of the demo changed after LMS's run;
	  files: attachments of those and of the demo's people;
	  linksToDemoPeople: documents that name a demo person and would keep the framework from deleting
	  them (a user group, an assignment rule, an event, a reminder...), whatever made them: the
	  framework's own link check, without what the cleaner and the deletion itself remove first;
	  rowsSinceTheSetup: rows referring to the demo content or its people that were made after LMS's
	  run or by or for somebody else (an enrolment, a lesson, a placement, a result, a payment); and,
	  whenever they were made, comments on the demo content or its people, tasks (ToDo) about them, and
	  tasks given to a demo person on any document: the framework deletes these with the person.

	Questions and contacts. LMS's cleaner leaves the quiz's questions and the Contacts the framework made
	of the demo's people. They go too where they are as they were made, by the setup's user, and nothing
	else refers to them (another quiz, a result, a comment, a file...), a Contact only when it is the person's
	one and holds what the framework puts there and no more; "left" counts the others. The questions are
	found through the demo quiz: where somebody deleted it earlier, they stay and "left" does not count them.

	Mail. The demo people are taken off the mails still to be sent, and a mail left with no recipient
	goes. The framework's own users (Administrator) are taken off as well only where the queue is provably
	the setup's: no user but them and the demo's, no other course, no mail that ever left the queue, and
	each waiting one made in LMS's run. A mail to anybody else always stays. An app that makes a user of
	its own at its installation (a connector's machine user) is enough for the Administrator's mails to
	stay queued: nobody could tell them from real ones. "left" counts every mail still to be sent, so the
	caller sees what the site will send once it may.

	The checks lock what they read until the caller's commit (not with dry_run), so nobody enrols or
	writes in between; the framework's link check locks nothing, as in the deletion itself. Run it with
	the site closed and its workers quiet (quiesce) all the same: such a request waits, and may
	afterwards write about a course that is gone, or one of the two ends as a deadlock's fault, which
	changed nothing. Does not commit: LMS's cleaner does not either, so a fault leaves the site as it
	was."""
	from frappe.cache_manager import clear_defaults_cache

	from sopho_lms import branding, lms_compat

	if not isinstance(dry_run, bool):
		return _refused("invalidDryRun")
	lock = not dry_run

	def read(doctype, filters, fields):
		return frappe.db.get_values(doctype, filters, fields, as_dict=True, for_update=lock)

	people = read("User", {"name": ("in", list(DEMO_USERS))}, ["name", "user_image", "last_login", "last_active", "creation"])
	looks = [person for person in people if person.user_image == DEMO_USERS.get(person.name)]
	if not looks:
		return {"status": "absent"}
	start = min(person.creation for person in looks)
	run = (start, start + DEMO_RUN)

	def of_the_run(row) -> bool:
		return run[0] <= row.creation <= run[1]

	demo = [person for person in looks if of_the_run(person)]
	courses = read("LMS Course", {"title": branding.DEMO_COURSE_TITLE}, ["name", "creation", "owner"])
	quizzes = read("LMS Quiz", {"title": DEMO_QUIZ_TITLE}, ["name", "course", "creation"])
	named = None
	if lms_compat.has("demo_batch"):  # LMS before 16.6 makes no batch.
		# The name is locked, and LMS's cleaner, which asks for it again, must get this one: a run that was
		# rolled back may have left the cache of the defaults without it.
		stored = read("DefaultValue", {"parent": "__default", "defkey": DEMO_BATCH_KEY}, ["defvalue"])
		named = (stored[0].defvalue if stored else None) or None
		clear_defaults_cache()
		if lms_compat.get("demo_batch")() != named:
			raise RuntimeError("LMS names another demo batch than the one read")
	batches = read("LMS Batch", {"name": named}, ["name", "title", "creation"]) if named else []
	course = courses[0].name if len(courses) == 1 else None

	def children(doctype, parenttype, parent, field):
		return [row[field] for row in read(doctype, {"parent": parent, "parenttype": parenttype}, [field])]

	def taught_by_the_demo(doctype, name) -> bool:
		return children("Course Instructor", doctype, name, "instructor") == [DEMO_INSTRUCTOR]

	course_is_the_demo_s = bool(course) and of_the_run(courses[0]) and taught_by_the_demo("LMS Course", course)
	targets = {
		"LMS Course": [row.name for row in courses],
		"LMS Batch": [row.name for row in batches],
		"LMS Quiz": [row.name for row in quizzes],
	}
	for doctype in ("Course Chapter", "Course Lesson"):
		targets[doctype] = (
			[row.name for row in read(doctype, {"course": ("in", targets["LMS Course"])}, ["name"])] if courses else []
		)
	targets = {doctype: names for doctype, names in targets.items() if names}
	names = [person.name for person in demo]
	makers = {row.owner for row in courses}
	problems = {
		"peopleAtDemoAddresses": len(people) - len(demo),
		"demoUsersSignedIn": sum(1 for person in demo if person.last_login or person.last_active),
		"incompleteDemo": int(not courses and len(demo) < len(DEMO_USERS)),
		"coursesOfTheTitle": 0 if not courses or course_is_the_demo_s else len(courses),
		"quizzesOfTheTitle": 0
		if not quizzes
		or (len(quizzes) == 1 and of_the_run(quizzes[0]) and quizzes[0].course in (None, "", *targets.get("LMS Course", ())))
		else len(quizzes),
		"batches": sum(
			1
			for row in batches
			if not (
				of_the_run(row)
				and row.title == DEMO_BATCH_TITLE
				and taught_by_the_demo("LMS Batch", row.name)
				and (taken := children("Batch Course", "LMS Batch", row.name, "course"))
				and set(taken) <= set(targets.get("LMS Course", ()))
			)
		),
		"editedSinceTheSetup": _edited(targets, run, lock),
		"files": sum(
			len(read("File", {"attached_to_doctype": doctype, "attached_to_name": ("in", rows)}, ["name"]))
			for doctype, rows in {**targets, "User": names}.items()
		),
		"linksToDemoPeople": _links_to_people(names, targets),
		"rowsSinceTheSetup": _rows_of_others(targets, names, makers, run, lock),
	}
	if any(problems.values()):
		return _refused("notDemoOnly", problems={name: count for name, count in problems.items() if count})

	mails, recipients, finished = _demo_mail(names, run, course, lock)
	# Read before LMS's cleaner: it deletes the quiz and leaves its rows, and unlinks the contacts.
	questions, questions_left = _demo_questions(targets.get("LMS Quiz", []), makers, run, lock)
	contacts, contacts_left = _demo_contacts(names, makers, lock)
	counts = {
		"users": len(demo),
		"courses": len(courses),
		"batches": len(batches),
		"quizzes": len(quizzes),
		"questions": len(questions),
		"contacts": len(contacts),
		"mails": len(mails),
	}
	remain = {
		"questions": questions_left,
		"contacts": contacts_left,
		"mails": len(read("Email Queue", {"status": ("in", UNSENT)}, ["name"])) - len(mails) - len(finished),
	}
	if dry_run:
		return {"status": "wouldClean", "counts": counts, "left": remain}

	with _as_administrator():
		lms_compat.get("clear_demo_data")()
		if quizzes:
			# The quiz is deleted as one row: its tables' rows are still there.
			for table in frappe.get_meta("LMS Quiz").get_table_fields():
				frappe.db.delete(table.options, {"parenttype": "LMS Quiz", "parent": ("in", targets["LMS Quiz"])})
		for doctype, rows in (("LMS Question", questions), ("Contact", contacts)):
			for name in rows:
				# Not by force: a reference the check above does not know is a fault, not a broken link.
				frappe.delete_doc(doctype, name, ignore_permissions=True)
	if recipients:
		frappe.db.delete("Email Queue Recipient", {"name": ("in", recipients)})
	if mails:
		frappe.db.delete("Email Queue Recipient", {"parent": ("in", mails), "parenttype": "Email Queue"})
		frappe.db.delete("Email Queue", {"name": ("in", mails)})
	for name in finished:
		frappe.db.set_value("Email Queue", name, "status", "Sent")
	gone = {**targets, "User": names, "LMS Question": questions, "Contact": contacts}
	kept = sum(frappe.db.count(doctype, {"name": ("in", rows)}) for doctype, rows in gone.items() if rows)
	if kept:
		raise RuntimeError(f"LMS's cleaner left {kept} of its demo records")
	return {"status": "cleaned", "counts": counts, "left": remain}


# What LMS's cleaner removes with the demo course and batch: doctype -> the field that names which.
_GOES_WITH = {
	"LMS Course": (
		"LMS Enrollment",
		"LMS Course Progress",
		"LMS Video Watch Duration",
		"LMS Certificate",
		"LMS Certificate Request",
		"LMS Certificate Evaluation",
		"LMS Course Interest",
		"LMS Course Mentor Mapping",
		"LMS Course Review",
	),
	"LMS Batch": ("LMS Batch Enrollment", "LMS Batch Feedback"),
}
_GOES_BY = {"LMS Course": "course", "LMS Batch": "batch"}
# What a user's deletion removes, or takes the user off, before the framework looks for links
# (User.on_trash and this app's retire_subject_of_deleted_user): doctype -> the field that names the user.
# Not the user's private events: on_trash drops their rows and leaves their participants', which count.
_GOES_WITH_THE_USER = {
	"Sopho Subject": "user",
	"User Permission": "user",
	"OAuth Authorization Code": "user",
	"Token Cache": "user",
	"Workflow Action": "user",
	"List Filter": "for_user",
	"User Invitation": "user",
	"Contact": "user",
}


def _links_to_people(people: list[str], targets: dict) -> int:
	"""How many documents would still name one of the people when LMS's cleaner asks the framework to
	delete them, and so make it refuse: what the framework's own link check finds now, without what the
	cleaner removes first (the demo documents, targets, and their rows) and what the deletion does."""
	from frappe.model.delete_doc import get_dynamic_linked_docs, get_linked_docs

	def names(doctype, filters) -> set:
		if not _has_columns(doctype, *filters):
			return set()
		return {(doctype, name) for name in frappe.get_all(doctype, filters=filters, pluck="name")}

	gone = {(doctype, name) for doctype, rows in targets.items() for name in rows}
	for target, doctypes in _GOES_WITH.items():
		for doctype in doctypes if targets.get(target) else ():
			gone |= names(doctype, {_GOES_BY[target]: ("in", targets[target])})
	kept = set()
	for person in people:
		doc = frappe.get_doc("User", person)
		links = {
			(link["reference_doctype"], link["reference_docname"])
			for link in (*get_linked_docs(doc), *get_dynamic_linked_docs(doc))
		}
		removed = {("User", person), ("Notification Settings", person)}
		for doctype, field in _GOES_WITH_THE_USER.items():
			removed |= names(doctype, {field: person})
		# A note's "seen by" row goes with the user.
		removed |= {("Note", name) for name in frappe.get_all("Note Seen By", filters={"user": person}, pluck="parent")}
		# A contact loses its user, not a link of its own to them.
		removed -= {
			("Contact", name)
			for name in frappe.get_all(
				"Dynamic Link", filters={"parenttype": "Contact", "link_doctype": "User", "link_name": person}, pluck="parent"
			)
		}
		kept |= links - gone - removed
	return len(kept)


def _demo_questions(quizzes: list[str], makers: set, run: tuple, lock: bool) -> tuple[list[str], int]:
	"""(the demo quiz's questions to delete, how many of its questions stay)."""
	if not quizzes:
		return [], 0
	asked = {
		row.question
		for row in frappe.db.get_values(
			"LMS Quiz Question", {"parenttype": "LMS Quiz", "parent": ("in", quizzes)}, ["question"], as_dict=True, for_update=lock
		)
		if row.question
	}
	if not asked:
		return [], 0
	untouched = [row.name for row in _untouched("LMS Question", {"name": ("in", list(asked))}, makers, lock) if run[0] <= row.creation <= run[1]]
	delete = sorted(set(untouched) - _referred_to("LMS Question", untouched, quizzes, lock))
	return delete, len(asked) - len(delete)


def _demo_contacts(people: list[str], makers: set, lock: bool) -> tuple[list[str], int]:
	"""(the demo people's Contacts to delete, how many stay). The framework makes a user's Contact in a
	background job, so at any time after the setup."""
	every = frappe.db.get_values("Contact", {"user": ("in", people)}, ["name", "user"], as_dict=True, for_update=lock)
	# The database compares without regard to letter case.
	of_the_person = Counter(row.user.casefold() for row in every)
	alone = {row.name for row in every if of_the_person[row.user.casefold()] == 1}
	untouched = [
		row.name
		for row in _untouched("Contact", {"user": ("in", people)}, makers, lock)
		if row.name in alone and _is_the_framework_s_contact(row.name)
	]
	delete = sorted(set(untouched) - _referred_to("Contact", untouched, [], lock))
	return delete, len(every) - len(delete)


def _is_the_framework_s_contact(name: str) -> bool:
	"""The Contact holds what the framework copies from its user (create_contact) and nothing else: a demo
	person has a name and an address, no phone."""
	contact = frappe.get_doc("Contact", name)
	user = frappe.db.get_value("User", contact.user, ["name", "first_name", "last_name", "full_name"], as_dict=True)
	copied = {
		"user": user.name,
		"email_id": user.name,
		"first_name": user.first_name,
		"last_name": user.last_name,
		"full_name": user.full_name,
	}

	def holds_only(doc, values) -> bool:
		made = frappe.new_doc(doc.doctype)
		fields = [field.fieldname for field in doc.meta.fields if field.fieldtype not in frappe.model.no_value_fields]
		return all((doc.get(field) or None) == (values.get(field, made.get(field)) or None) for field in fields)

	return (
		holds_only(contact, copied)
		and len(contact.email_ids) == 1
		and holds_only(contact.email_ids[0], {"email_id": user.name, "is_primary": 1})
		and not any(contact.get(table.fieldname) for table in contact.meta.get_table_fields() if table.fieldname != "email_ids")
	)


def _untouched(doctype: str, filters: dict, makers: set, lock: bool) -> list:
	"""The documents as the setup's user made them: never saved again."""
	rows = frappe.db.get_values(
		doctype, filters, ["name", "creation", "modified", "owner", "modified_by"], as_dict=True, for_update=lock
	)
	by = {*frappe.STANDARD_USERS, *makers}
	return [row for row in rows if row.modified == row.creation and row.owner in by and row.modified_by in by]


def _referred_to(doctype: str, names: list[str], quizzes: list[str], lock: bool) -> set[str]:
	"""Those of the documents that something refers to: a link, a reference by a doctype and a name (a
	comment, a task...), in a standard or a custom field, of a single doctype too; an attachment; or a link of
	a Contact's own. The rows of these quizzes do not count."""
	if not names:
		return set()
	found = set()

	def note(source, field, condition="1 = 1"):
		found.update(
			frappe.db.sql(
				f"select `{field}` from `tab{source}` where `{field}` in %(names)s and {condition}{' for update' if lock else ''}",
				{"names": names, "doctype": doctype, "quizzes": quizzes or [""]},
				pluck=True,
			)
		)

	doctypes = {row.name: row.issingle for row in frappe.get_all("DocType", filters={"is_virtual": 0}, fields=["name", "issingle"])}
	for source, field, kind, options in _reference_fields():
		if source not in doctypes or not options or (kind == "Link" and options != doctype):
			continue
		if doctypes[source]:
			stored = {
				row.field: row.value
				for row in frappe.db.get_values(
					"Singles", {"doctype": source, "field": ("in", [field, options])}, ["field", "value"], as_dict=True, for_update=lock, order_by=None
				)
			}
			if kind == "Link" or stored.get(options) == doctype:
				found.add(stored.get(field))
		elif _has_columns(source, field, *([options] if kind == "Dynamic Link" else [])):
			if kind == "Dynamic Link":
				note(source, field, f"`{options}` = %(doctype)s")
			elif source == "LMS Quiz Question":
				note(source, field, "not (`parenttype` = 'LMS Quiz' and `parent` in %(quizzes)s)")
			else:
				note(source, field)
	note("File", "attached_to_name", "`attached_to_doctype` = %(doctype)s")
	note("Dynamic Link", "parent", "`parenttype` = %(doctype)s")
	# The database compares without regard to letter case, a set does not.
	folded = {str(name).casefold() for name in found}
	return {name for name in names if name.casefold() in folded}


def _reference_fields() -> list[tuple]:
	"""(doctype, field, "Link" or "Dynamic Link", the doctype it links or the field that names it) of every
	standard and custom field that is stored, and of the options a Property Setter gives a field instead."""
	stored = {"fieldtype": ("in", ("Link", "Dynamic Link")), "is_virtual": 0}
	rows = {
		tuple(value or "" for value in row)
		for row in (
			*frappe.get_all("DocField", filters=stored, fields=["parent", "fieldname", "fieldtype", "options"], as_list=True),
			*frappe.get_all("Custom Field", filters=stored, fields=["dt", "fieldname", "fieldtype", "options"], as_list=True),
		)
	}
	# As the framework's rename (get_link_fields), the doctype such options name counts whatever the
	# field was made as; a Dynamic Link's options name its type's field. The field's own stay too.
	dynamic = {(doctype, field) for doctype, field, kind, _options in rows if kind == "Dynamic Link"}
	for doctype, field, options in frappe.get_all(
		"Property Setter", filters={"property": "options"}, fields=["doc_type", "field_name", "value"], as_list=True
	):
		if field and options:
			rows.add((doctype, field, "Dynamic Link" if (doctype, field) in dynamic else "Link", options))
	return sorted(rows)


def _has_columns(doctype: str, *fields: str) -> bool:
	"""Whether the doctype's table holds these fields: a virtual field, or a customization left of a field
	that is gone, has no column to read."""
	return frappe.db.table_exists(doctype) and all(frappe.db.has_column(doctype, field) for field in fields)


def _edited(targets: dict, run: tuple, lock: bool) -> int:
	"""How many of the demo's documents somebody changed. The course's own time says nothing (an hourly
	job of LMS's writes its statistics): its saved versions do. In its run LMS only adds chapters and
	lessons to what it made, so a version that changed or removed something is an author's at any time."""
	rows = {
		(doctype, row.name)
		for doctype, names in targets.items()
		if doctype != "LMS Course"
		for row in frappe.db.get_values(
			doctype, {"name": ("in", names), "modified": (">", run[1])}, ["name"], as_dict=True, for_update=lock
		)
	}
	for doctype, names in targets.items():
		for version in frappe.db.get_values(
			"Version",
			{"ref_doctype": doctype, "docname": ("in", names)},
			["docname", "creation", "data"],
			as_dict=True,
			for_update=lock,
		):
			data = frappe.parse_json(version.data or "{}")
			if version.creation > run[1] or any(data.get(kind) for kind in ("changed", "removed", "row_changed")):
				rows.add((doctype, version.docname))
	return len(rows)


def _rows_of_others(targets: dict, people: list[str], makers: set, run: tuple, lock: bool) -> int:
	"""Rows that refer to the demo documents (targets: doctype -> names) and were made outside LMS's run,
	by somebody who did not make the course (makers), or name a user who is not the demo's; rows of LMS's
	and this app's doctypes that name a demo person and were made outside the run or are of another
	course or batch; and what a person wrote about the content or a demo person, or gave them to do."""
	from sopho_lms import privacy

	users = {}
	for parent, field, single in privacy._user_fields():
		if not single and _has_columns(parent, field):
			users.setdefault(parent, []).append(field)
	found = {}
	allowed = (*people, *frappe.STANDARD_USERS)

	def note(doctype, condition, values, others=False, anytime=False, elsewhere=()):
		outside = " or ".join(["`creation` not between %(start)s and %(end)s", *elsewhere])
		if others:
			# A member who is not the demo's, enrolled while the setup still ran.
			outside = " or ".join(
				[outside, "`owner` not in %(makers)s", *(f"(ifnull(`{field}`, '') != '' and `{field}` not in %(allowed)s)" for field in users.get(doctype, ()))]
			)
		if anytime:
			outside = "1 = 1"
		rows = frappe.db.sql(
			f"select `name` from `tab{doctype}` where {condition} and ({outside}){' for update' if lock else ''}",
			{**values, "start": run[0], "end": run[1], "allowed": allowed, "makers": (*allowed, *makers)},
			pluck=True,
		)
		found.setdefault(doctype, set()).update(rows)

	for target, names in targets.items():
		for doctype, field in privacy._link_fields(target):
			if _has_columns(doctype, field):
				note(doctype, f"`{field}` in %(names)s", {"names": names}, others=True)
		for doctype, field, typed_by in _dynamic_links():
			note(doctype, f"`{typed_by}` = %(target)s and `{field}` in %(names)s", {"target": target, "names": names}, others=True)
	# What a person wrote about the content or a demo person: LMS's run writes none, so it is somebody's
	# whenever it was made. The framework deletes it with the document.
	for target, names in {**targets, "User": people}.items():
		for doctype, condition in (
			("Comment", "`reference_doctype` = %(target)s and `reference_name` in %(names)s and `comment_type` = 'Comment'"),
			("ToDo", "`reference_type` = %(target)s and `reference_name` in %(names)s"),
		):
			note(doctype, condition, {"target": target, "names": names}, anytime=True)
	note("ToDo", "`allocated_to` in %(people)s", {"people": people}, anytime=True)
	modules = frappe.get_all("Module Def", filters={"app_name": ("in", ("lms", "sopho_lms"))}, pluck="name")
	ours = set(frappe.get_all("DocType", filters={"module": ("in", modules)}, pluck="name")) - _MADE_BY_THE_SITE
	# A demo person in a real course or batch, also while the setup still ran.
	content = {"courses": targets.get("LMS Course") or [""], "batches": targets.get("LMS Batch") or [""]}
	elsewhere = {
		"Course Instructor": [
			"(`parenttype` = 'LMS Course' and `parent` not in %(courses)s)",
			"(`parenttype` = 'LMS Batch' and `parent` not in %(batches)s)",
		]
	}
	for target, values in (("LMS Course", "courses"), ("LMS Batch", "batches")):
		for doctype, field in privacy._link_fields(target):
			if not _has_columns(doctype, field):
				continue
			elsewhere.setdefault(doctype, []).append(f"(ifnull(`{field}`, '') != '' and `{field}` not in %({values})s)")
	for doctype in sorted(ours & set(users)):
		if frappe.db.table_exists(doctype):
			for field in users[doctype]:
				note(doctype, f"`{field}` in %(people)s", {"people": people, **content}, elsewhere=elsewhere.get(doctype, ()))
	return sum(len(rows) for rows in found.values())


def _dynamic_links() -> list[tuple]:
	"""(doctype, field, the field naming its doctype) of LMS's, this app's and the framework's
	discussions' references by a doctype and a name."""
	modules = frappe.get_all("Module Def", filters={"app_name": ("in", ("lms", "sopho_lms"))}, pluck="name")
	doctypes = {
		row.name
		for row in frappe.get_all("DocType", filters={"issingle": 0, "is_virtual": 0}, fields=["name", "module"])
		if row.module in modules or row.name == "Discussion Topic"
	}
	fields = frappe.get_all("DocField", filters={"fieldtype": "Dynamic Link"}, fields=["parent", "fieldname", "options"])
	return sorted(
		(field.parent, field.fieldname, field.options)
		for field in fields
		if field.parent in doctypes and field.options and _has_columns(field.parent, field.fieldname, field.options)
	)


def _only_the_setup_s(mails: list, run: tuple, course: str | None, lock: bool) -> bool:
	"""Every waiting mail was made by the setup: nobody but the framework's users and the demo's, no
	course but the demo's, no mail that was ever taken from the queue, and each made in LMS's run."""
	others = {
		"User": {"name": ("not in", (*frappe.STANDARD_USERS, *DEMO_USERS))},
		"LMS Course": {"name": ("!=", course or "")},
		"Email Queue": {"status": ("!=", "Not Sent")},
	}
	return all(mail.status == "Not Sent" and run[0] <= mail.creation <= run[1] for mail in mails) and not any(
		frappe.db.get_values(doctype, filters, "name", limit=1, for_update=lock) for doctype, filters in others.items()
	)


def _demo_mail(people: list[str], run: tuple, course: str | None, lock: bool) -> tuple[list, list, list]:
	"""Of the mails still to be sent, with the lock that keeps a worker from taking one meanwhile: (the
	mails to delete, the recipient rows to take off the others, those of the others that have then nobody
	left to be sent to). A recipient who was already sent to stays, as the mail's history."""
	mails = frappe.db.get_values(
		"Email Queue",
		{"status": ("in", UNSENT)},
		["name", "status", "creation"],
		as_dict=True,
		for_update=lock,
	)
	if not mails:
		return [], [], []
	if _only_the_setup_s(mails, run, course, lock):
		own = frappe.db.get_values(
			"User", {"name": ("in", frappe.STANDARD_USERS)}, ["name", "email"], as_dict=True, for_update=lock
		)
		people = [*people, *(_address(address) for user in own for address in (user.name, user.email) if address)]
	rows = {}
	for row in frappe.db.get_values(
		"Email Queue Recipient",
		{"parent": ("in", [mail.name for mail in mails]), "parenttype": "Email Queue"},
		["name", "parent", "recipient", "status"],
		as_dict=True,
		for_update=lock,
	):
		rows.setdefault(row.parent, []).append(row)
	delete, take_off, finished = [], [], []
	for mail, recipients in sorted(rows.items()):
		theirs = [row for row in recipients if row.status != "Sent" and _address(row.recipient) in people]
		others = [row for row in recipients if row not in theirs]
		if theirs and not others:
			delete.append(mail)
		elif theirs:
			take_off += [row.name for row in theirs]
			if all(row.status == "Sent" for row in others):
				finished.append(mail)
	return delete, take_off, finished


def _address(recipient) -> str:
	from email.utils import parseaddr

	return parseaddr(recipient or "")[1].strip().lower()


# --- A new site's settings --------------------------------------------------------------------

_LANGUAGE = re.compile(r"[A-Za-z]{2,3}(?:[-_][A-Za-z]{2,8})?")
_CURRENCY = re.compile(r"[A-Z]{3}")
# What a caller may say of a currency the site does not know: the Currency document's own fields.
CURRENCY_FIELDS = {
	"symbol": str,
	"symbol_on_right": int,
	"fraction": str,
	"fraction_units": int,
	"smallest_currency_fraction_value": (int, float),
	"number_format": str,
}


def set_up_site(
	language: str,
	country: str,
	timezone: str,
	currency: str,
	company_name: str | None = None,
	language_name: str | None = None,
	currency_details: dict | None = None,
) -> dict:
	"""A site's language, country, time zone and currency through the framework's setup wizard (which
	runs once, and here makes no user: it is given no address), LMS's default currency, and the
	company's name as the site's.

	language -- a code ("en"); one the site does not have is made with language_name, one switched off
	is switched on. currency -- a code ("EUR"); one the site does not have is made from
	currency_details (CURRENCY_FIELDS). country -- a Country of the framework's; timezone -- an IANA name.

	{"status": "applied", "language" and "currency": "present" | "enabled" | "created", "wizard":
	"completed" | "alreadyComplete", "differs": the values of an already complete site that are not the
	ones given ("language", "country", "timezone") -- they are left as they are --, "defaultCurrency" and
	"companyName": "set" | "unchanged" ("notGiven" without a name), "systemManagers": how many users hold
	the role, "onlyAdministratorIsSystemManager": for the caller to judge, "schedulerEnabled": whether the
	site's scheduler is on (a site closed by its config keys has it on, and paused)}.

	{"status": "refused", "reason": ...}, decided before the first write: invalidLanguage (no code, one
	the site has in other letter case, or the pseudo-language of the framework's translators),
	unknownLanguage (needs language_name), ambiguousLanguageName (the wizard finds a language by its
	name), unknownCountry, unknownTimezone, invalidCurrency, unknownCurrency (needs currency_details),
	invalidCurrencyDetails, invalidCompanyName (also a name that branding.py replaces), noCurrencyField (an LMS without the setting),
	currencyMismatch (the site was set up with another currency: "siteCurrency", "globalCurrency").

	The wizard also makes LMS's demo content (clean_demo removes it) and switches the site's scheduler
	on (System Settings.enable_scheduler): from the commit on, scheduled jobs run and queued mail may
	leave. A caller who does not want that yet closes the site first (maintenance_mode, pause_scheduler)
	and stops the jobs it does not want (stop_jobs). Does not commit; the wizard's own
	failure rolls the transaction back before it raises."""
	# As the wizard and the documents store them.
	language, country, timezone, currency, company_name, language_name = (
		value.strip() if isinstance(value, str) else value
		for value in (language, country, timezone, currency, company_name, language_name)
	)
	if isinstance(currency_details, dict):
		currency_details = {
			key: value.strip() if isinstance(value, str) else value for key, value in currency_details.items()
		}
	reason, facts = _setup_refusal(language, country, timezone, currency, company_name, language_name, currency_details)
	if reason:
		return _refused(reason, **facts)

	result = {"status": "applied"}
	with _as_administrator():
		result["language"] = _ensure_enabled("Language", language, {"language_code": language, "language_name": language_name})
		result["currency"] = _ensure_enabled("Currency", currency, {"currency_name": currency, **(currency_details or {})})
		if frappe.is_setup_complete():
			result["wizard"] = "alreadyComplete"
		else:
			_run_wizard(language, country, timezone, currency)
			result["wizard"] = "completed"
		wanted = {"language": language, "country": country, "timezone": timezone, "currency": currency}
		stored = _site_values()
		differs = sorted(name for name, value in wanted.items() if stored[name] != value)
		if differs and result["wizard"] == "completed":
			raise RuntimeError(f"the setup wizard did not store: {', '.join(differs)}")
		result["differs"] = differs
		result["defaultCurrency"] = _set_single("LMS Settings", "default_currency", currency)
		result["companyName"] = "notGiven"
		if company_name is not None:
			from sopho_lms import branding

			result["companyName"] = _set_single(*branding.SITE_NAME, company_name)
			# The rest of the site's names follow the company's, as after a migrate.
			branding.apply()
	managers = set(
		frappe.get_all("Has Role", filters={"role": "System Manager", "parenttype": "User"}, pluck="parent")
	)
	result["systemManagers"] = len(managers)
	result["onlyAdministratorIsSystemManager"] = managers == {"Administrator"}
	result["schedulerEnabled"] = list_jobs()["schedulerEnabled"]
	return result


def _setup_refusal(language, country, timezone, currency, company_name, language_name, currency_details) -> tuple:
	"""(the reason to refuse or None, facts): writes nothing, and locks the site's currency."""
	from zoneinfo import available_timezones

	from sopho_lms import branding, egress

	if not isinstance(language, str) or not _LANGUAGE.fullmatch(language) or language == egress.CROWDIN_LANGUAGE:
		return "invalidLanguage", {}
	# The database compares without regard to letter case.
	stored = frappe.db.get_value("Language", {"name": language}, ["name", "language_name"], as_dict=True)
	if stored and stored.name != language:
		return "invalidLanguage", {}
	name = stored.language_name if stored else None
	if not name:
		if not _is_name(language_name):
			return "unknownLanguage", {}
		name = language_name
	if set(frappe.get_all("Language", filters={"language_name": name}, pluck="name")) - {language}:
		return "ambiguousLanguageName", {}
	if not isinstance(country, str) or frappe.db.get_value("Country", {"name": country}, "name") != country:
		return "unknownCountry", {}
	if not isinstance(timezone, str) or timezone not in available_timezones():
		return "unknownTimezone", {}
	if not isinstance(currency, str) or not _CURRENCY.fullmatch(currency):
		return "invalidCurrency", {}
	if currency_details is not None and not _are_currency_details(currency_details):
		return "invalidCurrencyDetails", {}
	if not frappe.db.exists("Currency", currency) and not currency_details:
		return "unknownCurrency", {}
	if company_name is not None and (not _is_name(company_name) or branding._unnamed(company_name)):
		return "invalidCompanyName", {}
	if not frappe.get_meta("LMS Settings").has_field("default_currency"):
		return "noCurrencyField", {}
	if frappe.is_setup_complete():
		# The site's one currency is System Settings'; the global default counts only where one is set.
		# Read past the caller's own defaults, and locked: nobody changes it before LMS's is written.
		site = frappe.db.get_single_value("System Settings", "currency", cache=False, for_update=True) or None
		defaults = frappe.db.get_values(
			"DefaultValue", {"parent": "__default", "defkey": "currency"}, ["defvalue"], as_dict=True, for_update=True
		)
		everywhere = next((row.defvalue for row in defaults if row.defvalue and row.defvalue != currency), None)
		if site != currency or everywhere:
			return "currencyMismatch", {"siteCurrency": site, "globalCurrency": everywhere}
	return None, {}


def _is_name(value) -> bool:
	"""A name a page can show: one line of at most 140 characters, no markup."""
	return (
		isinstance(value, str)
		and 0 < len(value.strip()) <= 140
		and not any(ord(char) < 32 or ord(char) == 127 or char in "<>" for char in value)
	)


def _are_currency_details(details) -> bool:
	if not isinstance(details, dict) or not details.get("symbol") or set(details) - set(CURRENCY_FIELDS):
		return False
	for name, value in details.items():
		kind = CURRENCY_FIELDS[name]
		if kind is str:
			if not _is_name(value):
				return False
		elif isinstance(value, bool) or not isinstance(value, kind) or not 0 <= value <= (1 if name == "symbol_on_right" else 1_000_000):
			return False
	formats = (frappe.get_meta("Currency").get_field("number_format").options or "").split("\n")
	return "number_format" not in details or details["number_format"] in formats


def _ensure_enabled(doctype: str, name: str, values: dict) -> str:
	enabled = frappe.db.get_value(doctype, name, "enabled")
	if enabled is None:
		frappe.get_doc({"doctype": doctype, "enabled": 1, **values}).insert(ignore_permissions=True)
		return "created"
	if enabled:
		return "present"
	doc = frappe.get_doc(doctype, name)
	doc.enabled = 1
	doc.save(ignore_permissions=True)
	return "enabled"


def _run_wizard(language: str, country: str, timezone: str, currency: str):
	from frappe.desk.page.setup_wizard.setup_wizard import setup_complete

	setup_complete(
		{
			# The wizard takes a language's name and looks its code up.
			"language": frappe.db.get_value("Language", language, "language_name"),
			"country": country,
			"timezone": timezone,
			"currency": currency,
		}
	)
	# It answers "ok" as well when another run holds its lock.
	if not frappe.is_setup_complete():
		raise RuntimeError("the setup wizard did not complete")


def _site_values() -> dict:
	fields = {"language": "language", "country": "country", "timezone": "time_zone", "currency": "currency"}
	return {
		name: frappe.db.get_single_value("System Settings", field, cache=False) or None for name, field in fields.items()
	}


def _set_single(doctype: str, field: str, value: str) -> str:
	if frappe.db.get_single_value(doctype, field, cache=False) == value:
		return "unchanged"
	frappe.db.set_single_value(doctype, field, value)
	frappe.clear_cache(doctype=doctype)
	if frappe.db.get_single_value(doctype, field, cache=False) != value:
		raise RuntimeError(f"{doctype}.{field} did not keep its value")
	return "set"


# --- The scheduler ----------------------------------------------------------------------------


_METHOD = re.compile(r"\w+(?:\.\w+)*")


def stop_jobs(jobs: list) -> dict:
	"""The scheduled jobs of these methods stopped (Scheduled Job Type.stopped). The list is the
	caller's: this app names none. {"status": "stopped", "jobsStopped": the methods stopped now or
	before, "jobsAbsent": those the site has no job of, "changed": how many jobs were running} or
	{"status": "refused", "reason": "invalidJobs"} (not a list of method names; the answer repeats none)."""
	if not isinstance(jobs, list) or not all(
		isinstance(job, str) and len(job) <= 255 and _METHOD.fullmatch(job) for job in jobs
	):
		return _refused("invalidJobs")
	stopped, absent, changed = [], [], 0
	for method in dict.fromkeys(jobs):
		rows = frappe.get_all("Scheduled Job Type", filters={"method": method}, fields=["name", "stopped"])
		for row in rows:
			if not row.stopped:
				frappe.db.set_value("Scheduled Job Type", row.name, "stopped", 1)
				changed += 1
		(stopped if rows else absent).append(method)
	return {"status": "stopped", "jobsStopped": stopped, "jobsAbsent": absent, "changed": changed}


def list_jobs() -> dict:
	"""{"status": "ok", "running": the methods of the scheduled jobs that run, "stopped": of those
	that do not, "schedulerEnabled"}. Reads only."""
	from frappe.utils.scheduler import is_scheduler_disabled

	rows = frappe.get_all("Scheduled Job Type", fields=["method", "stopped"])
	return {
		"status": "ok",
		"running": sorted({row.method for row in rows if not row.stopped}),
		"stopped": sorted({row.method for row in rows if row.stopped}),
		"schedulerEnabled": not is_scheduler_disabled(verbose=False),
	}


def enable_scheduler() -> dict:
	"""{"status": "enabled" | "disabledByConfig", "changed"}: the site's scheduler switched on (System
	Settings.enable_scheduler). The site config's disable_scheduler wins over it: the site's operator
	removes that key."""
	from frappe.utils import scheduler

	changed = not frappe.db.get_single_value("System Settings", "enable_scheduler", cache=False)
	if changed:
		scheduler.enable_scheduler()
		frappe.clear_cache(doctype="System Settings")
	return {"status": "disabledByConfig" if scheduler.is_scheduler_disabled(verbose=False) else "enabled", "changed": changed}


# --- The background work before a suspension, and after it ------------------------------------

# The site config keys of a suspension; resume() reports the ones still there.
CLOSING_KEYS = ("maintenance_mode", "pause_scheduler", "allow_reads_during_maintenance")
MAX_WAIT_SECONDS = 3600
# "quiet" takes this many readings in a row, so far apart, that found no job of the site.
QUIET_READINGS = 3
READING_SECONDS = 1
# A job in rq's intermediate queue that no worker registers for so long is a dead worker's.
STARTING_SECONDS = 10
# What the readings may take past the caller's wait: a dead worker's job given up (STARTING_SECONDS),
# then the quiet ones, also where each reading is slow.
SETTLE_SECONDS = 30


def quiesce(wait_seconds: int = 0) -> dict:
	"""The site's queued jobs dropped, its running ones waited for (at most wait_seconds, and some
	SETTLE_SECONDS more for the readings themselves), and what is queued meanwhile dropped as well.

	{"status": "quiet": QUIET_READINGS readings in a row, READING_SECONDS apart, found no job of the site
	waiting, starting or running | "running": there were still some when the time was up, or new ones kept
	coming, "purged": jobs dropped, "purgedMethods": {method: how many of them} -- names of methods only,
	"unknown" for a job whose method cannot be read --, "running": jobs starting or running at the last reading,
	"closed": whether maintenance_mode and pause_scheduler are both on}; {"status": "refused", "reason":
	"invalidWait" | "notClosed"}. Without the two keys requests and the scheduler go on queueing, and what
	users queue would be dropped for as long as the call lasts: it is refused, with nothing dropped; where
	a key goes off during the wait, nothing more is dropped (the keys are read again before every drop) and
	the answer is "running" with "closed" false.

	A dropped job is lost, and nothing runs it later: a rename's follow-up (the old name left in other
	rows), a course's import, a mail's sending started by hand, a re-judging of results. Where the site
	is to be resumed, let the queue drain first (keys set, workers running, `bench --site <site>
	show-pending-jobs` empty) and call this for the rest; purgedMethods says what to do again. The scheduled
	jobs come again by themselves.

	A request or a tick of the scheduler that began before the keys were set may still queue a
	job when it ends: the readings catch what comes within them, not a request that takes minutes -- let
	those end, or stop the web workers. Writes nothing to the database and does not commit; a caller from
	Python that has written something commits before the call, or a running job may wait for its locks until
	the time is up."""
	if isinstance(wait_seconds, bool) or not isinstance(wait_seconds, int) or not 0 <= wait_seconds <= MAX_WAIT_SECONDS:
		return _refused("invalidWait", maximum=MAX_WAIT_SECONDS)
	if not _is_closed():
		return _refused("notClosed")
	site = frappe.local.site
	deadline = time.monotonic() + wait_seconds
	purged, first_seen, quiet, closed = Counter(), {}, 0, True
	while closed:
		# The queue first: a job taken from it meanwhile is then seen starting or running.
		dropped, waiting, opened = _drop_queued_jobs(site)
		running, starting = _taken_jobs(site)
		now = time.monotonic()
		first_seen = {job: first_seen.get(job, now) for job in starting}
		left = running | {job for job, since in first_seen.items() if now - since < STARTING_SECONDS}
		purged.update(dropped)
		quiet = 0 if waiting or left else quiet + 1
		if opened:
			# Also where the keys are on again by now: what users queued meanwhile is not to be dropped.
			closed = False
			break
		if quiet >= QUIET_READINGS or now >= deadline + SETTLE_SECONDS or (running and now >= deadline):
			break
		time.sleep(READING_SECONDS)
		closed = _is_closed()
	closed = closed and _is_closed()
	return {
		"status": "quiet" if closed and quiet >= QUIET_READINGS else "running",
		"purged": sum(purged.values()),
		"purgedMethods": dict(sorted(purged.items())),
		"running": len(left),
		"closed": closed,
	}


def _is_closed() -> bool:
	"""maintenance_mode and pause_scheduler are both on in the site's config, read from its files now."""
	config = frappe.get_site_config()
	return bool(config.get("maintenance_mode")) and bool(config.get("pause_scheduler"))


def _method_of(job) -> str:
	from frappe.utils.background_jobs import get_queue_args

	try:
		method = (get_queue_args(job) or {}).get("method")
	except Exception:
		method = None
	if callable(method):
		method = f"{getattr(method, '__module__', '')}.{getattr(method, '__qualname__', '')}"
	return method if isinstance(method, str) and len(method) <= 255 and _METHOD.fullmatch(method) else "unknown"


def _drop_queued_jobs(site: str) -> tuple[Counter, bool, bool]:
	"""The site's waiting jobs dropped: (method -> how many, whether any was seen waiting -- also one that a
	worker took first, which no registry may name yet --, whether the site was found open before a drop:
	nothing more is dropped then)."""
	from frappe.utils.background_jobs import get_queue, get_queue_list
	from rq.job import Job

	dropped, waiting = Counter(), False
	for name in get_queue_list():
		queue = get_queue(name)
		# The framework makes every job's id of the site's name (create_job_id): only these are read.
		ids = [job_id for job_id in queue.get_job_ids() if job_id.startswith(f"{site}||")]
		for job_id, job in zip(ids, Job.fetch_many(ids, connection=queue.connection, serializer=queue.serializer), strict=False):
			if job is None:
				# An id whose record is gone: nothing would run.
				queue.remove(job_id)
				continue
			waiting = True
			# Read before every drop: a long queue takes its time, and the site may be opened meanwhile.
			if not _is_closed():
				return dropped, waiting, True
			# Out of the queue first: a job that is no longer in it was taken by a worker, which reads its record.
			if queue.remove(job):
				dropped[_method_of(job)] += 1
				job.delete()
	return dropped, waiting, False


def _taken_jobs(site: str) -> tuple[set, set]:
	"""(running, starting): the ids of the site's jobs that the bench's workers have taken.

	rq 2.6.1 takes a job in steps. A worker of one queue moves its id into the queue's intermediate queue
	(BLMOVE), a worker of several just pops it (BLPOP); then it registers the job in the StartedJobRegistry
	and forks; the fork sets the worker's current job and takes the id out of the intermediate queue. So
	"current" alone misses a job that is starting, and between the pop and the registration, some
	milliseconds, the job is nowhere: that is what the readings in a row are for (quiesce). The framework's
	`bench ready-for-migration` reads the queue and the registry, three times a second apart, for the same reason.

	What a dead worker leaves ends by itself. A registry entry counts until its time runs out: the worker
	extends it every 30 seconds by 90 at most (one that does not fork: once, by the job's timeout and a minute). rq
	cleans the expired up only when somebody asks it to; here they are not counted, and nothing is cleaned. The worker's own
	record, with its current job, expires alike. An entry of the intermediate queue has no time (rq's
	workers clean it up every ten minutes at best): those in no registry are "starting", for the caller to give up on."""
	from frappe.utils.background_jobs import get_queue, get_queue_list, get_workers

	running, starting = set(), set()
	for name in get_queue_list():
		queue = get_queue(name)
		# In the order a job takes; the ids only, as a job's record may be gone.
		starting.update(queue.intermediate_queue.get_job_ids())
		registry = queue.started_job_registry
		running.update(registry.parse_job_id(entry) for entry in registry.connection.zrangebyscore(registry.key, time.time(), "+inf"))
		running.update(worker.get_current_job_id() or "" for worker in get_workers(queue))
	# The framework makes every job's id of the site's name (create_job_id).
	running, starting = ({job for job in jobs if job.startswith(f"{site}||")} for jobs in (running, starting))
	return running, starting - running


def resume() -> dict:
	"""After a suspension, once its keys are out of the site's config or off: the scheduler switched on.
	{"status": "resumed" | "closed", "schedulerEnabled", "suspensionKeys": those of CLOSING_KEYS the config
	still names, whatever their value}: "closed" while maintenance_mode or pause_scheduler is on, as the
	framework reads them (`bench set-maintenance-mode off` and `bench scheduler resume` leave the keys there,
	off). "schedulerEnabled" is false on a site that is open and whose config has disable_scheduler."""
	enabled = enable_scheduler()["status"] == "enabled"
	config = frappe.get_site_config()
	left = sorted(key for key in CLOSING_KEYS if key in config)
	closed = any(config.get(key) for key in ("maintenance_mode", "pause_scheduler"))
	return {"status": "closed" if closed else "resumed", "schedulerEnabled": enabled, "suspensionKeys": left}


# --- After a restore, after an update ---------------------------------------------------------


def after_restore(files_copied_unix: int = 0) -> dict:
	"""A site whose database, files and encryption_key were restored, checked, and the settings an
	older copy may bring back applied again.

	files_copied_unix -- when the files were copied (UTC, seconds; 0: not asked).

	{"status": "checked", "encryptionKey": "present" | "missing" (the site's config has none: no
	secret is read then, for the framework would write a new key into the config, and the old secrets
	would stay lost behind it), "passwordsStored": how many secrets the site stores, "passwordsChecked": how
	many of them were read (all, or none without the key), "passwordsUnreadable": how many could not be decrypted with the site's
	encryption_key, "passwordsReadable": whether all are (false without the key, null when the site stores none), "filesAfterCopy":
	attachments the database names that were made after the files' copy (null when not asked), "uploads":
	factory.apply_uploads()'s answer, or {"status": "failed", "error"}, "patchesPending" and
	"patchesPendingByApp" (_pending_patches: more than 0 -- the database is older than the code: migrate),
	"info": factory.info(), or {"error"}}; {"status": "refused", "reason": "invalidFilesCopied"}.

	An app beside this one restores itself: a connector's keys and registration are its own
	(info's connector.connectors names the installed ones). Its own command runs after this one, and
	`info` once more after it: the card counts the connector's problems. Does not commit."""
	from sopho_lms import factory

	if (
		isinstance(files_copied_unix, bool)
		or not isinstance(files_copied_unix, int)
		or not 0 <= files_copied_unix < 100_000_000_000
	):
		return _refused("invalidFilesCopied")
	has_key = bool(frappe.get_site_config().get("encryption_key"))
	stored, unreadable = _read_passwords(has_key)
	uploads, error = _reported(factory.apply_uploads)
	return {
		"status": "checked",
		"encryptionKey": "present" if has_key else "missing",
		"passwordsStored": stored,
		"passwordsChecked": stored if has_key else 0,
		"passwordsUnreadable": unreadable,
		"passwordsReadable": has_key and unreadable == 0 if stored else None,
		"filesAfterCopy": _files_after(files_copied_unix) if files_copied_unix else None,
		"uploads": uploads if error is None else {"status": "failed", "error": error},
		**_pending_patches(),
		"info": _card(),
	}


def _read_passwords(has_key: bool) -> tuple[int, int]:
	from frappe.utils.password import get_decrypted_password

	rows = frappe.db.sql(
		"select doctype, name, fieldname from `__Auth` where encrypted = 1 order by doctype, name, fieldname"
	)
	if not has_key:
		return len(rows), 0
	unreadable = 0
	# A failed read leaves a message for the desk: it is no message of this call's.
	messages = list(frappe.local.message_log or [])
	try:
		for doctype, name, fieldname in rows:
			try:
				if get_decrypted_password(doctype, name, fieldname, raise_exception=True) is None:
					unreadable += 1
			except Exception:
				unreadable += 1
	finally:
		frappe.local.message_log = messages
	return len(rows), unreadable


def _files_after(copied_unix: int) -> int:
	from frappe.utils import convert_utc_to_system_timezone

	# File.creation is in the site's time zone, without one.
	copied = convert_utc_to_system_timezone(datetime.fromtimestamp(copied_unix, timezone.utc).replace(tzinfo=None))
	return frappe.db.count("File", {"creation": (">", copied.replace(tzinfo=None)), "is_folder": 0})


def _pending_patches() -> dict:
	"""{"patchesPending": how many patches of the installed apps have not run on this site, null when that
	cannot be told for one of them, "patchesPendingByApp": {app: how many, or null}}. As the framework's migrate
	counts: a skipped patch has not run, and a "finally:" one is logged without that word."""

	def executed():
		return set(frappe.get_all("Patch Log", filters={"skipped": 0}, pluck="patch"))

	def pending(app, done) -> int:
		from frappe.modules.patch_handler import get_patches_from_app

		# get_app_path raises for an app that is not on the bench. A file that is not there is an empty
		# one, as to the framework; one that cannot be read is not (the framework would take it for empty).
		with contextlib.suppress(FileNotFoundError):
			with open(frappe.get_app_path(app, "patches.txt"), encoding="utf-8") as listed:
				listed.read()
		return len({patch for patch in get_patches_from_app(app) if patch and not {patch, patch.replace("finally:", "")} & done})

	done, error = _reported(executed)
	apps, unknown = _reported(frappe.get_installed_apps)
	by_app = {}
	for app in sorted(apps or ()):
		by_app[app] = None if error else _reported(lambda app=app: pending(app, done))[0]
	known = not error and not unknown and None not in by_app.values()
	return {"patchesPending": sum(by_app.values()) if known else None, "patchesPendingByApp": by_app}


def after_update(jobs: list | None = None) -> dict:
	"""A site after its bench got new code and was migrated: the site's cache cleared (a worker of the
	old code may have filled it meanwhile), the caller's jobs stopped again (an update may bring one
	back), and what the site is now.

	{"status": "checked", "cacheCleared", "jobsStopped", "jobsAbsent" (stop_jobs), "jobsRunning": the
	methods that run -- a new one the caller has not judged is among them --, "apps": the installed apps,
	"patchesPending" and "patchesPendingByApp" (_pending_patches: more than 0 -- the migrate did not
	run or did not finish), "info": factory.info(), or {"error"}}; {"status": "refused", "reason": "invalidJobs"}. Does not commit."""
	stopped = stop_jobs([] if jobs is None else jobs)
	if stopped["status"] == "refused":
		return stopped
	try:
		frappe.clear_cache()
		cleared = True
	except Exception:
		cleared = False
	return {
		"status": "checked",
		"cacheCleared": cleared,
		"jobsStopped": stopped["jobsStopped"],
		"jobsAbsent": stopped["jobsAbsent"],
		"jobsRunning": list_jobs()["running"],
		"apps": sorted(frappe.get_installed_apps()),
		**_pending_patches(),
		"info": _card(),
	}
