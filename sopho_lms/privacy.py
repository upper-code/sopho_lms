# SPDX-FileCopyrightText: 2026 Egor Surov
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The site's privacy subjects and the privacy functions the site's operator runs (capability
privacy.v1; docs/privacy.md).

The subject (`Sopho Subject`) is the site's pseudonymous id of a person: a uuid4, made with the user
(User.after_insert; the patch subjects_for_existing_users for the users from before; never for Administrator or
Guest), written as the canonical string (lower case, hyphens), never reused and never changed for its user -- also
not by a rename (the user is a Link; a merge of a user with a subject into another is refused). It is what the
operator and their system of record address a person of the site by, and the id a connector hands its tool (the LTI
connector uses it as its `sub`; connector.subject_for / subject_user). Flags:
- restricted: no launch, no result, no Deep Linking in the person's name; their user is disabled
  and cannot be enabled again (restrict_subject; the operator runs it on the company's request);
- retired: the user is gone -- deleted, or erased (erase_subject); the row is the tombstone: the
  subject, the flags, the erase profile, two timestamps -- no user, no name, nothing else.
A disabled user (whoever disabled them) has their sessions dropped and is treated as restricted at
the boundary while disabled (subject_user answers "disabled", launch_context "unknown_user").

The operator's functions (factory.py calls these, the operator runs them through commands.py; the
report of each is JSON without personal data, but export_subject's answer, which is the export):
- subject_of(email) -- the subject of the user with that address (read-only);
- restrict_subject(sub) -- the flag, the user disabled, their sessions dropped, their API key and
  OAuth tokens revoked;
- erase_subject(sub, profile) -- erase profile `profile` (PROFILES; 1 is the only one); a subject
  erased already answers alreadyErased with the profile it was erased under;
- export_subject(sub) -- everything the site holds about the person;
- apply_markers(markers | path) -- the markers file of the operator's system of record
  (sopho.lms-site-privacy-markers.v1)
  after a restore: each restriction and erasure again, idempotent, an unknown subject skipped;
- sweep_orphan_files(dry_run) -- files at the top of the files folders no File row names (after a
  restore of a newer files backup next to an older database, or an erasure the database rolled
  back);
- export_company(directory) -- the company's data, written into a directory.

Erase profile 1 (PROFILE_1, erase_profile_1) -- frozen once released: a change of what it erases
is a new profile next to it, never a change of profile 1, so that a marker of profile 1 replayed
after a restore erases what it erased the first time (a later LMS that adds a learner doctype is
reported by check() until it is classified -- and a new profile decides what to do with it):
1. the person's learning data (LEARNING: their enrolments, progress, submissions, certificates,
   results of sopho_lms, reviews, discussion posts, notes, payments -- a paid one archived first,
   cut to what bookkeeping needs and linked to the subject only (Sopho Archived Payment,
   archive_payments) --, their addresses -- but a common one other people's payments use, which
   only loses the person (_keep_shared_addresses) --, their instructor and author
   rows, ...), rows that depend on it (DEPENDENT), and every app's `user_data_fields` rows of
   the user (Frappe's own list, sopho_lms's and a connector's -- the extension point a connector
   uses for its own personal rows), with their child rows, attachments (the files on disk too),
   versions, comments, communications, shares, assignments, follows, notifications and global
   search entries; links of other rows to the deleted rows are cleared; LMS's course exports
   (ZIPs) that name the person;
2. Frappe's personal tables (FRAPPE_PERSONAL: sessions, logs, notifications, contacts and
   addresses, mails, tokens, settings, requests, ...) and the free-text logs that mention the
   person's e-mail (FRAPPE_TEXT: error logs, deleted documents, versions, comments, mails);
3. the User, deleted (Frappe's and every app's User.on_trash run: a connector drops its own rows
   there), without a Deleted Document -- nor one of what an on_trash deletes (their Notification
   Settings go raw first; a Deleted Document naming them made there is deleted);
4. what is left anywhere in the database but the site's metadata: every field a kept row fetched
   from the person (fetch_from through a link to their User or to one of their deleted rows) made
   ERASED (or cleared), links to the user cleared (every Link to User and every e-mail field),
   `owner` / `modified_by` rewritten to ERASED, rows named by the user's name or e-mail deleted,
   the e-mail (current, and former ones nobody else holds now) replaced by ERASED in every text
   column, and a column equal to it too (a setting equal to it is cleared). Their full name and
   username are not searched for elsewhere (a namesake, a course titled so, a field named so
   stay);
5. the subject's row kept as the tombstone (retired, erased_profile = 1, the user cleared);
6. what waits in the site's Redis that names the person or a deleted row -- the global search's
   queue, the deferred inserts, the rate limits' keys, the Recorder's requests and the Monitor's
   transactions (purge_site_queues; the operator's command writes the queues into the database
   first, flush_site_queues) -- and the bench's job records of this site that name the person, with
   their results, and the person taken out of a mailing waiting to run (purge_job_records): in the erasure and
   again after the commit; what runs meanwhile expires at the RQ terms the report names,
   job_record_terms; after the commit the site's caches cleared and its SQLite search indexes
   dropped and rebuilt.
Content other people own stays: courses, lessons, a batch -- an instructor's name goes from them
(their instructor rows deleted, `owner` rewritten), the content does not.
"""

import contextlib
import json
import os
import re
import shutil
import stat
import unicodedata
import uuid
import zlib
from urllib.parse import quote

import frappe
from frappe.utils import cint, now_datetime

from sopho_lms import erased_files

SUBJECT = "Sopho Subject"
CAPABILITY = "privacy.v1"
REPORT_FORMAT = "sopho.lms-privacy-report.v1"
EXPORT_FORMAT = "sopho.lms-subject-export.v1"
COMPANY_EXPORT_FORMAT = "sopho.lms-company-export.v1"
MARKERS_FORMAT = "sopho.lms-site-privacy-markers.v1"
# What owner / modified_by and every trace of an erased person's name or e-mail becomes: not an
# e-mail, so no user can ever be named so (a User's name is its e-mail).
ERASED = "erased-subject"
PROFILE_1 = 1
SAVEPOINT = "sopho_privacy"

# --- Profile 1: what is the person's own data -------------------------------------------------

# The person's learning data, deleted with everything attached to it: doctype -> the field naming
# the person. LMS 16.6.0 and sopho_lms. A doctype of LMS or sopho_lms with a link to User that is
# in neither this map nor CLEARED is reported by check().
LEARNING = {
	"LMS Enrollment": "member",
	"LMS Batch Enrollment": "member",
	"LMS Course Progress": "member",
	"LMS Quiz Submission": "member",
	"LMS Assignment Submission": "member",
	"LMS Programming Exercise Submission": "member",
	"LMS Certificate": "member",
	"LMS Certificate Request": "member",
	"LMS Certificate Evaluation": "member",
	"LMS Badge Assignment": "member",
	"LMS Batch Feedback": "member",
	"LMS Course Interest": "user",
	"LMS Lesson Note": "member",
	"LMS Live Class Participant": "member",
	"LMS Payment": "member",
	"LMS Video Watch Duration": "member",
	"LMS Job Application": "user",
	"LMS Zoom Settings": "member",
	"LMS Google Meet Settings": "member",
	"LMS Course Mentor Mapping": "mentor",
	"Course Evaluator": "evaluator",
	"Course Instructor": "instructor",
	"LMS Content Author": "author",
	"LMS Program Member": "member",
	"Sopho External Result": "member",
	"Sopho Completion Mark": "member",
	# Written by the person, named by its owner.
	"LMS Course Review": "owner",
	"Discussion Topic": "owner",
	"Discussion Reply": "owner",
}
# Rows that belong to a learning row: doctype -> (its link field, the learning doctype).
DEPENDENT = {
	"LMS Quiz Violation Log": ("quiz_submission", "LMS Quiz Submission"),
}
# Links to User in LMS's and sopho_lms's doctypes that name the person in someone else's row (an
# evaluator, a host): cleared, the row stays. Reviewed for LMS 16.6.0.
CLEARED = {
	("LMS Assignment Submission", "evaluator"),
	("LMS Certificate Evaluation", "evaluator"),
	("LMS Certificate Request", "evaluator"),
	("LMS Live Class", "host"),
	("Job Opportunity", "company_email_address"),
	# The subject's own row: cleared by the erasure itself (the tombstone).
	(SUBJECT, "user"),
}
# Links between LMS's doctypes to a LEARNING doctype that are cleared when the row is deleted
# (the row holding the link is someone else's: a batch's zoom account, a certificate's evaluator,
# an enrolment's payment of a deleted enrolment ...). Anything else linking to a LEARNING doctype
# from LMS or sopho_lms is reported by check().
LINKS_CLEARED = {
	("LMS Batch", "zoom_account"),
	("LMS Batch", "google_meet_account"),
	("LMS Live Class", "zoom_account"),
	("LMS Live Class", "google_meet_account"),
	("LMS Batch Enrollment", "payment"),
	("LMS Enrollment", "payment"),
	("LMS Enrollment", "certificate"),
	("LMS Certificate", "evaluator"),
	("LMS Course", "evaluator"),
	("Batch Course", "evaluator"),
}
# Frappe's tables of the person: doctype -> the fields naming the user or the e-mail (equal).
# A doctype this Frappe does not have is skipped.
FRAPPE_PERSONAL = {
	"Access Log": ("user", "owner"),
	"Activity Log": ("user", "owner"),
	"API Request Log": ("user",),
	"Route History": ("user",),
	"Notification Log": ("for_user", "from_user"),
	"ToDo": ("allocated_to",),
	"DocShare": ("user",),
	"User Permission": ("user",),
	"Document Follow": ("user",),
	"List Filter": ("for_user",),
	"Dashboard Settings": ("user",),
	"Desktop Layout": ("user",),
	"Custom Sidebar": ("user",),
	"Dock": ("user",),
	"Workspace Sidebar": ("for_user",),
	"Workspace": ("for_user",),
	"Note Seen By": ("user",),
	"OAuth Authorization Code": ("user",),
	"OAuth Bearer Token": ("user",),
	"Token Cache": ("user",),
	"User Group Member": ("user",),
	"User Invitation": ("user", "email"),
	"Contact": ("user", "email_id"),
	"Contact Email": ("email_id",),
	"Address": ("email_id",),
	"Communication": ("user", "sender"),
	"Email Queue Recipient": ("recipient",),
	"Email Group Member": ("email",),
	"Email Unsubscribe": ("email",),
	"Event Participants": ("email",),
	"Reminder": ("user",),
	"Google Calendar": ("user",),
	"Webhook Request Log": ("user",),
	"Personal Data Download Request": ("user",),
	"Personal Data Deletion Request": ("email",),
	"Comment": ("comment_email", "owner"),
	"Studio AI Session": ("user",),
	"Flow Agent Memory": ("user",),
	"Permission Inspector": ("user",),
	"Log Setting User": ("user",),
	"Assignment Rule User": ("user",),
	"Auto Repeat User": ("user",),
	"Workflow Action": ("user",),
}
# Frappe's free-text tables: a row whose text mentions the person's e-mail (or user name) is
# deleted -- a log, a mail, a version, a comment about them.
FRAPPE_TEXT = {
	"Communication": ("recipients", "cc", "bcc", "sender", "content", "subject", "text_content"),
	"Email Queue": ("sender", "message", "error", "show_as_cc"),
	# metadata: the request's or the job's -- the session's user, the form (a checkout's billing name,
	# address, phone), a job's arguments (Frappe 16's get_error_metadata).
	"Error Log": ("error", "method", "metadata"),
	"Deleted Document": ("data",),
	"Version": ("data", "docname"),
	"Comment": ("content", "comment_by", "subject"),
	"Unhandled Email": ("raw",),
	"Activity Log": ("subject", "content"),
	"Notification Log": ("subject", "email_content", "title", "description", "email_header"),
	"Scheduled Job Log": ("details", "debug_log"),
	# A payment's request to the gateway (LMS's payments: the payer's e-mail and name in its data).
	"Integration Request": ("data", "output", "error", "request_description", "url"),
}
# The trail of a deleted row elsewhere: (doctype, field of the doctype, field of the name).
TRAIL = (
	("Version", "ref_doctype", "docname"),
	("Comment", "reference_doctype", "reference_name"),
	("Communication", "reference_doctype", "reference_name"),
	("DocShare", "share_doctype", "share_name"),
	("ToDo", "reference_type", "reference_name"),
	("Document Follow", "ref_doctype", "ref_docname"),
	("Notification Log", "document_type", "document_name"),
	("Activity Log", "reference_doctype", "reference_name"),
	# A gateway's request about a deleted row (Payments' reference to the document paid for).
	("Integration Request", "reference_doctype", "reference_docname"),
)
# Trail rows that are documents of their own (attachments, child rows): deleted as such.
TRAIL_DOCUMENTS = {"Communication", "Integration Request"}
# The site's metadata: never rewritten or deleted by the generic steps.
METADATA_TABLES = {
	"tabDocType", "tabDocField", "tabDocPerm", "tabCustom Field", "tabCustom DocPerm", "tabProperty Setter",
	"tabDocType Link", "tabDocType Action", "tabDocType State", "tabModule Def", "tabRole", "tabPatch Log",
	"tabInstalled Application", "tabPrint Format", "tabReport", "tabPage", "tabWorkspace Link", "tabTranslation",
}
# Columns never rewritten by the generic steps: the row's identity and structure.
STRUCTURE_COLUMNS = {"name", "parent", "parenttype", "parentfield", "doctype", "idx", "docstatus"}
TEXT_TYPES = ("char", "varchar", "tinytext", "text", "mediumtext", "longtext", "json")
CHUNK = 500
# Released erase profiles: every one is kept (a marker of profile 1 runs profile 1 for good).
# Profile 1 is released (docs/privacy.md): frozen --
# its lists are pinned by profile_digest, and a change of what it erases is a new profile.
PROFILES = (PROFILE_1,)
# What privacy.v1 still lacks on this version (factory.info()["privacyOpen"]): a site with any takes
# no real data. Profile 1 is released, and the second part (the public surfaces closed by default,
# Log Settings, Deleted Document's cleanup, the "request to the company" page) is done: public_access.py,
# retention.py, privacy_requests.py -- their checks are part of check(). Nothing is left open. An item added
# here later is a name the readiness card shows; the profile's digest does not depend on it.
OPEN = ()

# --- Profile 1: a paid payment kept for bookkeeping ---------------------------------------------

# A paid LMS Payment of the person is not kept as LMS's row: before the row goes (with its trail --
# versions, comments, activity, the global search, which hold the old billing name and address) its
# bookkeeping minimum is copied into this app's own doctype, linked to the subject (the tombstone)
# and to nothing that names the person. Paid: LMS marked it received (payment_received) with a
# total above zero, or the gateway took the money and LMS did not mark it (PAYMENT_GATEWAY_TAKEN: a
# check that refused it, a callback that failed or had not come yet) -- kept with its real
# payment_received and paid_by_gateway, for the company to reconcile or refund. An unpaid one (a
# checkout left unfinished) and a free one (a total of 0: a whole-price coupon, LMS marks it received
# without any money) are no bookkeeping record and go as before. LMS 16.6.0's invoice: none --
# neither LMS nor Payments issues one, so no buyer's details are kept (docs/privacy.md).
ARCHIVE = "Sopho Archived Payment"
ARCHIVE_ROLE = "Sopho Payment Archive"
# Sopho Archived Payment's field -> the LMS Payment field it is copied from (LMS 16.6.0).
PAYMENT_KEPT = {
	"payment": "name",
	"currency": "currency",
	"amount": "amount",
	"original_amount": "original_amount",
	"discount_amount": "discount_amount",
	"amount_with_gst": "amount_with_gst",
	"payment_for_document_type": "payment_for_document_type",
	"payment_for_document": "payment_for_document",
	"payment_for_certificate": "payment_for_certificate",
	"coupon": "coupon",
	"order_id": "order_id",
	"payment_id": "payment_id",
	"payment_received": "payment_received",
}
# The archive's own fields beside PAYMENT_KEPT (payment_archive_problems checks the doctype has them).
ARCHIVE_FIELDS = ("subject", "payment_date", "payment_year", "retain_until", "paid_by_gateway")
# What goes with LMS's row, for the record (profile_digest pins it): the person and their billing
# details, the marketing source, the consent, and the coupon's code (the company's coupon stays by
# its id; a code may be a person's name).
PAYMENT_ERASED = ("member", "billing_name", "address", "gstin", "pan", "source", "member_consent", "coupon_code")
# The gateway's requests that say it took the money for a payment LMS did not mark received: LMS's
# own reading of a completed request (lms.lms.utils.get_completed_request -- the member's request
# for the document, its data naming the payment), Completed or Authorized (Razorpay's authorized
# payment is captured later).
PAYMENT_GATEWAY_TAKEN = ("Authorized", "Completed")
# The rule (archive_payments), pinned by profile_digest with the lists: its description and the
# fields it reads -- the total (the first of PAYMENT_TOTAL that is not zero) and the paid flag.
PAYMENT_ARCHIVED = "(amount_with_gst or amount) > 0 and (payment_received or a gateway request taken)"
PAYMENT_TOTAL = ("amount_with_gst", "amount")
PAYMENT_RECEIVED = "payment_received"
# Kept until 31 December of the payment's year plus this many years (Georgia's law on accounting,
# the longest term; retain_until), then deleted by expire_archived_payments. The company may shorten
# it: the site's own config key PAYMENT_RETENTION_KEY (1-6 years, or PAYMENT_RETENTION_NONE to keep
# none), set by the operator at its instruction; the shorter term is applied by the daily clean-up
# from payment_year, so a term lengthened again counts from the row's year (retain_until stays the
# legal longest).
PAYMENT_RETENTION_YEARS = 6
PAYMENT_RETENTION_KEY = "sopho_lms_payment_retention_years"
PAYMENT_RETENTION_NONE = "none"


class PrivacyFault(Exception):
	"""The database is not one the generic steps were written for (MariaDB)."""


# --- Subjects ---------------------------------------------------------------------------------


def canonical(subject) -> str | None:
	"""The canonical string of a subject (a uuid: lower case, hyphens) or None when it is none. Any
	spelling of the same uuid is accepted (upper case, braces, no hyphens, a urn)."""
	if not isinstance(subject, str) or not subject or len(subject) > 64:
		return None
	try:
		return str(uuid.UUID(subject.strip()))
	except ValueError:
		return None


def subject_row(subject, for_update: bool = False):
	sub = canonical(subject)
	if not sub:
		return None
	return frappe.db.get_value(
		SUBJECT,
		sub,
		["name", "user", "restricted", "retired", "erased_profile", "former_names"],
		as_dict=True,
		for_update=for_update,
	)


def is_restricted(user, for_update: bool = False) -> bool:
	"""The user's subject is restricted (restrict_subject). for_update: a locking read, after the
	User row's lock (the order of every writer in a member's name: User, then the subject)."""
	if not isinstance(user, str) or not user:
		return False
	return bool(frappe.db.get_value(SUBJECT, {"user": user, "restricted": 1}, "name", for_update=for_update))


def subject_for(user) -> dict:
	"""The user's subject (connector.subject_for): made with the user (make_subject_of_new_user,
	and the patch subjects_for_existing_users for the users from before), or here on first use when
	a user came in past the ORM. {"status": "ok", "subject"} or {"status": "unknown_user"} (no such
	user, Guest, Administrator, a disabled user) | {"status": "restricted"}."""
	if not isinstance(user, str) or not user or user in frappe.STANDARD_USERS:
		return {"status": "unknown_user"}
	enabled = frappe.db.get_value("User", user, "enabled")
	if enabled is None:
		return {"status": "unknown_user"}
	row = frappe.db.get_value(SUBJECT, {"user": user}, ["name", "restricted"], as_dict=True)
	if row and row.restricted:
		return {"status": "restricted"}
	if not cint(enabled):
		return {"status": "unknown_user"}
	if row:
		return {"status": "ok", "subject": row.name}
	row = _make_subject(user)
	return {"status": "restricted"} if row.restricted else {"status": "ok", "subject": row.name}


def _make_subject(user: str):
	"""Make the user's subject (a new uuid4), or read the one another transaction made in the
	meantime (the user is unique): {name, restricted}."""
	subject = str(uuid.uuid4())
	frappe.db.savepoint("sopho_subject")
	try:
		frappe.flags.sopho_subject_write = True
		try:
			frappe.get_doc({"doctype": SUBJECT, "subject": subject, "user": user}).insert(ignore_permissions=True)
		finally:
			frappe.flags.sopho_subject_write = False
	except (frappe.DuplicateEntryError, frappe.UniqueValidationError):
		# Another request made the user's subject in the meantime; a locking read sees its committed
		# row, which a plain read of this transaction's snapshot may not.
		frappe.db.rollback(save_point="sopho_subject")
		row = frappe.db.get_value(SUBJECT, {"user": user}, ["name", "restricted"], as_dict=True, for_update=True)
		if not row:
			raise
		return row
	frappe.db.release_savepoint("sopho_subject")
	# Made in the person's own session, the row would carry their name in owner and modified_by --
	# the tombstone must not.
	_anonymous_row(subject)
	return frappe._dict(name=subject, restricted=0)


def ensure_subject(user: str) -> str | None:
	"""The user's subject, made when it has none (whether the user is enabled or not): what
	the operator's system of record addresses the person by from the user's creation on -- also a person who never
	launched anything, and in a backup taken before their first launch. None for a standard user
	(Administrator, Guest) or no such user."""
	if not isinstance(user, str) or not user or user in frappe.STANDARD_USERS:
		return None
	if not frappe.db.exists("User", user):
		return None
	name = frappe.db.get_value(SUBJECT, {"user": user}, "name")
	return name or _make_subject(user).name


def subject_of(email) -> dict:
	"""The subject of the site's user with this e-mail (the user's name or e-mail, any case) -- for the operator,
	who knows a person by their address (a request names the address; the site's sub is what the privacy functions
	take). Read-only. The report holds the subject and its flags, never the address or the user's name. Statuses:
	found, unknownUser (no such user, a standard user), noSubject (a user without one: inserted past the ORM before
	the patch subjects_for_existing_users ran -- running ensure_subjects makes it), invalidEmail."""
	report = _report("subjectOf", None)
	if not isinstance(email, str) or "@" not in email or len(email) > 320:
		return {**report, "status": "invalidEmail"}
	value = email.strip().lower()
	rows = frappe.db.sql(
		"select `name` from `tabUser` where lower(`name`) = %s or lower(`email`) = %s", (value, value)
	)
	users = sorted({row[0] for row in rows} - set(frappe.STANDARD_USERS))
	if len(users) != 1:
		return {**report, "status": "unknownUser" if not users else "ambiguousUser"}
	row = frappe.db.get_value(SUBJECT, {"user": users[0]}, ["name", "restricted", "retired"], as_dict=True)
	if not row:
		return {**report, "status": "noSubject"}
	return {
		**report,
		"status": "found",
		"subject": row.name,
		"restricted": bool(row.restricted),
		"enabled": bool(cint(frappe.db.get_value("User", users[0], "enabled"))),
	}


def ensure_subjects() -> int:
	"""Every user's subject (the patch subjects_for_existing_users; safe to run again): how many
	were made."""
	made = 0
	for user in frappe.get_all("User", filters={"name": ("not in", frappe.STANDARD_USERS)}, pluck="name", order_by="creation asc"):
		if not frappe.db.get_value(SUBJECT, {"user": user}, "name"):
			_make_subject(user)
			made += 1
	return made


def subject_user(subject) -> dict:
	"""The user of a subject (connector.subject_user). {"status": "ok", "user"} or {"status":
	"unknown_subject"} (not a uuid, not known, retired) | "restricted" | "disabled"."""
	row = subject_row(subject)
	if not row or row.retired or not row.user:
		return {"status": "unknown_subject"}
	if row.restricted:
		return {"status": "restricted"}
	enabled = frappe.db.get_value("User", row.user, "enabled")
	if enabled is None:
		return {"status": "unknown_subject"}
	if not cint(enabled):
		return {"status": "disabled"}
	return {"status": "ok", "user": row.user}


# --- User events ------------------------------------------------------------------------------


def keep_restricted_users_disabled(doc, method=None):
	"""User.before_validate: a user whose subject is restricted stays disabled -- whoever saves."""
	if cint(doc.enabled) and not doc.is_new() and is_restricted(doc.name):
		frappe.throw(
			"This user's data is restricted on the company's request and the user cannot be enabled.",
			frappe.PermissionError,
		)


def refuse_restricted_login(login_manager):
	"""on_login: a restricted user does not sign in, also when enabled again past the save above (a
	plain write) -- before Frappe makes the session."""
	if is_restricted(getattr(login_manager, "user", None)):
		frappe.throw("This user's data is restricted on the company's request.", frappe.AuthenticationError)


def drop_sessions_of_disabled_users(doc, method=None):
	"""User.on_update: a user disabled has every session dropped at once, whoever disabled them --
	Frappe logs them out only inside a web request (its login manager), not in a job, an import or
	bench execute."""
	if not cint(doc.enabled) and doc.has_value_changed("enabled"):
		drop_sessions(doc.name)


def make_subject_of_new_user(doc, method=None):
	"""User.after_insert: every user gets their subject with the user (but Administrator and
	Guest), in the same transaction -- what the operator's system of record addresses the person by, also before
	their first launch and in a backup taken before it."""
	ensure_subject(doc.name)


def merge_subjects(doc, method=None, old_name=None, new_name=None, merge=False, *args):
	"""User.before_rename: a merge of two users (Frappe's rename with merge: the merged user's rows
	move to the other user, then the merged user is gone) is refused when the merged user has a
	subject -- every user made through the ORM has one. The operator's system of record may know the person by both
	subjects; a marker names one of them, and a replay after a restore from before the merge would
	leave the merged user unerased (the marker names the subject that stayed). The company deletes
	the duplicate account instead (erase_subject of its subject, docs/privacy.md). A merged user without a
	subject (inserted past the ORM, never handed out) is merged: the user that stays remembers its
	addresses (former_names), which an erasure of the person looks for."""
	if not merge or not new_name or old_name == new_name or frappe.flags.in_personal_data_deletion:
		return
	# Decided as committed now: both User rows (in a fixed order, as two merges would take them),
	# then the subjects -- the order of a restriction (User, then the subject), which this waits for.
	for name in sorted({old_name, new_name}):
		frappe.db.sql("select `name` from `tabUser` where `name` = %s for update", (name,))
	if frappe.db.sql(f"select `name` from `tab{SUBJECT}` where `user` = %s for update", (old_name,)):
		frappe.throw(
			"Two people's accounts cannot be merged; erase the duplicate account instead (docs/privacy.md).",
			frappe.PermissionError,
		)
	if is_restricted(new_name, for_update=True):
		frappe.throw(
			"A user whose data is restricted on the company's request cannot be merged with another user.",
			frappe.PermissionError,
		)
	kept = ensure_subject(new_name)
	if kept:
		_remember(kept, [frappe.db.get_value("User", old_name, "email", for_update=True), old_name])


def remember_former_name(doc, method=None, old_name=None, new_name=None, merge=False, *args):
	"""User.after_rename: the subject keeps the user's former name (an e-mail) for an erasure,
	which looks for it in the site's text as well -- a rename changes links, not old logs and
	messages. Cleared when the subject is retired. Not during Frappe's own deletion request (its
	rename to an anonymous id is an erasure: the former name is not kept). A merge (two users
	become one): merge_subjects did it before the links moved."""
	if not old_name or old_name == new_name or merge or frappe.flags.in_personal_data_deletion:
		# A merge: merge_subjects (before_rename) remembered the name already.
		return
	for name in frappe.get_all(SUBJECT, filters={"user": ("in", [old_name, new_name])}, pluck="name"):
		_remember(name, [old_name])


def _remember(subject: str, names):
	"""Add former names (e-mails) to the subject's former_names."""
	row = frappe.db.get_value(SUBJECT, subject, ["former_names", "user"], as_dict=True, for_update=True)
	known = json.loads(row.former_names) if row and row.former_names else []
	user = row.user if row else None
	for value in names:
		if isinstance(value, str) and value and value != user and value not in known:
			known.append(value)
	frappe.db.set_value(SUBJECT, subject, "former_names", json.dumps(known), update_modified=False)


def retire_subject_of_deleted_user(doc, method=None):
	"""User.on_trash: the user's subject is retired (no user, never handed out again; its former
	names dropped)."""
	for name in frappe.get_all(SUBJECT, filters={"user": doc.name}, pluck="name"):
		frappe.db.set_value(
			SUBJECT,
			name,
			{"user": None, "retired": 1, "retired_at": now_datetime(), "former_names": None},
			update_modified=False,
		)
		_anonymous_row(name)


def drop_sessions(user: str) -> int:
	"""Delete the user's sessions in this transaction (no commit, no logout feed: Frappe's
	delete_session commits and writes an Activity Log with the user's name) and from the cache --
	now and again after the commit."""
	# A locking read: the sessions as they are now, also one made after this transaction's snapshot.
	sids = [row[0] for row in frappe.db.sql("select `sid` from `tabSessions` where `user` = %s for update", (user,))]
	frappe.db.sql("delete from `tabSessions` where `user` = %s", (user,))
	if not sids:
		return 0

	def forget():
		for sid in sids:
			frappe.cache.hdel("session", sid)

	forget()
	frappe.db.after_commit.add(forget)
	return len(sids)


def _revoke_credentials(user: str):
	"""A restricted user's other ways in: their API key and secret cleared, their OAuth tokens
	revoked and authorization codes invalidated (Frappe checks both on every use)."""
	frappe.db.sql("update `tabUser` set `api_key` = NULL where `name` = %s", (user,))
	frappe.db.sql("delete from `__Auth` where `doctype` = 'User' and `name` = %s and `fieldname` = 'api_secret'", (user,))
	if _has_table("OAuth Bearer Token"):
		frappe.db.sql("update `tabOAuth Bearer Token` set `status` = 'Revoked' where `user` = %s", (user,))
	if _has_table("OAuth Authorization Code"):
		frappe.db.sql("update `tabOAuth Authorization Code` set `validity` = 'Invalid' where `user` = %s", (user,))


def _anonymous_row(subject: str):
	frappe.db.sql(
		f"update `tab{SUBJECT}` set `owner` = 'Administrator', `modified_by` = 'Administrator' where `name` = %s", (subject,)
	)


def _locked_subject(sub):
	"""The subject's row after its user's User row, both under an exclusive lock: the order of
	every writer in a member's name (results: the User row, then the subject), so a restriction or
	an erasure waits for a result being recorded and the result's writer then sees it.
	(row, user) -- user None when the subject has no living user."""
	row = subject_row(sub)
	if not row:
		return None, None
	tried = row.user
	user = tried if tried and frappe.db.get_value("User", tried, "name", for_update=True) else None
	row = subject_row(sub, for_update=True)
	if row and row.user != tried:
		# Renamed (or retired) in the meantime: the current user, now under the subject's lock --
		# which a rename needs too, so the user cannot change again. The order is reversed here
		# (rare: a rename during the call); a deadlock with a result's writer is MariaDB's to break.
		user = row.user if row.user and frappe.db.get_value("User", row.user, "name", for_update=True) else None
	return row, user


# --- The operator's functions -----------------------------------------------------------------


def restrict_subject(sub, operation=None) -> dict:
	"""Restrict the subject: the flag (sticky), the user disabled, their sessions dropped. A launch,
	a result or a Deep Linking choice in their name is refused from then on. Idempotent."""
	report = _report("restrict", operation)
	if not canonical(sub):
		return {**report, "status": "invalidSubject"}
	row, user = _locked_subject(sub)
	if not row:
		return {**report, "status": "unknownSubject"}
	if row.erased_profile:
		return {**report, "status": "alreadyErased", "profile": row.erased_profile}
	if row.retired or not user:
		# The user was deleted around the privacy functions (or its row is gone): nobody to
		# restrict, nothing written -- as erase_subject's userGone.
		return {**report, "status": "userGone"}
	if user in frappe.STANDARD_USERS:
		return {**report, "status": "standardUser"}
	status = "alreadyRestricted" if row.restricted else "restricted"
	if not row.restricted:
		frappe.db.set_value(SUBJECT, row.name, {"restricted": 1, "restricted_at": now_datetime()}, update_modified=False)
	# A plain write: a save would run every app's User hooks (and fail on an unrelated
	# validation); the user's caches are cleared below, as Frappe's on_update does.
	# Written whatever this transaction's snapshot says: the user may have been enabled since.
	frappe.db.sql("update `tabUser` set `enabled` = 0 where `name` = %s", (user,))
	sessions = drop_sessions(user)
	_revoke_credentials(user)
	frappe.clear_cache(user=user)
	frappe.cache.delete_key("enabled_users")
	frappe.cache.delete_key("users_for_mentions")
	return {**report, "status": status, "sessionsDropped": sessions}


def erase_subject(sub, profile=PROFILE_1, operation=None) -> dict:
	"""Erase the subject under erase profile `profile` (PROFILES). Idempotent: a subject erased
	already answers alreadyErased (and the profile it was erased under). filesLeft: how many of the
	person's files are still on the disk -- known only after the commit, so None here; the operator's
	command puts the number in (commands.py). A subject whose user is
	gone already (deleted around the privacy functions: the identifiers to search for are gone
	with it) answers userGone and is not marked erased -- what the deletion left is for the
	operator (docs/privacy.md)."""
	report = _report("erase", operation)
	if isinstance(profile, bool) or not isinstance(profile, int) or profile not in PROFILES:
		return {**report, "status": "unknownProfile"}
	report["profile"] = profile
	if not canonical(sub):
		return {**report, "status": "invalidSubject"}
	row, user = _locked_subject(sub)
	if not row:
		return {**report, "status": "unknownSubject"}
	if row.erased_profile:
		# A repeat (a marker replayed, the operator's retry): what comes after the commit runs again
		# -- the first run may have stopped between its commit and its cleanup.
		_after_erasure_commit()
		return {
			**report,
			"status": "alreadyErased",
			"profile": row.erased_profile,
			"jobRecordTerms": job_record_terms(),
			"filesLeft": None,
		}
	if not user:
		return {**report, "status": "userGone"}
	if user in frappe.STANDARD_USERS:
		return {**report, "status": "standardUser"}
	_require_mariadb()
	counts = {}
	extra = ERASERS[profile](user, counts, _former(row), row.name) or {}
	now = now_datetime()
	values = {"user": None, "retired": 1, "erased_profile": profile, "retired_at": now, "former_names": None}
	if not row.restricted:
		values.update({"restricted": 1, "restricted_at": now})
	frappe.db.set_value(SUBJECT, row.name, values, update_modified=False)
	_anonymous_row(row.name)
	# The bench's job records of the person's own requests that ran meanwhile (or that the purge
	# after the commit could not reach) are kept by RQ up to these terms (docs/privacy.md).
	return {**report, "status": "erased", "counts": counts, **extra, "jobRecordTerms": job_record_terms(), "filesLeft": None}


# Live credentials in the person's rows: never in the export (a token's name is the token).
WITHHELD = {
	"OAuth Bearer Token": ("name", "access_token", "refresh_token"),
	"OAuth Authorization Code": ("name", "authorization_code", "code_challenge", "nonce"),
	"User Invitation": ("key",),
	"Token Cache": ("state",),
}
USER_WITHHELD = ("api_key", "api_secret", "reset_password_key", "last_reset_password_key_generated_on", "new_password")
# How much of a free-text row that only mentions the person goes into the export: the text around
# each mention, a few per field.
EXCERPT_CONTEXT = 80
EXCERPTS_PER_FIELD = 5


def export_subject(sub) -> dict:
	"""Everything the site holds about the subject's person: their User (no password, no keys),
	every row erase profile 1 would delete as theirs (their learning data, every app's
	user_data_fields rows, Frappe's personal tables; with child rows) -- live credentials withheld
	(WITHHELD) --, the free-text rows of others that only mention their e-mail as excerpts around
	each mention (mentions: Error Log, Version, Email Queue, ... -- not the whole row, which is
	someone else's), their defaults and user settings, the rows of others that link to them or
	that they own (references: doctype -> names), and their files (the URL, the name, the size, and
	the path on the bench the operator copies them from -- inside the site's files folders only).
	The answer is the export itself -- personal data. Read-only. An erased subject (noUser) gets
	its archived payments (archivedPayments: what profile 1 kept for bookkeeping)."""
	if not canonical(sub):
		return {"format": EXPORT_FORMAT, "status": "invalidSubject"}
	row = subject_row(sub)
	if not row:
		return {"format": EXPORT_FORMAT, "status": "unknownSubject"}
	state = {"restricted": bool(row.restricted), "retired": bool(row.retired), "erasedProfile": row.erased_profile or None}
	export = {"format": EXPORT_FORMAT, "subject": row.name, "exportedAtUtc": _utc_now(), "state": state}
	if not row.user or not frappe.db.exists("User", row.user):
		# An erased person's archived payments (profile 1 keeps them for bookkeeping): what is left
		# of them, by their subject.
		return {**export, "status": "noUser", "archivedPayments": _archived_payments(row.name)}
	user = row.user
	values = _identifiers(user, _former(row))
	data = {}
	text_only = {}
	personal = _personal_rows(user, values, text_only=text_only)
	for doctype, names in personal.items():
		_export_rows(data, doctype, sorted(set(names) - text_only.get(doctype, set())))
	mentions = {}
	for doctype, names in sorted(text_only.items()):
		excerpts = _excerpts(doctype, sorted(names), values)
		if excerpts:
			mentions[doctype] = excerpts
	user_doc = frappe.get_doc("User", user).as_dict()
	for secret in USER_WITHHELD:
		user_doc.pop(secret, None)
	files = []
	# The files of the rows exported whole (not of someone else's row that only mentions them).
	rows = {doctype: sorted(set(names) - text_only.get(doctype, set())) for doctype, names in personal.items()}
	for name in sorted(_attached_files(user, rows) | _owned_files(user)):
		file = frappe.db.get_value("File", name, ["file_url", "file_name", "file_size", "is_private"], as_dict=True)
		if file and file.file_url:
			files.append(
				{
					"fileUrl": file.file_url,
					"fileName": file.file_name,
					"size": file.file_size,
					"private": bool(file.is_private),
					"path": _file_path(file.file_url),
				}
			)
	return {
		**export,
		"status": "exported",
		"user": _plain(user_doc),
		"formerNames": _former(row),
		"data": {doctype: [_plain(item) for item in items] for doctype, items in sorted(data.items()) if items},
		"mentions": mentions,
		"settings": _plain(_user_settings(values)),
		"references": _references(user, values, personal),
		"files": files,
	}


def _archived_payments(subject: str) -> list:
	"""The subject's archived payments (Sopho Archived Payment), oldest first."""
	if not _has_table(ARCHIVE):
		return []
	names = frappe.get_all(ARCHIVE, filters={"subject": subject}, pluck="name", order_by="creation asc")
	return [_plain(frappe.get_doc(ARCHIVE, name).as_dict()) for name in names]


def _excerpts(doctype: str, names, values: dict) -> list:
	"""[{"name", "creation", "excerpts": {field: [text around each mention]}}] of free-text rows."""
	fields = list(FRAPPE_TEXT.get(doctype, ()))
	for entry in frappe.get_hooks("user_data_fields") or []:
		# A text field an app lists (searched by mention: Communication.recipients).
		if entry.get("doctype") == doctype and (entry.get("filter_by") or "owner") not in fields:
			fields.append(entry.get("filter_by") or "owner")
	fields = [field for field in fields if _has_column(doctype, field)]
	if not fields:
		return []
	pattern = _pattern(values)
	found = []
	for chunk in _chunks(names):
		for row in frappe.db.sql(
			f"select `name`, `creation`, {', '.join(f'`{f}`' for f in fields)} from `tab{doctype}` where `name` in %s",
			(tuple(chunk),),
		):
			excerpts = {}
			for field, text in zip(fields, row[2:], strict=True):
				if not isinstance(text, str):
					continue
				parts = []
				for match in list(pattern.finditer(text))[:EXCERPTS_PER_FIELD]:
					start, end = max(0, match.start() - EXCERPT_CONTEXT), min(len(text), match.end() + EXCERPT_CONTEXT)
					parts.append(text[start:end])
				if parts:
					excerpts[field] = parts
			if excerpts:
				found.append({"name": row[0], "creation": str(row[1]) if row[1] else None, "excerpts": excerpts})
	return found


def _user_settings(values: dict) -> dict:
	"""The person's defaults (DefaultValue rows of the user) and saved list and form settings."""
	exact = tuple(values["exact"])
	settings = {"defaults": [], "userSettings": []}
	if _table_exists("tabDefaultValue"):
		settings["defaults"] = [
			{"key": key, "value": value}
			for key, value in frappe.db.sql(
				"select `defkey`, `defvalue` from `tabDefaultValue` where `parent` in %s order by `defkey`", (exact,)
			)
		]
	if _table_exists("__UserSettings"):
		settings["userSettings"] = [
			{"doctype": doctype, "data": data}
			for doctype, data in frappe.db.sql("select `doctype`, `data` from `__UserSettings` where `user` in %s", (exact,))
		]
	return settings


def _references(user: str, values: dict, personal: dict) -> dict:
	"""Rows that are not the person's own but name them -- doctype -> sorted names: someone else's
	row linking to them (an evaluator, a host: profile 1 clears the link) and rows they own or last
	modified (the company's content they wrote: profile 1 rewrites owner / modified_by)."""
	exact = tuple(values["exact"])
	found = {}
	for parent, field, issingle in _user_fields():
		if issingle or not _has_table(parent) or not _has_column(parent, field):
			continue
		for (name,) in frappe.db.sql(f"select `name` from `tab{parent}` where `{field}` in %s", (exact,)):
			found.setdefault(parent, set()).add(name)
	for table, column, _length in _columns(only=("owner", "modified_by")):
		if not table.startswith("tab") or table in METADATA_TABLES or table == f"tab{SUBJECT}":
			continue
		for (name,) in frappe.db.sql(f"select `name` from `{table}` where `{column}` in %s", (exact,)):
			found.setdefault(table[3:], set()).add(name)
	for doctype, names in personal.items():
		if doctype in found:
			found[doctype] -= set(names)
	found.pop("User", None)
	found.pop(SUBJECT, None)
	# A doctype whose name is a credential (a bearer token) is named by a count only.
	return {
		doctype: (["withheld"] * len(names) if "name" in WITHHELD.get(doctype, ()) else sorted(names))
		for doctype, names in sorted(found.items())
		if names
	}


def apply_markers(markers=None, path=None) -> dict:
	"""The privacy markers the operator's system of record holds for this site,
	after a restore (the operator has checked the file's tenant, age and hash) -- the file's object, or
	path: the absolute path of the file itself: every restriction and erasure again, oldest first (by
	recordedAtUtc; the file lists them so). Takes the file's object ({"format":
	"sopho.lms-site-privacy-markers.v1", "count", "markers": [...]} -- a count that does not match
	the list is invalidFormat) or its list of markers ({"subject", "action": "restrict" | "erase",
	"profile", "recordedAtUtc"}). Idempotent: a subject restricted or erased already is counted as
	such; a subject the site does not know (made after the backup, or never on this site) is
	skipped. A marker that is not valid is counted, never applied; an erasure that fails is a fault
	(the operator's command commits nothing then). filesLeft: as erase_subject's, of the whole site."""
	report = _report("applyMarkers", None)
	if path is not None:
		# The checked file itself (its JSON is never passed through a command line).
		if markers is not None or not isinstance(path, str) or not os.path.isabs(path):
			return {**report, "status": "invalidFormat"}
		try:
			with open(path, encoding="utf-8") as source:
				markers = json.load(source)
		except (OSError, ValueError):
			return {**report, "status": "invalidFormat"}
	if isinstance(markers, dict):
		if markers.get("format") != MARKERS_FORMAT:
			return {**report, "status": "invalidFormat"}
		count = markers.get("count")
		markers = markers.get("markers")
		if count is not None and (not isinstance(markers, list) or count != len(markers)):
			return {**report, "status": "invalidFormat"}
	if not isinstance(markers, list):
		return {**report, "status": "invalidFormat"}
	tally = {
		"restricted": 0, "erased": 0, "alreadyRestricted": 0, "alreadyErased": 0, "unknownSubject": 0, "userGone": 0,
		"standardUser": 0, "invalid": 0,
	}
	# Also what a copy of the database brought back of an erasure that had not deleted its files.
	erased_files.delete_after_commit()
	ordered = sorted(enumerate(markers), key=lambda item: (_recorded_at(item[1]), item[0]))
	for _index, marker in ordered:
		action = marker.get("action") if isinstance(marker, dict) else None
		subject = canonical(marker.get("subject")) if isinstance(marker, dict) else None
		profile = marker.get("profile", PROFILE_1) if isinstance(marker, dict) else None
		if not subject or action not in ("restrict", "erase") or isinstance(profile, bool) or not isinstance(profile, int):
			tally["invalid"] += 1
			continue
		if action == "erase" and profile not in PROFILES:
			tally["invalid"] += 1
			continue
		answer = restrict_subject(subject) if action == "restrict" else erase_subject(subject, profile)
		status = answer["status"]
		tally[status if status in tally else "invalid"] += 1
	return {**report, "status": "applied", "count": len(markers), **tally, "filesLeft": None}


def sweep_orphan_files(dry_run=False) -> dict:
	"""Files at the top level of the site's public and private files folders that no File row
	names (its file_url or thumbnail_url): deleted (or only counted, dry_run). Only the top level:
	Frappe keeps every upload there (a File's file is never in a folder of its own), and the
	folders below are other features' own files that no File row names -- the website theme's CSS
	(public/files/website_theme), Studio's app builds (public/files/app_builds). At the top level a
	DuckDB Sync's database (private/files/<its filename>) is kept too. Run while the site takes no
	uploads (closed for maintenance after a restore): an upload whose File row is not committed
	yet would be taken for an orphan. After the commit the files recorded for deletion that are gone
	now are forgotten (erased_files.py)."""
	report = _report("sweepOrphanFiles", None)
	known = set()
	for file_url, thumbnail in frappe.db.sql("select `file_url`, `thumbnail_url` from `tabFile`"):
		for url in (file_url, thumbnail):
			path = _file_path(url) if url else None
			if path:
				known.add(os.path.realpath(path))
	private = os.path.realpath(frappe.get_site_path("private", "files"))
	if _has_table("DuckDB Sync") and _has_column("DuckDB Sync", "filename"):
		for (filename,) in frappe.db.sql("select `filename` from `tabDuckDB Sync`"):
			if filename:
				for suffix in ("", ".wal"):
					known.add(os.path.realpath(os.path.join(private, filename + suffix)))
	# What a killed deletion has moved aside may be somebody's again: erased_files decides, after the commit.
	known |= erased_files.aside_paths()
	if not dry_run:
		erased_files.delete_after_commit()
	found = deleted = size = 0
	for folder in (frappe.get_site_path("public", "files"), frappe.get_site_path("private", "files")):
		if not os.path.isdir(folder) or os.path.islink(folder):
			continue
		with os.scandir(folder) as entries:
			for entry in entries:
				if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
					continue
				if os.path.realpath(entry.path) in known:
					continue
				found += 1
				size += entry.stat(follow_symlinks=False).st_size
				if not dry_run:
					os.remove(entry.path)
					deleted += 1
	return {**report, "status": "swept", "dryRun": bool(dry_run), "orphans": found, "deleted": deleted, "bytes": size}


# Frappe's doctypes the company's data holds beside LMS's and sopho_lms's: the discussions of its
# courses (LMS writes them as Frappe's Discussion Topic / Reply) and the files' rows (their names,
# who uploaded them, what they are attached to).
COMPANY_FRAPPE_DOCTYPES = ("Discussion Topic", "Discussion Reply", "File")


def export_company(directory) -> dict:
	"""The company's data, for its return (the operator encrypts and hands it over): every row of
	LMS's and sopho_lms's doctypes and of COMPANY_FRAPPE_DOCTYPES (with their child rows), the
	site's users (no passwords or keys), and the site's files, written into `directory` (absolute;
	created; must be empty, and not in the site's files folders): data/<doctype>.json,
	files/public/..., files/private/..., manifest.json. Only regular files and folders are copied; what
	else the files folders hold is counted in skipped (_copy_files), and complete says whether there was
	any. A files folder that is a link itself is refused (filesFolderIsLink), before anything is
	written: none of its files would be in the export. The answer is the report: counts, no personal
	data."""
	report = _report("exportCompany", None)
	if not isinstance(directory, str) or not os.path.isabs(directory):
		return {**report, "status": "invalidDirectory"}
	if os.path.islink(directory) or (os.path.exists(directory) and (not os.path.isdir(directory) or os.listdir(directory))):
		return {**report, "status": "invalidDirectory"}
	paths = {kind: frappe.get_site_path(kind, "files") for kind in ("public", "private")}
	if any(os.path.islink(folder) or os.path.islink(os.path.dirname(folder)) for folder in paths.values()):
		return {**report, "status": "filesFolderIsLink"}
	wanted = os.path.realpath(directory)
	if any(os.path.commonpath([wanted, os.path.realpath(folder)]) == os.path.realpath(folder) for folder in paths.values()):
		# The copy would find itself among the files.
		return {**report, "status": "invalidDirectory"}
	# Held open from here on: a folder that goes or is exchanged meanwhile is not taken for an empty one.
	with contextlib.ExitStack() as held:
		folders = {kind: _open_files_folder(kind, held) for kind in paths}
		# What is there before the rows are read: a file that goes before its folder is copied is missed, too.
		missed = {_FILES_PREFIX[kind] + name for kind, folder in folders.items() if folder is not None for name in _file_names(folder)}
		return {**report, "status": "exported", **_export_company(directory, folders, missed)}


def _export_company(directory: str, folders: dict, missed: set) -> dict:
	"""Writes the export; what the report and the manifest say about it. folders: kind -> the open files
	folder, or None for one the site does not have. missed: the addresses of the files in them."""
	os.makedirs(os.path.join(directory, "data"), mode=0o700, exist_ok=True)
	os.chmod(directory, 0o700)
	counts = {}
	for doctype in _company_doctypes():
		meta = frappe.get_meta(doctype)
		with open(os.path.join(directory, "data", _file_name(doctype)), "w", encoding="utf-8") as out:
			# Row by row: a large table is never held in memory whole.
			out.write("[")
			count = 0
			names = [None] if meta.issingle else frappe.get_all(doctype, pluck="name", order_by="creation asc")
			for name in names:
				try:
					doc = frappe.get_single(doctype) if meta.issingle else frappe.get_doc(doctype, name)
				except frappe.DoesNotExistError:
					continue
				out.write(",\n" if count else "\n")
				json.dump(_without_secrets(meta, _plain(doc.as_dict())), out, ensure_ascii=False, sort_keys=True)
				count += 1
			out.write("\n]\n")
		counts[doctype] = count
	users = frappe.get_all(
		"User",
		filters={"name": ("not in", ("Administrator", "Guest"))},
		fields=["name", "email", "full_name", "first_name", "last_name", "username", "enabled", "user_type", "creation", "last_login", "language"],
		order_by="creation asc",
	)
	for user in users:
		user["roles"] = frappe.get_roles(user["name"])
	with open(os.path.join(directory, "data", "User.json"), "w", encoding="utf-8") as out:
		json.dump([_plain(user) for user in users], out, ensure_ascii=False, indent=1, sort_keys=True)
	counts["User"] = len(users)
	met = set(missed)
	copied = {"files": 0, "bytes": 0}
	skipped = {"links": 0, "special": 0, "vanished": 0, "missing": 0, "changed": 0, "unclear": 0, "erased": 0}
	awaiting = erased_files.awaiting()
	for kind, folder in folders.items():
		if folder is None:
			skipped["vanished"] += 1
			continue
		_copy_files(folder, os.path.join(directory, "files", kind), _FILES_PREFIX[kind], awaiting, copied, skipped, missed, met)
	skipped["vanished"] += len(missed)
	# The files that File rows name and the disk has not: neither met during the export, nor behind a link that
	# was, whatever became of them, nor there now.
	urls = frappe.db.sql_list("select `file_url` from `tabFile` where ifnull(`is_folder`, 0) = 0 and `file_url` is not null")
	skipped["missing"] = sum(met.isdisjoint(_and_folders(url)) for url in erased_files.missing(urls))
	# An erased person's file waiting for its deletion is left out on purpose: it is not the company's.
	complete = not any(count for what, count in skipped.items() if what != "erased")
	content = {"doctypes": counts, **copied, "skipped": skipped, "complete": complete}
	manifest = {"format": COMPANY_EXPORT_FORMAT, "exportedAtUtc": _utc_now(), **content}
	if counts.get(ARCHIVE):
		# Blocked data (the Georgian law's art. 17, GDPR's art. 18): kept for bookkeeping only, each row
		# until its retain_until (or the company's shorter term), never for anything else.
		manifest["blocked"] = {
			ARCHIVE: {
				"rows": counts[ARCHIVE],
				"use": "bookkeeping only",
				"until": "each row's retain_until (data/Sopho_Archived_Payment.json), or payment_year plus the company's shorter term",
			}
		}
	with open(os.path.join(directory, "manifest.json"), "w", encoding="utf-8") as out:
		json.dump(manifest, out, indent=1, sort_keys=True)
	return content


def _and_folders(url: str) -> list[str]:
	"""The address and those of the folders it lies in."""
	parts = url.split("/")
	return ["/".join(parts[:end]) for end in range(2, len(parts) + 1)]


_FOLDER_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_FILES_PREFIX = {"public": "/files/", "private": "/private/files/"}


def _open_files_folder(kind: str, held) -> int | None:
	"""The site's public/files or private/files, opened without following a link and closed with held; None
	when there is none. Anything else (a link put there meanwhile, no permission) raises."""
	folder = None
	try:
		for name in (frappe.get_site_path(kind), "files"):
			folder = os.open(name, _FOLDER_FLAGS, dir_fd=folder)
			held.callback(os.close, folder)
	except FileNotFoundError:
		return None
	return folder


def _file_names(folder: int) -> list[str]:
	"""The regular files below the open folder, as paths in it."""
	names = []
	for root, _folders, files, opened in os.fwalk(".", dir_fd=folder, follow_symlinks=False):
		inside = "" if root == "." else f"{root[2:]}/"
		for name in files:
			with contextlib.suppress(FileNotFoundError):
				if stat.S_ISREG(os.stat(name, dir_fd=opened, follow_symlinks=False).st_mode):
					names.append(inside + name)
	return names


def _copy_files(
	source: int, target: str, prefix: str, awaiting: dict, copied: dict, skipped: dict, missed: set, met: set
):
	"""The regular files and folders below the open folder, into target (made; 0700, files 0600). Every
	name is opened from its open folder without following a link: a link to /etc or to another site's
	files is never followed, also one put there meanwhile. Skipped and counted: links; sockets, pipes and
	devices (special); what the open site removed since the folder was listed (vanished); erased people's
	files waiting for their deletion, and those of which that is not certain (erased, unclear: awaiting,
	addresses beginning with prefix); a file moved aside for a deletion that began since (unclear). What is
	met here is taken out of missed and, but for folders, put into met. Counted too: a file written to
	during its copy (changed). Anything else that cannot be read is a fault: the export would lack it
	without a word."""
	os.makedirs(target, mode=0o700, exist_ok=True)
	for name in sorted(os.listdir(source)):
		missed.discard(prefix + name)
		met.add(prefix + name)
		try:
			mode = os.stat(name, dir_fd=source, follow_symlinks=False).st_mode
			if stat.S_ISLNK(mode):
				skipped["links"] += 1
				continue
			if not (stat.S_ISDIR(mode) or stat.S_ISREG(mode)):
				skipped["special"] += 1
				continue
			waits = awaiting.get(prefix + name) or ("unclear" if erased_files.is_aside(name) else None)
			if stat.S_ISREG(mode) and waits:
				skipped[waits] += 1
				continue
			# O_NONBLOCK: a pipe put in the file's place is opened without waiting for its writer.
			found = os.open(name, _FOLDER_FLAGS if stat.S_ISDIR(mode) else os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=source)
		except FileNotFoundError:
			skipped["vanished"] += 1
			continue
		if stat.S_ISDIR(mode):
			met.discard(prefix + name)
			try:
				_copy_files(found, os.path.join(target, name), f"{prefix}{name}/", awaiting, copied, skipped, missed, met)
			finally:
				os.close(found)
			continue
		with os.fdopen(found, "rb") as data:
			state = os.fstat(data.fileno())
			if not stat.S_ISREG(state.st_mode):
				skipped["special"] += 1
				continue
			path = os.path.join(target, name)
			with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600), "wb") as out:
				shutil.copyfileobj(data, out, 1024 * 1024)
				size = out.tell()
			now = os.fstat(data.fileno())
			if (size, now.st_size, now.st_mtime_ns) != (state.st_size, state.st_size, state.st_mtime_ns):
				skipped["changed"] += 1
			copied["bytes"] += size
			os.utime(path, ns=(state.st_atime_ns, state.st_mtime_ns))
			copied["files"] += 1


# --- Erase profile 1 --------------------------------------------------------------------------


def erase_profile_1(user: str, counts: dict, former=(), subject: str | None = None) -> dict:
	"""Erase profile 1 (the module's docstring). Runs in the caller's transaction (the operator's
	command commits it), after the User row's lock (_locked_subject): a result being recorded for
	the person has committed or waits, and finds the user gone. _delete_file records the files on disk,
	which are deleted after the commit (erased_files.py). former: the user's former names (renames),
	searched as well.
	subject: the person's subject, which their archived payments name (archive_payments; a paid
	payment and no subject is a fault). The report's other fields: {"archivedUntil"} when a payment
	was archived."""
	frappe.local.flags.sopho_privacy_locking = True
	try:
		return _erase_profile_1(user, counts, former, subject)
	finally:
		frappe.local.flags.sopho_privacy_locking = False


def _erase_profile_1(user: str, counts: dict, former, subject) -> dict:
	values = _identifiers(user, former)
	report = {}
	_count(counts, "Sessions", drop_sessions(user))
	files = set()

	# 1.-2. Every row of the person: learning data and its dependents, every app's user_data_fields
	# rows, Frappe's personal tables, the free-text rows naming their e-mail (_personal_rows: the
	# export's list too) -- with their child rows, attachments and trail. Their paid payments are
	# archived first, from the rows as they are (before anything is scrubbed or cleared).
	rows = _personal_rows(user, values)
	archived, until = archive_payments(rows.get("LMS Payment", []), subject)
	_count(counts, "archivedPayments", archived)
	if until:
		report["archivedUntil"] = until
	# An address other people's payments use (a group's common address that carries the person's
	# e-mail) stays theirs: only the person goes from it (_keep_shared_addresses).
	if rows.get("Address"):
		rows["Address"] = _keep_shared_addresses(rows["Address"], user, values, counts)
		if not rows["Address"]:
			rows.pop("Address")
	_scrub_fetched(values, rows, counts)
	files |= _attached_files(user, rows)
	# The addresses' naming-series counters: read and locked before the rows go (the order of an
	# address's insert: the counter, then the row).
	series = _series_of(rows)
	deleted = set()
	for doctype, names in rows.items():
		_delete_rows(doctype, names, counts, files, gone=deleted)
	_drop_series(series, counts)
	for table, column in USER_TABLES:
		if _table_exists(table):
			frappe.db.sql(f"delete from `{table}` where `{column}` in %s", (tuple(values["exact"]),))
	frappe.db.sql(f"delete from `{USER_AUTH[0]}` where `doctype` = %s and `name` in %s", (USER_AUTH[1], tuple(values["exact"])))
	if _table_exists("__global_search"):
		for pattern in values["like"]:
			frappe.db.sql("delete from `__global_search` where `content` like %s", (pattern,))
	# Their own uploads that nothing kept uses any more (a course's image stays), and the course
	# exports (LMS's ZIP of a course, kept as a private File of whoever exported it) that name them.
	files |= _unreferenced(_owned_files(user), user)
	files |= _course_exports_naming(values)
	for name in sorted(files):
		_count(counts, "File", _delete_file(name, subject))
	deleted |= {("File", name) for name in files}

	# 3. The User itself: Frappe's and every app's User.on_trash run (a connector's too). delete_doc
	# checks the row's existence by a plain read of this transaction's snapshot: a user it did not
	# delete is a fault (rolled back; the operator runs the erasure again, in a new transaction).
	# Their Notification Settings first, raw: User.on_trash deletes it through delete_doc, which
	# would leave a Deleted Document of it.
	if _has_table("Notification Settings"):
		_delete_rows("Notification Settings", _select("Notification Settings", "name", values["exact"]), counts, files, gone=deleted)
	frappe.delete_doc("User", user, force=True, ignore_permissions=True, delete_permanently=True)
	if frappe.db.sql("select 1 from `tabUser` where `name` = %s for update", (user,)):
		raise PrivacyFault("the user was not deleted (a snapshot older than the row); run the erasure again")
	_count(counts, "User", 1)
	deleted.add(("User", user))
	# Another app's User.on_trash that deletes a row of the person through delete_doc leaves a
	# Deleted Document naming them: none of the erasure's own deletions keeps one.
	if _has_table("Deleted Document"):
		names = set(_select("Deleted Document", "deleted_name", values["exact"]))
		names |= set(_mentioning("Deleted Document", FRAPPE_TEXT["Deleted Document"], values))
		_delete_rows("Deleted Document", names, counts, files, gone=deleted)
	# Attachments those late deletions found.
	late = files - {name for doctype, name in deleted if doctype == "File"}
	for name in sorted(late):
		_count(counts, "File", _delete_file(name, subject))
	deleted |= {("File", name) for name in late}

	# 4. What is left anywhere.
	_clear_links(values, counts)
	_rewrite_owner_fields(values, counts)
	_delete_named(values, counts)
	_scrub_text(values, counts)
	_scrub_exact(values, counts)
	if _former_taken(values):
		raise PrivacyFault("a former address of the person was given to another user during the erasure; run it again")
	frappe.clear_cache(user=user)
	for key in ("enabled_users", "users_for_mentions"):
		frappe.cache.delete_key(key)
	# What waits in the site's Redis to be written into the database later (the global search's
	# queue, deferred inserts -- an Error Log with the session's user and form, an Access Log, a
	# Route History) or keeps an address in a key's name (the rate limits): now and again after the
	# commit (a request of theirs that ended meanwhile). The bench's job records naming the person:
	# now, while their identifiers are known -- a Redis out of reach is a fault (rolled back, the
	# operator runs the erasure again: an erasure needs the bench's Redis, docs/privacy.md) -- and again after
	# the commit, for a job of theirs that was running meanwhile (nothing when rolled back).
	site, exact = frappe.local.site, list(values["exact"])
	pattern = _pattern(values) if values["inside"] else None
	_count(counts, "queuedEntries", purge_site_queues(exact, pattern, deleted, strict=True))
	_count(counts, "jobRecords", purge_job_records(site, exact, pattern, strict=True))

	def after_commit():
		purge_site_queues(exact, pattern, deleted)
		purge_job_records(site, exact, pattern)

	frappe.db.after_commit.add(after_commit)
	# After it: a run killed at the files leaves records of them, but the person's identifiers are
	# known only here.
	_after_erasure_commit()
	return report


def _after_erasure_commit():
	"""After the erasure's commit (once per transaction, however many subjects it erased): every
	cache of the site cleared -- other users' boot info and lists may hold the person's name -- and
	the site's SQLite search indexes (LMS's learning.db: the courses' and batches' owner and text)
	dropped and rebuilt in the background from the erased database (Frappe's scheduler builds a
	missing one too); last the files recorded for deletion, of an earlier erasure too
	(erased_files.py). Nothing when the erasure is rolled back."""
	# Both behind the clean-up of every erasure of the transaction, which nothing repeats.
	erased_files.run_last(_after_erasure)
	erased_files.delete_after_commit()


SEARCH_BUILD_WAIT = 120


def _remove_index_files(search) -> int:
	removed = 0
	for path in (search._get_db_path(), search._get_db_path(is_temp=True)):
		for suffix in ("", "-wal", "-shm", "-journal"):
			if os.path.isfile(path + suffix) and not os.path.islink(path + suffix):
				os.remove(path + suffix)
				removed += 1
	return removed


def _after_erasure():
	frappe.clear_cache()
	drop_search_indexes()


def drop_search_indexes() -> int:
	"""Drop the site's SQLite search indexes (Frappe's sqlite_search hook: LMS's learning.db), with
	a build left half done, and queue their rebuild. How many files were removed."""
	from frappe.search.sqlite_search import _build_lock_name, build_index_in_background, get_search_classes
	from frappe.utils.file_lock import LockTimeoutError
	from frappe.utils.synchronization import filelock

	removed = 0
	retry = False
	for search_class in get_search_classes():
		search = search_class()
		# Under the build's own lock: a build running from a snapshot before the erasure finishes
		# first, and its result is removed here (a build after this reads the erased database).
		try:
			with filelock(_build_lock_name(search_class), timeout=SEARCH_BUILD_WAIT):
				removed += _remove_index_files(search)
		except LockTimeoutError:
			# A build held the lock too long: nothing is removed under it (the build would publish its
			# old snapshot after), the cleanup is queued again for when it is done.
			retry = True
	if retry:
		_log_after_commit("sopho_lms: a search index build outlasted an erasure's cleanup; queued again")
		frappe.enqueue("sopho_lms.privacy.drop_search_indexes", queue="long", enqueue_after_commit=False)
		return removed
	try:
		build_index_in_background()
	except Exception as error:
		# The queue is down: the scheduler's build_index_if_not_exists builds the missing index.
		_log_after_commit("sopho_lms: the search index rebuild was not queued after an erasure", error)
	return removed


def error_code(error: Exception) -> str:
	"""An error for a log: its class and code. Its text and Frappe's traceback, with the frames' locals, may
	carry a file's path or a person's address."""
	code = getattr(error, "errno", None) or next((arg for arg in error.args[:1] if isinstance(arg, int)), "")
	return f"{type(error).__name__} {code}".strip()


def _log_after_commit(title: str, error: Exception | None = None):
	"""An Error Log from a callback after the erasure's commit: queued (defer_insert -- Frappe's
	scheduler writes it), since the operator's command ends its connection without another commit;
	the message is error_code alone."""
	frappe.log_error(title=title, message=error_code(error) if error else "-", defer_insert=True)


def payment_retention_years() -> int:
	"""How many years after its year a paid payment is kept (PAYMENT_RETENTION_KEY in the site's own
	config, never the bench's common one: one key there would shorten every site's): 1 to
	PAYMENT_RETENTION_YEARS, or 0 for PAYMENT_RETENTION_NONE (the company keeps none on the site). Any
	other value -- absent, 0, a number out of range, a text -- counts as the legal longest: never a
	shorter term by mistake."""
	term = _retention_term(_site_config().get(PAYMENT_RETENTION_KEY))
	return PAYMENT_RETENTION_YEARS if term is None else term


def _retention_term(value) -> int | None:
	"""A value of PAYMENT_RETENTION_KEY as a term: 1 to PAYMENT_RETENTION_YEARS, 0 for
	PAYMENT_RETENTION_NONE, None for anything else (absent, 0, a number out of range, a text such as
	"3" -- bench set-config without --parse writes one -- counted as the legal longest and reported
	by payment_archive_problems when it is set)."""
	if value == PAYMENT_RETENTION_NONE:
		return 0
	if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= PAYMENT_RETENTION_YEARS:
		return None
	return value


def _common_config() -> dict:
	"""The bench's common_site_config.json (PAYMENT_RETENTION_KEY never belongs there)."""
	try:
		return frappe.get_file_json(os.path.join(frappe.local.sites_path, "common_site_config.json")) or {}
	except (OSError, ValueError):
		return {}


def _site_config() -> dict:
	"""The site's own site_config.json (not merged with the bench's common_site_config)."""
	try:
		return frappe.get_file_json(frappe.get_site_path("site_config.json")) or {}
	except (OSError, ValueError):
		return {}


def _gateway_requests(row, statuses) -> list:
	"""The gateway's requests for an LMS Payment, as LMS reads its completed one
	(lms.lms.utils.get_completed_request): the member's own (owner), for the document paid for,
	their data naming the payment -- [(status, modified)]."""
	if not _has_table("Integration Request") or not row.get("name"):
		return []
	found = []
	for data, status, when in frappe.db.sql(
		"select `data`, `status`, `modified` from `tabIntegration Request` where `status` in %s and `owner` = %s "
		"and `reference_doctype` = %s and `reference_docname` = %s and `data` like %s",
		(
			tuple(statuses),
			row.get("member") or "",
			row.get("payment_for_document_type") or "",
			row.get("payment_for_document") or "",
			"%" + _like_escape(f'"{row["name"]}"') + "%",
		),
	):
		try:
			named = json.loads(data).get("payment") if data else None
		except (ValueError, AttributeError):
			named = None
		if named == row["name"] and when:
			found.append((status, frappe.utils.get_datetime(when)))
	return found


def paid_at(row) -> tuple:
	"""(when, year) an LMS Payment (a row: name, member, payment_for_document_type,
	payment_for_document, creation, modified) was paid -- its date and the bookkeeping year its term
	counts from. LMS keeps no time of the payment (the checkout writes the row, the paid flag is a
	plain write that leaves no version). A gateway's payment is completed in its Integration Request
	(_gateway_requests: LMS's own reading of it): the earliest completed one's last change, read
	before the erasure deletes it. The requests are kept 30 days (retention), so an older payment has
	none -- nor has one staff recorded or marked as paid: the row's creation then, and the year of its
	last change, no later than which the paid flag was written (a checkout paid after midnight, a
	payment a Moderator marked received a year later): never a year early -- a row edited after its
	payment is kept until its last edit's year's term."""
	requests = _gateway_requests(row, PAYMENT_GATEWAY_TAKEN)
	# Its completion first; one only authorized (taken, not captured -- LMS did not mark it): its
	# authorization, never the earlier row's creation (a year early).
	for status in ("Completed", "Authorized"):
		times = [when for found, when in requests if found == status]
		if times:
			return min(times), min(times).year
	created = frappe.utils.get_datetime(row.get("creation"))
	changed = frappe.utils.get_datetime(row.get("modified")) if row.get("modified") else created
	return created, max(created.year, changed.year)


def archive_payments(names, subject: str | None) -> tuple:
	"""Copy the person's paid LMS Payments into Sopho Archived Payment (PAYMENT_KEPT, linked to the
	subject) before erase profile 1 deletes LMS's rows: what bookkeeping needs -- the amounts, the
	currency, the date, what was bought, the coupon, the gateway's order and payment ids -- and
	nothing that names the person (PAYMENT_ERASED). Paid: received with a total above zero, or taken
	by the gateway (PAYMENT_GATEWAY_TAKEN) and not marked -- paid_by_gateway. The date and the year:
	when it was paid (paid_at). retain_until: 31 December of that year plus the legal longest term; a
	payment past the company's term (payment_retention_years; every one when it keeps none) is not
	archived. (how many were archived, the latest date the archived rows are kept to -- ISO, or
	None). A paid payment without a subject to archive it under is a fault, never erased unarchived."""
	from datetime import date

	if not names:
		return 0, None
	years = payment_retention_years()
	today = frappe.utils.getdate()
	fields = sorted(set(PAYMENT_KEPT.values()) | set(PAYMENT_TOTAL) | {PAYMENT_RECEIVED, "creation", "modified", "member"})
	archived, until = 0, None
	for chunk in _chunks(sorted(set(names))):
		rows = frappe.db.sql(
			f"select {', '.join(f'`{field}`' for field in fields)} from `tabLMS Payment` where `name` in %s lock in share mode",
			(tuple(chunk),),
			as_dict=True,
		)
		for row in rows:
			total = next((frappe.utils.flt(row.get(field)) for field in PAYMENT_TOTAL if frappe.utils.flt(row.get(field))), 0)
			if total <= 0:
				# Free (a whole-price coupon): no money, no bookkeeping record -- whatever a gateway says.
				continue
			received = bool(cint(row.get(PAYMENT_RECEIVED)))
			taken = not received and bool(_gateway_requests(row, PAYMENT_GATEWAY_TAKEN))
			if not received and not taken:
				continue
			if not subject:
				raise PrivacyFault("a paid payment of the person and no subject to archive it under")
			if not years:
				continue
			when, year = paid_at(row)
			kept_until = date(year + years, 12, 31)
			if kept_until < today or frappe.db.exists(ARCHIVE, {"payment": row.name}):
				continue
			doc = frappe.get_doc(
				{
					"doctype": ARCHIVE,
					"subject": subject,
					"payment_year": year,
					"retain_until": date(year + PAYMENT_RETENTION_YEARS, 12, 31),
					**{field: row.get(source) for field, source in PAYMENT_KEPT.items()},
					"payment_date": when,
					"paid_by_gateway": 1 if taken else 0,
				}
			)
			frappe.flags.sopho_archive_write = True
			try:
				# A legacy row without a currency or an amount is archived as it is, never a fault that
				# stops the erasure for good.
				doc.insert(ignore_permissions=True, ignore_links=True, ignore_mandatory=True)
			finally:
				frappe.flags.sopho_archive_write = False
			# Made in the erasure's session: the row names nobody.
			frappe.db.sql(
				f"update `tab{ARCHIVE}` set `owner` = 'Administrator', `modified_by` = 'Administrator' where `name` = %s",
				(doc.name,),
			)
			archived += 1
			until = max(until, kept_until) if until else kept_until
	return archived, until.isoformat() if until else None


def expire_archived_payments() -> int:
	"""The daily clean-up (scheduler_events): archived payments past their term deleted -- past
	retain_until (the legal longest), or past the shorter term the company has set (payment_year
	plus payment_retention_years(); none kept: every one). A raw delete with their trail
	(_delete_rows): no Deleted Document, no version (the doctype tracks none). Decided by the date
	alone, so after a restore it deletes them again. How many."""
	if not _has_table(ARCHIVE):
		return 0
	today = frappe.utils.getdate()
	years = payment_retention_years()
	if not years:
		# The company keeps none on the site any more: every archived payment goes.
		names = frappe.db.sql_list(f"select `name` from `tab{ARCHIVE}`")
	else:
		names = frappe.db.sql_list(
			f"select `name` from `tab{ARCHIVE}` where `retain_until` < %s or `payment_year` + %s < %s",
			(today, years, today.year),
		)
	if not names:
		return 0
	# With their trail (a comment, an activity, an attachment someone added): as any row profile 1
	# deletes, the files on disk after the commit.
	counts, files = {}, set()
	_delete_rows(ARCHIVE, names, counts, files)
	failure = None
	try:
		for name in sorted(files):
			_delete_file(name)
	except Exception as error:
		failure = error_code(error)
	if failure:
		# Raised here, without the error: Frappe logs a failed job's traceback, where the file's address would be.
		raise PrivacyFault(f"an archived payment's attachment could not be deleted: {failure}")
	return len(names)


# The site's Redis keys that hold what is written into the database later (Frappe's
# persistent_cache_keys, which clear_cache keeps): the global search's queue ({doctype, name,
# content, title, ...}, synced every 15 minutes) and the deferred inserts' lists (an Error Log with
# the session's user and form, an Access Log, a Route History, a View Log -- written every 15
# minutes); and the rate limits' counters, named by the user (rl:<method>:<user>[:<key>]).
SEARCH_QUEUE = "global_search_queue"
DEFERRED_PREFIX = "insert_queue_for_"
RATE_LIMIT_PREFIX = "rl:"
# Frappe's developer tools that keep requests in the site's Redis without a term (persistent_cache_keys
# too): the Recorder's requests (a hash per uuid: the path, the form, the headers, every query with
# its values -- a System Manager's recording) and the Monitor's transactions (a list of JSON: a
# request's path and IP, a job's method; the scheduler moves them into the bench's log file).
RECORDER_HASHES = ("recorder-requests", "recorder-requests-sparse")
MONITOR_LIST = "monitor-transactions"


# Remove one entry of a list and, when it was there, push its kept records back (atomically).
_REQUEUE = """
local removed = redis.call('LREM', KEYS[1], 1, ARGV[1])
if removed > 0 and ARGV[2] ~= '' then redis.call('RPUSH', KEYS[1], ARGV[2]) end
return removed
"""


def _names_person(text, exact, pattern) -> bool:
	"""A queued entry's JSON names the person: a value equal to their name or e-mail, or their
	address inside its text."""
	if not isinstance(text, str):
		return False
	if any(json.dumps(value) in text for value in exact):
		return True
	return bool(pattern and pattern.search(text))


def flush_site_queues():
	"""Write the site's queues into the database now, as Frappe's 15-minute jobs do (the deferred
	inserts' save_to_db, the global search's sync_global_search): the operator's command runs it,
	committed, before an erasure -- what the person's last requests left there (an Error Log with
	their form, a search entry of their address) is then in the tables the erasure reads. The
	caller commits."""
	from frappe.deferred_insert import save_to_db
	from frappe.utils.global_search import sync_global_search

	save_to_db()
	sync_global_search()


def purge_site_queues(exact, pattern, deleted=(), strict: bool = False) -> int:
	"""Deleted from the site's Redis: the global search's queued entries that name the person
	(_names_person) or a row the erasure deleted (deleted: {(doctype, name)}); the deferred inserts'
	records that name the person (a list entry of several records loses those records, the others are
	queued again -- a record about a deleted row that does not name them stays: Frappe writes it, and
	the row it names is gone); the rate limits' keys that name them; the Recorder's requests and the
	Monitor's transactions that name them (RECORDER_HASHES, MONITOR_LIST). strict (in the erasure):
	Redis out of reach is a fault; after the commit it is logged without detail. How many entries and
	keys."""
	removed = 0
	deleted = {tuple(item) for item in deleted}
	try:
		cache = frappe.cache
		search = cache.make_key(SEARCH_QUEUE)
		for raw in cache.lrange(SEARCH_QUEUE, 0, -1) or []:
			text = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw)
			try:
				item = json.loads(text)
			except ValueError:
				item = {}
			row = (item.get("doctype"), item.get("name")) if isinstance(item, dict) else None
			if row in deleted or _names_person(text, exact, pattern):
				removed += cache.lrem(search, 0, raw)
		for key in cache.get_keys(DEFERRED_PREFIX):
			for raw in cache.execute_command("LRANGE", key, 0, -1) or []:
				text = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw)
				if not _names_person(text, exact, pattern):
					continue
				try:
					records = json.loads(text)
				except ValueError:
					records = []
				records = [records] if isinstance(records, dict) else records if isinstance(records, list) else []
				kept = [record for record in records if not _names_person(json.dumps(record), exact, pattern)]
				# The entry out and the other people's records back in one step (Redis runs a script
				# whole): a failure between them never loses someone else's record. 0: the scheduler's
				# save_to_db took it meanwhile -- it is in the database, which the erasure reads (docs/privacy.md).
				removed += int(cache.eval(_REQUEUE, 1, key, raw, json.dumps(kept) if kept else "") or 0)
		limits = []
		for key in cache.get_keys(RATE_LIMIT_PREFIX):
			name = key.decode("utf-8", "replace") if isinstance(key, bytes) else str(key)
			if any(f":{value}:" in name + ":" for value in exact) or (pattern and pattern.search(name)):
				limits.append(key)
		if limits:
			cache.delete_value(limits, make_keys=False)
			removed += len(limits)
		removed += _purge_recorder(cache, exact, pattern)
		monitor = cache.make_key(MONITOR_LIST)
		for raw in cache.execute_command("LRANGE", monitor, 0, -1) or []:
			text = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw)
			if _names_person(text, exact, pattern):
				removed += cache.lrem(monitor, 0, raw)
	except Exception as error:
		if strict:
			raise
		_log_after_commit("sopho_lms: an erasure's queued entries were not purged", error)
	return removed


def _purge_recorder(cache, exact, pattern) -> int:
	"""The Recorder's requests (RECORDER_HASHES, values pickled by frappe.cache.hset) that name the
	person -- in any of its hashes -- deleted from every one of them. How many requests."""
	import pickle

	uuids = set()
	for name in RECORDER_HASHES:
		for field, raw in (cache.execute_command("HGETALL", cache.make_key(name)) or {}).items():
			try:
				value = pickle.loads(raw)
			except Exception:
				value = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw)
			text = value if isinstance(value, str) else json.dumps(value, default=str)
			if _names_person(text, exact, pattern):
				uuids.add(field)
	for name in RECORDER_HASHES:
		if uuids:
			cache.execute_command("HDEL", cache.make_key(name), *sorted(uuids))
	return len(uuids)


def job_record_terms() -> dict:
	"""How long RQ keeps the bench's job records (seconds), as Frappe enqueues them: a finished
	job's (rq_results_ttl, RQ_RESULTS_TTL) and a failed one's (rq_job_failure_ttl,
	RQ_JOB_FAILURE_TTL). A job records its arguments and the session's user -- the person's name
	(their address) for a job enqueued in their session; purge_job_records deletes what it reaches
	after an erasure, what ran meanwhile expires at these terms (docs/privacy.md)."""
	from frappe.utils.background_jobs import RQ_JOB_FAILURE_TTL, RQ_RESULTS_TTL

	return {
		"finishedSeconds": cint(frappe.conf.get("rq_results_ttl") or RQ_RESULTS_TTL),
		"failedSeconds": cint(frappe.conf.get("rq_job_failure_ttl") or RQ_JOB_FAILURE_TTL),
	}


def _job_names_person(job, site: str, exact, pattern, waiting: bool = False) -> bool:
	"""A job of this site enqueued in the person's session, or -- a job that has ended (finished,
	failed, canceled) -- whose arguments (its stored data: also an object's fields a repr does not
	show), description or error name their address. A job still waiting (queued, deferred,
	scheduled) is someone else's work when it only names them among its arguments (LMS's
	recalculate_progress of a course's members): it is left to run, and its record expires at the
	RQ terms (docs/privacy.md)."""
	from frappe.utils.background_jobs import get_queue_args

	args = get_queue_args(job) or {}
	if args.get("site") != site:
		return False
	if args.get("user") in exact:
		return True
	if pattern is None or waiting:
		return False
	texts = [repr(args), job.description or ""]
	try:
		texts += _stored_strings(job.data)
	except Exception as error:
		if _is_redis_fault(error):
			raise
	try:
		texts.append(job.exc_info or "")
	except Exception as error:
		if _is_redis_fault(error):
			raise
	return any(isinstance(text, str) and pattern.search(text) for text in texts)


# Someone else's mailing waiting to run that would write the person's address into a new Email Queue
# and mail them after the erasure: Frappe's QueueBuilder.send_emails (a mail queued separately per
# recipient -- an Auto Email Report, a mail to more than 100 -- runs in a job of up to 1000
# recipients, MAILING_RECIPIENTS in its arguments, the builder's own lists MAILING_BUILDER_LISTS).
# The person is taken out of it, the others still get theirs; a job left with no recipient goes.
MAILINGS = ("frappe.email.doctype.email_queue.email_queue.QueueBuilder.send_emails",)
MAILING_RECIPIENTS = ("final_recipients",)
MAILING_BUILDER_LISTS = ("_recipients", "_cc", "_bcc")

# Write a job's new data and description, only while its record exists (a record that ended and
# expired meanwhile is not made again, without its term) and still holds the data it was read with
# (another erasure that rewrote it meanwhile is not undone: -1, read again).
_SET_JOB_DATA = """
if redis.call('EXISTS', KEYS[1]) == 0 then return 0 end
if redis.call('HGET', KEYS[1], 'data') ~= ARGV[3] then return -1 end
redis.call('HSET', KEYS[1], 'data', ARGV[1], 'description', ARGV[2])
return 1
"""
MAILING_ATTEMPTS = 5


def _mailing_without(job, site: str, exact, pattern) -> str | None:
	"""A waiting job of this site that is a mailing (MAILINGS) to the person: "rewritten" (the person
	taken out of its recipients and its builder's lists, the record written again -- its data and its
	description, which RQ made from the arguments), "empty" (no other recipient: the caller deletes
	it), or None (no mailing, or not to them). Read and written by compare-and-set: two erasures at
	once of people in one mailing each take their own out of what the other wrote; one that keeps
	losing the race is Redis's fault (the erasure rolled back and run again)."""
	from redis.exceptions import WatchError

	for _attempt in range(MAILING_ATTEMPTS):
		state = _mailing_attempt(job, site, exact, pattern)
		if state != "conflict":
			return state
	raise WatchError("a mailing's job record kept changing while the person was taken out of it")


def _mailing_attempt(job, site: str, exact, pattern) -> str | None:
	from frappe.utils.background_jobs import get_queue_args

	raw = job.connection.hget(job.key, "data")
	if raw is None:
		return None
	job.data = zlib.decompress(raw)
	args = get_queue_args(job) or {}
	if args.get("site") != site:
		return None
	method = args.get("method")
	builder = getattr(method, "__self__", None)
	if builder is None or f"{type(builder).__module__}.{type(builder).__qualname__}.{getattr(method, '__name__', '')}" not in MAILINGS:
		return None
	folded = {value.casefold() for value in exact}

	def theirs(value) -> bool:
		return isinstance(value, str) and (value.strip().casefold() in folded or bool(pattern and pattern.search(value)))

	def without(values):
		items = [item.strip() for item in re.split(r"[,;\n]", values)] if isinstance(values, str) else values
		if not isinstance(items, list | tuple):
			return values, False
		kept = [item for item in items if item and not theirs(item)]
		return kept, len(kept) != len([item for item in items if item])

	kwargs = args.get("kwargs") or {}
	changed = False
	for field in MAILING_RECIPIENTS:
		kwargs[field], dropped = without(kwargs.get(field) or [])
		changed |= dropped
	for field in MAILING_BUILDER_LISTS:
		if getattr(builder, field, None):
			value, dropped = without(getattr(builder, field))
			setattr(builder, field, value)
			changed |= dropped
	if not changed:
		return None
	if not any(kwargs.get(field) for field in MAILING_RECIPIENTS):
		return "empty"
	args["kwargs"] = kwargs
	job.kwargs = args
	written = int(job.connection.eval(_SET_JOB_DATA, 1, job.key, zlib.compress(job.data), job.get_call_string() or "", raw) or 0)
	return "conflict" if written < 0 else "rewritten" if written else None


def _stored_strings(data) -> list:
	"""The strings in a job's stored data (RQ's pickle) -- its text and bytes values, each one apart
	(read as plain text, a pickle's length byte before a string would read as part of an address).
	Not a pickle: the data as text."""
	import pickletools

	if not isinstance(data, bytes):
		return [str(data or "")]
	try:
		return [
			arg if isinstance(arg, str) else bytes(arg).decode("utf-8", "replace")
			for _op, arg, _pos in pickletools.genops(data)
			if isinstance(arg, str | bytes | bytearray)
		]
	except Exception:
		return [data.decode("utf-8", "replace")]


# The RQ registries of a queue read for the person's job records, and whether their jobs are still
# waiting to run (_job_names_person). The queue itself: waiting.
RQ_REGISTRIES = (
	("finished_job_registry", False),
	("failed_job_registry", False),
	("canceled_job_registry", False),
	("deferred_job_registry", True),
	("scheduled_job_registry", True),
)


def _is_redis_fault(error: Exception) -> bool:
	"""Redis out of reach (or refusing): a fault of the whole purge, never one record's."""
	from redis.exceptions import RedisError

	return isinstance(error, RedisError | OSError)


def purge_job_records(site: str, exact, pattern, strict: bool = False) -> int:
	"""The bench's RQ job records of this site that name the person (_job_names_person) -- queued,
	finished, failed, deferred, scheduled or canceled -- and a mailing waiting to run to them and
	others (_mailing_without: the person taken out of it; deleted when no one else is left) --
	deleted with their results (rq:results:<id>,
	which hold a failed job's error and a finished one's value: RQ's Job.delete leaves them): in the
	erasure's transaction (strict: a fault -- Redis out of reach -- is raised, and the erasure is
	rolled back) and after its commit (a fault logged without detail). A job running then is left: it
	finishes or fails, and its record expires at job_record_terms(). How many were deleted or
	rewritten."""
	from rq.job import Job
	from rq.results import Result

	from frappe.utils.background_jobs import get_queues, get_redis_conn

	deleted = 0
	try:
		connection = get_redis_conn()
		for queue in get_queues(connection=connection):
			ids = {job_id: True for job_id in queue.get_job_ids()}
			for registry, waiting in RQ_REGISTRIES:
				for job_id in getattr(queue, registry).get_job_ids():
					ids[job_id] = ids.get(job_id, False) or waiting
			for chunk in _chunks(sorted(ids)):
				try:
					jobs = Job.fetch_many(chunk, connection=connection)
				except Exception as error:
					if _is_redis_fault(error):
						raise
					# One record that does not load spoils the batch: one by one, that one skipped.
					jobs = []
					for job_id in chunk:
						try:
							jobs.append(Job.fetch(job_id, connection=connection))
						except Exception as error:
							if _is_redis_fault(error):
								raise
							continue
				for job in jobs:
					waiting = ids.get(job.id, False) if job else False
					try:
						names_person = bool(job) and _job_names_person(job, site, exact, pattern, waiting)
						if job and not names_person and waiting:
							mailing = _mailing_without(job, site, exact, pattern)
							if mailing == "rewritten":
								deleted += 1
							names_person = mailing == "empty"
					except Exception as error:
						if _is_redis_fault(error):
							raise
						# One job that does not load (a renamed method, another app's object) is skipped.
						continue
					if names_person:
						# A delete that fails is Redis's fault: never skipped.
						Result.delete_all(job)
						job.delete()
						deleted += 1
	except Exception as error:
		if strict:
			raise
		_log_after_commit("sopho_lms: an erasure's job records were not purged", error)
	return deleted


ERASERS = {PROFILE_1: erase_profile_1}


def _former(row) -> list:
	try:
		names = json.loads(row.former_names) if row and row.former_names else []
	except ValueError:
		names = []
	return [name for name in names if isinstance(name, str) and name]


def _identifiers(user: str, former=()) -> dict:
	"""What names the person: the user's name and e-mail -- equal (exact) and inside text as whole
	addresses (inside, like) -- and their former addresses that no user holds now (inside text only). Their full name and username are not searched
	for: where a row holds them, it fetched them from the person (_scrub_fetched)."""
	row = frappe.db.get_value("User", user, ["name", "email"], as_dict=True) or {}
	exact = {value for value in (user, row.get("email")) if value}
	# A former address another user holds now is theirs: never searched for. Former addresses
	# select no row and clear no link -- they are looked for in text only. Read as committed now; a
	# user who takes one of them while the erasure runs is caught at its end (_former_taken).
	former = {
		value
		for value in former
		if value not in exact
		and not frappe.db.sql(
			"select 1 from `tabUser` where `name` = %s or `email` = %s lock in share mode", (value, value)
		)
	}
	inside = {value for value in exact | former if "@" in value and len(value) >= 6}
	like = set()
	for value in inside:
		for variant in (value, quote(value, safe="")):
			like.add("%" + _like_escape(variant) + "%")
	return {"exact": sorted(exact), "inside": sorted(inside), "like": sorted(like), "former": sorted(former)}


# Another user's address is never rewritten by the text steps: it is theirs (the person's own User
# is deleted before them), and a former address of the person found there at the end is what
# _former_taken looks for.
USER_IDENTITY = {("tabUser", "name"), ("tabUser", "email")}
# Frappe's tables of the user that are no doctype (no _personal_rows): their defaults and saved list
# settings, by the user's name; the password row (__Auth, doctype User) apart.
USER_TABLES = (("tabDefaultValue", "parent"), ("__UserSettings", "user"))
# The user's password row: __Auth's rows of doctype User named by them.
USER_AUTH = ("__Auth", "User")


def _former_taken(values: dict) -> bool:
	"""A former address searched for is now held by a user (one made or renamed while the erasure
	ran: under READ COMMITTED nothing kept the address free). Read as committed now, after every
	write of the erasure -- a user inserted before a write that touched it is committed by now (the
	write waited for its lock) and is seen: the erasure is then a fault, rolled back, and run again
	without that address."""
	former = [value for value in values.get("former", []) if value]
	if not former:
		return False
	return bool(
		frappe.db.sql(
			"select 1 from `tabUser` where `name` in %s or `email` in %s limit 1 lock in share mode",
			(tuple(former), tuple(former)),
		)
	)


def _personal_rows(user: str, values: dict, lock: bool = False, text_only: dict | None = None) -> dict:
	"""doctype -> names of every row erase profile 1 deletes as the person's (and the export holds):
	LEARNING, DEPENDENT, every app's user_data_fields (Frappe's, sopho_lms's, a connector's -- but
	the User itself and the files, apart), FRAPPE_PERSONAL, and the FRAPPE_TEXT rows naming their
	e-mail as a whole address. text_only (filled when given): doctype -> the names found only
	because their free text mentions the person (the export gives excerpts of them)."""
	rows = {}
	# Rows found only because their free text names the person (an address among a group mail's
	# recipients, a mention in a log): theirs to erase, someone else's to export whole.
	mentioned = {}
	owned = {}

	def add(doctype, names, mention=False):
		if names:
			rows.setdefault(doctype, set()).update(names)
			(mentioned if mention else owned).setdefault(doctype, set()).update(names)

	for doctype, field in LEARNING.items():
		if _has_table(doctype) and _has_column(doctype, field):
			add(doctype, _select(doctype, field, values["exact"], lock))
	for doctype, (field, parent) in DEPENDENT.items():
		if _has_table(doctype) and rows.get(parent):
			add(doctype, _select(doctype, field, rows[parent], lock))
	for entry in frappe.get_hooks("user_data_fields") or []:
		doctype = entry.get("doctype")
		field = entry.get("filter_by") or "owner"
		if doctype in ("User", "File") or not doctype or not _has_table(doctype) or not _has_column(doctype, field):
			continue
		df = frappe.get_meta(doctype).get_field(field)
		add(doctype, _select(doctype, field, values["exact"], lock))
		if not df or df.fieldtype != "Link":
			add(doctype, _mentioning(doctype, (field,), values), mention=True)
	for doctype, fields in FRAPPE_PERSONAL.items():
		if _has_table(doctype):
			for field in fields:
				if _has_column(doctype, field):
					add(doctype, _select(doctype, field, values["exact"], lock))
	for doctype, fields in FRAPPE_TEXT.items():
		if _has_table(doctype):
			add(doctype, _mentioning(doctype, fields, values), mention=True)
	# The trail documents about these rows (a communication about an enrolment, a reply to it, a
	# gateway's request about a payment): the person's as well -- the erasure deletes them with their
	# rows (_delete_rows), the export holds them. One walk over every kind of trail document at once:
	# a communication about a request about a payment is found whichever comes first.
	trails = [(trail, *next((t, n) for d, t, n in TRAIL if d == trail)) for trail in sorted(TRAIL_DOCUMENTS)]
	trails = [entry for entry in trails if _has_table(entry[0])]
	# (doctype, mention): a trail document of the person's own row is theirs; one about a row that
	# only mentions them (a reply to someone else's mail) is erased with it but exported as excerpts.
	pending = {}
	for doctype, names in rows.items():
		own = owned.get(doctype, set())
		pending.setdefault((doctype, False), set()).update(names & own)
		pending.setdefault((doctype, True), set()).update(names - own)
	# Visited per kind and doctype: a row reached as a mention is still followed as the person's own
	# when its own path reaches it (the person's reply inside someone else's thread), and own wins.
	seen = {}
	while pending:
		(doctype, mention), names = pending.popitem()
		for trail, type_field, name_field in trails:
			for chunk in _chunks(sorted(names)):
				found = {
					row[0]
					for row in frappe.db.sql(
						f"select `name` from `tab{trail}` where `{type_field}` = %s and `{name_field}` in %s{_locking()}",
						(doctype, tuple(chunk)),
					)
				} - seen.get((trail, mention), set())
				if found:
					seen.setdefault((trail, mention), set()).update(found)
					add(trail, found, mention=mention)
					pending.setdefault((trail, mention), set()).update(found)
	if text_only is not None:
		for doctype, names in mentioned.items():
			rest = names - owned.get(doctype, set())
			if rest:
				text_only[doctype] = rest
	return {doctype: sorted(names) for doctype, names in rows.items()}


def _attached_files(user: str, rows: dict) -> set:
	"""File rows attached to the person's User or to their rows."""
	names = set(_attachments("User", [user]))
	for doctype, ids in rows.items():
		names |= set(_attachments(doctype, ids))
	return names


def _delete_file(name: str, subject: str | None = None) -> int:
	"""Delete a File row (raw: its existence read as committed now, which Frappe's delete_doc
	would read from this transaction's snapshot) and, after the commit, its file and thumbnail
	on disk -- unless another File row names the same file (Frappe's own rule), as the rows are then
	(erased_files.py). 1 when deleted."""
	row = frappe.db.sql(
		"select `file_url`, `thumbnail_url`, ifnull(`is_folder`, 0) from `tabFile` where `name` = %s for update",
		(name,),
	)
	if not row or row[0][2]:
		return 0
	url, thumbnail, _folder = row[0]
	frappe.db.sql("delete from `tabFile` where `name` = %s", (name,))
	if _table_exists("__global_search"):
		frappe.db.sql("delete from `__global_search` where `doctype` = 'File' and `name` = %s", (name,))
	# Looked at now, too: the erasure's later steps rewrite the person's address in the rows that stay.
	if url and not erased_files._named(url):
		erased_files.record(url, subject)
	if thumbnail and not erased_files._named(thumbnail):
		erased_files.record(thumbnail, subject)
	return 1


# LMS's course export (lms.lms.course_import_export): a ZIP with course.json and the instructors'
# and evaluator's names, e-mails and images, kept as a private File attached to nothing, named
# <course>_<YYYYmmdd_HHMMSS>_<8 hex>.zip.
COURSE_EXPORT_MEMBER = "course.json"
COURSE_EXPORT_NAME = r"^/private/files/.+_[0-9]{8}_[0-9]{6}_[0-9a-f]{8}\.zip$"
EXPORT_MEMBER_LIMIT = 64 * 1024 * 1024
# What one course export may make an erasure read: past it the export cannot be checked (docs/privacy.md)
# -- an erasure is never held up for long by an archive, and never guesses whether it names the
# person.
EXPORT_ARCHIVE_LIMIT = 256 * 1024 * 1024
EXPORT_MEMBERS_LIMIT = 10000
# The central directory zipfile reads whole into memory before anything else (its size from the
# archive's end record): an archive whose directory is larger is not opened at all.
EXPORT_DIRECTORY_LIMIT = 8 * 1024 * 1024


class UnverifiableArchive(PrivacyFault):
	"""Course exports that cannot be checked for the person within the budget (or at all: a member
	zipfile cannot read). files: their File rows' names (Frappe's random hashes, no personal
	data) -- the fault's answer carries them (commands.py), so the operator knows what to delete
	or re-export before running the erasure again (docs/privacy.md)."""

	def __init__(self, files):
		self.files = sorted(files)
		super().__init__(f"course exports that cannot be checked for the person: {', '.join(self.files)}; see docs/privacy.md")


def _course_exports_naming(values: dict) -> set:
	"""The File rows of LMS's course exports (private ZIPs attached to nothing, with a course.json)
	whose JSON members name the person's e-mail (current or former, as a whole address): deleted
	with the person. Other files' contents are not read (docs/privacy.md). A course export that cannot be
	checked (_archive_verdict) makes the erasure a fault naming it (UnverifiableArchive)."""
	if not values["inside"]:
		return set()
	pattern = _pattern(values)
	found, unverifiable = set(), set()
	rows = frappe.db.sql(
		"select `name`, `file_url` from `tabFile` where `is_private` = 1 and ifnull(`is_folder`, 0) = 0 "
		"and lower(`file_url`) like '/private/files/%%.zip' "
		f"and (ifnull(`attached_to_doctype`, '') = '' or ifnull(`attached_to_name`, '') = ''){_locking()}"
	)
	for name, url in rows:
		path = _file_path(url)
		if not path or os.path.islink(path) or not os.path.isfile(path):
			continue
		verdict = _archive_verdict(path, pattern, bool(re.match(COURSE_EXPORT_NAME, url)))
		if verdict == "names":
			found.add(name)
		elif verdict == "unverifiable":
			unverifiable.add(name)
	if unverifiable:
		# Whether they name the person cannot be told: a fault, never a guess (deleting someone
		# else's archive, or keeping the person's data). The operator deletes or re-exports them
		# (docs/privacy.md), then the erasure runs again.
		raise UnverifiableArchive(unverifiable)
	return found


def _archive_verdict(path: str, pattern, export_named: bool) -> str:
	"""names / clean / skip (not a course export) / unverifiable, for one ZIP. The archive's end
	record is the one zipfile itself takes (zipfile._EndRecData: its ZIP64 values for a ZIP64
	archive -- a course export with videos past 4 GiB is one), read before the central directory
	is: a directory larger than EXPORT_DIRECTORY_LIMIT is never read. An archive whose directory
	is not read (too large, or no archive zipfile opens) is unverifiable when its name is LMS's
	export's (COURSE_EXPORT_NAME), else skipped -- any user may upload a ZIP attached to nothing,
	and whether it is a course export cannot be told. One with a course.json is checked within
	the budget (EXPORT_MEMBERS_LIMIT entries, EXPORT_MEMBER_LIMIT per JSON member,
	EXPORT_ARCHIVE_LIMIT in all) -- past it, or with a JSON member zipfile cannot read (damaged,
	encrypted, an unknown compression), unverifiable; one without a course.json is skipped."""
	import zipfile

	unreadable = "unverifiable" if export_named else "skip"
	try:
		with open(path, "rb") as data:
			record = zipfile._EndRecData(data)
		if record is None or record[zipfile._ECD_SIZE] > EXPORT_DIRECTORY_LIMIT:
			return unreadable
		with zipfile.ZipFile(path) as archive:
			members = archive.infolist()
			if COURSE_EXPORT_MEMBER not in {member.filename for member in members}:
				return "skip"
			json_members = [member for member in members if member.filename.endswith(".json")]
			if (
				len(members) > EXPORT_MEMBERS_LIMIT
				or any(member.file_size > EXPORT_MEMBER_LIMIT for member in json_members)
				or sum(member.file_size for member in json_members) > EXPORT_ARCHIVE_LIMIT
			):
				return "unverifiable"
			try:
				for member in json_members:
					if pattern.search(archive.read(member).decode("utf-8", "replace")):
						return "names"
			except Exception:
				# zlib.error, EOFError, a bad CRC, an encrypted or unknown member: unread is unchecked.
				return "unverifiable"
			return "clean"
	except Exception:
		# The file or its directory cannot be read (gone meanwhile, damaged, a multi-disk archive).
		return unreadable


def _attachments(doctype: str, names) -> list:
	found = []
	for chunk in _chunks(sorted(set(names))):
		found += [
			row[0]
			for row in frappe.db.sql(
				f"select `name` from `tabFile` where `attached_to_doctype` = %s and `attached_to_name` in %s{_locking()}",
				(doctype, tuple(chunk)),
			)
		]
	return found


def _owned_files(user: str) -> set:
	"""Files the person uploaded that are attached to nothing (public or private); a file they
	attached to someone else's row or to the company's content stays that row's."""
	return {
		row[0]
		for row in frappe.db.sql(
			"select `name` from `tabFile` where `owner` = %s and ifnull(`is_folder`, 0) = 0 "
			f"and (ifnull(`attached_to_doctype`, '') = '' or ifnull(`attached_to_name`, '') = ''){_locking()}",
			(user,),
		)
	}


# The tables whose text does not keep an upload in use: the File rows themselves and the history.
UNREFERENCED_SKIP = frozenset({"tabFile", "tabVersion", "tabDeleted Document", "__global_search"})


def _unreferenced(names: set, user: str | None = None) -> set:
	"""Of the File rows, those whose URL no text column of the database names (but the File table
	and the history -- versions, deleted documents, the global search): an image a course shows
	stays."""
	urls = {}
	missing = set()
	for name in names:
		row = frappe.db.sql(f"select `file_url` from `tabFile` where `name` = %s{_locking()}", (name,))
		if row and row[0][0]:
			urls.setdefault(row[0][0], set()).add(name)
		else:
			missing.add(name)
	if not urls:
		return set(names)
	used = set()
	skip = UNREFERENCED_SKIP
	patterns = ["%" + _like_escape(url) + "%" for url in urls]
	# A URL as a whole: not the start of a longer file name (/files/a.pdf inside /files/a.pdf.sig).
	whole = {url: re.compile(re.escape(url) + r"(?![A-Za-z0-9._\-~%/])") for url in urls}
	for table, column, _length in _columns():
		if table in skip or column in STRUCTURE_COLUMNS:
			continue
		where = " or ".join(f"`{column}` like %s" for _pattern in patterns)
		args = list(patterns)
		if table == "tabUser" and user:
			# The person's own User row is about to go: it keeps nothing.
			where = f"({where}) and `name` != %s"
			args.append(user)
		for (text,) in frappe.db.sql(f"select `{column}` from `{table}` where {where}{_locking()}", args):
			used |= {url for url in urls if isinstance(text, str) and whole[url].search(text)}
		if len(used) == len(urls):
			break
	return {name for url, files in urls.items() if url not in used for name in files} | missing


def _delete_rows(doctype: str, names, counts: dict, files: set, depth: int = 0, gone: set | None = None):
	"""Delete rows (raw: no controller, no Deleted Document) with their child rows, attachments
	(collected into files), their trail (TRAIL; a communication about them as a document of its
	own, with its attachments; the global search) and clear the links of other rows to them. gone
	(when given): every (doctype, name) deleted, the trail documents too."""
	names = sorted({name for name in names if name})
	if not names:
		return
	meta = frappe.get_meta(doctype)
	for chunk in _chunks(names):
		for df in meta.get_table_fields():
			frappe.db.delete(df.options, {"parent": ("in", chunk), "parenttype": doctype})
		files.update(_attachments(doctype, chunk))
		for trail, type_field, name_field in TRAIL:
			if not _has_table(trail) or (trail == doctype and trail not in TRAIL_DOCUMENTS):
				continue
			if trail in TRAIL_DOCUMENTS and depth < 8:
				found = [
					row[0]
					for row in frappe.db.sql(
						f"select `name` from `tab{trail}` where `{type_field}` = %s and `{name_field}` in %s{_locking()}",
						(doctype, tuple(chunk)),
					)
				]
				_delete_rows(trail, found, counts, files, depth + 1, gone)
			else:
				# Named first: a trail row (a to-do about the row, its version) leaves no search entry, in
				# the table or in the queue (gone).
				found = [
					row[0]
					for row in frappe.db.sql(
						f"select `name` from `tab{trail}` where `{type_field}` = %s and `{name_field}` in %s{_locking()}",
						(doctype, tuple(chunk)),
					)
				]
				if found:
					frappe.db.delete(trail, {"name": ("in", found)})
					if _table_exists("__global_search"):
						frappe.db.sql("delete from `__global_search` where `doctype` = %s and `name` in %s", (trail, tuple(found)))
					if gone is not None:
						gone.update((trail, name) for name in found)
		if _table_exists("__global_search"):
			frappe.db.sql("delete from `__global_search` where `doctype` = %s and `name` in %s", (doctype, tuple(chunk)))
		frappe.db.delete(doctype, {"name": ("in", chunk)})
		for parent, field in _link_fields(doctype):
			if _has_table(parent):
				frappe.db.sql(f"update `tab{parent}` set `{field}` = NULL where `{field}` in %s", (tuple(chunk),))
	_count(counts, doctype, len(names))
	if gone is not None:
		gone.update((doctype, name) for name in names)


# The doctypes whose names a person's own words make (an Address is named after its title -- LMS's
# checkout gives it the person's full name): their counters go with the person's rows. Other
# doctypes' counters stay (dropped, a counter would hand an old name out again). An Address's
# counter is keyed <address_title>-<address_type>- (Frappe's Address.autoname: the plain name takes
# the type translated, the numbered ones -- and the counter -- the type as stored).
SERIES_DOCTYPES = ("Address",)
SERIES_KEY = "{address_title}-{address_type}-"
# A name numbered by a naming series: its counter's key is the name's prefix -- read too, for an
# address whose title or type was edited after it was named (its counter is the old one's).
SERIES_NAME = r"^(.+-)[0-9]+$"


def _series_of(rows: dict) -> dict:
	"""{counter key: [(title, type)]} of the person's rows in SERIES_DOCTYPES, read before they are
	deleted -- the counters locked now (exclusive), in the order of an address's insert (its
	counter, then its row)."""
	keys = {}
	if not _table_exists("tabSeries"):
		return keys
	for doctype in SERIES_DOCTYPES:
		names = [name for name in rows.get(doctype, []) if isinstance(name, str) and name]
		if not names or not _has_table(doctype):
			continue
		# From the name as well (an address retitled after it was named): a numbered one's prefix, a
		# plain one's own key -- only when it ends in one of Address's types, the scheme Address's
		# names take (tabSeries is every doctype's: a renamed address named like another doctype's
		# series, QTS-2026-00001, does not touch it; one renamed into another doctype's series that
		# itself ends in an Address type is a known gap, docs/privacy.md).
		kinds = [kind for kind in (frappe.get_meta(doctype).get_field("address_type").options or "").split("\n") if kind]
		for name in names:
			match = re.match(SERIES_NAME, name)
			key = match.group(1) if match else name + "-"
			if any(key.endswith(f"-{kind}-") and len(key) > len(kind) + 2 for kind in kinds):
				keys.setdefault(key, set())
		for chunk in _chunks(sorted(names)):
			for title, kind in frappe.db.sql(
				f"select `address_title`, `address_type` from `tab{doctype}` where `name` in %s{_locking()}", (tuple(chunk),)
			):
				title, kind = (title or "").strip(), (kind or "").strip()
				if title and kind:
					keys.setdefault(SERIES_KEY.format(address_title=title, address_type=kind), set()).add((title, kind))
	found = {}
	for chunk in _chunks(sorted(keys)):
		for (key,) in frappe.db.sql("select `name` from `tabSeries` where `name` in %s order by `name` for update", (tuple(chunk),)):
			found[key] = sorted(keys[key])
	return found


def _drop_series(series: dict, counts: dict):
	"""The naming-series counters of the person's deleted addresses (_series_of: <title>-Billing-1
	keeps <title>-Billing- in tabSeries, whatever language the plain name took its type in) --
	deleted when no address of that title and type is left (by its fields: a plain name holds the
	type translated) and no row is named by the key. One another row still uses (a namesake's
	address) stays: it names them as much."""
	for key, pairs in sorted(series.items()):
		used = frappe.db.sql(
			"select 1 from `tabAddress` where `name` like %s or `name` = %s limit 1 lock in share mode",
			(_like_escape(key) + "%", key[:-1]),
		)
		for title, kind in pairs:
			used = used or frappe.db.sql(
				"select 1 from `tabAddress` where trim(`address_title`) = %s and trim(`address_type`) = %s limit 1 lock in share mode",
				(title, kind),
			)
		if used:
			continue
		frappe.db.sql("delete from `tabSeries` where `name` = %s", (key,))
		_count(counts, "seriesDropped", 1)


# What a shared address keeps when the person goes from it: nothing of theirs (_keep_shared_addresses)
# -- their e-mail, and the phone and fax an address carrying their e-mail holds (Frappe's own
# redact_fields of Address, filtered by email_id).
SHARED_ADDRESS_CLEARED = ("email_id", "phone", "fax")
# An address named after the person (_named_after): what of the address is read, what of the
# person, and how names are compared -- Unicode NFKC, casefold, the folds (ё as е), whitespace
# collapsed; their e-mail or user name as a whole address anywhere in it (Address.autoname names an
# address made with only a link to the user by the link's name: their e-mail), or every word of their
# first and last name, or of their full name, as whole words in any order ("Lee Ann", "Lee  Ann
# Petrovna"; "Joann Lee School" is not Ann Lee's).
SHARED_ADDRESS_NAMED = {
	"address": ("name", "address_title"),
	"person": ("full_name", "first_name", "middle_name", "last_name"),
	"normalization": "NFKC",
	"folds": (("ё", "е"),),
	# Where a whole address ends: at the end, before what no address holds, before a dot that ends a
	# sentence, or before Address's own suffix -- "-" and one of Address's types ({types}: its
	# options), with a number ("-Billing", "-Billing-1"), or a type translated out of ASCII
	# ("-Выставление счетов"). Any other "-..." is more of a domain (a.li@x.com-team, -team.org).
	"address_end": r"(?=$|[^A-Za-z0-9_.\-]|\.(?![A-Za-z0-9])|-(?:{types})(?:-[0-9]+)?(?![A-Za-z0-9_.\-])|-[^\x00-\x7f])",
}


def _keep_shared_addresses(names, user: str, values: dict, counts: dict) -> list:
	"""Of the person's addresses (their e-mail on it), those that other living people's LMS Payments
	use -- a group's common address LMS's bulk enrolment links to every member's payment -- are kept
	for them: the person's e-mail (SHARED_ADDRESS_CLEARED) and the address's links named by the
	person (Dynamic Link to their User -- or to any row named by their address, which the erasure
	deletes: _delete_named) go, the address stays (addressLinksCleared). Not when the
	address is named after the person (_named_after: their name or their address in its title or
	name -- LMS's checkout makes such an address for the buyer, Frappe one made with only a link to
	them, never a common one) -- it goes, and the others' payments lose the link, as before. The
	names that go."""
	if not _has_table("LMS Payment"):
		return list(names)
	person = frappe.db.get_value("User", user, list(SHARED_ADDRESS_NAMED["person"]), as_dict=True) or {}
	exact = tuple(values["exact"])
	gone = []
	for name in names:
		shared = frappe.db.sql(
			"select 1 from `tabLMS Payment` p join `tabUser` u on u.`name` = p.`member` "
			f"where p.`address` = %s and p.`member` not in %s limit 1{_locking()}",
			(name, exact),
		)
		row = frappe.db.get_value("Address", name, [field for field in SHARED_ADDRESS_NAMED["address"] if field != "name"], as_dict=True) or {}
		texts = [name if field == "name" else row.get(field) for field in SHARED_ADDRESS_NAMED["address"]]
		if not shared or _named_after(texts, person, values):
			gone.append(name)
			continue
		frappe.db.sql(
			f"update `tabAddress` set {', '.join(f'`{field}` = NULL' for field in SHARED_ADDRESS_CLEARED)} where `name` = %s",
			(name,),
		)
		if _has_table("Dynamic Link"):
			frappe.db.sql(
				"delete from `tabDynamic Link` where `parenttype` = 'Address' and `parent` = %s and `link_name` in %s",
				(name, exact),
			)
		_count(counts, "addressLinksCleared", 1)
	return gone


def _normalized_name(text) -> str:
	"""A name as SHARED_ADDRESS_NAMED compares it."""
	text = unicodedata.normalize(SHARED_ADDRESS_NAMED["normalization"], str(text or "")).casefold()
	for source, target in SHARED_ADDRESS_NAMED["folds"]:
		text = text.replace(source, target)
	return " ".join(text.split())


def _address_types() -> list:
	"""Address's types (its address_type options), as _normalized_name compares them."""
	options = frappe.get_meta("Address").get_field("address_type").options if frappe.db.exists("DocType", "Address") else ""
	return sorted({_normalized_name(kind) for kind in (options or "").split("\n") if kind.strip()}, key=len, reverse=True) or ["billing"]


def _named_after(texts, person: dict, values: dict) -> bool:
	"""An address's texts (its name, its title) name the person (SHARED_ADDRESS_NAMED): their e-mail
	or user name as a whole address (an address inside a longer one, a@b.co in aa@b.co, is someone
	else's; one followed by "-Billing" is theirs), or their name's words, all of them, in any order."""
	texts = [_normalized_name(text) for text in texts if text]
	addresses = sorted({_normalized_name(value) for value in [*values["exact"], *values["inside"]] if value}, key=len, reverse=True)
	if addresses:
		# Followed by "-Billing" (Address's name) it is theirs; by "-team.org" it is another address
		# (a domain may hold a hyphen: a.li@x.com-team.org).
		found = re.compile(
			rf"(?<![{_ADDRESS}])(?:{'|'.join(re.escape(value) for value in addresses)})"
			+ SHARED_ADDRESS_NAMED["address_end"].replace("{types}", "|".join(re.escape(kind) for kind in _address_types()))
		)
		if any(found.search(text) for text in texts):
			return True
	words = set()
	for text in texts:
		words |= set(re.findall(r"\w+", text))
	full = re.findall(r"\w+", _normalized_name(person.get("full_name")))
	parts = re.findall(r"\w+", _normalized_name(" ".join(person.get(field) or "" for field in ("first_name", "last_name"))))
	for name in (full, parts):
		# One word alone (a first name only) names the person when it is a whole word of three letters or more.
		if (len(name) >= 2 or (len(name) == 1 and len(name[0]) >= 3)) and set(name) <= words:
			return True
	return False


def _mentioning(doctype: str, fields, values: dict) -> list:
	"""Names of the rows whose text fields mention the person's e-mail (or user name) -- the
	whole address, not a part of a longer one."""
	fields = [field for field in fields if _has_column(doctype, field)]
	if not fields or not values["like"]:
		return []
	where = " or ".join(f"`{field}` like %s" for field in fields for _pattern in values["like"])
	args = [pattern for _field in fields for pattern in values["like"]]
	rows = frappe.db.sql(
		f"select `name`, {', '.join(f'`{f}`' for f in fields)} from `tab{doctype}` where {where}{_locking()}", args
	)
	pattern = _pattern(values)
	return [row[0] for row in rows if any(isinstance(text, str) and pattern.search(text) for text in row[1:])]


def _clear_links(values: dict, counts: dict):
	"""Every Link to User and every e-mail field equal to the person: cleared (NULL). And any setting
	equal to the person's address (a single's value: the company's contact address, a sender) is
	cleared -- the company sets it anew --, not made ERASED by the text steps after it: an address
	the site would send to or show."""
	frappe.db.sql("delete from `tabSingles` where `value` in %s", (tuple(values["exact"]),))
	_count(counts, "settingsCleared", frappe.db._cursor.rowcount)
	for parent, field, issingle in _user_fields():
		if issingle:
			frappe.db.sql(
				"delete from `tabSingles` where `doctype` = %s and `field` = %s and `value` in %s",
				(parent, field, tuple(values["exact"])),
			)
			continue
		if not _has_column(parent, field):
			continue
		frappe.db.sql(f"update `tab{parent}` set `{field}` = NULL where `{field}` in %s", (tuple(values["exact"]),))
		_count(counts, "links", frappe.db._cursor.rowcount)


def _rewrite_owner_fields(values: dict, counts: dict):
	for table, column, _length in _columns(only=("owner", "modified_by")):
		frappe.db.sql(f"update `{table}` set `{column}` = %s where `{column}` in %s", (ERASED, tuple(values["exact"])))
		_count(counts, "ownerFields", frappe.db._cursor.rowcount)


def _delete_named(values: dict, counts: dict):
	"""Rows named by the user's name or e-mail (a settings row per user, an evaluator, a password),
	but in the site's metadata."""
	for table, column, _length in _columns(only=("name",)):
		if table == f"tab{SUBJECT}" or table in METADATA_TABLES:
			continue
		frappe.db.sql(f"delete from `{table}` where `{column}` in %s", (tuple(values["exact"]),))
		deleted = frappe.db._cursor.rowcount
		# A mail account under the person's address is the company's configuration: counted apart,
		# so the operator sees the site lost it (docs/privacy.md).
		_count(counts, "emailAccounts" if table == "tabEmail Account" else "namedRows", deleted)
		doctype = table[3:] if table.startswith("tab") else None
		if deleted and doctype and frappe.db.exists("DocType", doctype):
			# Their child rows (named by the parent's name, which is never rewritten).
			for df in frappe.get_meta(doctype).get_table_fields():
				if _has_table(df.options):
					frappe.db.sql(
						f"delete from `tab{df.options}` where `parent` in %s and `parenttype` = %s",
						(tuple(values["exact"]), doctype),
					)


def _scrub_text(values: dict, counts: dict):
	"""The e-mail (and its URL-encoded form) replaced by ERASED in every text column but the site's
	metadata, as a whole address (an address that only contains it, a@b.co in aa@b.co, stays)."""
	if not values["like"]:
		return
	regex = _sql_regex(values)
	for table, column, length in _columns():
		if column in STRUCTURE_COLUMNS or table in METADATA_TABLES or (table, column) in USER_IDENTITY:
			continue
		# LIKE finds the candidates, the pattern decides: a longer address that only contains the
		# person's is not touched -- also by the unique column's fallback.
		where = "(" + " or ".join(f"`{column}` like %s" for _pattern in values["like"]) + f") and `{column}` regexp %s"
		_rewrite(
			table,
			column,
			length,
			f"regexp_replace(`{column}`, %s, %s)",
			(regex, ERASED),
			where,
			(*values["like"], regex),
			counts,
			"textScrubbed",
		)


def _scrub_exact(values: dict, counts: dict):
	"""A column equal to the person's e-mail or user name, anywhere but the site's metadata: ERASED.
	(A full name or a username equal to someone else's value is never searched for globally: a
	namesake, a course titled so, a field named so. Where a row holds the person's name it has
	fetched it from them -- _scrub_fetched.)"""
	exact = tuple(values["exact"])
	for table, column, length in _columns():
		if column in STRUCTURE_COLUMNS or table in METADATA_TABLES or table == "tabSingles" or (table, column) in USER_IDENTITY:
			continue
		_rewrite(table, column, length, "%s", (ERASED,), f"`{column}` in %s", (exact,), counts, "exactScrubbed")


def _scrub_fetched(values: dict, rows: dict, counts: dict):
	"""Before the links are cleared: every field a row fetched from the person (fetch_from through
	a Link to their User -- a member's or an evaluator's full name, username, image -- or through a
	Link to any of their rows being deleted: a certificate's evaluator, a contact) in the rows
	still linking to them: a text field becomes ERASED, a link, a choice or a date is cleared, a
	number stays (it names nobody). Singles too."""
	targets = {"User", *rows}
	for parent, field, link, target, issingle in _fetched_fields(targets):
		keys = values["exact"] if target == "User" else rows.get(target, [])
		if not keys:
			continue
		kind = _scrub_kind(parent, field)
		if kind is None:
			continue
		if issingle:
			# A locking read (exclusive): the link as it is now, held until the copied field is written.
			linked = frappe.db.sql(
				"select `value` from `tabSingles` where `doctype` = %s and `field` = %s for update", (parent, link)
			)
			if linked and linked[0][0] in keys:
				frappe.db.sql(
					"update `tabSingles` set `value` = %s where `doctype` = %s and `field` = %s",
					(ERASED if kind == "text" else None, parent, field),
				)
				_count(counts, "fetchedScrubbed", 1)
			continue
		if not _has_table(parent) or not _has_column(parent, field) or not _has_column(parent, link):
			continue
		length = _column_length(f"tab{parent}", field)
		for chunk in _chunks(keys):
			if kind == "text":
				_rewrite(f"tab{parent}", field, length, "%s", (ERASED,), f"`{link}` in %s", (tuple(chunk),), counts, "fetchedScrubbed")
			else:
				frappe.db.sql(f"update `tab{parent}` set `{field}` = NULL where `{link}` in %s", (tuple(chunk),))
				_count(counts, "fetchedScrubbed", frappe.db._cursor.rowcount)


# An image or a file fetched from the person (their photo) is cleared, not made ERASED: it is a URL.
CLEARED_TYPES = {"Link", "Dynamic Link", "Select", "Date", "Datetime", "Time", "Duration", "JSON", "Attach", "Attach Image"}
KEPT_TYPES = {"Int", "Float", "Currency", "Percent", "Check", "Rating"}


def _scrub_kind(doctype: str, field: str) -> str | None:
	"""text (ERASED), clear (NULL) or None (a number: kept), by the field's type."""
	fieldtype = frappe.db.get_value("DocField", {"parent": doctype, "fieldname": field}, "fieldtype") or frappe.db.get_value(
		"Custom Field", {"dt": doctype, "fieldname": field}, "fieldtype"
	)
	if fieldtype in KEPT_TYPES:
		return None
	if fieldtype in CLEARED_TYPES:
		return "clear"
	return "text"


def _fetched_fields(targets) -> list[tuple]:
	"""(doctype, field, its link field, the link's target, is single) of every field fetched
	(fetch_from) through a Link to one of targets, standard or custom."""
	rows = frappe.db.sql(
		"select f.parent, f.fieldname, f.fetch_from, d.issingle from `tabDocField` f join `tabDocType` d on d.name = f.parent "
		"where d.is_virtual = 0 and ifnull(f.fetch_from, '') like '%%.%%'"
	)
	rows += frappe.db.sql(
		"select c.dt, c.fieldname, c.fetch_from, d.issingle from `tabCustom Field` c join `tabDocType` d on d.name = c.dt "
		"where d.is_virtual = 0 and ifnull(c.fetch_from, '') like '%%.%%'"
	)
	targets = tuple(sorted(targets))
	links = {}
	for parent, field, target in frappe.db.sql(
		"select parent, fieldname, options from `tabDocField` where fieldtype = 'Link' and options in %s", (targets,)
	) + frappe.db.sql("select dt, fieldname, options from `tabCustom Field` where fieldtype = 'Link' and options in %s", (targets,)):
		links[(parent, field)] = target
	found = set()
	for parent, field, fetch_from, issingle in rows:
		link = fetch_from.split(".", 1)[0]
		if (parent, link) in links:
			found.add((parent, field, link, links[(parent, link)], bool(issingle)))
	return sorted(found)


def _column_length(table: str, column: str):
	rows = frappe.db.sql(
		"select character_maximum_length from information_schema.columns where table_schema = database() "
		"and table_name = %s and column_name = %s",
		(table, column),
	)
	length = rows[0][0] if rows else None
	return length if length and length < 65535 else None


def _rewrite(table, column, length, base, set_args, where, where_args, counts, key):
	"""One column's rewrite to the expression base, cut to the column's length; in a column with a
	unique index, where every row taking the same value would collide, each row takes a value of its
	own (a random suffix that fits the length)."""
	if length:
		plain = f"left({base}, {int(length)})"
		unique = (
			f"concat(left({base}, {int(length) - 33}), '-', md5(rand()))"
			if length >= 34
			# Too short for the marker and a suffix: a random value alone (the base's arguments still bound).
			else f"concat(left(md5(rand()), {int(length)}), left({base}, 0))"
		)
	else:
		plain, unique = base, f"concat({base}, '-', md5(rand()))"
	frappe.db.savepoint(SAVEPOINT)
	try:
		frappe.db.sql(f"update `{table}` set `{column}` = {plain} where {where}", (*set_args, *where_args))
		rows = frappe.db._cursor.rowcount
	except Exception as error:
		frappe.db.rollback(save_point=SAVEPOINT)
		if not (isinstance(error, frappe.DuplicateEntryError) or frappe.db.is_duplicate_entry(error)):
			raise
		frappe.db.sql(f"update `{table}` set `{column}` = {unique} where {where}", (*set_args, *where_args))
		rows = frappe.db._cursor.rowcount
	else:
		frappe.db.release_savepoint(SAVEPOINT)
	_count(counts, key, rows)


# --- Check ------------------------------------------------------------------------------------


SNAPSHOT_PROBLEM = "privacy: innodb_snapshot_isolation is ON; this app needs it OFF (README, Requirements)"
SNAPSHOT_REMEDY = (
	"innodb_snapshot_isolation is ON (the default since MariaDB 11.6.2). Saving results and erasing a person then fail "
	"with error 1020 (\"Record has changed since last read\").\n"
	"Put this under [mysqld] in the server's configuration and restart it:\n"
	"    innodb_snapshot_isolation = OFF"
)


def check() -> list[str]:
	"""Problems of erase profile 1 on this site: a link to User (or an e-mail field) in LMS's or
	sopho_lms's doctypes that is neither the person's learning data (LEARNING) nor reviewed as
	someone else's row (CLEARED), a link to a learning doctype from them that is neither a
	dependent (DEPENDENT) nor reviewed (LINKS_CLEARED), a learning doctype that is gone, and a
	database the generic steps were not written for; and those of the second part -- a surface open
	to guests (public_access.check), a log kept longer (retention.check), Frappe's self-service requests
	back (privacy_requests.check). After every migrate and in the tests."""
	problems = []
	if frappe.db.db_type != "mariadb":
		problems.append(f"privacy: erase profile 1 is written for MariaDB, this site runs {frappe.db.db_type}")
	elif snapshot_isolation():
		# MariaDB 11.8's default: a locking read of a row committed after the transaction's snapshot
		# fails (ER_CHECKREAD, 1020) under REPEATABLE READ -- the locking reads after a member's lock
		# (results, completion) and the erasure's locking reads rely on reading such rows.
		problems.append(SNAPSHOT_PROBLEM)
	apps = {"lms", "sopho_lms"}
	modules = {row.name for row in frappe.get_all("Module Def", filters={"app_name": ("in", list(apps))}, fields=["name"])}
	doctypes = {row.name for row in frappe.get_all("DocType", filters={"module": ("in", list(modules))}, fields=["name"])}
	learning_fields = {(doctype, field) for doctype, field in LEARNING.items()}
	for parent, field, _issingle in _user_fields():
		if parent in doctypes and (parent, field) not in learning_fields and (parent, field) not in CLEARED:
			problems.append(f"privacy: {parent}.{field} names a user and is not classified for erase profile 1")
	targets = set(LEARNING) | set(DEPENDENT)
	for doctype in targets:
		if doctype in doctypes:
			for parent, field in _link_fields(doctype):
				if parent in doctypes and parent not in targets and (parent, field) not in LINKS_CLEARED:
					problems.append(f"privacy: {parent}.{field} links to {doctype} and is not classified for erase profile 1")
	for doctype in LEARNING:
		if not frappe.db.exists("DocType", doctype):
			problems.append(f"privacy: {doctype} (erase profile 1) no longer exists")
	missing = frappe.db.sql(
		f"select count(*) from `tabUser` u left join `tab{SUBJECT}` s on s.`user` = u.`name` "
		"where s.`name` is null and u.`name` not in %s",
		(frappe.STANDARD_USERS,),
	)[0][0]
	if missing:
		problems.append(f"privacy: {missing} user(s) without a subject (privacy.ensure_subjects makes them)")
	problems += payment_archive_problems()
	problems += developer_tool_problems()
	problems += erased_files.check()
	# The second part: what a guest sees, how long logs are kept, Frappe's self-service requests.
	from sopho_lms import privacy_requests, public_access, retention

	for part in (public_access.check, retention.check, privacy_requests.check):
		problems += part()
	return problems


LAYOUT_TYPES = {"Section Break", "Column Break", "Tab Break", "HTML", "Heading", "Button", "Fold"}


def payment_archive_problems() -> list[str]:
	"""Profile 1's payment archive on this site: every field of LMS Payment kept (PAYMENT_KEPT) or
	erased (PAYMENT_ERASED) -- an LMS update adding one is seen --, the archive's permissions only
	its role's, and read only (DocPerm or Custom DocPerm), the daily clean-up's hook, and RQ's terms
	for the bench's job records no longer than Frappe's (job_record_terms: a failed job's record
	holds its session's user)."""
	from frappe.utils.background_jobs import RQ_JOB_FAILURE_TTL, RQ_RESULTS_TTL

	problems = []
	if frappe.db.exists("DocType", "LMS Payment"):
		fields = {
			df.fieldname for df in frappe.get_meta("LMS Payment").fields if df.fieldtype not in LAYOUT_TYPES
		}
		known = set(PAYMENT_KEPT.values()) | set(PAYMENT_ERASED)
		for field in sorted(fields - known):
			problems.append(f"privacy: LMS Payment.{field} is neither kept nor erased by erase profile 1's payment archive")
		for field in sorted(known - fields - {"name", "creation"}):
			problems.append(f"privacy: LMS Payment.{field} (erase profile 1's payment archive) no longer exists")
	if not frappe.db.exists("DocType", ARCHIVE):
		problems.append(f"privacy: {ARCHIVE} (erase profile 1) does not exist")
	else:
		# Every field an erasure writes: a missing one would be dropped silently by its insert.
		archive_fields = {df.fieldname for df in frappe.get_meta(ARCHIVE).fields}
		for field in sorted((set(PAYMENT_KEPT) | set(ARCHIVE_FIELDS)) - archive_fields):
			problems.append(f"privacy: {ARCHIVE}.{field} (erase profile 1's payment archive) does not exist")
		# A column of an older version (coupon_code): Frappe keeps a column its doctype
		# lost, with its values -- the patch archive_without_coupon_code drops it.
		if _has_table(ARCHIVE):
			from frappe.model import child_table_fields, default_fields, optional_fields

			known = archive_fields | set(default_fields) | set(child_table_fields) | set(optional_fields) | {"_comments"}
			columns = frappe.db.sql_list(
				"select column_name from information_schema.columns where table_schema = database() and table_name = %s",
				(f"tab{ARCHIVE}",),
			)
			for column in sorted(set(columns) - known):
				problems.append(f"privacy: {ARCHIVE} keeps a column of no field ({column}): its values stay with the rows")
		# A desk share of an archived row opens it past the role.
		if _has_table("DocShare"):
			shares = frappe.db.count("DocShare", {"share_doctype": ARCHIVE})
			if shares:
				problems.append(f"privacy: {shares} archived payment(s) shared past the role {ARCHIVE_ROLE} (DocShare)")
		for table in ("DocPerm", "Custom DocPerm"):
			for perm in frappe.get_all(table, filters={"parent": ARCHIVE}, fields=["role", "write", "create", "delete", "submit", "cancel", "amend", "share", "import"]):
				writes = any(cint(perm.get(key)) for key in ("write", "create", "delete", "submit", "cancel", "amend", "share", "import"))
				if perm.role != ARCHIVE_ROLE or writes:
					problems.append(f"privacy: {ARCHIVE} is open to {perm.role} beyond reading by {ARCHIVE_ROLE} ({table})")
	if "sopho_lms.privacy.expire_archived_payments" not in (frappe.get_hooks("scheduler_events") or {}).get("daily", []):
		problems.append("privacy: the daily clean-up of archived payments is not scheduled")
	# The company's term: a value that is not one counts as the legal longest -- said, so that a term
	# the company asked for is not silently six years; the bench's common config is not read.
	config = _site_config()
	if PAYMENT_RETENTION_KEY in config and _retention_term(config[PAYMENT_RETENTION_KEY]) is None:
		problems.append(
			f"privacy: {PAYMENT_RETENTION_KEY} in the site's config is not a term (1-{PAYMENT_RETENTION_YEARS} or "
			f'"{PAYMENT_RETENTION_NONE}"; bench set-config --parse for a number): the archive keeps payments {PAYMENT_RETENTION_YEARS} years'
		)
	if PAYMENT_RETENTION_KEY in _common_config():
		problems.append(
			f"privacy: {PAYMENT_RETENTION_KEY} is in the bench's common config, which is not read (the site's own config decides; without it, {PAYMENT_RETENTION_YEARS} years)"
		)
	terms = job_record_terms()
	# A negative term is RQ's "for ever" (-1); 0 is a record not kept (shorter, fine).
	if not 0 <= terms["finishedSeconds"] <= RQ_RESULTS_TTL or not 0 <= terms["failedSeconds"] <= RQ_JOB_FAILURE_TTL:
		problems.append(
			"privacy: rq_results_ttl or rq_job_failure_ttl keeps the bench's job records longer than Frappe's defaults (or for ever)"
		)
	return problems


def developer_tool_problems() -> list[str]:
	"""Frappe's developer tools that keep people's requests without a term (docs/privacy.md, "Checks"):
	the Monitor switched on in the effective config (frappe.conf: the site's config over the bench's
	common one, where Pilot keeps monitor: true -- the site's monitor: 0 switches it off; its log file
	on the bench is out of the erasure's reach) and the Recorder holding recorded requests (their forms and queries; the erasure deletes
	those that name the person, the rest stay until a System Manager clears them)."""
	problems = []
	# Truthiness, as Frappe decides (frappe.monitor.start: `if frappe.conf.monitor`): "0", "false"
	# or "no" as a string switch it on too.
	if frappe.conf.get("monitor"):
		problems.append("privacy: the Monitor is on (the effective config's monitor -- set monitor: 0 in the site's config over monitor: true in the bench's common one, which Pilot keeps): the bench's monitor log keeps request paths without a term")
	try:
		recorded = max(int(frappe.cache.execute_command("HLEN", frappe.cache.make_key(name)) or 0) for name in RECORDER_HASHES)
	except Exception as error:
		# Not read is not empty: said, so that a site is never ready on a check that did not run.
		problems.append(f"privacy: the Recorder could not be checked ({type(error).__name__})")
		recorded = 0
	if recorded:
		problems.append(f"privacy: the Recorder holds {recorded} recorded request(s) without a term (Recorder: clear them)")
	return problems


def payment_archive_readers() -> int:
	"""How many enabled users hold the archive's role (the readiness card shows the count, no names;
	Administrator and a System Manager's console reach the archive besides -- docs/privacy.md)."""
	if not frappe.db.exists("Role", ARCHIVE_ROLE):
		return 0
	return len(
		frappe.db.sql(
			"select distinct u.`name` from `tabHas Role` r join `tabUser` u on u.`name` = r.`parent` "
			"where r.`parenttype` = 'User' and r.`role` = %s and u.`enabled` = 1",
			(ARCHIVE_ROLE,),
		)
	)


def snapshot_isolation() -> bool:
	"""innodb_snapshot_isolation is ON for this connection (absent before MariaDB 10.6.18: OFF)."""
	rows = frappe.db.sql("show variables like 'innodb_snapshot_isolation'")
	return bool(rows) and str(rows[0][1]).upper() in ("ON", "1")


def profile_digest(profile: int = PROFILE_1) -> str:
	"""The SHA-256 of an erase profile's definition (its lists, canonical JSON): a test pins it, so
	a change of a released profile's lists is seen (a change is a new profile, docs/privacy.md)."""
	import hashlib

	definition = {
		"LEARNING": sorted(LEARNING.items()),
		"DEPENDENT": sorted((key, list(value)) for key, value in DEPENDENT.items()),
		"CLEARED": sorted(list(pair) for pair in CLEARED),
		"LINKS_CLEARED": sorted(list(pair) for pair in LINKS_CLEARED),
		"FRAPPE_PERSONAL": sorted((key, list(value)) for key, value in FRAPPE_PERSONAL.items()),
		"FRAPPE_TEXT": sorted((key, list(value)) for key, value in FRAPPE_TEXT.items()),
		"TRAIL": sorted(list(entry) for entry in TRAIL),
		"TRAIL_DOCUMENTS": sorted(TRAIL_DOCUMENTS),
		"METADATA_TABLES": sorted(METADATA_TABLES),
		"STRUCTURE_COLUMNS": sorted(STRUCTURE_COLUMNS),
		"CLEARED_TYPES": sorted(CLEARED_TYPES),
		"KEPT_TYPES": sorted(KEPT_TYPES),
		"COURSE_EXPORT_MEMBER": COURSE_EXPORT_MEMBER,
		"COURSE_EXPORT_NAME": COURSE_EXPORT_NAME,
		"COURSE_EXPORT_LIMITS": [EXPORT_MEMBER_LIMIT, EXPORT_ARCHIVE_LIMIT, EXPORT_MEMBERS_LIMIT, EXPORT_DIRECTORY_LIMIT],
		"ENCODED_DELIMITERS": list(_ENCODED_DELIMITERS),
		"ENCODED_ALNUM": _ENCODED_ALNUM,
		"ADDRESS": _ADDRESS,
		"ERASED": ERASED,
		"ARCHIVE": [ARCHIVE, ARCHIVE_ROLE],
		"PAYMENT_KEPT": sorted(PAYMENT_KEPT.items()),
		"PAYMENT_ERASED": list(PAYMENT_ERASED),
		"PAYMENT_RETENTION": [PAYMENT_RETENTION_YEARS, PAYMENT_RETENTION_KEY, PAYMENT_RETENTION_NONE],
		"PAYMENT_ARCHIVED": [PAYMENT_ARCHIVED, list(PAYMENT_TOTAL), PAYMENT_RECEIVED],
		"PAYMENT_GATEWAY_TAKEN": list(PAYMENT_GATEWAY_TAKEN),
		"ARCHIVE_FIELDS": list(ARCHIVE_FIELDS),
		"SERIES_KEY": SERIES_KEY,
		"SERIES_NAME": SERIES_NAME,
		"SERIES_DOCTYPES": list(SERIES_DOCTYPES),
		"SHARED_ADDRESS_CLEARED": list(SHARED_ADDRESS_CLEARED),
		"SHARED_ADDRESS_NAMED": {key: [list(item) if isinstance(item, tuple) else item for item in value] if isinstance(value, tuple) else value
			for key, value in SHARED_ADDRESS_NAMED.items()},
		"USER_AUTH": list(USER_AUTH),
		"MAILINGS": [list(MAILINGS), list(MAILING_RECIPIENTS), list(MAILING_BUILDER_LISTS)],
		"DEVELOPER_TOOLS": [list(RECORDER_HASHES), MONITOR_LIST],
		"TEXT_TYPES": list(TEXT_TYPES),
		"USER_IDENTITY": sorted(list(pair) for pair in USER_IDENTITY),
		"USER_TABLES": [list(pair) for pair in USER_TABLES],
		"UNREFERENCED_SKIP": sorted(UNREFERENCED_SKIP),
		"QUEUES": [SEARCH_QUEUE, DEFERRED_PREFIX, RATE_LIMIT_PREFIX],
		"RQ_REGISTRIES": [list(entry) for entry in RQ_REGISTRIES],
		"profile": profile,
	}
	return hashlib.sha256(json.dumps(definition, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


# --- Helpers ----------------------------------------------------------------------------------


def _recorded_at(marker) -> float:
	"""A marker's recordedAtUtc as a timestamp (chronological, whatever the precision); one without
	a readable time first."""
	from datetime import datetime

	value = marker.get("recordedAtUtc") if isinstance(marker, dict) else None
	try:
		return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
	except (TypeError, ValueError):
		return float("-inf")


def _locking() -> str:
	"""The clause of a locking read (shared) while an erasure runs (erase_profile_1): the rows as
	committed now -- a row another transaction committed while the erasure waited for the User
	row's lock is seen -- not as this transaction's snapshot had them."""
	return " lock in share mode" if frappe.local.flags.get("sopho_privacy_locking") else ""


def _report(action: str, operation) -> dict:
	report = {"format": REPORT_FORMAT, "action": action}
	if isinstance(operation, str) and operation:
		report["operation"] = operation[:128]
	return report


def _require_mariadb():
	if frappe.db.db_type != "mariadb":
		raise PrivacyFault(f"erase profile 1 is written for MariaDB, not {frappe.db.db_type}")


def _count(counts: dict, key: str, number: int):
	if number and number > 0:
		counts[key] = counts.get(key, 0) + number


def _chunks(items):
	items = list(items)
	for start in range(0, len(items), CHUNK):
		yield items[start : start + CHUNK]


def _select(doctype: str, field: str, values, lock: bool = False) -> list:
	"""Names of the rows whose field is one of values (raw: a child doctype too, no permission
	engine). lock: a locking read (shared) -- the rows as committed now, not as this transaction's
	snapshot saw them before the User row's lock was granted."""
	names = []
	suffix = " lock in share mode" if lock or _locking() else ""
	for chunk in _chunks(sorted({value for value in values if value})):
		names += [
			row[0] for row in frappe.db.sql(f"select `name` from `tab{doctype}` where `{field}` in %s{suffix}", (tuple(chunk),))
		]
	return names


def _table_exists(table: str) -> bool:
	return bool(frappe.db.sql("select 1 from information_schema.tables where table_schema = database() and table_name = %s", (table,)))


def _has_table(doctype: str) -> bool:
	return _table_exists(f"tab{doctype}")


def _has_column(doctype: str, column: str) -> bool:
	return bool(
		frappe.db.sql(
			"select 1 from information_schema.columns where table_schema = database() and table_name = %s and column_name = %s",
			(f"tab{doctype}", column),
		)
	)


def _columns(only=None) -> list[tuple]:
	"""(table, column, its length in characters or None) of every text column of the database (or
	of the named columns)."""
	select = "select table_name, column_name, character_maximum_length from information_schema.columns"
	if only:
		rows = frappe.db.sql(
			f"{select} where table_schema = database() and column_name in %s and data_type in %s", (tuple(only), TEXT_TYPES)
		)
	else:
		rows = frappe.db.sql(f"{select} where table_schema = database() and data_type in %s", (TEXT_TYPES,))
	return [
		(table, column, length if length and length < 65535 else None) for table, column, length in rows
	]


def _user_fields() -> list[tuple]:
	"""(doctype, field, is single) of every Link to User and every e-mail field (Data, Email
	options), standard or custom, that has a column (_stored)."""
	rows = frappe.db.sql(
		"select f.parent, f.fieldname, f.is_virtual, d.issingle from `tabDocField` f join `tabDocType` d on d.name = f.parent "
		"where d.is_virtual = 0 and ((f.fieldtype = 'Link' and f.options = 'User') or (f.fieldtype = 'Data' and f.options = 'Email'))"
	)
	rows += frappe.db.sql(
		"select c.dt, c.fieldname, c.is_virtual, d.issingle from `tabCustom Field` c join `tabDocType` d on d.name = c.dt "
		"where d.is_virtual = 0 and ((c.fieldtype = 'Link' and c.options = 'User') or (c.fieldtype = 'Data' and c.options = 'Email'))"
	)
	return sorted({(parent, field, bool(single)) for parent, field, virtual, single in rows if _stored(parent, field, virtual)})


def _link_fields(doctype: str) -> list[tuple]:
	"""(doctype, field) of every non-single Link (or Table MultiSelect's child link) to doctype that has
	a column (_stored)."""
	rows = frappe.db.sql(
		"select f.parent, f.fieldname, f.is_virtual from `tabDocField` f join `tabDocType` d on d.name = f.parent "
		"where d.is_virtual = 0 and d.issingle = 0 and f.fieldtype = 'Link' and f.options = %s",
		(doctype,),
	)
	rows += frappe.db.sql(
		"select c.dt, c.fieldname, c.is_virtual from `tabCustom Field` c join `tabDocType` d on d.name = c.dt "
		"where d.is_virtual = 0 and d.issingle = 0 and c.fieldtype = 'Link' and c.options = %s",
		(doctype,),
	)
	return sorted({(parent, field) for parent, field, virtual in rows if _stored(parent, field, virtual)})


def _stored(doctype: str, field: str, virtual) -> bool:
	"""A virtual field has no column -- but one that was made virtual later, whose column the framework
	keeps with its values: an erasure clears those too."""
	return not virtual or _has_column(doctype, field)


def _like_escape(value: str) -> str:
	return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


_ADDRESS = r"A-Za-z0-9._%+\-"


# URL-encoded characters that end what comes before an address (a space, quotes, brackets, ":",
# ",", ";", "=", "/", "?", "&", a line break): an address right after one of them is a whole one.
# Not the encoded characters an address may hold (%2B "+", %2D "-", %2E ".", %5F "_", %25 "%").
_ENCODED_DELIMITERS = ("09", "0A", "0D", "20", "22", "26", "27", "28", "29", "2C", "2F", "3A", "3B", "3C", "3D", "3E", "3F", "5B", "5D", "7B", "7D")


# An encoded letter or digit (%30-%39, %41-%5A, %61-%7A): what may go on an address or a domain.
_ENCODED_ALNUM = "%(?:3[0-9]|4[1-9A-F]|5[0-9A]|6[1-9A-F]|7[0-9A])"


def _pattern(values: dict):
	"""The person's addresses as whole addresses (Python, case-insensitive): not inside a longer
	address (a@b.co in aa@b.co, or followed by more of an address or a domain -- also encoded: %6D,
	%2D, %2E and a letter; a dot before an encoded space ends it),
	but right after an encoded delimiter (mailto%3Azeb%40x.com)."""
	variants = sorted({variant for value in values["inside"] for variant in (value, quote(value, safe=""))}, key=len, reverse=True)
	body = "|".join(re.escape(variant) for variant in variants)
	encoded = "|".join(f"%{code}" for code in _ENCODED_DELIMITERS)
	return re.compile(
		rf"(?:(?<![{_ADDRESS}])|(?<={encoded}))(?:{body})"
		rf"(?![A-Za-z0-9_\-]|{_ENCODED_ALNUM}|%2D|%5F|(?:\.|%2E)(?:[A-Za-z0-9]|{_ENCODED_ALNUM}))",
		re.IGNORECASE,
	)


def _sql_regex(values: dict) -> str:
	"""The same pattern for MariaDB's REGEXP_REPLACE (PCRE)."""
	return "(?i)" + _pattern(values).pattern


def _export_rows(data: dict, doctype: str, names):
	if not names or not _has_table(doctype):
		return
	for name in sorted(set(names)):
		try:
			doc = frappe.get_doc(doctype, name)
		except frappe.DoesNotExistError:
			continue
		data.setdefault(doctype, []).append(_without_secrets(doc.meta, doc.as_dict()))


def _without_secrets(meta, row: dict) -> dict:
	"""Password fields dropped, and a live credential (WITHHELD: a token, a code, an invitation's
	key -- a bearer token's name is the token) replaced by "withheld"."""
	for df in meta.fields:
		if df.fieldtype == "Password":
			row.pop(df.fieldname, None)
	for field in WITHHELD.get(meta.name, ()):
		if row.get(field):
			row[field] = "withheld"
	for table in meta.get_table_fields():
		child_meta = frappe.get_meta(table.options)
		for child in row.get(table.fieldname) or []:
			if isinstance(child, dict):
				_without_secrets(child_meta, child)
				# A credential's child rows carry its name as their parent.
				if "name" in WITHHELD.get(meta.name, ()):
					child["parent"] = "withheld"
	return row


def _plain(value):
	"""A JSON-ready copy (datetimes and decimals as strings)."""
	return json.loads(frappe.as_json(value))


def _file_path(url) -> str | None:
	"""The path on the bench of a file URL of the site (/files/..., /private/files/...), only inside
	its files folder (no "..", no link out of it); None for anything else."""
	if not isinstance(url, str):
		return None
	for prefix, folder in (("/private/files/", ("private", "files")), ("/files/", ("public", "files"))):
		if url.startswith(prefix):
			root = os.path.realpath(frappe.get_site_path(*folder))
			path = os.path.realpath(os.path.join(root, url[len(prefix) :]))
			return path if os.path.commonpath([root, path]) == root and path != root else None
	return None


def _company_doctypes() -> list[str]:
	modules = [row.name for row in frappe.get_all("Module Def", filters={"app_name": ("in", ["lms", "sopho_lms"])}, fields=["name"])]
	doctypes = frappe.get_all(
		"DocType",
		filters={"module": ("in", modules), "istable": 0, "is_virtual": 0},
		pluck="name",
		order_by="name asc",
	)
	# The addresses of erased people's files are no data of the company.
	doctypes = [doctype for doctype in doctypes if doctype != erased_files.ERASED_FILE]
	return doctypes + [doctype for doctype in COMPANY_FRAPPE_DOCTYPES if doctype not in doctypes and _has_table(doctype)]


def _file_name(doctype: str) -> str:
	return re.sub(r"[^A-Za-z0-9._-]+", "_", doctype) + ".json"


def _utc_now() -> str:
	from datetime import datetime, timezone

	return datetime.now(timezone.utc).replace(tzinfo=None).isoformat(timespec="seconds") + "Z"
