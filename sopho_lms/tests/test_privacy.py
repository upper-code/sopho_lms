# SPDX-FileCopyrightText: 2026 Egor Surov
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The site's privacy subjects and privacy.v1 (privacy.py, factory.py): the subject, restriction,
erase profile 1 and its "no traces" check, the markers after a restore, the export of a person and
of the company, the orphaned files."""

import contextlib
import io
import json
import os
import shutil
import tempfile
import uuid
import zipfile
from unittest.mock import call, patch
from urllib.parse import quote

import frappe
from frappe.tests import IntegrationTestCase
from lms.lms.test_helpers import BaseTestUtils

from sopho_lms import commands, connector, erased_files, factory, privacy, public_access, retention
from sopho_lms.tests.network import NoNetwork

MONITOR_ON = (
	"privacy: the Monitor is on (the effective config's monitor -- set monitor: 0 in the site's config over monitor: "
	"true in the bench's common one, which Pilot keeps): the bench's monitor log keeps request paths without a term"
)


class PrivacyFixtures(NoNetwork, BaseTestUtils):
	"""A course with a lesson, an author, and a learner with distinctive identifiers."""

	def setUp(self):
		super().setUp()
		self.key = frappe.generate_hash(length=8)
		self.author = self._create_user(f"sopho-p-author-{self.key}@example.com", "Author", "T", ["Course Creator"]).name
		self.course = self._create_course(title=f"Sopho privacy {self.key}", instructor=self.author).name
		self.chapter = self._create_chapter(f"Chapter {self.key}", self.course).name
		self._create_chapter_reference(self.course, self.chapter)
		self.lesson = self._create_lesson(f"Lesson {self.key}", self.chapter, self.course).name
		self._create_lesson_reference(self.chapter, self.lesson)
		self.first, self.last = f"Zeb{self.key}", f"Quark{self.key}"
		self.email = f"zeb.quark-{self.key}@example.com"
		learner = self._create_user(self.email, self.first, self.last, ["LMS Student"])
		learner.db_set("username", f"zq{self.key}")
		self.learner = learner.name
		self._create_enrollment(self.learner, self.course)
		self.created_files = []

	def tearDown(self):
		frappe.db.after_commit.reset()
		for path in self.created_files:
			if os.path.lexists(path):
				os.remove(path)
		super().tearDown()

	def subject(self, user=None) -> str:
		answer = connector.subject_for(user or self.learner)
		self.assertEqual(answer["status"], "ok", answer)
		return answer["subject"]

	def placement(self) -> str:
		answer = connector.create_placement(self.lesson, "Exam", self.author)
		self.assertEqual(answer["status"], "created", answer)
		return answer["placement"]["name"]

	def result(self, placement, member=None, score=80):
		return connector.record_result(
			placement,
			member or self.learner,
			{"score_given": score, "score_maximum": 100, "activity_progress": "Completed", "grading_progress": "FullyGraded",
				"timestamp": frappe.utils.now_datetime().isoformat() + "Z", "comment": "well done"},
		)

	def add_session(self, user) -> str:
		sid = frappe.generate_hash(length=20)
		frappe.db.sql(
			"insert into `tabSessions` (`user`, `sid`, `sessiondata`, `lastupdate`, `status`) values (%s, %s, %s, now(), 'Active')",
			(user, sid, json.dumps({"user": user})),
		)
		return sid

	def file(self, name, content, private=1, **attached):
		doc = frappe.get_doc(
			{"doctype": "File", "file_name": name, "content": content if isinstance(content, bytes) else content.encode(),
				"is_private": private, **attached}
		).insert(ignore_permissions=True)
		self.created_files.append(privacy._file_path(doc.file_url))
		return doc

	def delete_recorded_files(self):
		"""What runs after the commit, in the test's own transaction."""
		self.assertIn(erased_files.delete_recorded, frappe.db.after_commit._functions)
		with patch.object(erased_files, "_end_transaction"), patch.object(erased_files, "SETTLE", 0):
			erased_files.delete_recorded()

	def course_export(self, name, members: dict):
		"""A ZIP as LMS's course export keeps it: a private File attached to nothing."""
		buffer = io.BytesIO()
		with zipfile.ZipFile(buffer, "w") as archive:
			for member, text in members.items():
				archive.writestr(member, text)
		return self.file(name, buffer.getvalue())


class TestSubjects(PrivacyFixtures):
	def test_a_subject_is_a_canonical_uuid_made_once_and_kept_through_a_rename(self):
		sub = self.subject()
		self.assertEqual(sub, str(uuid.UUID(sub)))
		self.assertEqual(self.subject(), sub)
		for spelling in (sub.upper(), "{" + sub + "}", sub.replace("-", ""), "urn:uuid:" + sub):
			self.assertEqual(connector.subject_user(spelling), {"status": "ok", "user": self.learner}, spelling)
		for bad in ("", "nobody", None, 42, str(uuid.uuid4())):
			self.assertEqual(connector.subject_user(bad), {"status": "unknown_subject"}, bad)
		for bad in ("", "Guest", "nobody@example.com", None):
			self.assertEqual(connector.subject_for(bad), {"status": "unknown_user"}, bad)
		renamed = f"renamed-{self.key}@example.com"
		frappe.rename_doc("User", self.learner, renamed, force=True, show_alert=False)
		self.assertEqual(connector.subject_user(sub), {"status": "ok", "user": renamed})
		self.assertEqual(self.subject(renamed), sub)

	def test_a_deleted_user_retires_the_subject_and_the_name_gets_a_new_one(self):
		frappe.set_user(self.author)
		sub = self.subject(self.author)
		frappe.set_user("Administrator")
		# Made in the person's own session, the row still names nobody.
		self.assertEqual(frappe.db.get_value(privacy.SUBJECT, sub, ["owner", "modified_by"]), ("Administrator", "Administrator"))
		frappe.db.delete("Course Instructor", {"instructor": self.author})
		frappe.delete_doc("User", self.author, force=True, ignore_permissions=True)
		self.assertEqual(connector.subject_user(sub), {"status": "unknown_subject"})
		self.assertTrue(frappe.db.get_value(privacy.SUBJECT, sub, "retired"))
		again = self._create_user(self.author, "Author", "T", ["Course Creator"]).name
		self.assertNotEqual(self.subject(again), sub)
		# Deleted around the privacy functions: an erasure cannot find the person any more and says so.
		self.assertEqual(factory.erase_subject(sub)["status"], "userGone")
		self.assertFalse(frappe.db.get_value(privacy.SUBJECT, sub, "erased_profile"))
		# Nobody to restrict either: nothing written (the command's restriction first commits nothing).
		self.assertEqual(factory.restrict_subject(sub)["status"], "userGone")
		answer, code = commands.call("erase_subject", {"sub": sub}, commit=lambda: None, rollback=lambda: None,
			isolate=False)
		self.assertEqual((answer["status"], code), ("userGone", 0))
		self.assertFalse(frappe.db.get_value(privacy.SUBJECT, sub, "restricted"))

	def test_a_disabled_user_loses_every_session_and_gets_nothing_issued(self):
		sub = self.subject()
		self.add_session(self.learner)
		user = frappe.get_doc("User", self.learner)
		user.enabled = 0
		user.save(ignore_permissions=True)
		self.assertFalse(frappe.db.sql("select 1 from `tabSessions` where `user` = %s", (self.learner,)))
		self.assertEqual(connector.subject_for(self.learner), {"status": "unknown_user"})
		self.assertEqual(connector.subject_user(sub), {"status": "disabled"})
		place = self.placement()
		self.assertEqual(connector.launch_context(place, self.learner)["reason"], "unknown_user")
		# Interface 2: told apart from a user who is not there (docs/connector-interface.md).
		self.assertEqual(self.result(place)["status"], "disabled")
		self.assertFalse(frappe.db.exists("Sopho External Result", {"member": self.learner}))
		# Enabled again (not restricted): back.
		user.reload()
		user.enabled = 1
		user.save(ignore_permissions=True)
		self.assertEqual(connector.subject_user(sub), {"status": "ok", "user": self.learner})


class TestRestriction(PrivacyFixtures):
	def test_a_restricted_subject_gets_no_role_no_result_and_stays_disabled(self):
		place = self.placement()
		author_sub = self.subject(self.author)
		sub = self.subject()
		self.add_session(self.learner)
		report = factory.restrict_subject(sub, operation="task-1")
		self.assertEqual(
			report,
			{"format": privacy.REPORT_FORMAT, "action": "restrict", "operation": "task-1", "status": "restricted", "sessionsDropped": 1},
		)
		self.assertNotIn(self.learner, json.dumps(report))
		self.assertEqual(frappe.db.get_value("User", self.learner, "enabled"), 0)
		self.assertEqual(factory.restrict_subject(sub)["status"], "alreadyRestricted")
		# Restricted (and disabled): every refusal names the restriction.
		self.assertEqual(connector.launch_context(place, self.learner)["reason"], "restricted")
		self.assertEqual(connector.lesson_context(self.lesson, self.learner)["reason"], "restricted")
		self.assertEqual(self.result(place)["status"], "restricted")
		# Enabled around Frappe's save: the subject still refuses everything in the person's name,
		# and the person does not sign in.
		frappe.db.set_value("User", self.learner, "enabled", 1)
		with self.assertRaises(frappe.AuthenticationError):
			privacy.refuse_restricted_login(frappe._dict(user=self.learner))
		privacy.refuse_restricted_login(frappe._dict(user=self.author))
		self.assertEqual(connector.subject_for(self.learner), {"status": "restricted"})
		self.assertEqual(connector.subject_user(sub), {"status": "restricted"})
		self.assertEqual(connector.launch_context(place, self.learner)["reason"], "restricted")
		self.assertEqual(self.result(place)["status"], "restricted")
		self.assertFalse(frappe.db.exists("Sopho External Result", {"member": self.learner}))
		# A save that enables the user is refused.
		user = frappe.get_doc("User", self.learner)
		with self.assertRaises(frappe.PermissionError):
			user.save(ignore_permissions=True)
		# An author restricted: no Deep Linking right, no placement made or switched off.
		factory.restrict_subject(author_sub)
		frappe.db.set_value("User", self.author, "enabled", 1)
		self.assertEqual(connector.lesson_context(self.lesson, self.author)["reason"], "restricted")
		self.assertEqual(connector.create_placement(self.lesson, "Exam", self.author), {"status": "forbidden"})

	def test_refusals_are_answers_without_personal_data(self):
		self.assertEqual(factory.restrict_subject("not-a-uuid")["status"], "invalidSubject")
		self.assertEqual(factory.restrict_subject(str(uuid.uuid4()))["status"], "unknownSubject")
		self.assertEqual(factory.erase_subject(str(uuid.uuid4()))["status"], "unknownSubject")
		self.assertEqual(factory.erase_subject(self.subject(), profile=2)["status"], "unknownProfile")
		self.assertEqual(factory.erase_subject(self.subject(), profile=True)["status"], "unknownProfile")
		self.assertEqual(factory.export_subject("x")["status"], "invalidSubject")


class TestErasure(PrivacyFixtures):
	def traces(self, values) -> list[str]:
		"""(table.column: value) wherever a value is found in a text column of the database."""
		found = []
		for table, column, _length in privacy._columns():
			for value in values:
				pattern = "%" + privacy._like_escape(value) + "%"
				if frappe.db.sql(f"select 1 from `{table}` where `{column}` like %s limit 1", (pattern,)):
					found.append(f"{table}.{column}: {value}")
		return found

	def test_erase_profile_1_leaves_no_trace_of_the_person(self):
		"""The test "no traces": after the erasure no identifying field and no learning data of the
		person in any table or file of the site, but the subject's pseudonymous tombstone."""
		place = self.placement()
		sub = self.subject()
		self.assertEqual(self.result(place)["status"], "accepted")
		enrollment = frappe.db.get_value("LMS Enrollment", {"member": self.learner}, "name")
		self._create_certificate(self.course, self.learner)
		self._add_rating(self.course, self.learner, 4, f"Good course, {self.first} says")
		full_name = f"{self.first} {self.last}"
		frappe.get_doc({"doctype": "Contact", "first_name": self.first, "last_name": self.last,
			"email_ids": [{"email_id": self.email, "is_primary": 1}]}).insert(ignore_permissions=True)
		frappe.get_doc({"doctype": "Communication", "communication_medium": "Email", "sent_or_received": "Sent",
			"subject": "Welcome", "recipients": self.email, "content": f"Hello {full_name}"}).insert(ignore_permissions=True)
		frappe.get_doc({"doctype": "Comment", "comment_type": "Comment", "reference_doctype": "LMS Course",
			"reference_name": self.course, "comment_email": self.email, "comment_by": full_name,
			"content": "A question"}).insert(ignore_permissions=True)
		frappe.get_doc({"doctype": "Activity Log", "user": self.learner, "full_name": full_name,
			"subject": f"{full_name} logged in", "status": "Success"}).insert(ignore_permissions=True)
		frappe.get_doc({"doctype": "Error Log", "method": "probe", "error": f"failed for {quote(self.email)}"}).insert(ignore_permissions=True)
		# An Error Log whose text names them only in its metadata (Frappe 16: the session's user and
		# the request's form -- a checkout's billing name).
		frappe.get_doc({"doctype": "Error Log", "method": "probe", "error": "Traceback: KeyError",
			"metadata": json.dumps({"user": self.email, "form_dict": {"billing_name": full_name}})}).insert(ignore_permissions=True)
		# What waits in the site's Redis to be written later: a deferred Error Log of their request
		# (and another person's, kept), the global search's entries of their rows and of their name.
		from frappe.deferred_insert import deferred_insert
		from frappe.utils.global_search import sync_value_in_queue

		deferred_insert("Error Log", [
			{"method": "deferred", "error": "x", "metadata": json.dumps({"user": self.email, "form_dict": {"billing_name": full_name}})},
			{"method": f"deferred-other-{self.key}", "error": "y", "metadata": json.dumps({"user": "Administrator"})},
		])
		sync_value_in_queue({"doctype": "LMS Enrollment", "name": enrollment, "content": f"member_name: {full_name}",
			"published": 0, "title": full_name, "route": ""})
		sync_value_in_queue({"doctype": "Note", "name": f"probe-{self.key}", "content": f"for {self.email}", "published": 0,
			"title": "x", "route": ""})
		from frappe.desk.doctype.notification_settings.notification_settings import create_notification_settings

		create_notification_settings(self.learner)
		self.assertTrue(frappe.db.exists("Notification Settings", self.learner))
		# A rate limit's counter named by their address (Frappe's rl:<method>:<user>).
		limit = frappe.cache.make_key(f"rl:probe.method:{self.email}:60")
		frappe.cache.set(limit, 1, ex=60)
		todo = frappe.get_doc({"doctype": "ToDo", "description": f"call {self.email}"}).insert(ignore_permissions=True)
		frappe.delete_doc("ToDo", todo.name, ignore_permissions=True)
		frappe.defaults.set_user_default("sopho_probe", "1", self.learner)
		self.add_session(self.learner)
		user = frappe.get_doc("User", self.learner)
		user.bio = f"I am {full_name}"
		user.save(ignore_permissions=True)
		# Written by the person: a note listed in a connector's user_data_fields (the extension point),
		# a row they own in someone else's table, their private upload, and a file on their enrolment.
		note = frappe.get_doc({"doctype": "Note", "title": f"note {self.key}", "content": "mine"}).insert(ignore_permissions=True)
		frappe.db.set_value("Note", note.name, {"owner": self.learner, "modified_by": self.learner})
		upload = self.file(f"upload-{self.key}.txt", f"{full_name}'s homework")
		frappe.db.set_value("File", upload.name, "owner", self.learner)
		attached = self.file(f"attached-{self.key}.txt", f"{self.email}", attached_to_doctype="LMS Enrollment",
			attached_to_name=enrollment)
		other = self._create_user(f"sopho-p-other-{self.key}@example.com", "Other", "T", ["LMS Student"]).name
		self._create_enrollment(other, self.course)
		self.assertEqual(self.result(place, member=other)["status"], "accepted")
		paths = [privacy._file_path(doc.file_url) for doc in (upload, attached)]
		self.assertTrue(all(os.path.exists(path) for path in paths))

		hooks = list(frappe.get_hooks("user_data_fields")) + [{"doctype": "Note", "filter_by": "owner"}]
		real = frappe.get_hooks

		def get_hooks(hook=None, *args, **kwargs):
			return hooks if hook == "user_data_fields" else real(hook, *args, **kwargs)

		with patch("frappe.get_hooks", get_hooks):
			report = factory.erase_subject(sub, profile=1, operation="task-2")
		self.assertEqual(report["status"], "erased", report)
		self.assertEqual((report["profile"], report["operation"]), (1, "task-2"))
		for value in (self.learner, self.email, self.first, self.last):
			self.assertNotIn(value.lower(), json.dumps(report).lower())

		values = [self.email, quote(self.email, safe=""), self.first, self.last, f"zq{self.key}"]
		self.assertEqual(self.traces(values), [])
		self.assertGreaterEqual(report["counts"].get("queuedEntries", 0), 4, report)
		self.assertFalse(frappe.cache.exists(limit))
		# Frappe's 15-minute jobs write the queues after the erasure: still nothing of the person, and
		# another person's deferred row is written as before.
		from frappe.deferred_insert import save_to_db
		from frappe.utils.global_search import sync_global_search

		save_to_db()
		sync_global_search()
		self.assertEqual(self.traces(values), [])
		self.assertTrue(frappe.db.exists("Error Log", {"method": f"deferred-other-{self.key}"}))
		# Their Notification Settings went raw: no Deleted Document of anything of theirs.
		self.assertFalse(frappe.db.exists("Deleted Document", {"deleted_name": ("in", (self.learner, privacy.ERASED))}))
		# The files on disk go after the commit (bench execute commits): their callbacks.
		self.delete_recorded_files()
		self.assertFalse(any(os.path.exists(path) for path in paths))
		for doctype in ("LMS Enrollment", "LMS Course Progress", "LMS Certificate", "Sopho External Result", "LMS Course Review"):
			self.assertFalse(frappe.db.exists(doctype, {"member" if doctype != "LMS Course Review" else "owner": ("in", (self.learner, privacy.ERASED))}), doctype)
		self.assertFalse(frappe.db.exists("Note", note.name))
		# The tombstone: the subject, its flags, the profile.
		tomb = frappe.db.get_value(privacy.SUBJECT, sub, ["user", "retired", "restricted", "erased_profile"], as_dict=True)
		self.assertEqual((tomb.user, tomb.retired, tomb.restricted, tomb.erased_profile), (None, 1, 1, 1))
		# Someone else's data and the company's content stay.
		self.assertTrue(frappe.db.exists("Sopho External Result", {"member": other}))
		self.assertTrue(frappe.db.exists("LMS Enrollment", {"member": other}))
		self.assertTrue(frappe.db.exists("LMS Course", self.course))
		self.assertTrue(frappe.db.exists("Sopho Placement", place))
		# A repeat (a marker replayed) changes nothing.
		self.assertEqual(factory.erase_subject(sub)["status"], "alreadyErased")
		self.assertEqual(connector.subject_user(sub), {"status": "unknown_subject"})

	def test_an_erased_author_leaves_the_course_without_their_name(self):
		place = self.placement()
		frappe.db.set_value("LMS Course", self.course, "owner", self.author)
		sub = self.subject(self.author)
		self.assertEqual(factory.erase_subject(sub)["status"], "erased")
		self.assertTrue(frappe.db.exists("LMS Course", self.course))
		self.assertFalse(frappe.db.exists("Course Instructor", {"parent": self.course}))
		self.assertEqual(frappe.db.get_value("Sopho Placement", place, "owner"), privacy.ERASED)
		self.assertEqual(frappe.db.get_value("LMS Course", self.course, "owner"), privacy.ERASED)
		self.assertEqual(self.traces([self.author]), [])

	def test_an_address_that_only_contains_the_persons_stays(self):
		longer = "x" + self.email
		other = self._create_user(longer, "Longer", "T", ["LMS Student"]).name
		frappe.get_doc({"doctype": "Error Log", "method": "probe", "error": f"failed for {longer}"}).insert(ignore_permissions=True)
		self.assertEqual(factory.erase_subject(self.subject())["status"], "erased")
		self.assertTrue(frappe.db.exists("User", other))
		self.assertTrue(frappe.db.exists("Error Log", {"error": f"failed for {longer}"}))


	def test_names_are_scrubbed_only_where_they_were_fetched_from_the_person(self):
		"""A full name or username equal to a namesake's, a course's title, a field's name or an option
		stays there; a name a row fetched from the person (an evaluator's) goes."""
		frappe.db.set_value("User", self.learner, {"first_name": "member", "last_name": "", "full_name": "member", "username": "User"})
		frappe.db.set_value("LMS Course", self.course, "title", "member")
		other = self._create_user(f"sopho-p-o-{self.key}@example.com", "member", "", ["LMS Student"]).name
		frappe.db.set_value("User", other, "full_name", "member")
		self._create_enrollment(other, self.course)
		self._create_evaluator(self.learner)
		certificate = self._create_certificate(self.course, other)
		frappe.db.set_value("LMS Certificate", certificate.name, {"evaluator": self.learner, "evaluator_name": "member"})
		self.assertEqual(factory.erase_subject(self.subject())["status"], "erased")
		self.assertEqual(frappe.db.get_value("LMS Course", self.course, "title"), "member")
		self.assertEqual(frappe.db.get_value("User", other, "full_name"), "member")
		self.assertEqual(frappe.db.get_value("LMS Enrollment", {"member": other}, "member_name"), "member")
		self.assertTrue(frappe.db.exists("DocField", {"parent": "LMS Enrollment", "fieldname": "member"}))
		self.assertTrue(frappe.db.exists("DocField", {"fieldtype": "Link", "options": "User"}))
		self.assertEqual(
			frappe.db.get_value("LMS Certificate", certificate.name, ["evaluator", "evaluator_name"]), (None, privacy.ERASED)
		)

	def test_a_former_address_of_a_renamed_user_is_erased_too(self):
		sub = self.subject()
		frappe.get_doc({"doctype": "Error Log", "method": "probe", "error": f"failed for {self.email}"}).insert(ignore_permissions=True)
		renamed = f"renamed-{self.key}@example.com"
		frappe.rename_doc("User", self.learner, renamed, force=True, show_alert=False)
		self.assertIn(self.email, factory.export_subject(sub)["formerNames"])
		self.assertEqual(factory.erase_subject(sub)["status"], "erased")
		self.assertEqual(self.traces([self.email, renamed]), [])
		self.assertIsNone(frappe.db.get_value(privacy.SUBJECT, sub, "former_names"))

	def test_files_go_with_the_person_and_stay_with_what_others_use(self):
		place = self.placement()
		other = self._create_user(f"sopho-p-o-{self.key}@example.com", "Other", "T", ["LMS Student"]).name
		self._create_enrollment(other, self.course)
		others = frappe.db.get_value("LMS Enrollment", {"member": other}, "name")
		mine = frappe.db.get_value("LMS Enrollment", {"member": self.learner}, "name")
		public = self.file(f"public-{self.key}.txt", "my essay", private=0)
		image = self.file(f"image-{self.key}.txt", "a course image", private=0)
		frappe.db.set_value("LMS Course", self.course, "image", image.file_url)
		graded = self.file(f"graded-{self.key}.txt", "feedback", attached_to_doctype="LMS Enrollment", attached_to_name=others)
		avatar = self.file(f"avatar-{self.key}.txt", "my face", private=0)
		frappe.db.set_value("User", self.learner, "user_image", avatar.file_url)
		prefix = self.file(f"scan-{self.key}.txt", "my scan", private=0)
		frappe.db.set_value("LMS Course", self.course, "short_introduction", f"see {prefix.file_url}.sig")
		for doc in (public, image, graded, avatar, prefix):
			frappe.db.set_value("File", doc.name, "owner", self.learner)
		mail = frappe.get_doc({"doctype": "Communication", "communication_medium": "Email", "subject": "About you",
			"reference_doctype": "LMS Enrollment", "reference_name": mine, "content": "see attached"}).insert(ignore_permissions=True)
		letter = self.file(f"letter-{self.key}.txt", "a letter", attached_to_doctype="Communication", attached_to_name=mail.name)
		self.assertEqual(factory.erase_subject(self.subject())["status"], "erased")
		self.assertFalse(frappe.db.exists("File", public.name))
		self.assertFalse(frappe.db.exists("File", avatar.name))
		self.assertFalse(frappe.db.exists("File", prefix.name))
		self.assertFalse(frappe.db.exists("File", letter.name))
		self.assertFalse(frappe.db.exists("Communication", mail.name))
		self.assertTrue(frappe.db.exists("File", image.name))
		self.assertTrue(frappe.db.exists("File", graded.name))
		self.assertTrue(place)

	def test_a_file_path_never_leaves_the_files_folders(self):
		for url in ("/private/files/../../site_config.json", "/files/../private/x", "/files/", "/etc/passwd", None):
			self.assertIsNone(privacy._file_path(url), url)
		self.assertTrue(privacy._file_path("/files/a.txt").endswith("/public/files/a.txt"))

	def test_a_unique_column_takes_a_value_of_its_own_per_row(self):
		names = [self._create_user(f"sopho-p-u{n}-{self.key}@example.com", "U", "T", ["LMS Student"]).name for n in (1, 2)]
		usernames = [f"u{n}x{self.key}" for n in (1, 2)]
		for name, username in zip(names, usernames, strict=True):
			frappe.db.set_value("User", name, "username", username)
		counts = {}
		privacy._rewrite("tabUser", "username", None, "%s", (privacy.ERASED,), "`username` in %s", (tuple(usernames),), counts,
			"exactScrubbed")
		written = [frappe.db.get_value("User", name, "username") for name in names]
		self.assertEqual(counts, {"exactScrubbed": 2})
		self.assertEqual(len(set(written)), 2)
		self.assertTrue(all(value.startswith(privacy.ERASED + "-") for value in written))
		# A short column: the value of its own still fits and still differs.
		privacy._rewrite("tabUser", "username", 14, "%s", (privacy.ERASED,), "`name` in %s", (tuple(names),), counts, "short")
		written = [frappe.db.get_value("User", name, "username") for name in names]
		self.assertEqual(len(set(written)), 2)
		self.assertTrue(all(len(value) <= 14 for value in written))

	def test_a_former_address_someone_else_holds_now_is_not_theirs(self):
		sub = self.subject()
		renamed = f"renamed-{self.key}@example.com"
		frappe.rename_doc("User", self.learner, renamed, force=True, show_alert=False)
		newcomer = self._create_user(self.email, "New", "Comer", ["LMS Student"]).name
		self._create_enrollment(newcomer, self.course)
		self.assertNotIn(newcomer, [row["member"] for row in factory.export_subject(sub)["data"].get("LMS Enrollment", [])])
		self.assertEqual(factory.erase_subject(sub)["status"], "erased")
		self.assertTrue(frappe.db.exists("User", newcomer))
		self.assertEqual(frappe.db.get_value("User", newcomer, "enabled"), 1)
		self.assertTrue(frappe.db.exists("LMS Enrollment", {"member": newcomer}))

	def test_a_reply_about_the_persons_row_goes_with_it_and_is_exported(self):
		mine = frappe.db.get_value("LMS Enrollment", {"member": self.learner}, "name")
		first = frappe.get_doc({"doctype": "Communication", "communication_medium": "Email", "subject": "About you",
			"reference_doctype": "LMS Enrollment", "reference_name": mine, "content": "x"}).insert(ignore_permissions=True)
		reply = frappe.get_doc({"doctype": "Communication", "communication_medium": "Email", "subject": "Re",
			"reference_doctype": "Communication", "reference_name": first.name, "content": "y"}).insert(ignore_permissions=True)
		letter = self.file(f"reply-{self.key}.txt", "z", attached_to_doctype="Communication", attached_to_name=reply.name)
		sub = self.subject()
		exported = {row["name"] for row in factory.export_subject(sub)["data"]["Communication"]}
		self.assertTrue({first.name, reply.name} <= exported)
		self.assertIn(letter.file_url, [file["fileUrl"] for file in factory.export_subject(sub)["files"]])
		self.assertEqual(factory.erase_subject(sub)["status"], "erased")
		for name in (first.name, reply.name):
			self.assertFalse(frappe.db.exists("Communication", name))
		self.assertFalse(frappe.db.exists("File", letter.name))


class TestMarkersAndExports(PrivacyFixtures):
	def test_markers_are_applied_idempotently_and_unknown_subjects_skipped(self):
		erased, restricted = self.subject(), self.subject(self.author)
		markers = {
			"format": privacy.MARKERS_FORMAT,
			"tenantId": "t-1",
			"markers": [
				{"subject": restricted.upper(), "action": "restrict", "profile": 1, "recordedAtUtc": "2026-12-01T00:00:00Z"},
				{"subject": erased, "action": "erase", "profile": 1, "recordedAtUtc": "2026-12-02T00:00:00Z"},
				{"subject": str(uuid.uuid4()), "action": "erase", "profile": 1, "recordedAtUtc": "2026-12-03T00:00:00Z"},
				{"subject": erased, "action": "erase", "profile": 7},
				{"subject": "nope", "action": "erase", "profile": 1},
			],
		}
		first = factory.apply_markers(markers)
		self.assertEqual(
			{key: first[key] for key in ("status", "count", "restricted", "erased", "unknownSubject", "invalid")},
			{"status": "applied", "count": 5, "restricted": 1, "erased": 1, "unknownSubject": 1, "invalid": 2},
		)
		again = factory.apply_markers(markers["markers"])
		self.assertEqual((again["alreadyRestricted"], again["alreadyErased"], again["erased"]), (1, 1, 0))
		self.assertEqual(factory.apply_markers({"format": "other", "markers": []})["status"], "invalidFormat")
		self.assertEqual(factory.apply_markers({**markers, "count": 4})["status"], "invalidFormat")
		self.assertEqual(factory.apply_markers("x")["status"], "invalidFormat")
		self.assertEqual(factory.apply_markers([])["count"], 0)
		self.assertEqual(
			[privacy._recorded_at({"recordedAtUtc": value}) < privacy._recorded_at({"recordedAtUtc": "2026-12-01T00:00:00.100Z"})
				for value in ("2026-12-01T00:00:00Z", "2026-12-01T00:00:00.050Z")], [True, True])
		# Oldest first, whatever the order of the list.
		later = self.subject(self._create_user(f"sopho-p-l-{self.key}@example.com", "L", "T", ["LMS Student"]).name)
		answer = factory.apply_markers([
			{"subject": later, "action": "restrict", "profile": 1, "recordedAtUtc": "2026-12-05T00:00:00Z"},
			{"subject": later, "action": "erase", "profile": 1, "recordedAtUtc": "2026-12-04T00:00:00Z"},
		])
		self.assertEqual((answer["erased"], answer["alreadyErased"], answer["restricted"]), (1, 1, 0))

	def test_the_export_holds_the_persons_data(self):
		place = self.placement()
		self.result(place)
		sub = self.subject()
		upload = self.file(f"upload-{self.key}.txt", "homework")
		frappe.db.set_value("File", upload.name, "owner", self.learner)
		export = factory.export_subject(sub)
		self.assertEqual((export["format"], export["status"], export["subject"]), (privacy.EXPORT_FORMAT, "exported", sub))
		self.assertEqual(export["user"]["email"], self.email)
		self.assertNotIn("api_secret", export["user"])
		self.assertEqual([row["member"] for row in export["data"]["LMS Enrollment"]], [self.learner])
		self.assertEqual(len(export["data"]["Sopho External Result"]), 1)
		self.assertNotIn("Error Log", export["data"])
		self.assertEqual([file["fileUrl"] for file in export["files"]], [upload.file_url])
		json.dumps(export)
		# Someone else's log that mentions the person: an excerpt around the mention, not the row.
		secret = "trace of another request " + "x" * 300
		log = frappe.get_doc({"doctype": "Error Log", "method": "probe", "error": f"{secret} failed for {self.email} at once"}).insert(
			ignore_permissions=True
		)
		again = factory.export_subject(sub)
		self.assertNotIn("Error Log", again["data"])
		(mention,) = [row for row in again["mentions"]["Error Log"] if row["name"] == log.name]
		(excerpt,) = mention["excerpts"]["error"]
		self.assertIn(self.email, excerpt)
		self.assertNotIn("trace of another request", excerpt)
		# Live credentials are withheld (a bearer token's name is the token).
		token = frappe.get_doc({"doctype": "OAuth Bearer Token", "user": self.learner, "access_token": "tok-" + self.key,
			"refresh_token": "ref-" + self.key, "scopes": "all", "status": "Active", "expires_in": 3600}).insert(ignore_permissions=True)
		text = json.dumps(factory.export_subject(sub))
		self.assertNotIn("tok-" + self.key, text)
		self.assertNotIn("ref-" + self.key, text)
		self.assertTrue(token.name)
		# Their defaults, someone else's row naming them (a to-do they assigned) and the company's
		# content they wrote: references.
		frappe.defaults.set_user_default("sopho_probe", "42", self.learner)
		todo = frappe.get_doc({"doctype": "ToDo", "description": "check", "allocated_to": self.author,
			"assigned_by": self.learner}).insert(ignore_permissions=True)
		frappe.db.set_value("LMS Course", self.course, "owner", self.learner)
		third = factory.export_subject(sub)
		self.assertIn({"key": "sopho_probe", "value": "42"}, third["settings"]["defaults"])
		self.assertIn(todo.name, third["references"]["ToDo"])
		self.assertIn(self.course, third["references"]["LMS Course"])
		self.assertNotIn(self.learner, third["references"].get("User", []))

	def test_orphaned_files_are_swept_and_named_ones_kept(self):
		kept = self.file(f"kept-{self.key}.txt", "kept")
		orphan = frappe.get_site_path("private", "files", f"orphan-{self.key}.txt")
		with open(orphan, "w") as out:
			out.write("x")
		self.created_files.append(orphan)
		# Below the top level: other features' own files (the website theme's CSS), never swept.
		theme = frappe.get_site_path("public", "files", "website_theme", f"theme-{self.key}.css")
		os.makedirs(os.path.dirname(theme), exist_ok=True)
		with open(theme, "w") as out:
			out.write("body{}")
		self.created_files.append(theme)
		counted = factory.sweep_orphan_files(dry_run=True)
		self.assertGreaterEqual(counted["orphans"], 1)
		self.assertTrue(os.path.exists(orphan))
		swept = factory.sweep_orphan_files()
		self.assertGreaterEqual(swept["deleted"], 1)
		self.assertFalse(os.path.exists(orphan))
		self.assertTrue(os.path.exists(privacy._file_path(kept.file_url)))
		self.assertTrue(os.path.exists(theme))

	def test_the_company_export_writes_its_data(self):
		self.placement()
		link = frappe.get_site_path("private", "files", f"link-{self.key}")
		os.symlink(frappe.get_site_path("site_config.json"), link)
		self.created_files.append(link)
		with tempfile.TemporaryDirectory() as parent:
			target = os.path.join(parent, "export")
			report = factory.export_company(target)
			self.assertEqual(report["status"], "exported", report)
			self.assertGreaterEqual(report["doctypes"]["LMS Course"], 1)
			self.assertNotIn(self.email, json.dumps(report))
			with open(os.path.join(target, "data", "LMS_Course.json")) as data:
				self.assertIn(self.course, [row["name"] for row in json.load(data)])
			with open(os.path.join(target, "manifest.json")) as data:
				self.assertEqual(json.load(data)["format"], privacy.COMPANY_EXPORT_FORMAT)
			# A symbolic link in the files folders is neither followed nor copied.
			self.assertFalse(os.path.lexists(os.path.join(target, "files", "private", f"link-{self.key}")))
			self.assertGreaterEqual(report["skipped"]["links"], 1)
			self.assertIs(report["complete"], False)
			self.assertIn("Discussion Topic", report["doctypes"])
			with open(os.path.join(target, "data", "File.json")) as data:
				self.assertIsInstance(json.load(data), list)
			self.assertEqual(factory.export_company(target)["status"], "invalidDirectory")
		self.assertEqual(factory.export_company("relative/dir")["status"], "invalidDirectory")


class TestCheck(NoNetwork, BaseTestUtils):
	def test_profile_1_classifies_every_link_to_a_user_of_lms_and_sopho_lms(self):
		# What a disposable test site always has (allow_tests, the scheduler off, sign-up opened by
		# Frappe's before_tests) has its own tests: test_public, test_retention.
		with patch.object(public_access, "site_problems", return_value=[]), patch.object(retention, "scheduler_problems", return_value=[]):
			self.assertEqual(privacy.check(), [])
			info = factory.info()
		self.assertIn(privacy.CAPABILITY, info["capabilities"])
		self.assertEqual((info["privacyProfiles"], info["privacyProblems"]), ([1], 0))
		with patch.dict(privacy.LEARNING, clear=False):
			privacy.LEARNING.pop("LMS Lesson Note")
			self.assertIn(
				"privacy: LMS Lesson Note.member names a user and is not classified for erase profile 1", privacy.check()
			)
		with patch.object(privacy, "LINKS_CLEARED", privacy.LINKS_CLEARED - {("LMS Batch", "zoom_account")}):
			self.assertIn(
				"privacy: LMS Batch.zoom_account links to LMS Zoom Settings and is not classified for erase profile 1",
				privacy.check(),
			)


class TestSubjectsWithTheUser(PrivacyFixtures):
	def test_every_user_has_a_subject_from_the_start_and_the_operator_finds_it(self):
		sub = frappe.db.get_value(privacy.SUBJECT, {"user": self.learner}, "name")
		self.assertTrue(sub)
		self.assertEqual(self.subject(), sub)
		for standard in frappe.STANDARD_USERS:
			self.assertEqual(connector.subject_for(standard), {"status": "unknown_user"})
			self.assertIsNone(privacy.ensure_subject(standard))
		answer = factory.subject_of(self.email.upper())
		self.assertEqual(
			answer,
			{"format": privacy.REPORT_FORMAT, "action": "subjectOf", "status": "found", "subject": sub, "restricted": False,
				"enabled": True},
		)
		self.assertNotIn(self.email, json.dumps(answer))
		self.assertEqual(factory.subject_of("nobody-" + self.email)["status"], "unknownUser")
		self.assertEqual(factory.subject_of("Administrator")["status"], "invalidEmail")
		# A user from before (no subject): the patch's run makes it, once.
		frappe.db.delete(privacy.SUBJECT, {"user": self.learner})
		self.assertEqual(factory.subject_of(self.email)["status"], "noSubject")
		self.assertGreaterEqual(privacy.ensure_subjects(), 1)
		self.assertEqual(privacy.ensure_subjects(), 0)
		self.assertEqual(factory.subject_of(self.email)["status"], "found")

	def test_a_subject_is_not_written_through_the_desk(self):
		doc = frappe.get_doc(privacy.SUBJECT, self.subject())
		doc.restricted = 0
		with self.assertRaises(frappe.PermissionError):
			doc.save(ignore_permissions=True)
		with self.assertRaises(frappe.PermissionError):
			frappe.delete_doc(privacy.SUBJECT, doc.name, ignore_permissions=True, force=True)

	def test_standard_users_are_never_restricted_or_erased(self):
		row = privacy._make_subject("Administrator")
		self.assertEqual(factory.restrict_subject(row.name)["status"], "standardUser")
		self.assertEqual(factory.erase_subject(row.name)["status"], "standardUser")
		self.assertEqual(frappe.db.get_value("User", "Administrator", "enabled"), 1)

	def test_a_merge_of_a_user_with_a_subject_is_refused(self):
		merged = self._create_user(f"sopho-p-m-{self.key}@example.com", "M", "T", ["LMS Student"]).name
		merged_sub, kept_sub = self.subject(merged), self.subject()
		with self.assertRaises(frappe.PermissionError):
			frappe.rename_doc("User", merged, self.learner, merge=True, force=True, show_alert=False)
		self.assertEqual(connector.subject_user(merged_sub), {"status": "ok", "user": merged})
		# One without a subject (inserted past the ORM, never handed out) is merged: its address is remembered.
		frappe.db.delete(privacy.SUBJECT, {"user": merged})
		frappe.rename_doc("User", merged, self.learner, merge=True, force=True, show_alert=False)
		self.assertEqual(self.subject(), kept_sub)
		self.assertIn(merged, factory.export_subject(kept_sub)["formerNames"])
		restricted = self._create_user(f"sopho-p-r-{self.key}@example.com", "R", "T", ["LMS Student"]).name
		other = self._create_user(f"sopho-p-o-{self.key}@example.com", "O", "T", ["LMS Student"]).name
		frappe.db.delete(privacy.SUBJECT, {"user": other})
		factory.restrict_subject(privacy.ensure_subject(restricted))
		with self.assertRaises(frappe.PermissionError):
			frappe.rename_doc("User", other, restricted, merge=True, force=True, show_alert=False)

	def test_frappes_own_deletion_request_keeps_no_former_name(self):
		sub = self.subject()
		frappe.flags.in_personal_data_deletion = True
		try:
			privacy.remember_former_name(None, None, self.learner, "anonymous@example.invalid")
		finally:
			frappe.flags.in_personal_data_deletion = False
		self.assertIsNone(frappe.db.get_value(privacy.SUBJECT, sub, "former_names"))

	def test_a_restriction_revokes_the_api_key_and_oauth_tokens(self):
		sub = self.subject()
		frappe.db.set_value("User", self.learner, "api_key", "key-" + self.key)
		token = frappe.get_doc({"doctype": "OAuth Bearer Token", "user": self.learner, "access_token": "tok-" + self.key,
			"scopes": "all", "status": "Active", "expires_in": 3600}).insert(ignore_permissions=True)
		self.assertEqual(factory.restrict_subject(sub)["status"], "restricted")
		self.assertIsNone(frappe.db.get_value("User", self.learner, "api_key"))
		self.assertEqual(frappe.db.get_value("OAuth Bearer Token", token.name, "status"), "Revoked")


class TestErasureEdges(PrivacyFixtures):
	def test_course_exports_and_payment_requests_naming_the_person_go(self):
		naming = self.course_export(f"course-{self.key}.zip", {"course.json": "{}", "instructors.json": json.dumps([{"email": self.email}])})
		other = self.course_export(f"other-{self.key}.zip", {"course.json": "{}", "instructors.json": "[]"})
		plain = self.course_export(f"plain-{self.key}.zip", {"notes.json": json.dumps([self.email])})
		request = frappe.get_doc({"doctype": "Integration Request", "integration_request_service": "Razorpay", "status": "Queued",
			"data": json.dumps({"payer_email": self.email, "payer_name": self.first})}).insert(ignore_permissions=True)
		self.assertEqual(factory.erase_subject(self.subject())["status"], "erased")
		self.assertFalse(frappe.db.exists("File", naming.name))
		self.assertTrue(frappe.db.exists("File", other.name))
		# Not a course export: its contents are not read (docs/privacy.md).
		self.assertTrue(frappe.db.exists("File", plain.name))
		self.assertFalse(frappe.db.exists("Integration Request", request.name))

	def test_an_encoded_address_after_an_encoded_delimiter_is_erased_and_a_longer_one_stays(self):
		encoded = quote(self.email, safe="")
		near = frappe.get_doc({"doctype": "Error Log", "method": "probe", "error": f"href=mailto%3A{encoded}"}).insert(ignore_permissions=True)
		longer = frappe.get_doc({"doctype": "Error Log", "method": "probe", "error": f"x%2B{encoded}"}).insert(ignore_permissions=True)
		values = privacy._identifiers(self.learner)
		self.assertTrue(privacy._pattern(values).search(f"mailto%3A{encoded}"))
		self.assertFalse(privacy._pattern(values).search(f"x%2B{encoded}"))
		self.assertEqual(factory.erase_subject(self.subject())["status"], "erased")
		self.assertFalse(frappe.db.exists("Error Log", near.name))
		self.assertTrue(frappe.db.exists("Error Log", longer.name))

	def test_a_setting_equal_to_the_address_is_cleared_and_a_fetched_image_too(self):
		frappe.db.sql(
			"insert into `tabSingles` (`doctype`, `field`, `value`) values ('LMS Settings', 'sopho_probe', %s)", (self.email,)
		)
		self.assertEqual(factory.erase_subject(self.subject())["status"], "erased")
		self.assertFalse(frappe.db.sql("select 1 from `tabSingles` where `doctype` = 'LMS Settings' and `field` = 'sopho_probe'"))
		self.assertEqual(privacy._scrub_kind("LMS Enrollment", "member_image"), "clear")

	def test_a_custom_virtual_link_has_no_column_and_stops_neither_export_nor_erasure(self):
		# An administrator's own fields: a virtual one has no column in its doctype's table.
		for doctype, options in (("ToDo", "User"), ("ToDo", "LMS Enrollment"), ("LMS Course Review", "User")):
			fieldname = f"sopho_virtual_{frappe.scrub(options)}"
			frappe.get_doc({"doctype": "Custom Field", "name": f"{doctype}-{fieldname}", "dt": doctype, "fieldname": fieldname,
				"fieldtype": "Link", "options": options, "label": fieldname, "is_virtual": 1}).db_insert()
		sub = self.subject()
		self.assertEqual(factory.export_subject(sub)["status"], "exported")
		report = factory.erase_subject(sub)
		self.assertEqual((report["status"], report["counts"]["LMS Enrollment"]), ("erased", 1))
		self.assertNotIn("sopho_virtual", " ".join(privacy.check()))

	def test_a_field_made_virtual_later_keeps_its_column_and_is_still_cleared(self):
		link, user = ("LMS Batch Enrollment", "payment"), ("LMS Batch Enrollment", "member")
		self.assertIn(link, privacy._link_fields("LMS Payment"))
		for doctype, field in (link, user):
			frappe.db.set_value("DocField", {"parent": doctype, "fieldname": field}, "is_virtual", 1)
		self.assertIn(link, privacy._link_fields("LMS Payment"))
		self.assertIn((*user, False), privacy._user_fields())

	def test_an_erasure_clears_the_column_of_a_field_made_virtual_later(self):
		# The host of a company's live class: the row stays and the link to the person is cleared --
		# NULL, not the placeholder the text steps write (they walk every column, virtual or not).
		name = f"sopho-live-{self.key}"
		frappe.get_doc({"doctype": "LMS Live Class", "name": name, "host": self.learner}).db_insert()
		frappe.db.set_value("DocField", {"parent": "LMS Live Class", "fieldname": "host"}, "is_virtual", 1)
		self.assertEqual(factory.erase_subject(self.subject())["status"], "erased")
		self.assertEqual(frappe.db.sql("select `host` from `tabLMS Live Class` where `name` = %s", (name,)), ((None,),))

	def test_the_search_index_and_the_caches_go_after_the_commit(self):
		from frappe.search.sqlite_search import _build_lock_name, get_search_classes

		# The index files in a folder of the test's own: the site's index (LMS's install queues its
		# build, the scheduler builds a missing one) and a build running meanwhile are left alone.
		folder = tempfile.mkdtemp(prefix="sopho-search-")
		self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
		for search_class in get_search_classes():

			def in_folder(search, is_temp=False, _name=search_class.__name__):
				return os.path.join(folder, f"{_name}.temp.db" if is_temp else f"{_name}.db")

			patcher = patch.object(search_class, "_get_db_path", in_folder)
			patcher.start()
			self.addCleanup(patcher.stop)
		# Nor the build's lock: a real build holding it would make the cleanup queue itself again, and a
		# worker would run that without the paths above (on the site's own index).
		lock = patch("frappe.utils.synchronization.filelock", side_effect=lambda *args, **kwargs: contextlib.nullcontext())
		filelock = lock.start()
		self.addCleanup(lock.stop)
		paths = [search_class()._get_db_path() for search_class in get_search_classes()]
		self.assertTrue(paths)
		self.assertFalse(any(os.path.exists(path) for path in paths))
		frappe.db.after_commit.reset()
		self.assertEqual(factory.erase_subject(self.subject())["status"], "erased")
		self.assertEqual(factory.erase_subject(self.subject(self.author))["status"], "erased")
		self.assertEqual(list(frappe.db.after_commit._functions).count(privacy._after_erasure), 1)
		# An index written before the commit (a stand-in file: Frappe's own hooks are not run on it).
		for path in paths:
			with open(path, "w") as out:
				out.write(self.email)
			self.created_files.append(path)
		filelock.reset_mock()
		with patch("frappe.search.sqlite_search.build_index_in_background") as rebuild, patch.object(frappe, "enqueue") as queued:
			privacy._after_erasure()
		# The stand-in takes the build's own lock as privacy.drop_search_indexes calls it.
		self.assertEqual(
			filelock.call_args_list,
			[call(_build_lock_name(search_class), timeout=privacy.SEARCH_BUILD_WAIT) for search_class in get_search_classes()],
		)
		rebuild.assert_called_once()
		queued.assert_not_called()
		self.assertFalse(any(os.path.exists(path) for path in paths))


class TestPaymentArchive(PrivacyFixtures):
	"""Erase profile 1's payments: a paid one archived for bookkeeping (Sopho Archived Payment),
	linked to the subject only; the rest of the person goes as before."""

	def payment(self, received=1, **values):
		if not frappe.db.exists("Currency", "GEL"):
			frappe.get_doc({"doctype": "Currency", "currency_name": "GEL", "enabled": 1}).insert(ignore_permissions=True)
		if not frappe.db.exists("Country", "Georgia"):
			frappe.get_doc({"doctype": "Country", "country_name": "Georgia"}).insert(ignore_permissions=True)
		address = frappe.get_doc({"doctype": "Address", "address_title": f"{self.first} {self.last}", "address_type": "Billing",
			"address_line1": f"{self.last} street 1", "city": "Tbilisi", "country": "Georgia", "email_id": self.email}).insert(
			ignore_permissions=True)
		doc = frappe.get_doc({"doctype": "LMS Payment", "member": self.learner, "billing_name": f"{self.first} {self.last}",
			"address": address.name, "amount": 90, "original_amount": 100, "discount_amount": 10, "currency": "GEL",
			"payment_for_document_type": "LMS Course", "payment_for_document": self.course, "gstin": f"G{self.key}",
			"pan": f"P{self.key}", "member_consent": 1, "order_id": f"order-{self.key}-{received}",
			"payment_id": f"pay-{self.key}-{received}", "payment_received": received, **values})
		doc.flags.recorded_by_staff = True
		doc.insert(ignore_permissions=True)
		return doc

	def retention(self, value):
		"""The company's term in the site's own config (privacy._site_config)."""
		return patch.object(privacy, "_site_config", return_value={privacy.PAYMENT_RETENTION_KEY: value})

	def gateway_request(self, payment, status, owner=None, **data):
		"""The gateway's request for a payment as LMS's checkout makes it: the member's own, for the
		document paid for, its data naming the payment."""
		doc = frappe.get_doc({"doctype": "Integration Request", "integration_request_service": "Razorpay", "status": status,
			"reference_doctype": payment.payment_for_document_type, "reference_docname": payment.payment_for_document,
			"data": json.dumps({**data, "payment": payment.name})}).insert(ignore_permissions=True)
		frappe.db.set_value("Integration Request", doc.name, "owner", owner or payment.member, update_modified=False)
		return doc

	def test_a_paid_payment_is_archived_with_the_subject_and_no_trace_of_the_person_stays(self):
		sub = self.subject()
		paid = self.payment()
		unpaid = self.payment(received=0)
		full_name = f"{self.first} {self.last}"
		# Its trail: a version with the old billing name, a comment, an activity, the global search,
		# an attachment, and the gateway's request with the payer's address and name.
		frappe.get_doc({"doctype": "Version", "ref_doctype": "LMS Payment", "docname": paid.name,
			"data": json.dumps({"changed": [["billing_name", full_name, f"{full_name} Jr"]]})}).insert(ignore_permissions=True)
		frappe.get_doc({"doctype": "Comment", "comment_type": "Comment", "reference_doctype": "LMS Payment",
			"reference_name": paid.name, "content": f"paid by {full_name}"}).insert(ignore_permissions=True)
		frappe.get_doc({"doctype": "Activity Log", "subject": f"{full_name} paid", "reference_doctype": "LMS Payment",
			"reference_name": paid.name, "status": "Success"}).insert(ignore_permissions=True)
		frappe.db.sql("insert into `__global_search` (`doctype`, `name`, `title`, `content`, `published`) values "
			"('LMS Payment', %s, %s, %s, 0)", (paid.name, full_name, f"billing name: {full_name}"))
		# Someone else's to-do about the payment, naming the payer by name only, and its search entry.
		todo = frappe.get_doc({"doctype": "ToDo", "description": f"check {full_name}'s payment", "reference_type": "LMS Payment",
			"reference_name": paid.name}).insert(ignore_permissions=True)
		frappe.db.sql("insert into `__global_search` (`doctype`, `name`, `title`, `content`, `published`) values "
			"('ToDo', %s, %s, %s, 0)", (todo.name, "to-do", f"check {full_name}'s payment"))
		# A namesake's address keeps the series counter of the title they share; the person's own
		# second address (numbered by it) goes with them.
		namesake = frappe.get_doc({"doctype": "Address", "address_title": f"Namesake {self.key}", "address_type": "Billing",
			"address_line1": "x", "city": "Tbilisi", "country": "Georgia"}).insert(ignore_permissions=True)
		second = frappe.get_doc({"doctype": "Address", "address_title": f"Namesake {self.key}", "address_type": "Billing",
			"address_line1": "y", "city": "Tbilisi", "country": "Georgia", "email_id": self.email}).insert(ignore_permissions=True)
		self.assertEqual(second.name, f"Namesake {self.key}-Billing-1")
		receipt = self.file(f"receipt-{self.key}.txt", f"receipt of {full_name}", attached_to_doctype="LMS Payment",
			attached_to_name=paid.name)
		request = self.gateway_request(paid, "Completed", payer_email=self.email, payer_name=full_name)
		# One that names the payment by reference and the payer by name only: it goes with the payment.
		referenced = frappe.get_doc({"doctype": "Integration Request", "integration_request_service": "Razorpay",
			"status": "Completed", "reference_doctype": "LMS Payment", "reference_docname": paid.name,
			"data": json.dumps({"payer_name": full_name})}).insert(ignore_permissions=True)
		ir_comment = frappe.get_doc({"doctype": "Comment", "comment_type": "Comment", "reference_doctype": "Integration Request",
			"reference_name": referenced.name, "content": f"retried for {full_name}"}).insert(ignore_permissions=True)
		self.assertIn(referenced.name, [row["name"] for row in factory.export_subject(sub)["data"]["Integration Request"]])
		creation = frappe.db.get_value("LMS Payment", paid.name, "creation")
		completed_at = frappe.db.get_value("Integration Request", request.name, "modified")

		report = factory.erase_subject(sub)
		self.assertEqual(report["status"], "erased", report)
		self.assertEqual(report["counts"]["archivedPayments"], 1)
		self.assertEqual(report["jobRecordTerms"], {"finishedSeconds": 600, "failedSeconds": 7 * 24 * 3600})
		self.assertEqual(report["archivedUntil"], f"{completed_at.year + 6}-12-31")
		self.delete_recorded_files()
		# No trace: not in any text column of any table (versions, comments, logs, the global search,
		# the archive itself), not on disk, no User.
		values = [self.email, quote(self.email, safe=""), self.first, self.last, f"zq{self.key}", f"G{self.key}", f"P{self.key}"]
		self.assertEqual(TestErasure.traces(self, values), [])
		self.assertFalse(os.path.exists(privacy._file_path(receipt.file_url)))
		self.assertFalse(frappe.db.exists("User", self.learner))
		for doctype, name in (("LMS Payment", paid.name), ("LMS Payment", unpaid.name), ("Address", paid.address),
				("Integration Request", request.name), ("Integration Request", referenced.name)):
			self.assertFalse(frappe.db.exists(doctype, name), doctype)
		self.assertFalse(frappe.db.exists("Version", {"ref_doctype": "LMS Payment", "docname": paid.name}))
		self.assertFalse(frappe.db.exists("Comment", ir_comment.name))
		self.assertFalse(frappe.db.exists("Address", second.name))
		self.assertTrue(frappe.db.exists("Address", namesake.name))
		self.assertTrue(frappe.db.sql("select 1 from `tabSeries` where `name` = %s", (f"Namesake {self.key}-Billing-",)))
		# The archive: the bookkeeping minimum, the subject, the term.
		(archived,) = frappe.get_all(privacy.ARCHIVE, filters={"subject": sub}, fields=["*"])
		self.assertEqual(
			{key: archived[key] for key in ("payment", "currency", "amount", "original_amount", "discount_amount",
				"payment_for_document_type", "payment_for_document", "order_id", "payment_id", "payment_received", "owner",
				"modified_by")},
			{"payment": paid.name, "currency": "GEL", "amount": 90, "original_amount": 100, "discount_amount": 10,
				"payment_for_document_type": "LMS Course", "payment_for_document": self.course, "order_id": f"order-{self.key}-1",
				"payment_id": f"pay-{self.key}-1", "payment_received": 1, "owner": "Administrator", "modified_by": "Administrator"},
		)
		# Paid when the gateway's request that names it completed (none: the row's creation).
		self.assertEqual((archived.payment_date, archived.payment_year), (completed_at, completed_at.year))
		self.assertLessEqual(creation, completed_at)
		self.assertEqual(str(archived.retain_until), f"{archived.payment_year + 6}-12-31")
		self.assertFalse({"member", "billing_name", "address", "gstin", "pan", "source", "member_consent"} & set(archived))
		# The coupon's code (a column left from before on an older site) is not copied: the coupon stays by its id.
		self.assertFalse(archived.get("coupon_code"))
		self.assertEqual(archived.paid_by_gateway, 0)
		# Again, and by a marker after a restore: nothing new.
		self.assertEqual(factory.erase_subject(sub)["status"], "alreadyErased")
		marker = {"subject": sub, "action": "erase", "profile": 1, "recordedAtUtc": "2026-12-14T00:00:00Z"}
		self.assertEqual(factory.apply_markers([marker])["alreadyErased"], 1)
		self.assertEqual(frappe.db.count(privacy.ARCHIVE, {"subject": sub}), 1)
		# What is left is the person's to ask for, and the company's export holds it.
		export = factory.export_subject(sub)
		self.assertEqual((export["status"], [row["payment"] for row in export["archivedPayments"]]), ("noUser", [paid.name]))
		with tempfile.TemporaryDirectory() as parent:
			target = os.path.join(parent, "export")
			self.assertEqual(factory.export_company(target)["doctypes"][privacy.ARCHIVE], frappe.db.count(privacy.ARCHIVE))
			with open(os.path.join(target, "data", "Sopho_Archived_Payment.json")) as data:
				self.assertIn(paid.name, [row["payment"] for row in json.load(data)])
			with open(os.path.join(target, "manifest.json")) as data:
				self.assertEqual(json.load(data)["blocked"][privacy.ARCHIVE]["use"], "bookkeeping only")

	def test_the_daily_clean_up_deletes_an_archived_payment_after_its_term(self):
		sub = self.subject()
		paid = self.payment()
		self.assertEqual(factory.erase_subject(sub)["status"], "erased")
		name = frappe.db.get_value(privacy.ARCHIVE, {"payment": paid.name}, "name")
		self.assertEqual(privacy.expire_archived_payments(), 0)
		self.assertTrue(frappe.db.exists(privacy.ARCHIVE, name))
		# When it was paid: its gateway request's completion (a checkout opened on 31 December and paid
		# after midnight counts from the new year), else the row's creation; a later edit moves nothing.
		probe = frappe._dict(name="pay-probe-" + self.key, member=self.learner, payment_for_document_type="LMS Course",
			payment_for_document=self.course, creation="2025-12-31 23:50:00", modified=None)
		completed = self.gateway_request(probe, "Completed", amount=1)
		frappe.db.set_value("Integration Request", completed.name, "modified", "2026-01-01 00:10:00", update_modified=False)
		# Another request that only mentions the payment elsewhere in its data is not its completion
		# (earlier than the real one); nor is one someone else raised naming it (LMS reads the member's
		# own); a later completed one of the same payment is not the first.
		other = frappe.get_doc({"doctype": "Integration Request", "integration_request_service": "Razorpay",
			"status": "Completed", "reference_doctype": "LMS Course", "reference_docname": self.course,
			"data": json.dumps({"payment": "x", "note": probe.name})}).insert(ignore_permissions=True)
		frappe.db.set_value("Integration Request", other.name, {"modified": "2025-12-31 23:55:00", "owner": self.learner},
			update_modified=False)
		forged = self.gateway_request(probe, "Completed", owner="Administrator")
		frappe.db.set_value("Integration Request", forged.name, "modified", "2025-06-01 00:00:00", update_modified=False)
		again = self.gateway_request(probe, "Completed")
		frappe.db.set_value("Integration Request", again.name, "modified", "2027-05-01 00:00:00", update_modified=False)
		self.assertEqual(privacy.paid_at(probe)[1], 2026)
		self.assertEqual(str(privacy.paid_at(probe)[0]), "2026-01-01 00:10:00")
		# Its request gone (kept 30 days): the creation as its date, the year of the row's last change
		# (a checkout paid after midnight, a payment marked received a year later).
		none = frappe._dict(probe, name="pay-none-" + self.key)
		self.assertEqual(privacy.paid_at(frappe._dict(none, modified="2025-12-31 23:55:00"))[1], 2025)
		self.assertEqual(privacy.paid_at(frappe._dict(none, modified="2026-01-01 00:05:00"))[1], 2026)
		self.assertEqual(privacy.paid_at(frappe._dict(none, creation="2025-12-01 10:00:00", modified="2027-01-15 00:00:00"))[1], 2027)
		# A comment someone added to the archived row goes with it.
		comment = frappe.get_doc({"doctype": "Comment", "comment_type": "Comment", "reference_doctype": privacy.ARCHIVE,
			"reference_name": name, "content": "checked by the accountant"}).insert(ignore_permissions=True)
		# The company shortens the term (the site config the operator sets): the year counts.
		year = frappe.db.get_value(privacy.ARCHIVE, name, "payment_year")
		frappe.db.set_value(privacy.ARCHIVE, name, "payment_year", year - 3, update_modified=False)
		with self.retention(2):
			self.assertEqual(privacy.payment_retention_years(), 2)
			self.assertGreaterEqual(privacy.expire_archived_payments(), 1)
		self.assertFalse(frappe.db.exists(privacy.ARCHIVE, name))
		self.assertFalse(frappe.db.exists("Comment", comment.name))
		# Past retain_until: deleted, whatever the setting.
		other = self._create_user(f"sopho-p-pay-{self.key}@example.com", "Pay", "T", ["LMS Student"]).name
		self.learner = other
		paid = self.payment()
		# Archived under a shorter term: retain_until is still the legal longest (the shorter term is
		# the company's setting, applied from payment_year; lengthened again, the row stays).
		with self.retention(2):
			report = factory.erase_subject(self.subject(other))
		self.assertEqual(report["status"], "erased")
		name = frappe.db.get_value(privacy.ARCHIVE, {"payment": paid.name}, "name")
		archived = frappe.db.get_value(privacy.ARCHIVE, name, ["payment_year", "retain_until"], as_dict=True)
		self.assertEqual(str(archived.retain_until), f"{archived.payment_year + 6}-12-31")
		self.assertEqual(report["archivedUntil"], f"{archived.payment_year + 2}-12-31")
		self.assertEqual(privacy.expire_archived_payments(), 0)
		frappe.db.set_value(privacy.ARCHIVE, name, "retain_until", frappe.utils.add_days(frappe.utils.today(), -1),
			update_modified=False)
		self.assertGreaterEqual(privacy.expire_archived_payments(), 1)
		self.assertFalse(frappe.db.exists(privacy.ARCHIVE, name))
		# A value that is not a term counts as the longest -- 0 too (keeping none is said in so many
		# words); the bench's common config is not the site's.
		for value in ("3", 7, -1, 0, True, None, "None"):
			with self.retention(value):
				self.assertEqual(privacy.payment_retention_years(), 6, value)
		with patch.dict(frappe.conf, {privacy.PAYMENT_RETENTION_KEY: 1}):
			self.assertEqual(privacy.payment_retention_years(), 6)
		# "none" keeps none: an archived payment of this year goes too.
		fourth = self._create_user(f"sopho-p-pay4-{self.key}@example.com", "Pay", "T", ["LMS Student"]).name
		self.learner = fourth
		paid = self.payment()
		self.assertEqual(factory.erase_subject(self.subject(fourth))["status"], "erased")
		name = frappe.db.get_value(privacy.ARCHIVE, {"payment": paid.name}, "name")
		with self.retention("none"):
			self.assertGreaterEqual(privacy.expire_archived_payments(), 1)
		self.assertFalse(frappe.db.exists(privacy.ARCHIVE, name))
		third = self._create_user(f"sopho-p-pay3-{self.key}@example.com", "Pay", "T", ["LMS Student"]).name
		self.learner = third
		paid = self.payment()
		with self.retention("none"):
			report = factory.erase_subject(self.subject(third))
		self.assertNotIn("archivedPayments", report["counts"])
		self.assertFalse(frappe.db.exists(privacy.ARCHIVE, {"payment": paid.name}))
		self.assertFalse(frappe.db.exists("LMS Payment", paid.name))

	def test_a_series_counter_left_by_a_deleted_address_goes_with_the_persons_plain_named_one(self):
		self.payment()
		title = f"Plain {self.key}"
		first = frappe.get_doc({"doctype": "Address", "address_title": title, "address_type": "Billing", "address_line1": "x",
			"city": "Tbilisi", "country": "Georgia", "email_id": self.email}).insert(ignore_permissions=True)
		second = frappe.get_doc({"doctype": "Address", "address_title": title, "address_type": "Billing", "address_line1": "y",
			"city": "Tbilisi", "country": "Georgia", "email_id": self.email}).insert(ignore_permissions=True)
		self.assertEqual((first.name, second.name), (f"{title}-Billing", f"{title}-Billing-1"))
		frappe.delete_doc("Address", second.name, ignore_permissions=True, force=True)
		self.assertEqual(factory.erase_subject(self.subject())["status"], "erased")
		self.assertFalse(frappe.db.exists("Address", first.name))
		self.assertFalse(frappe.db.sql("select 1 from `tabSeries` where `name` = %s", (f"{title}-Billing-",)))

	def test_the_persons_address_goes_also_when_another_members_payment_links_it(self):
		paid = self.payment()
		other = self._create_user(f"sopho-p-sh-{self.key}@example.com", "Sh", "T", ["LMS Student"]).name
		theirs = frappe.get_doc({"doctype": "LMS Payment", "member": other, "billing_name": "Sh T", "address": paid.address,
			"amount": 5, "currency": "GEL", "payment_for_document_type": "LMS Course", "payment_for_document": self.course,
			"payment_received": 1})
		theirs.flags.recorded_by_staff = True
		theirs.insert(ignore_permissions=True)
		self.assertEqual(factory.erase_subject(self.subject())["status"], "erased")
		self.assertFalse(frappe.db.exists("Address", paid.address))
		self.assertTrue(frappe.db.exists("LMS Payment", theirs.name))
		self.assertFalse(frappe.db.get_value("LMS Payment", theirs.name, "address"))

	def test_a_payment_the_gateway_took_is_archived_and_a_free_one_is_not(self):
		sub = self.subject()
		# The gateway took the money, LMS did not mark it (a refused check, a failed callback).
		taken = self.payment(received=0, payment_id=f"pay-{self.key}-taken", order_id=f"order-{self.key}-taken")
		authorized = self.gateway_request(taken, "Authorized")
		# Authorized in the new year, the row of the old one: its authorization is when it was paid.
		frappe.db.set_value("LMS Payment", taken.name, {"creation": "2025-12-31 23:50:00", "modified": "2025-12-31 23:50:00"},
			update_modified=False)
		frappe.db.set_value("Integration Request", authorized.name, "modified", "2026-01-01 00:10:00", update_modified=False)
		# A request someone else raised naming it says nothing of this member's payment.
		forged = self.payment(received=0, payment_id=f"pay-{self.key}-forged", order_id=f"order-{self.key}-forged")
		self.gateway_request(forged, "Completed", owner="Administrator")
		free = self.payment(amount=0, original_amount=0, discount_amount=0, payment_id=f"pay-{self.key}-free", order_id=f"order-{self.key}-free")
		# Free whatever a gateway request says.
		free_taken = self.payment(received=0, amount=0, original_amount=0, discount_amount=0, payment_id=f"pay-{self.key}-free2",
			order_id=f"order-{self.key}-free2")
		self.gateway_request(free_taken, "Completed")
		self.payment(received=0, payment_id=f"pay-{self.key}-left", order_id=f"order-{self.key}-left")
		# A paid payment and no subject to archive it under: a fault, never erased unarchived.
		paid = self.payment()
		with self.assertRaises(privacy.PrivacyFault):
			privacy.archive_payments([paid.name], None)
		report = factory.erase_subject(sub)
		self.assertEqual((report["status"], report["counts"]["archivedPayments"]), ("erased", 2), report)
		rows = {row.payment: row for row in frappe.get_all(privacy.ARCHIVE, filters={"subject": sub}, fields=["*"])}
		self.assertEqual(set(rows), {taken.name, paid.name})
		self.assertEqual((rows[taken.name].payment_received, rows[taken.name].paid_by_gateway), (0, 1))
		self.assertEqual((str(rows[taken.name].payment_date), rows[taken.name].payment_year), ("2026-01-01 00:10:00", 2026))
		self.assertFalse(frappe.db.exists(privacy.ARCHIVE, {"payment": free_taken.name}))
		self.assertEqual((rows[paid.name].payment_received, rows[paid.name].paid_by_gateway), (1, 0))
		self.assertFalse(frappe.db.exists("LMS Payment", free.name))

	def test_a_common_address_other_members_use_keeps_them_and_loses_the_person(self):
		paid = self.payment()
		title = f"Acme {self.key}"
		common = frappe.get_doc({"doctype": "Address", "address_title": title, "address_type": "Billing", "address_line1": "Main 1",
			"city": "Tbilisi", "country": "Georgia", "email_id": self.email, "phone": "+995555123456", "fax": "+995555123457",
			"links": [{"link_doctype": "User", "link_name": self.learner}]}).insert(ignore_permissions=True)
		# A link to anything else named by their address goes too: the erasure deletes that row
		# (_delete_named), so the link would point at nothing.
		frappe.get_doc({"doctype": "Dynamic Link", "parenttype": "Address", "parentfield": "links", "parent": common.name,
			"link_doctype": "Email Account", "link_name": self.learner}).db_insert()
		frappe.db.set_value("LMS Payment", paid.name, "address", common.name)
		other = self._create_user(f"sopho-p-co-{self.key}@example.com", "Co", "T", ["LMS Student"]).name
		theirs = frappe.get_doc({"doctype": "LMS Payment", "member": other, "billing_name": "Co T", "address": common.name,
			"amount": 5, "currency": "GEL", "payment_for_document_type": "LMS Course", "payment_for_document": self.course,
			"payment_received": 1})
		theirs.flags.recorded_by_staff = True
		theirs.insert(ignore_permissions=True)
		school = frappe.get_doc({"doctype": "Address", "address_title": f"Jo{self.first} {self.last} School", "address_type": "Billing",
			"address_line1": "Main 2", "city": "Tbilisi", "country": "Georgia", "email_id": self.email}).insert(ignore_permissions=True)
		schooled = frappe.get_doc({"doctype": "LMS Payment", "member": other, "billing_name": "Co T", "address": school.name,
			"amount": 6, "currency": "GEL", "payment_for_document_type": "LMS Course", "payment_for_document": self.course,
			"payment_received": 1})
		schooled.flags.recorded_by_staff = True
		schooled.insert(ignore_permissions=True)
		report = factory.erase_subject(self.subject())
		self.assertEqual((report["status"], report["counts"].get("addressLinksCleared")), ("erased", 2), report)
		self.assertTrue(frappe.db.exists("Address", common.name))
		self.assertEqual(frappe.db.get_value("LMS Payment", theirs.name, "address"), common.name)
		# Their e-mail goes, and the phone and fax an address under their e-mail holds.
		self.assertEqual(frappe.db.get_value("Address", common.name, ["email_id", "phone", "fax"]), (None, None, None))
		self.assertFalse(frappe.db.exists("Dynamic Link", {"parent": common.name, "link_doctype": "User"}))
		self.assertFalse(frappe.db.exists("Dynamic Link", {"parent": common.name, "link_doctype": "Email Account"}))
		# A whole name only: a common address whose title holds the person's name inside a longer word
		# (Ann Lee in Joann Lee School) is not named after them.
		self.assertTrue(frappe.db.exists("Address", school.name))
		self.assertEqual(frappe.db.get_value("LMS Payment", schooled.name, "address"), school.name)
		self.assertEqual(TestErasure.traces(self, [self.email]), [])

	def test_a_series_counter_goes_also_when_the_address_was_retitled(self):
		self.payment()
		title = f"Old {self.key}"
		first = frappe.get_doc({"doctype": "Address", "address_title": title, "address_type": "Billing", "address_line1": "x",
			"city": "Tbilisi", "country": "Georgia", "email_id": self.email}).insert(ignore_permissions=True)
		second = frappe.get_doc({"doctype": "Address", "address_title": title, "address_type": "Billing", "address_line1": "y",
			"city": "Tbilisi", "country": "Georgia", "email_id": self.email}).insert(ignore_permissions=True)
		self.assertEqual(second.name, f"{title}-Billing-1")
		frappe.delete_doc("Address", first.name, ignore_permissions=True, force=True)
		# Retitled after it was named: the counter is still the old title's.
		frappe.db.set_value("Address", second.name, "address_title", f"New {self.key}")
		self.assertEqual(factory.erase_subject(self.subject())["status"], "erased")
		self.assertFalse(frappe.db.sql("select 1 from `tabSeries` where `name` = %s", (f"{title}-Billing-",)))

	def test_a_renamed_address_never_drops_another_doctypes_series(self):
		self.payment()
		other = f"QTS{self.key}-2026-"
		frappe.db.sql("insert into `tabSeries` (`name`, `current`) values (%s, 7)", (other,))
		address = frappe.get_doc({"doctype": "Address", "address_title": f"Q {self.key}", "address_type": "Billing",
			"address_line1": "x", "city": "Tbilisi", "country": "Georgia", "email_id": self.email}).insert(ignore_permissions=True)
		frappe.rename_doc("Address", address.name, f"{other}00001", force=True)
		self.assertEqual(factory.erase_subject(self.subject())["status"], "erased")
		self.assertEqual(frappe.db.sql("select `current` from `tabSeries` where `name` = %s", (other,))[0][0], 7)

	def test_a_series_counter_goes_whatever_language_the_plain_name_took(self):
		self.payment()
		title = f"Ru {self.key}"
		lang = frappe.local.lang
		try:
			frappe.local.lang = "ru"
			first = frappe.get_doc({"doctype": "Address", "address_title": title, "address_type": "Billing", "address_line1": "x",
				"city": "Tbilisi", "country": "Georgia", "email_id": self.email}).insert(ignore_permissions=True)
			second = frappe.get_doc({"doctype": "Address", "address_title": title, "address_type": "Billing", "address_line1": "y",
				"city": "Tbilisi", "country": "Georgia", "email_id": self.email}).insert(ignore_permissions=True)
		finally:
			frappe.local.lang = lang
		# The plain name took the type translated, the numbered one -- and the counter -- the type as stored.
		self.assertEqual(second.name, f"{title}-Billing-1")
		self.assertTrue(frappe.db.sql("select 1 from `tabSeries` where `name` = %s", (f"{title}-Billing-",)))
		frappe.delete_doc("Address", second.name, ignore_permissions=True, force=True)
		self.assertEqual(factory.erase_subject(self.subject())["status"], "erased")
		self.assertFalse(frappe.db.exists("Address", first.name))
		self.assertFalse(frappe.db.sql("select 1 from `tabSeries` where `name` = %s", (f"{title}-Billing-",)))

	def test_the_export_follows_a_chain_of_trail_documents_of_both_kinds(self):
		paid = self.payment()
		request = frappe.get_doc({"doctype": "Integration Request", "integration_request_service": "Razorpay", "status": "Queued",
			"reference_doctype": "LMS Payment", "reference_docname": paid.name, "data": "{}"}).insert(ignore_permissions=True)
		mail = frappe.get_doc({"doctype": "Communication", "communication_medium": "Email", "sent_or_received": "Sent",
			"subject": "Receipt", "content": "x", "reference_doctype": "Integration Request",
			"reference_name": request.name}).insert(ignore_permissions=True)
		retry = frappe.get_doc({"doctype": "Integration Request", "integration_request_service": "Razorpay", "status": "Queued",
			"reference_doctype": "Communication", "reference_docname": mail.name, "data": "{}"}).insert(ignore_permissions=True)
		data = factory.export_subject(self.subject())["data"]
		self.assertEqual(sorted(row["name"] for row in data["Integration Request"]), sorted([request.name, retry.name]))
		self.assertIn(mail.name, [row["name"] for row in data["Communication"]])
		self.assertEqual(factory.erase_subject(self.subject())["status"], "erased")
		for doctype, name in (("Integration Request", request.name), ("Communication", mail.name), ("Integration Request", retry.name)):
			self.assertFalse(frappe.db.exists(doctype, name), doctype)

	def test_only_the_archive_role_reads_an_archived_payment_and_nobody_changes_it(self):
		sub = self.subject()
		paid = self.payment()
		self.assertEqual(factory.erase_subject(sub)["status"], "erased")
		name = frappe.db.get_value(privacy.ARCHIVE, {"payment": paid.name}, "name")
		# The company's owner holds Moderator (and sees LMS's payments): not the archive.
		owner = self._create_user(f"sopho-p-own-{self.key}@example.com", "Own", "T", ["Moderator"]).name
		keeper = self._create_user(f"sopho-p-acc-{self.key}@example.com", "Acc", "T", [privacy.ARCHIVE_ROLE]).name
		self.assertTrue(frappe.has_permission("LMS Payment", "read", user=owner))
		self.assertFalse(frappe.has_permission(privacy.ARCHIVE, "read", doc=name, user=owner))
		self.assertTrue(frappe.has_permission(privacy.ARCHIVE, "read", doc=name, user=keeper))
		for ptype in ("write", "create", "delete"):
			self.assertFalse(frappe.has_permission(privacy.ARCHIVE, ptype, user=keeper), ptype)
		try:
			frappe.set_user(owner)
			with self.assertRaises(frappe.PermissionError):
				frappe.get_list(privacy.ARCHIVE, filters={"name": name})
			frappe.set_user(keeper)
			self.assertEqual(frappe.get_list(privacy.ARCHIVE, filters={"name": name}, pluck="name"), [name])
		finally:
			frappe.set_user("Administrator")
		# Read-only whoever asks, Administrator too: written by an erasure, deleted by its term.
		doc = frappe.get_doc(privacy.ARCHIVE, name)
		doc.amount = 1
		with self.assertRaises(frappe.PermissionError):
			doc.save(ignore_permissions=True)
		with self.assertRaises(frappe.PermissionError):
			frappe.delete_doc(privacy.ARCHIVE, name, ignore_permissions=True, force=True)
		with self.assertRaises(frappe.PermissionError):
			frappe.get_doc({"doctype": privacy.ARCHIVE, "subject": sub, "payment": "x", "currency": "GEL",
				"retain_until": "2030-12-31"}).insert(ignore_permissions=True)
		# check(): the archive's permissions, every LMS Payment field classified, the hook, RQ's terms.
		self.assertEqual(privacy.payment_archive_problems(), [])
		with patch.object(privacy, "PAYMENT_ERASED", tuple(field for field in privacy.PAYMENT_ERASED if field != "pan")):
			self.assertIn("privacy: LMS Payment.pan is neither kept nor erased by erase profile 1's payment archive",
				privacy.payment_archive_problems())
		for ttl in ({"rq_job_failure_ttl": 365 * 24 * 3600}, {"rq_results_ttl": -1}, {"rq_job_failure_ttl": -1}):
			with patch.dict(frappe.conf, ttl):
				self.assertEqual(len(privacy.payment_archive_problems()), 1, ttl)
		with patch.object(privacy, "ARCHIVE_FIELDS", (*privacy.ARCHIVE_FIELDS, "buyer_vat")):
			self.assertIn(f"privacy: {privacy.ARCHIVE}.buyer_vat (erase profile 1's payment archive) does not exist",
				privacy.payment_archive_problems())
		share = frappe.get_doc({"doctype": "DocShare", "share_doctype": privacy.ARCHIVE, "share_name": name, "user": owner,
			"read": 1}).insert(ignore_permissions=True)
		self.assertIn(f"privacy: 1 archived payment(s) shared past the role {privacy.ARCHIVE_ROLE} (DocShare)",
			privacy.payment_archive_problems())
		frappe.db.delete("DocShare", {"name": share.name})
		# The readiness card: the term and how many hold the role (a count, no names).
		card = factory.info()
		self.assertEqual(card["paymentRetentionYears"], 6)
		self.assertGreaterEqual(card["paymentArchiveReaders"], 1)
		self.assertNotIn(keeper, json.dumps(card))
		frappe.get_doc({"doctype": "Custom DocPerm", "parent": privacy.ARCHIVE, "parenttype": "DocType", "parentfield": "permissions",
			"role": "Moderator", "read": 1}).db_insert()
		self.assertIn(f"privacy: {privacy.ARCHIVE} is open to Moderator beyond reading by {privacy.ARCHIVE_ROLE} (Custom DocPerm)",
			privacy.payment_archive_problems())

	def test_the_benchs_job_records_naming_the_person_go_after_the_commit(self):
		from rq import Queue

		from frappe.utils.background_jobs import generate_qname, get_redis_conn

		connection = get_redis_conn()
		queue = Queue(generate_qname(f"sopho-test-{self.key}"), connection=connection)
		site = frappe.local.site

		def job(**kwargs):
			return queue.enqueue_call("frappe.ping", kwargs={"site": site, "method": "frappe.ping", "event": None,
				"job_name": "probe", "is_async": True, "kwargs": {}, "user": "Administrator", **kwargs}).id

		from rq.job import Job, JobStatus
		from rq.results import Result

		def failed(job_id, error):
			"""The job failed with this error: its record in the failed registry, its result kept by RQ."""
			record = Job.fetch(job_id, connection=connection)
			queue.remove(record)
			record.set_status(JobStatus.FAILED)
			Result.create_failure(record, 600, exc_string=error)
			queue.failed_job_registry.add(record, 600)
			return job_id

		try:
			theirs = job(user=self.learner)
			# Someone else's job waiting to run that names them among its arguments (LMS's
			# recalculate_progress of a course's members) runs; one that has ended goes, with its result.
			waiting = job(kwargs={"members": [self.email]})
			named = failed(job(kwargs={"recipients": ["x@example.com"]}), f"SMTP refused {self.email}")
			elsewhere = job(site="another.site", user=self.learner)
			unrelated = failed(job(kwargs={"recipients": ["someone-else@example.com"]}), "SMTP refused someone-else@example.com")
			# The stored data is read string by string (a pickle's length byte before a string -- "2" for
			# 50 bytes -- would read as part of an address).
			import pickle

			address = "a" * (50 - len("@example.com")) + "@example.com"
			self.assertIn(address, privacy._stored_strings(pickle.dumps(("m", None, (), {"to": address}))))
			self.assertIn(f"to {address}", privacy._stored_strings(pickle.dumps(("m", None, (), {"raw": f"to {address}".encode()}))))
			self.assertIsNone(privacy._pattern({"inside": [address]}).search(pickle.dumps(address).decode("utf-8", "replace")))
			named_result = Result.get_key(named)
			self.assertTrue(connection.exists(named_result))
			# A queue of its own (no worker of the bench takes its jobs), read as the bench's queues are.
			with patch("frappe.utils.background_jobs.get_queues", return_value=[queue]):
				report = factory.erase_subject(self.subject())
				self.assertEqual((report["status"], report["counts"]["jobRecords"]), ("erased", 2))
				left = set(queue.get_job_ids()) | set(queue.failed_job_registry.get_job_ids())
				self.assertEqual(left & {theirs, named}, set())
				self.assertEqual(left & {elsewhere, unrelated, waiting}, {elsewhere, unrelated, waiting})
				# RQ's Job.delete leaves the job's results (rq:results:<id>): the purge deletes them too.
				self.assertFalse(connection.exists(named_result))
				self.assertTrue(connection.exists(Result.get_key(unrelated)))
				# Again after the commit: a job of theirs that ran meanwhile.
				late = job(user=self.learner)
				callbacks = [callback for callback in frappe.db.after_commit._functions
					if "_erase_profile_1" in getattr(callback, "__qualname__", "")]
				self.assertEqual(len(callbacks), 1)
				callbacks[0]()
				self.assertNotIn(late, queue.get_job_ids())
			# Redis out of reach during the erasure: a fault (the command rolls it back), not a purge skipped.
			other = self._create_user(f"sopho-p-rq-{self.key}@example.com", "Rq", "T", ["LMS Student"]).name
			sub = self.subject(other)
			with patch("frappe.utils.background_jobs.get_queues", side_effect=ConnectionError("down")):
				with self.assertRaises(ConnectionError):
					factory.erase_subject(sub)
			# Also when Redis fails on a record's delete (one that does not load is skipped instead).
			from redis.exceptions import ConnectionError as RedisDown

			job(user=other)
			with patch("frappe.utils.background_jobs.get_queues", return_value=[queue]), patch.object(
				Job, "delete", side_effect=RedisDown("down")
			):
				with self.assertRaises(RedisDown):
					privacy.purge_job_records(site, [other], None, strict=True)
				self.assertEqual(privacy.purge_job_records(site, [other], None), 0)
		finally:
			for job_id in queue.failed_job_registry.get_job_ids():
				queue.failed_job_registry.remove(job_id)
				if Job.exists(job_id, connection=connection):
					record = Job.fetch(job_id, connection=connection)
					Result.delete_all(record)
					record.delete()
			queue.delete(delete_jobs=True)

	def test_a_common_address_named_after_the_person_goes_by_their_address_or_their_name_in_any_order(self):
		self.payment()
		other = self._create_user(f"sopho-p-nm-{self.key}@example.com", "Nm", "T", ["LMS Student"]).name

		def address(**values):
			return frappe.get_doc({"doctype": "Address", "address_type": "Billing", "address_line1": "Main 3", "city": "Tbilisi",
				"country": "Georgia", "email_id": self.email, **values}).insert(ignore_permissions=True)

		# Made with only a link to the user: Frappe names it by the link's name -- their address.
		linked = address(links=[{"link_doctype": "User", "link_name": self.learner}])
		self.assertTrue(linked.name.startswith(self.email), linked.name)
		# Their name the other way round, another case, a non-breaking and a double space.
		turned = address(address_title=f"{self.last.upper()}  {self.first.lower()} Group")
		# Their last name alone is not their name: a common address of a family or a firm stays.
		family = address(address_title=f"{self.last} Holdings")
		payments = {}
		for doc in (linked, turned, family):
			theirs = frappe.get_doc({"doctype": "LMS Payment", "member": other, "billing_name": "Nm T", "address": doc.name,
				"amount": 5, "currency": "GEL", "payment_for_document_type": "LMS Course", "payment_for_document": self.course,
				"payment_received": 1})
			theirs.flags.recorded_by_staff = True
			payments[doc.name] = theirs.insert(ignore_permissions=True).name
		report = factory.erase_subject(self.subject())
		self.assertEqual((report["status"], report["counts"].get("addressLinksCleared")), ("erased", 1), report)
		for doc in (linked, turned):
			self.assertFalse(frappe.db.exists("Address", doc.name), doc.name)
			self.assertFalse(frappe.db.get_value("LMS Payment", payments[doc.name], "address"))
		self.assertTrue(frappe.db.exists("Address", family.name))
		self.assertEqual(frappe.db.get_value("LMS Payment", payments[family.name], "address"), family.name)
		self.assertEqual(TestErasure.traces(self, [self.email, self.first]), [])
		# The comparison: Unicode forms, case, ё, spaces; whole words and whole addresses only.
		import unicodedata

		person = {"full_name": "Алёна Петровна Ли", "first_name": "Алёна", "last_name": "Ли"}
		values = {"exact": ["a.li@x.com"], "inside": ["a.li@x.com"]}
		self.assertTrue(privacy._named_after([unicodedata.normalize("NFD", "ЛИ  Алена Петровна")], person, values))
		self.assertTrue(privacy._named_after(["Petrovna", "Ли Алёна"], person, values))
		self.assertTrue(privacy._named_after(["A.LI@X.COM-Billing"], person, values))
		self.assertFalse(privacy._named_after(["aa.li@x.com-Billing", "a.li@x.com.ge"], person, values))
		# A domain may hold a hyphen: a.li@x.com-team.org is another address; a numbered name is theirs.
		self.assertFalse(privacy._named_after(["a.li@x.com-team.org-Billing", "a.li@x.com-team.org", "a.li@x.com-team"], person, values))
		self.assertTrue(privacy._named_after(["a.li@x.com-Billing-1"], person, values))
		self.assertTrue(privacy._named_after(["a.li@x.com-Выставление счетов"], person, values))
		self.assertFalse(privacy._named_after(["Лиана Алёна School"], person, values))

	def test_a_mailing_waiting_to_run_loses_the_person_and_keeps_the_others(self):
		import zlib

		from rq import Queue
		from rq.job import Job
		from rq.results import Result

		from frappe.email.doctype.email_queue.email_queue import QueueBuilder
		from frappe.utils.background_jobs import generate_qname, get_redis_conn

		connection = get_redis_conn()
		queue = Queue(generate_qname(f"sopho-mail-{self.key}"), connection=connection)
		site = frappe.local.site
		others = [f"one-{self.key}@example.com", f"two-{self.key}@example.com"]

		def mailing(recipients, cc=()):
			"""QueueBuilder.process's job for a mail queued separately (an Auto Email Report)."""
			builder = QueueBuilder(recipients=list(recipients), cc=list(cc), subject="Report", message="m",
				queue_separately=True)
			return queue.enqueue_call("frappe.ping", kwargs={"site": site, "method": builder.send_emails, "event": None,
				"job_name": "send_bulk_emails_for", "is_async": True, "user": "Administrator",
				"kwargs": {"queue_data": {"subject": "Report"}, "final_recipients": list(recipients)}}).id

		try:
			shared = mailing([others[0], self.email, others[1]], cc=[self.email.upper()])
			mailing([self.email])
			unrelated = mailing(others)
			with patch("frappe.utils.background_jobs.get_queues", return_value=[queue]):
				report = factory.erase_subject(self.subject())
			self.assertEqual((report["status"], report["counts"]["jobRecords"]), ("erased", 2), report)
			self.assertEqual(set(queue.get_job_ids()), {shared, unrelated})
			job = Job.fetch(shared, connection=connection)
			arguments = job.kwargs
			self.assertEqual(arguments["kwargs"]["final_recipients"], others)
			self.assertEqual(arguments["method"].__self__._recipients, others)
			self.assertEqual(arguments["method"].__self__._cc, [])
			stored = zlib.decompress(connection.hget(job.key, "data")) + connection.hget(job.key, "description")
			self.assertNotIn(self.email.encode(), stored.lower())
			self.assertEqual(Job.fetch(unrelated, connection=connection).kwargs["kwargs"]["final_recipients"], others)
			# Two erasures at once in one mailing: the second read the record before the first wrote it,
			# and writes over nothing -- it reads again and takes its own person out of what is there.
			key = Job.key_for(unrelated)
			read_before = connection.hget(key, "data")
			self.assertEqual(privacy._mailing_without(Job.fetch(unrelated, connection=connection), site, [others[0]], None),
				"rewritten")
			real, reads = connection.hget, []

			def first_read_stale(name, field):
				reads.append(name)
				return read_before if len(reads) == 1 else real(name, field)

			with patch.object(connection, "hget", side_effect=first_read_stale):
				self.assertEqual(privacy._mailing_without(Job.fetch(unrelated, connection=connection), site, [others[1]], None),
					"empty")
			self.assertEqual(len(reads), 2)
		finally:
			for job_id in queue.get_job_ids():
				if Job.exists(job_id, connection=connection):
					record = Job.fetch(job_id, connection=connection)
					Result.delete_all(record)
					record.delete()
			queue.delete(delete_jobs=True)

	def test_the_recorder_and_the_monitor_lose_the_persons_requests(self):
		values = privacy._identifiers(self.learner)
		pattern = privacy._pattern(values)
		mine, theirs = f"sopho-{self.key}-1", f"sopho-{self.key}-2"
		monitor = frappe.cache.make_key(privacy.MONITOR_LIST)
		try:
			for name in privacy.RECORDER_HASHES:
				frappe.cache.hset(name, mine, {"uuid": mine, "path": "/api/method/x", "form_dict": {"usr": self.email}})
				frappe.cache.hset(name, theirs, {"uuid": theirs, "path": "/api/method/x", "form_dict": {"usr": "a@example.com"}})
			frappe.cache.rpush(privacy.MONITOR_LIST, json.dumps({"request": {"path": f"/api/resource/User/{quote(self.email, safe='')}"}}))
			frappe.cache.rpush(privacy.MONITOR_LIST, json.dumps({"request": {"path": f"/x-{self.key}"}}))
			self.assertIn("privacy: the Recorder holds 2 recorded request(s) without a term (Recorder: clear them)",
				privacy.developer_tool_problems())
			# Their recorded request and monitored transaction (and what the fixtures queued for the search).
			self.assertGreaterEqual(privacy.purge_site_queues(values["exact"], pattern, strict=True), 2)
			for name in privacy.RECORDER_HASHES:
				keys = {key.decode() if isinstance(key, bytes) else key for key in frappe.cache.hkeys(name)}
				self.assertEqual((mine in keys, theirs in keys), (False, True), name)
			entries = [entry.decode() if isinstance(entry, bytes) else entry for entry in frappe.cache.lrange(privacy.MONITOR_LIST, 0, -1)]
			self.assertFalse([entry for entry in entries if quote(self.email, safe="") in entry])
			self.assertTrue([entry for entry in entries if f"/x-{self.key}" in entry])
			# The sparse hash alone is a recording too; a check that could not run is no "empty".
			frappe.cache.execute_command("HDEL", frappe.cache.make_key(privacy.RECORDER_HASHES[0]), theirs)
			self.assertIn("privacy: the Recorder holds 1 recorded request(s) without a term (Recorder: clear them)",
				privacy.developer_tool_problems())
			from redis.exceptions import TimeoutError as RedisTimeout

			with patch.object(frappe.cache, "execute_command", side_effect=RedisTimeout("slow")):
				self.assertIn("privacy: the Recorder could not be checked (TimeoutError)", privacy.developer_tool_problems())
			with patch.dict(frappe.conf, {"monitor": 1}):
				self.assertIn(MONITOR_ON, privacy.developer_tool_problems())
		finally:
			for name in privacy.RECORDER_HASHES:
				frappe.cache.execute_command("HDEL", frappe.cache.make_key(name), mine, theirs)
			frappe.cache.execute_command("LREM", monitor, 0, json.dumps({"request": {"path": f"/x-{self.key}"}}))

	def test_the_monitor_is_read_as_the_effective_config(self):
		"""Pilot keeps monitor: true in the bench's common config; a monitor: 0 in the site's
		own config overrides it (Frappe's merge: frappe.conf)."""
		with tempfile.TemporaryDirectory() as sites:
			site = os.path.join(sites, "site.test")
			os.mkdir(site)
			with open(os.path.join(sites, "common_site_config.json"), "w") as common:
				json.dump({"monitor": True}, common)

			def problems(site_config: dict) -> list[str]:
				with open(os.path.join(site, "site_config.json"), "w") as own:
					json.dump(site_config, own)
				merged = frappe.get_site_config(sites_path=sites, site_path=site)
				conf = frappe._dict(frappe.local.conf)
				conf.pop("monitor", None)
				conf.update({key: value for key, value in merged.items() if key == "monitor"})
				with patch.object(frappe.local, "conf", conf):
					return [problem for problem in privacy.developer_tool_problems() if "Monitor" in problem]

			self.assertEqual(problems({}), [MONITOR_ON])
			self.assertEqual(problems({"monitor": 1}), [MONITOR_ON])
			self.assertEqual(problems({"monitor": 0}), [])
			self.assertEqual(problems({"monitor": False}), [])
			# Read as Frappe reads it (frappe.monitor.start: `if frappe.conf.monitor`): any true value.
			for on in ("0", "true", "yes", "false", "1", 2):
				self.assertEqual(problems({"monitor": on}), [MONITOR_ON], on)
			for off in ("", None, [], {}):
				self.assertEqual(problems({"monitor": off}), [], off)

	def test_a_term_that_is_not_one_is_a_problem(self):
		self.assertFalse([problem for problem in privacy.payment_archive_problems() if privacy.PAYMENT_RETENTION_KEY in problem])
		for value in ("3", 0, 7, "None"):
			with self.retention(value):
				self.assertEqual(privacy.payment_retention_years(), 6, value)
				self.assertTrue([problem for problem in privacy.payment_archive_problems()
					if problem.startswith(f"privacy: {privacy.PAYMENT_RETENTION_KEY} in the site's config is not a term")], value)
		for value in (3, "none"):
			with self.retention(value):
				self.assertFalse([problem for problem in privacy.payment_archive_problems() if privacy.PAYMENT_RETENTION_KEY in problem])
		# In the bench's common config: said whatever the site's own value (and whatever its value).
		message = (f"privacy: {privacy.PAYMENT_RETENTION_KEY} is in the bench's common config, which is not read "
			"(the site's own config decides; without it, 6 years)")
		self.assertNotIn(message, privacy.payment_archive_problems())
		for site_config in ({}, {privacy.PAYMENT_RETENTION_KEY: 3}):
			with patch.object(privacy, "_site_config", return_value=site_config), patch.object(
				privacy, "_common_config", return_value={privacy.PAYMENT_RETENTION_KEY: None}
			):
				self.assertIn(message, privacy.payment_archive_problems(), site_config)


class TestArchiveColumns(NoNetwork, IntegrationTestCase):
	"""The patch archive_without_coupon_code: the coupon's code a site migrated from before keeps in a
	column Frappe does not drop (DDL: commits -- no fixtures here)."""

	def test_the_coupon_codes_column_is_dropped_and_a_left_column_is_a_problem(self):
		from sopho_lms.patches.v1 import archive_without_coupon_code

		table = f"tab{privacy.ARCHIVE}"
		try:
			if not privacy._has_column(privacy.ARCHIVE, "coupon_code"):
				frappe.db.sql_ddl(f"alter table `{table}` add column `coupon_code` varchar(140)")
			self.assertIn(f"privacy: {privacy.ARCHIVE} keeps a column of no field (coupon_code): its values stay with the rows",
				privacy.payment_archive_problems())
			archive_without_coupon_code.execute()
			self.assertFalse(privacy._has_column(privacy.ARCHIVE, "coupon_code"))
			self.assertFalse([problem for problem in privacy.payment_archive_problems() if "column of no field" in problem])
			archive_without_coupon_code.execute()
		finally:
			if privacy._has_column(privacy.ARCHIVE, "coupon_code"):
				frappe.db.sql_ddl(f"alter table `{table}` drop column `coupon_code`")
			frappe.client_cache.delete_value(f"table_columns::{table}") if hasattr(frappe, "client_cache") else None


class TestTheOperatorsCommand(PrivacyFixtures):
	def call(self, function, arguments):
		done = []
		answer, code = commands.call(
			function, arguments, commit=lambda: done.append("commit"), rollback=lambda: done.append("rollback"), isolate=False
		)
		return answer, code, done

	def test_json_arguments_and_answers(self):
		answer, code, done = self.call("subject_of", {"email": self.email})
		self.assertEqual((answer["status"], code, done), ("found", 0, ["commit"]))
		self.assertEqual(self.call("subject_of", {"mail": self.email})[1], 2)
		self.assertEqual(self.call("drop_everything", {})[1], 2)
		self.assertEqual(self.call("info", {})[0]["privacyOpen"], list(privacy.OPEN))

	def test_an_erasure_restricts_first_in_a_transaction_of_its_own(self):
		sub = self.subject()
		answer, code, done = self.call("erase_subject", {"sub": sub, "operation": "task-9"})
		self.assertEqual((answer["status"], answer["operation"], code), ("erased", "task-9", 0))
		# The restriction, the site's queues written, the erasure: three commits.
		self.assertEqual(done, ["commit", "commit", "commit"])

	def test_a_fault_is_rolled_back_and_answered_without_its_message(self):
		with patch.object(factory, "restrict_subject", side_effect=RuntimeError(self.email)):
			answer, code, done = self.call("restrict_subject", {"sub": self.subject()})
		self.assertEqual((answer["status"], answer["error"], code, done), ("fault", "RuntimeError", 1, ["rollback"]))
		self.assertNotIn(self.email, json.dumps(answer))

	def test_the_arguments_are_a_json_object_from_a_file(self):
		with tempfile.TemporaryDirectory() as folder:
			path = os.path.join(folder, "args.json")
			with open(path, "w") as out:
				json.dump({"dry_run": True}, out)
			self.assertEqual(commands._arguments(path), {"dry_run": True})
			for text in ("[1]", "{'a': 1}", '{"1x": 1}'):
				with open(path, "w") as out:
					out.write(text)
				with self.assertRaises(ValueError):
					commands._arguments(path)

	def test_markers_are_read_from_their_file(self):
		sub = self.subject()
		with tempfile.TemporaryDirectory() as folder:
			path = os.path.join(folder, "markers.json")
			with open(path, "w") as out:
				json.dump({"format": privacy.MARKERS_FORMAT, "count": 1, "markers": [
					{"subject": sub, "action": "restrict", "profile": 1, "recordedAtUtc": "2026-12-01T00:00:00Z"}]}, out)
			answer = factory.apply_markers(path=path)
		self.assertEqual((answer["status"], answer["restricted"]), ("applied", 1))
		self.assertEqual(factory.apply_markers(path="relative.json")["status"], "invalidFormat")
		self.assertEqual(factory.apply_markers(path="/nonexistent/markers.json")["status"], "invalidFormat")


class TestProfileDefinition(NoNetwork, BaseTestUtils):
	# The digest of erase profile 1's lists (privacy.profile_digest). Profile 1 is released
	# and frozen: this value is never updated -- a change of what it erases is a new profile beside it.
	PROFILE_1_DIGEST = "c1761008a0e063720e5d79cca2d822aa6b4cb426eeecb31114a28db859fee2f1"

	def test_profile_1_is_what_it_was(self):
		self.assertEqual(privacy.profile_digest(1), self.PROFILE_1_DIGEST)

	def test_snapshot_isolation_on_is_a_problem(self):
		with patch.object(privacy, "snapshot_isolation", return_value=True):
			self.assertIn("privacy: innodb_snapshot_isolation is ON; this app needs it OFF (README, Requirements)", privacy.check())
		self.assertFalse(privacy.snapshot_isolation())

	def test_a_migrate_says_it_first_and_apart(self):
		from sopho_lms import install

		out = io.StringIO()
		with (
			patch.object(privacy, "snapshot_isolation", return_value=True),
			patch.object(frappe, "log_error") as log,
			contextlib.redirect_stdout(out),
		):
			install.after_migrate()
		printed = out.getvalue()
		self.assertTrue(printed.startswith("sopho_lms: the database server must be changed:"), printed[:200])
		self.assertIn("innodb_snapshot_isolation = OFF", printed)
		self.assertNotIn(privacy.SNAPSHOT_PROBLEM, printed)
		logged = [call.kwargs["message"] for call in log.call_args_list if call.kwargs.get("title") == "sopho_lms: compatibility problems"]
		self.assertEqual(logged[0].splitlines()[0], privacy.SNAPSHOT_PROBLEM)


class TestReviewEdges(PrivacyFixtures):
	def test_a_group_mail_naming_the_person_is_exported_as_excerpts_without_its_attachments(self):
		mail = frappe.get_doc({"doctype": "Communication", "communication_medium": "Email", "sent_or_received": "Sent",
			"subject": "Team", "recipients": f"boss-{self.key}@example.com, {self.email}", "content": "private plans"}).insert(
			ignore_permissions=True)
		letter = self.file(f"plans-{self.key}.txt", "plans", attached_to_doctype="Communication", attached_to_name=mail.name)
		token = frappe.get_doc({"doctype": "OAuth Bearer Token", "user": self.author, "access_token": "tok2-" + self.key,
			"scopes": "all", "status": "Active", "expires_in": 3600}).insert(ignore_permissions=True)
		frappe.db.set_value("OAuth Bearer Token", token.name, "owner", self.learner)
		export = factory.export_subject(self.subject())
		self.assertNotIn(mail.name, [row["name"] for row in export["data"].get("Communication", [])])
		self.assertIn(mail.name, [row["name"] for row in export["mentions"]["Communication"]])
		self.assertNotIn(letter.file_url, [file["fileUrl"] for file in export["files"]])
		# A reply to that mail is about someone else's row: not the person's whole either.
		reply = frappe.get_doc({"doctype": "Communication", "communication_medium": "Email", "subject": "Re: Team",
			"reference_doctype": "Communication", "reference_name": mail.name, "content": "more plans"}).insert(
			ignore_permissions=True)
		attached = self.file(f"reply-{self.key}.txt", "x", attached_to_doctype="Communication", attached_to_name=reply.name)
		again = factory.export_subject(self.subject())
		self.assertNotIn(reply.name, [row["name"] for row in again["data"].get("Communication", [])])
		self.assertNotIn(attached.file_url, [file["fileUrl"] for file in again["files"]])
		self.assertNotIn("more plans", json.dumps(again))
		# The person's own reply in that thread is theirs, and so is a reply to it.
		own = frappe.get_doc({"doctype": "Communication", "communication_medium": "Email", "subject": "Re: Team",
			"sender": self.email, "reference_doctype": "Communication", "reference_name": mail.name, "content": "ok"}).insert(
			ignore_permissions=True)
		answer = frappe.get_doc({"doctype": "Communication", "communication_medium": "Email", "subject": "Re: Re: Team",
			"reference_doctype": "Communication", "reference_name": own.name, "content": "thanks"}).insert(ignore_permissions=True)
		third = {row["name"] for row in factory.export_subject(self.subject())["data"].get("Communication", [])}
		self.assertTrue({own.name, answer.name} <= third)
		self.assertNotIn("private plans", json.dumps(export))
		self.assertNotIn("tok2-" + self.key, json.dumps(export))
		self.assertEqual(export["references"]["OAuth Bearer Token"], ["withheld"])

	def test_an_unknown_profile_through_the_command_restricts_nobody(self):
		sub = self.subject()
		answer, code = commands.call("erase_subject", {"sub": sub, "profile": 7}, commit=lambda: None, rollback=lambda: None,
			isolate=False)
		self.assertEqual((answer["status"], code), ("unknownProfile", 0))
		self.assertFalse(frappe.db.get_value(privacy.SUBJECT, sub, "restricted"))
		self.assertEqual(frappe.db.get_value("User", self.learner, "enabled"), 1)

	def test_an_encoded_domain_continuation_is_another_address(self):
		values = privacy._identifiers(self.learner)
		encoded = quote(self.email, safe="")
		for text in (f"{encoded}%2Eevil", f"{self.email}%2Eevil", f"{encoded}%2Dx", f"{encoded}%6D", f"{self.email}.%6Dx"):
			self.assertFalse(privacy._pattern(values).search(text), text)
		for text in (f"{encoded}%3E", f"Contact%20{encoded}%2E%20Next", f"{encoded}%2E%22", f"{self.email}. Next"):
			self.assertTrue(privacy._pattern(values).search(text), text)

	def test_a_former_address_taken_during_the_erasure_is_a_fault(self):
		values = privacy._identifiers(self.learner, [f"gone-{self.key}@example.com"])
		self.assertFalse(privacy._former_taken(values))
		self._create_user(f"gone-{self.key}@example.com", "New", "Holder", ["LMS Student"])
		self.assertTrue(privacy._former_taken(values))

	def test_a_user_without_a_subject_is_a_problem_and_an_oversized_export_goes(self):
		frappe.db.delete(privacy.SUBJECT, {"user": self.learner})
		self.assertIn("privacy: 1 user(s) without a subject (privacy.ensure_subjects makes them)", privacy.check())
		privacy.ensure_subjects()
		big = self.course_export(f"big-{self.key}.zip", {"course.json": "{}", "a.json": "[]", "b.json": "[]"})
		# Too large to check: a fault naming the file, never a guess either way.
		with patch.object(privacy, "EXPORT_MEMBERS_LIMIT", 2):
			with self.assertRaises(privacy.UnverifiableArchive) as raised:
				privacy._course_exports_naming(privacy._identifiers(self.learner))
		self.assertEqual(raised.exception.files, [big.name])
		with patch.object(privacy, "EXPORT_ARCHIVE_LIMIT", 3):
			with self.assertRaises(privacy.PrivacyFault):
				privacy._course_exports_naming(privacy._identifiers(self.learner))
		self.assertNotIn(big.name, privacy._course_exports_naming(privacy._identifiers(self.learner)))

	def zip_bytes(self, members: dict, comment=b"") -> bytes:
		buffer = io.BytesIO()
		with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
			for member, text in members.items():
				archive.writestr(member, text)
			archive.comment = comment
		return buffer.getvalue()

	@staticmethod
	def as_zip64(raw: bytes) -> bytes:
		"""The archive with a ZIP64 end record (as a writer makes past 4 GiB or 65 535 entries)."""
		import struct

		body, (signature, _d, _c, on_disk, total, size, offset, _l) = raw[:-22], struct.unpack("<4s4H2LH", raw[-22:])
		record = struct.pack("<4sQ2H2L4Q", b"PK\x06\x06", 44, 45, 45, 0, 0, on_disk, total, size, offset)
		locator = struct.pack("<4sLQL", b"PK\x06\x07", 0, len(body), 1)
		return body + record + locator + struct.pack("<4s4H2LH", signature, 0, 0, 0xFFFF, 0xFFFF, 0xFFFFFFFF, 0xFFFFFFFF, 0)

	def test_archives_are_read_as_zipfile_reads_them_and_only_course_exports_are_held_to_the_budget(self):
		naming = {"course.json": "{}", "instructors.json": json.dumps([{"email": self.email}])}
		raw = self.zip_bytes(naming)
		commented = self.file(f"commented-{self.key}.zip", self.zip_bytes(naming, b"exported by hand"))
		trailing = self.file(f"trailing-{self.key}.zip", raw + b"\n")
		zip64 = self.file(f"zip64-{self.key}.zip", self.as_zip64(raw))
		self.assertEqual(len(zipfile.ZipFile(privacy._file_path(zip64.file_url)).infolist()), 2)
		# Not course exports: many entries, or a directory that cannot be read, under a name of one's own.
		many = self.file(f"many-{self.key}.zip", self.zip_bytes({f"{index}.txt": "" for index in range(privacy.EXPORT_MEMBERS_LIMIT + 1)}))
		junk = self.file(f"junk-{self.key}.zip", b"not an archive " + self.key.encode())
		found = privacy._course_exports_naming(privacy._identifiers(self.learner))
		self.assertTrue({commented.name, trailing.name, zip64.name} <= found, found)
		self.assertFalse({many.name, junk.name} & found)
		# Under LMS's export name an unreadable archive, and any course export with a member zipfile
		# cannot read, are faults naming them -- through the command, the File rows in the answer.
		export_named = self.file(f"course-{self.key}_20261214_101500_0a1b2c3d.zip", b"not an archive either " + self.key.encode())
		broken = bytearray(self.zip_bytes({"course.json": "{}", "instructors.json": "y" * 1000}))
		at = broken.find(b"instructors.json") + len("instructors.json")
		broken[at + 2 : at + 8] = b"\xff" * 6
		damaged = self.file(f"damaged-{self.key}.zip", bytes(broken))
		answer, code = commands.call("erase_subject", {"sub": self.subject()}, commit=lambda: None, rollback=lambda: None,
			isolate=False)
		self.assertEqual((answer["status"], answer["error"], code), ("fault", "UnverifiableArchive", 1))
		self.assertTrue({export_named.name, damaged.name} <= set(answer["files"]), answer)
		self.assertFalse({many.name, junk.name, commented.name} & set(answer["files"]))
