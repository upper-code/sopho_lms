# SPDX-FileCopyrightText: 2026 Egor Surov
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The operations on a whole site (site_operations.py), called as the command calls them: a repeat, a
refusal, a fault in the middle, and a site that holds real people, courses and mail."""

import errno
import json
import os
import stat
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, patch

import frappe
from click.testing import CliRunner
from lms.demo.demo_data import create_demo_data
from lms.lms.test_helpers import BaseTestUtils

from sopho_lms import branding, commands, egress, factory, lms_compat, site_operations
from sopho_lms.tests.network import NoNetwork

DEMO = list(site_operations.DEMO_USERS)
JOB = "frappe.utils.change_log.check_for_update"


class Operations(NoNetwork, BaseTestUtils):
	def run_function(self, function, **arguments):
		"""The command's call without its commit and rollback: (answer, exit code, what it did)."""
		done = []
		answer, code = commands.call(
			function, arguments, commit=lambda: done.append("commit"), rollback=lambda: done.append("rollback"), isolate=False
		)
		json.dumps(answer)
		return answer, code, done

	def answer(self, function, **arguments):
		answer, code, _done = self.run_function(function, **arguments)
		self.assertEqual(code, 0, answer)
		return answer


class TestCommand(NoNetwork, BaseTestUtils):
	def test_both_names_of_the_command_run_the_same_functions(self):
		names = {command.name: command for command in commands.commands}
		self.assertEqual(sorted(names), ["sopho-factory", "sopho-lms"])
		self.assertIs(names["sopho-factory"].callback, names["sopho-lms"].callback)
		for name, command in names.items():
			with (
				patch.object(commands, "get_site", return_value="a-site"),
				patch.object(commands.os, "geteuid", return_value=1000),
				patch.object(frappe, "init"),
				patch.object(frappe, "connect"),
				patch.object(frappe, "destroy"),
				patch.object(commands, "call", return_value=({"status": "ok"}, 0)) as call,
			):
				result = CliRunner().invoke(command, ["info"], obj=frappe._dict(sites=["a-site"]))
			self.assertEqual((result.exit_code, json.loads(result.stdout)), (0, {"status": "ok"}), name)
			call.assert_called_once_with("info", {})

	def test_no_function_runs_as_root_or_unknown(self):
		for command in commands.commands:
			with patch.object(commands.os, "geteuid", return_value=0), patch.object(commands, "call") as call:
				self.assertEqual(CliRunner().invoke(command, ["clean_demo"], obj=frappe._dict(sites=["a-site"])).exit_code, 2)
				call.assert_not_called()
			with patch.object(commands.os, "geteuid", return_value=1000):
				self.assertEqual(CliRunner().invoke(command, ["drop_everything"], obj=frappe._dict(sites=["a-site"])).exit_code, 2)

	@contextmanager
	def command_line(self):
		"""The command as the bench runs it, without a connection of its own."""
		with (
			patch.object(commands, "get_site", return_value="a-site"),
			patch.object(commands.os, "geteuid", return_value=1000),
			patch.object(frappe, "init"),
			patch.object(frappe, "connect"),
			patch.object(frappe, "destroy"),
			tempfile.TemporaryDirectory() as folder,
		):
			yield folder

	def invoke(self, *arguments, **options):
		result = CliRunner().invoke(commands.sopho_lms, list(arguments), obj=frappe._dict(sites=["a-site"]), **options)
		return result, json.loads(result.stdout) if result.stdout else None

	def test_the_answer_goes_into_a_new_file_only_its_owner_reads(self):
		with self.command_line() as folder:
			target = os.path.join(folder, "answer.json")
			with patch.object(commands, "call", return_value=({"status": "ok", "person": "Zeb"}, 0)):
				result, printed = self.invoke("info", "--output", target)
			self.assertEqual((result.exit_code, printed), (0, {"status": "ok", "output": target}))
			self.assertEqual(stat.S_IMODE(os.stat(target).st_mode), 0o600)
			with open(target) as written:
				self.assertEqual(json.load(written), {"status": "ok", "person": "Zeb"})
			# A fault's answer goes into the file too.
			target = os.path.join(folder, "fault.json")
			with patch.object(commands, "call", return_value=({"status": "fault", "error": "ValueError"}, 1)):
				result, printed = self.invoke("info", "--output", target)
			self.assertEqual((result.exit_code, printed), (1, {"status": "fault", "output": target}))
			with open(target) as written:
				self.assertEqual(json.load(written), {"status": "fault", "error": "ValueError"})

	def test_an_output_that_cannot_be_created_stops_the_call_before_the_function_runs(self):
		with self.command_line() as folder:
			existing = os.path.join(folder, "existing.json")
			with open(existing, "w") as out:
				out.write("kept")
			link = os.path.join(folder, "link.json")
			os.symlink(os.path.join(folder, "elsewhere.json"), link)
			for target in (existing, link, os.path.join(folder, "missing", "answer.json"), ""):
				with patch.object(commands, "call") as call:
					result, printed = self.invoke("info", "--output", target)
				self.assertEqual((result.exit_code, printed["status"]), (2, "invalidArguments"), target)
				self.assertIn("cannot create the output file", printed["error"])
				call.assert_not_called()
			with open(existing) as kept:
				self.assertEqual(kept.read(), "kept")
			self.assertEqual(sorted(os.listdir(folder)), ["existing.json", "link.json"])

	def test_a_call_that_is_not_one_or_breaks_off_leaves_no_file(self):
		with self.command_line() as folder:
			target = os.path.join(folder, "answer.json")
			for arguments, stdin in ((["drop_everything"], None), (["info", "--input", "-"], "not json"),
					(["info", "--input", "-"], '{"no_such_argument": 1}')):
				result, printed = self.invoke(*arguments, "--output", target, input=stdin)
				self.assertEqual((result.exit_code, printed["status"]), (2, "invalidArguments"), arguments)
				self.assertEqual(os.listdir(folder), [], arguments)
			with patch.object(commands.os, "geteuid", return_value=0):
				result, printed = self.invoke("info", "--output", target)
			self.assertEqual((result.exit_code, printed["status"], os.listdir(folder)), (2, "refused", []))
			with patch.object(commands, "call", side_effect=KeyboardInterrupt):
				result, printed = self.invoke("info", "--output", target)
			self.assertNotEqual(result.exit_code, 0)
			self.assertEqual((printed, os.listdir(folder)), (None, []))

	def test_an_answer_that_cannot_be_written_is_not_printed_and_the_work_is_said_to_stand(self):
		new_file = commands._new_file

		def full_disk(target):
			output = new_file(target)
			output.write = Mock(side_effect=OSError(errno.ENOSPC, "No space left on device"))
			return output

		for code, outcome in ((0, "has finished and its result stands"), (1, "ended with a fault")):
			with self.command_line() as folder:
				target = os.path.join(folder, "answer.json")
				with (
					patch.object(commands, "_new_file", full_disk),
					patch.object(commands, "call", return_value=({"status": "erased", "person": "Zeb"}, code)) as call,
				):
					result, _printed = self.invoke("info", "--output", target)
				call.assert_called_once_with("info", {})
				self.assertEqual((result.exit_code, result.stdout, os.listdir(folder)), (1, "", []))
				self.assertIn(outcome, result.stderr)
				self.assertIn("No space left on device", result.stderr)
				self.assertNotIn("Zeb", result.stderr)

	def test_a_file_put_in_the_answer_files_place_is_not_removed_and_the_answer_is_said_to_be_lost(self):
		with self.command_line() as folder:
			target = os.path.join(folder, "answer.json")

			def replaced(*_arguments):
				os.rename(target, f"{target}.moved")
				with open(target, "w") as out:
					out.write("another's")
				return {"status": "swept"}, 0

			with patch.object(commands, "call", side_effect=replaced):
				result, _printed = self.invoke("info", "--output", target)
			self.assertEqual((result.exit_code, result.stdout), (1, ""))
			self.assertIn("removed or replaced", result.stderr)
			with open(target) as kept:
				self.assertEqual(kept.read(), "another's")
			# Nothing was written into the file that was moved away.
			self.assertEqual(os.path.getsize(f"{target}.moved"), 0)

	def test_the_card_announces_the_operations_and_not_what_is_not_here(self):
		self.assertEqual(factory.info()["capabilities"], ["privacy.v1", "siteOps.v1"])
		self.assertFalse(set(commands.FUNCTIONS) & set(commands.SITE_OPERATIONS))
		for name in commands.SITE_OPERATIONS:
			self.assertTrue(callable(getattr(site_operations, name)), name)
			self.assertFalse(hasattr(factory, name), name)
		for name in ("ensure_owner", "resend_activation", "apply_profile"):
			self.assertFalse(hasattr(factory, name), name)


class TestCleanDemo(Operations):
	def setUp(self):
		super().setUp()
		self.key = frappe.generate_hash(length=8)
		self.person = self._create_user(f"sopho-ops-{self.key}@example.com", "Zeb", "Q", ["LMS Student"]).name
		self.assertFalse(frappe.db.exists("User", {"name": ("in", DEMO)}), "the test site holds LMS's demo")

	def demo(self) -> str:
		create_demo_data()
		self.assertEqual(frappe.db.count("User", {"name": ("in", DEMO)}), 4)
		return frappe.db.get_value("LMS Course", {"title": branding.DEMO_COURSE_TITLE})

	def refused(self, *names):
		answer = self.answer("clean_demo")
		self.assertEqual((answer["status"], answer["reason"]), ("refused", "notDemoOnly"))
		self.assertEqual(sorted(answer["problems"]), sorted(names))
		self.assertEqual(frappe.db.count("User", {"name": ("in", DEMO)}), 4)
		self.assertTrue(frappe.db.exists("LMS Quiz", {"title": site_operations.DEMO_QUIZ_TITLE}))
		return answer

	def questions(self) -> list:
		quiz = frappe.db.get_value("LMS Quiz", {"title": site_operations.DEMO_QUIZ_TITLE})
		return frappe.get_all("LMS Quiz Question", filters={"parent": quiz}, pluck="question")

	def mail(self, *recipients, status="Not Sent") -> str:
		return frappe.get_doc(
			{
				"doctype": "Email Queue",
				"sender": "site@example.com",
				"message": "x",
				"status": status,
				"recipients": [{"recipient": recipient, "status": status} for recipient in recipients],
			}
		).insert(ignore_permissions=True).name

	def test_the_demo_goes_the_site_s_own_stays_and_a_repeat_finds_nothing(self):
		own = self._create_course(f"Own course {self.key}", instructor=self._create_user(
			f"sopho-ops-author-{self.key}@example.com", "A", "T", ["Course Creator"]).name).name
		self._create_enrollment(self.person, own)
		course = self.demo()
		counts = {"users": 4, "courses": 1, "batches": 1, "quizzes": 1, "questions": 8, "contacts": 4, "mails": 0}
		left = {"questions": 0, "contacts": 0, "mails": frappe.db.count("Email Queue", {"status": ("in", site_operations.UNSENT)})}
		questions = self.questions()
		self.assertEqual(self.answer("clean_demo", dry_run=True), {"status": "wouldClean", "counts": counts, "left": left})
		self.assertTrue(frappe.db.exists("LMS Course", course))
		answer, code, done = self.run_function("clean_demo")
		self.assertEqual((answer, code, done), ({"status": "cleaned", "counts": counts, "left": left}, 0, ["commit"]))
		self.assertEqual(len(questions), 8)
		self.assertFalse(frappe.db.exists("LMS Question", {"name": ("in", questions)}))
		self.assertFalse(frappe.db.exists("LMS Quiz Question", {"question": ("in", questions)}))
		self.assertFalse(frappe.db.exists("Contact", {"email_id": ("in", DEMO)}))
		self.assertFalse(frappe.db.exists("LMS Course", course))
		self.assertFalse(frappe.db.exists("User", {"name": ("in", DEMO)}))
		self.assertTrue(frappe.db.exists("LMS Enrollment", {"member": self.person, "course": own}))
		self.assertEqual(self.answer("clean_demo"), {"status": "absent"})
		self.assertEqual(self.answer("clean_demo", dry_run=True), {"status": "absent"})

	def test_a_site_without_a_demo_keeps_a_person_and_a_course_that_look_like_it(self):
		ash = self._create_user("ash@ipp.com", "Ash", "Real", ["LMS Student"]).name
		course = self._create_course(branding.DEMO_COURSE_TITLE, instructor=self._create_user(
			f"sopho-ops-author-{self.key}@example.com", "A", "T", ["Course Creator"]).name).name
		self.assertEqual(self.answer("clean_demo"), {"status": "absent"})
		self.assertTrue(frappe.db.exists("User", ash) and frappe.db.exists("LMS Course", course))

	def test_a_real_person_at_a_demo_address_is_kept(self):
		ash = self._create_user("ash@ipp.com", "Ash", "Real", ["LMS Student"]).name
		self.demo()
		# LMS enrolled them in its demo course: a row of a person who is not the demo's.
		self.refused("peopleAtDemoAddresses", "rowsSinceTheSetup")
		self.assertTrue(frappe.db.exists("User", ash))

	def test_a_person_with_a_photo_of_lms_s_is_kept(self):
		def person(photo):
			self._create_user("ash@ipp.com", "Ash", "Real", ["LMS Student"])
			frappe.db.set_value("User", "ash@ipp.com", "user_image", photo)

		# Another address's photo is no sign of the demo; the right one alone is not enough either.
		person(site_operations.DEMO_USERS["john.doe@example.com"])
		self.assertEqual(self.answer("clean_demo"), {"status": "absent"})
		person(site_operations.DEMO_USERS["ash@ipp.com"])
		answer = self.answer("clean_demo")
		self.assertEqual(answer["problems"].pop("incompleteDemo"), 1)
		self.assertTrue(frappe.db.exists("User", "ash@ipp.com"))
		frappe.db.delete("User", {"name": "ash@ipp.com"})
		# One of the four made anew long after the rest.
		self.demo()
		frappe.db.set_value("User", "ash@ipp.com", "creation", frappe.utils.now_datetime() + timedelta(days=30), update_modified=False)
		self.assertEqual(self.answer("clean_demo")["problems"]["peopleAtDemoAddresses"], 1)

	def test_a_demo_somebody_rewrote_is_kept(self):
		course = self.demo()
		later = frappe.utils.now_datetime() + timedelta(days=1)
		# LMS's hourly statistics touch the course: no sign of an author.
		frappe.db.set_value("LMS Course", course, "modified", later, update_modified=False)
		self.assertEqual(self.answer("clean_demo", dry_run=True)["status"], "wouldClean")
		batch = lms_compat.get("demo_batch")()
		lesson = frappe.db.get_value("Course Lesson", {"course": course})
		quiz = frappe.db.get_value("LMS Quiz", {"title": site_operations.DEMO_QUIZ_TITLE})
		for doctype, name in (("Course Lesson", lesson), ("LMS Quiz", quiz), ("LMS Batch", batch)):
			frappe.db.savepoint("rewritten")
			frappe.db.set_value(doctype, name, "modified", later, update_modified=False)
			self.refused("editedSinceTheSetup")
			frappe.db.rollback(save_point="rewritten")
		frappe.db.savepoint("rewritten")
		version = frappe.get_doc({"doctype": "Version", "ref_doctype": "LMS Course", "docname": course, "data": "{}"}).insert()
		frappe.db.set_value("Version", version.name, "creation", later, update_modified=False)
		self.refused("editedSinceTheSetup")
		frappe.db.rollback(save_point="rewritten")
		frappe.get_doc(
			{"doctype": "File", "file_name": f"{self.key}.txt", "content": self.key, "attached_to_doctype": "LMS Course", "attached_to_name": course}
		).insert()
		self.refused("files")

	def test_an_edit_during_the_setup_is_an_author_s(self):
		course = self.demo()
		lesson = frappe.get_doc("Course Lesson", {"course": course})
		frappe.db.savepoint("edited")
		lesson.title = "Ours"
		lesson.save(ignore_permissions=True, ignore_version=False)
		self.refused("editedSinceTheSetup")
		frappe.db.rollback(save_point="edited")
		doc = frappe.get_doc("LMS Course", course)
		doc.short_introduction = "Ours"
		doc.save(ignore_permissions=True, ignore_version=False)
		self.refused("editedSinceTheSetup")

	def test_a_comment_or_a_task_about_the_demo_is_kept(self):
		course = self.demo()
		# Made by the Administrator and within the setup's time.
		for fields in (
			{"doctype": "Comment", "comment_type": "Comment", "reference_doctype": "LMS Course", "reference_name": course, "content": "x"},
			{"doctype": "ToDo", "reference_type": "LMS Course", "reference_name": course, "description": "x"},
		):
			frappe.db.savepoint("noted")
			frappe.get_doc(fields).insert(ignore_permissions=True)
			self.refused("rowsSinceTheSetup")
			frappe.db.rollback(save_point="noted")
		self.assertEqual(self.answer("clean_demo", dry_run=True)["status"], "wouldClean")

	def test_what_a_person_tied_to_a_demo_person_is_kept(self):
		self.demo()
		john = "john.doe@example.com"
		for fields, problem in (
			({"doctype": "ToDo", "allocated_to": john, "description": "x"}, "rowsSinceTheSetup"),
			({"doctype": "ToDo", "allocated_to": john, "description": "x", "reference_type": "User", "reference_name": self.person}, "rowsSinceTheSetup"),
			({"doctype": "ToDo", "reference_type": "User", "reference_name": john, "description": "x"}, "rowsSinceTheSetup"),
			({"doctype": "Comment", "comment_type": "Comment", "reference_doctype": "User", "reference_name": john, "content": "x"}, "rowsSinceTheSetup"),
			({"doctype": "File", "file_name": f"{self.key}.txt", "content": self.key, "attached_to_doctype": "User", "attached_to_name": john}, "files"),
		):
			frappe.db.savepoint("tied")
			name = frappe.get_doc(fields).insert(ignore_permissions=True).name
			answer = self.refused(problem)
			self.assertEqual(answer["problems"], {problem: 1})
			self.assertTrue(frappe.db.exists(fields["doctype"], name))
			frappe.db.rollback(save_point="tied")
		# Somebody else's task is no reason.
		frappe.get_doc({"doctype": "ToDo", "allocated_to": self.person, "description": "x"}).insert(ignore_permissions=True)
		self.assertEqual(self.answer("clean_demo", dry_run=True)["status"], "wouldClean")

	def test_what_would_keep_the_framework_from_deleting_a_demo_person_is_kept(self):
		self.demo()
		john = "john.doe@example.com"
		soon = frappe.utils.add_days(frappe.utils.now_datetime(), 1)
		meeting = {"doctype": "Event", "subject": self.key, "starts_on": soon,
			"event_participants": [{"reference_doctype": "User", "reference_docname": john}]}

		def row(doctype, parenttype, parentfield):
			return lambda: frappe.get_doc(
				{"doctype": doctype, "parenttype": parenttype, "parentfield": parentfield, "parent": self.key, "user": john}
			).db_insert()

		def made(**fields):
			return lambda: frappe.get_doc(fields).insert(ignore_permissions=True)

		def reminder():
			# A reminder takes its user from who saves it.
			name = made(doctype="Reminder", remind_at=soon, description=self.key)().name
			frappe.db.set_value("Reminder", name, "user", john)

		def private_event():
			# The deletion drops the event and leaves its participants' rows, which the link check finds.
			name = made(**meeting, event_type="Private")().name
			frappe.db.set_value("Event", name, "owner", john, update_modified=False)

		for tie, make in (
			("User Group Member", row("User Group Member", "User Group", "user_group_members")),
			("Assignment Rule User", row("Assignment Rule User", "Assignment Rule", "users")),
			("Auto Repeat User", row("Auto Repeat User", "Auto Repeat", "assignee")),
			("Event Participants", made(**meeting, event_type="Public")),
			("Reminder", reminder),
			("the person's own private event", private_event),
		):
			with self.subTest(tie):
				frappe.db.savepoint("tie")
				make()
				self.assertEqual(self.answer("clean_demo", dry_run=True)["problems"], {"linksToDemoPeople": 1})
				self.assertEqual(self.refused("linksToDemoPeople")["problems"], {"linksToDemoPeople": 1})
				# What the refusal is for: the framework would not delete the user.
				with self.assertRaises(frappe.LinkExistsError):
					frappe.delete_doc("User", john, ignore_permissions=True)
				frappe.db.rollback(save_point="tie")
		self.assertEqual(self.answer("clean_demo", dry_run=True)["status"], "wouldClean")

	def test_what_the_deletion_of_a_demo_person_takes_with_it_is_no_reason(self):
		self.demo()
		john = "john.doe@example.com"
		frappe.get_doc({"doctype": "User Permission", "user": john, "allow": "User", "for_value": self.person}).insert(ignore_permissions=True)
		frappe.get_doc({"doctype": "Note", "title": self.key, "seen_by": [{"user": john}]}).insert(ignore_permissions=True)
		# Rows made as they are: what the framework checks on a save is not the point here.
		for fields in (
			{"doctype": "List Filter", "filter_name": self.key, "reference_doctype": "ToDo", "for_user": john, "filters": "[]"},
			{"doctype": "Token Cache", "user": john},
			{"doctype": "OAuth Authorization Code", "authorization_code": self.key, "user": john},
			{"doctype": "Workflow Action", "user": john, "reference_doctype": "ToDo", "reference_name": self.key},
		):
			frappe.get_doc({"name": self.key, **fields}).db_insert()
		self.assertEqual(self.answer("clean_demo", dry_run=True)["status"], "wouldClean")
		self.assertEqual(self.answer("clean_demo")["status"], "cleaned")

	def forget_fields(self, *doctypes):
		"""After the test: a doctype's meta cached with a field that the rollback takes away."""
		for doctype in doctypes:
			self.addCleanup(frappe.clear_cache, doctype=doctype)

	def test_virtual_fields_are_not_read(self):
		self.forget_fields("LMS Enrollment", "ToDo")
		self.demo()
		# A virtual field has no column: nothing may be asked of its table.
		for doctype, options in (("LMS Enrollment", "LMS Course"), ("LMS Enrollment", "User"), ("ToDo", "LMS Question"), ("ToDo", "Contact")):
			fieldname = f"sopho_ops_{frappe.scrub(options)}"
			frappe.get_doc({"doctype": "Custom Field", "name": f"{doctype}-{fieldname}", "dt": doctype, "fieldname": fieldname,
				"fieldtype": "Link", "options": options, "label": fieldname, "is_virtual": 1}).db_insert()
			self.assertNotIn((doctype, fieldname, "Link", options), site_operations._reference_fields())
		self.assertEqual(self.answer("clean_demo", dry_run=True)["status"], "wouldClean")
		self.assertEqual(self.answer("clean_demo")["status"], "cleaned")
		frappe.db.savepoint("field")
		frappe.get_doc({"doctype": "DocField", "parent": "ToDo", "parenttype": "DocType", "parentfield": "fields",
			"fieldname": "sopho_ops_virtual", "fieldtype": "Link", "options": "Contact", "is_virtual": 1}).db_insert()
		self.assertNotIn(("ToDo", "sopho_ops_virtual", "Link", "Contact"), site_operations._reference_fields())
		frappe.db.rollback(save_point="field")

	def test_a_property_setter_s_options_count(self):
		self.forget_fields("ToDo", "Comment")
		self.demo()
		name = self.questions()[0]
		quizzes = frappe.get_all("LMS Quiz", filters={"title": site_operations.DEMO_QUIZ_TITLE}, pluck="name")

		def setter(doctype, field, value):
			frappe.get_doc({"doctype": "Property Setter", "name": f"{doctype}-{field}-options-{self.key}", "doctype_or_field": "DocField",
				"doc_type": doctype, "field_name": field, "property": "options", "value": value, "property_type": "Text"}).db_insert()

		task = frappe.get_doc({"doctype": "ToDo", "description": "x", "allocated_to": self.person}).insert(ignore_permissions=True)
		frappe.db.set_value("ToDo", task.name, "role", name)
		self.assertEqual(site_operations._referred_to("LMS Question", [name], quizzes, False), set())
		setter("ToDo", "role", "LMS Question")
		# Of a field that is gone: nothing to read.
		setter("ToDo", "sopho_ops_gone", "LMS Question")
		self.assertEqual(site_operations._referred_to("LMS Question", [name], quizzes, True), {name})
		# A Dynamic Link's options name the field of the type.
		setter("Comment", "reference_name", "comment_type")
		fields = site_operations._reference_fields()
		self.assertIn(("Comment", "reference_name", "Dynamic Link", "comment_type"), fields)
		self.assertIn(("Comment", "reference_name", "Dynamic Link", "reference_doctype"), fields)

	def test_questions_and_contacts_somebody_uses_stay_and_are_counted(self):
		self.demo()
		used, edited, noted, later, foreign, *_rest = self.questions()
		quiz = frappe.get_doc({"doctype": "LMS Quiz", "title": f"Own quiz {self.key}", "passing_percentage": 50, "total_marks": 5})
		quiz.append("questions", {"question": used, "marks": 5})
		quiz.insert(ignore_permissions=True)
		doc = frappe.get_doc("LMS Question", edited)
		doc.explanation_1 = "Ours"
		doc.save(ignore_permissions=True)
		frappe.get_doc({"doctype": "Comment", "comment_type": "Comment", "reference_doctype": "LMS Question", "reference_name": noted, "content": "x"}).insert()
		after = frappe.utils.now_datetime() + timedelta(days=1)
		frappe.db.set_value("LMS Question", later, {"creation": after, "modified": after}, update_modified=False)
		frappe.db.set_value("LMS Question", foreign, "owner", self.person, update_modified=False)
		contacts = {row.user: row.name for row in frappe.get_all("Contact", filters={"user": ("in", DEMO)}, fields=["name", "user"])}
		self.assertEqual(len(contacts), 4)
		ash, john, jane = (contacts[user] for user in ("ash@ipp.com", "john.doe@example.com", "jane.smith@example.com"))
		doc = frappe.get_doc("Contact", ash)
		doc.company_name = "Ours"
		doc.save(ignore_permissions=True)
		frappe.get_doc({"doctype": "Dynamic Link", "parenttype": "Contact", "parentfield": "links", "parent": john, "link_doctype": "User", "link_name": self.person}).db_insert()
		frappe.get_doc({"doctype": "File", "file_name": f"{self.key}.txt", "content": self.key, "attached_to_doctype": "Contact", "attached_to_name": jane}).insert()
		dry = self.answer("clean_demo", dry_run=True)
		answer = self.answer("clean_demo")
		self.assertEqual((dry["status"], answer["status"]), ("wouldClean", "cleaned"))
		self.assertEqual((answer["counts"], answer["left"]), (dry["counts"], dry["left"]))
		self.assertEqual((answer["counts"]["questions"], answer["left"]["questions"]), (3, 5))
		self.assertEqual((answer["counts"]["contacts"], answer["left"]["contacts"]), (1, 3))
		self.assertEqual(frappe.db.count("LMS Question", {"name": ("in", [used, edited, noted, later, foreign])}), 5)
		self.assertEqual(frappe.db.count("Contact", {"name": ("in", [ash, john, jane])}), 3)
		self.assertEqual(frappe.get_all("LMS Quiz Question", filters={"question": used}, pluck="parent"), [quiz.name])

	def test_a_contact_a_person_made_or_filled_stays(self):
		self.demo()

		def contact(**fields):
			return frappe.get_doc({"doctype": "Contact", "user": "ash@ipp.com", "first_name": "Ashley", "last_name": "Ippolito", "email_ids": [{"email_id": "ash@ipp.com", "is_primary": 1}], **fields})

		def answer():
			found = self.answer("clean_demo", dry_run=True)
			return found["counts"]["contacts"], found["left"]["contacts"]

		self.assertEqual(answer(), (4, 0))
		frappe.db.savepoint("contacts")
		# A second one beside the framework's: nobody can tell which is which.
		contact().insert(ignore_permissions=True)
		self.assertEqual(answer(), (3, 2))
		for fields in ({"company_name": "Ours"}, {"phone_nos": [{"phone": "+49 30 1234567"}]}, {"first_name": "Ash"}):
			frappe.db.rollback(save_point="contacts")
			frappe.db.delete("Contact", {"user": "ash@ipp.com"})
			contact(**fields).insert(ignore_permissions=True)
			self.assertEqual(answer(), (3, 1), fields)
		frappe.db.rollback(save_point="contacts")
		# Something of a person's in the address's row, and a second contact whose user is spelled otherwise.
		row = frappe.db.get_value("Contact Email", {"email_id": "ash@ipp.com", "parenttype": "Contact"})
		frappe.db.set_value("Contact Email", row, "is_primary", 0, update_modified=False)
		self.assertEqual(answer(), (3, 1))
		frappe.db.rollback(save_point="contacts")
		second = contact().insert(ignore_permissions=True)
		frappe.db.set_value("Contact", second.name, "user", "Ash@ipp.com", update_modified=False)
		self.assertEqual(answer(), (3, 2))

	def test_a_reference_in_any_field_keeps_the_document(self):
		self.demo()
		name = self.questions()[0]
		self.assertEqual(site_operations._referred_to("LMS Question", [name], [], False), {name})
		quizzes = frappe.get_all("LMS Quiz", filters={"title": site_operations.DEMO_QUIZ_TITLE}, pluck="name")
		self.assertEqual(site_operations._referred_to("LMS Question", [name], quizzes, True), set())
		frappe.db.set_single_value("LMS Settings", "contact_us_url", name)
		frappe.db.set_single_value("LMS Settings", "contact_us_email", "LMS Question")
		frappe.db.set_value("User", self.person, {"location": name, "interest": "LMS Question"})
		for field, held in (
			(("LMS Settings", "contact_us_url", "Link", "LMS Question"), True),
			(("LMS Settings", "contact_us_url", "Link", "Contact"), False),
			(("LMS Settings", "contact_us_url", "Dynamic Link", "contact_us_email"), True),
			(("LMS Settings", "contact_us_url", "Dynamic Link", "default_home"), False),
			(("User", "location", "Dynamic Link", "interest"), True),
		):
			with patch.object(site_operations, "_reference_fields", return_value=[field]):
				self.assertEqual(site_operations._referred_to("LMS Question", [name], quizzes, True), {name} if held else set(), field)
		custom = {"doctype": "Custom Field", "dt": "ToDo", "fieldname": "sopho_ops_ref", "fieldtype": "Dynamic Link", "options": "reference_type", "label": "x"}
		frappe.get_doc(custom).db_insert()
		self.assertIn(("ToDo", "sopho_ops_ref", "Dynamic Link", "reference_type"), site_operations._reference_fields())

	def test_a_batch_lms_would_take_and_nobody_checked_is_a_fault(self):
		self.demo()
		with patch("lms.lms.telemetry.demo_batch", return_value="another-batch"):
			answer, code, _done = self.run_function("clean_demo")
		self.assertEqual((answer["status"], code), ("fault", 1))
		self.assertEqual(frappe.db.count("User", {"name": ("in", DEMO)}), 4)

	def test_a_batch_that_is_not_as_the_demo_s_is_kept(self):
		self.demo()
		batch = lms_compat.get("demo_batch")()
		frappe.db.set_value("LMS Batch", batch, "title", "Autumn group", update_modified=False)
		self.refused("batches")
		frappe.db.set_value("LMS Batch", batch, "title", site_operations.DEMO_BATCH_TITLE, update_modified=False)
		self.assertEqual(self.answer("clean_demo", dry_run=True)["status"], "wouldClean")
		frappe.db.delete("Batch Course", {"parent": batch})
		self.refused("batches")

	def test_a_row_somebody_else_made_during_the_setup_is_kept(self):
		course = self.demo()
		lesson = frappe.db.get_value("Course Lesson", {"course": course})
		frappe.db.set_value("Course Lesson", lesson, "owner", self.person, update_modified=False)
		self.refused("rowsSinceTheSetup")

	def test_an_lms_without_the_demo_batch(self):
		self.demo()
		with patch.object(lms_compat, "installed_version", side_effect=lambda app: "16.5.0" if app == "lms" else frappe.__version__):
			self.assertFalse(lms_compat.has("demo_batch"))
			self.assertTrue(lms_compat.has("clear_demo_data"))
			batch = frappe.db.get_value("LMS Batch", {"title": site_operations.DEMO_BATCH_TITLE})
			for doctype, field in (("LMS Batch Enrollment", "batch"), ("Batch Course", "parent"), ("Course Instructor", "parent"), ("LMS Batch", "name")):
				frappe.db.delete(doctype, {field: batch})
			get = lms_compat.get
			asked = []
			with patch.object(lms_compat, "get", side_effect=lambda name: asked.append(name) or get(name)):
				answer = self.answer("clean_demo", dry_run=True)
			self.assertNotIn("demo_batch", asked)
			self.assertEqual((answer["status"], answer["counts"]["batches"]), ("wouldClean", 0))

	def test_a_demo_user_somebody_signed_in_as_is_kept(self):
		self.demo()
		frappe.db.set_value("User", "john.doe@example.com", "last_login", frappe.utils.now())
		answer = self.refused("demoUsersSignedIn")
		self.assertNotIn("@", json.dumps(answer))

	def test_a_course_or_a_quiz_of_the_demo_s_title_is_kept(self):
		self.demo()
		author = self._create_user(f"sopho-ops-author-{self.key}@example.com", "A", "T", ["Course Creator"]).name
		frappe.db.savepoint("two_courses")
		self._create_course(f"Another {self.key}", instructor=author).db_set("title", branding.DEMO_COURSE_TITLE)
		self.refused("coursesOfTheTitle")
		frappe.db.rollback(save_point="two_courses")
		quiz = frappe.copy_doc(frappe.get_doc("LMS Quiz", {"title": site_operations.DEMO_QUIZ_TITLE}))
		quiz.title = f"Own quiz {self.key}"
		quiz.insert(ignore_permissions=True)
		quiz.db_set("title", site_operations.DEMO_QUIZ_TITLE)
		self.refused("quizzesOfTheTitle")

	def test_a_demo_course_taken_over_by_a_real_author_is_kept(self):
		course = self.demo()
		author = self._create_user(f"sopho-ops-author-{self.key}@example.com", "A", "T", ["Course Creator"]).name
		doc = frappe.get_doc("LMS Course", course)
		doc.append("instructors", {"instructor": author})
		doc.save(ignore_permissions=True)
		self.assertIn("coursesOfTheTitle", self.answer("clean_demo")["problems"])
		self.assertTrue(frappe.db.exists("LMS Course", course))

	def test_work_in_the_demo_course_is_kept(self):
		course = self.demo()
		# A real member enrolled while the setup still ran: told by the name.
		enrolment = self._create_enrollment(self.person, course)
		self.refused("rowsSinceTheSetup")
		frappe.db.delete("LMS Enrollment", {"name": enrolment.name})
		self.assertEqual(self.answer("clean_demo", dry_run=True)["status"], "wouldClean")
		# A row made later: told by its time, whoever it names.
		lesson = frappe.db.get_value("Course Lesson", {"course": course})
		frappe.db.set_value("Course Lesson", lesson, "creation", frappe.utils.now_datetime() + timedelta(days=1), update_modified=False)
		self.refused("rowsSinceTheSetup")

	def test_a_demo_person_in_a_real_course_is_kept(self):
		self.demo()
		author = self._create_user(f"sopho-ops-author-{self.key}@example.com", "A", "T", ["Course Creator"]).name
		own = self._create_course(f"Own course {self.key}", instructor=author).name
		frappe.db.savepoint("in_a_real_course")
		enrolment = self._create_enrollment("john.doe@example.com", own)
		# Also while the setup still ran. Such a row would keep the framework from deleting the person, too.
		self.refused("linksToDemoPeople", "rowsSinceTheSetup")
		frappe.db.set_value("LMS Enrollment", enrolment.name, "creation", frappe.utils.now_datetime() + timedelta(days=1), update_modified=False)
		self.refused("linksToDemoPeople", "rowsSinceTheSetup")
		frappe.db.rollback(save_point="in_a_real_course")
		doc = frappe.get_doc("LMS Course", own)
		doc.append("instructors", {"instructor": site_operations.DEMO_INSTRUCTOR})
		doc.save(ignore_permissions=True)
		self.refused("linksToDemoPeople", "rowsSinceTheSetup")

	def test_only_the_demo_people_s_mail_goes_on_a_site_with_people(self):
		self.demo()
		real = self.mail(self.person)
		demo = self.mail("john.doe@example.com", "Jane <Jane.Smith@example.com>")
		both = self.mail("ash@ipp.com", self.person)
		sent = self.mail("ash@ipp.com", status="Sent")
		waiting = frappe.db.count("Email Queue", {"status": ("in", site_operations.UNSENT)})
		for dry_run in (True, False):
			answer = self.answer("clean_demo", dry_run=dry_run)
			self.assertEqual((answer["counts"]["mails"], answer["left"]["mails"]), (1, waiting - 1))
		self.assertEqual(frappe.db.count("Email Queue", {"status": ("in", site_operations.UNSENT)}), waiting - 1)
		self.assertFalse(frappe.db.exists("Email Queue", demo))
		self.assertFalse(frappe.db.exists("Email Queue Recipient", {"parent": demo}))
		self.assertTrue(frappe.db.exists("Email Queue", real) and frappe.db.exists("Email Queue", sent))
		self.assertEqual(frappe.get_all("Email Queue Recipient", filters={"parent": both}, pluck="recipient"), [self.person])

	def test_a_mail_sent_in_part_keeps_its_history(self):
		self.demo()
		partly = self.mail("john.doe@example.com", self.person, "ash@ipp.com", status="Not Sent")
		frappe.db.set_value("Email Queue", partly, "status", "Partially Sent")
		for person in (self.person, "ash@ipp.com"):
			frappe.db.set_value("Email Queue Recipient", {"parent": partly, "recipient": person}, "status", "Sent")
		dry = self.answer("clean_demo", dry_run=True)
		answer = self.answer("clean_demo")
		self.assertEqual((answer["counts"]["mails"], answer["left"]), (0, dry["left"]))
		self.assertEqual(answer["left"]["mails"], frappe.db.count("Email Queue", {"status": ("in", site_operations.UNSENT)}))
		self.assertEqual(
			sorted(frappe.get_all("Email Queue Recipient", filters={"parent": partly}, pluck="recipient")),
			sorted(["ash@ipp.com", self.person]),
		)
		self.assertEqual(frappe.db.get_value("Email Queue", partly, "status"), "Sent")

	def test_on_a_fresh_site_the_administrator_s_mail_goes_too_and_a_stranger_s_stays(self):
		course = self.demo()
		admin = frappe.db.get_value("User", "Administrator", "email")
		own, stranger = self.mail(admin), self.mail("someone@example.org")
		run = (frappe.utils.now_datetime() - timedelta(minutes=1), frappe.utils.now_datetime() + timedelta(minutes=1))
		for fresh in (True, False):
			with patch.object(site_operations, "_only_the_setup_s", return_value=fresh):
				delete, take_off, finished = site_operations._demo_mail(DEMO, run, course, lock=False)
			self.assertEqual((own in delete, stranger in delete, take_off, finished), (fresh, False, [], []))

	def test_the_administrator_s_mail_goes_only_where_all_of_it_is_the_setup_s(self):
		now = frappe.utils.now_datetime()
		run = (now, now + site_operations.DEMO_RUN)
		mails = [frappe._dict(status="Not Sent", creation=now)]
		counts = {"User": 0, "LMS Course": 0, "Email Queue": 0}
		with patch.object(frappe.db, "get_values", side_effect=lambda doctype, *a, **k: [("x",)] * counts[doctype]):
			self.assertTrue(site_operations._only_the_setup_s(mails, run, "a-course", lock=False))
			# A mail somebody wrote after the setup, on a site otherwise untouched.
			later = frappe._dict(status="Not Sent", creation=now + timedelta(hours=1))
			self.assertFalse(site_operations._only_the_setup_s([*mails, later], run, "a-course", lock=False))
			for doctype in counts:
				with patch.dict(counts, {doctype: 1}):
					self.assertFalse(site_operations._only_the_setup_s(mails, run, "a-course", lock=False), doctype)

	def test_a_fault_in_the_middle_is_the_caller_s_to_roll_back(self):
		course = self.demo()
		real = self.mail(self.person)
		frappe.db.savepoint("before_the_fault")
		delete = frappe.delete_doc

		def fails(doctype, name=None, *args, **kwargs):
			if doctype == "User":
				raise RuntimeError(name)
			return delete(doctype, name, *args, **kwargs)

		with patch.object(frappe, "delete_doc", side_effect=fails), patch.object(frappe.db, "commit") as commit:
			answer, code, done = self.run_function("clean_demo")
			commit.assert_not_called()
		self.assertEqual((answer["status"], answer["error"], code, done), ("fault", "RuntimeError", 1, ["rollback"]))
		self.assertNotIn("@", json.dumps(answer))
		frappe.db.rollback(save_point="before_the_fault")
		self.assertTrue(frappe.db.exists("LMS Course", course) and frappe.db.exists("Email Queue", real))
		self.assertEqual(self.answer("clean_demo")["status"], "cleaned")

	def test_what_is_left_after_the_cleaner_is_a_fault(self):
		self.demo()
		with patch("lms.lms.api.clear_demo_data"):
			self.assertEqual(self.run_function("clean_demo")[1], 1)
		# One thing left of the demo is enough: LMS's cleaner did not know the batch.
		with patch("lms.lms.api.demo_batch", return_value=None):
			self.assertEqual(self.run_function("clean_demo")[1], 1)
		self.assertEqual(self.answer("clean_demo", dry_run="yes")["reason"], "invalidDryRun")


class TestSetUpSite(Operations):
	def setUp(self):
		super().setUp()
		# A site set up before (the test site itself may not be).
		self.site = {"language": "en", "country": "Germany", "timezone": "Europe/Berlin", "currency": "EUR"}
		for field, value in (("language", "en"), ("country", "Germany"), ("time_zone", "Europe/Berlin"), ("currency", "EUR")):
			frappe.db.set_single_value("System Settings", field, value)
		frappe.defaults.set_global_default("currency", "EUR")
		complete = patch.object(frappe, "is_setup_complete", return_value=True)
		complete.start()
		self.addCleanup(complete.stop)
		self.arguments = {**self.site, "company_name": "Example Academy"}

	def tearDown(self):
		super().tearDown()
		for doctype in ("System Settings", "LMS Settings", "Website Settings"):
			frappe.clear_cache(doctype=doctype)

	def test_a_complete_site_gets_the_missing_settings_and_a_repeat_changes_nothing(self):
		frappe.db.set_single_value("LMS Settings", "default_currency", None)
		with patch.object(site_operations, "_run_wizard") as wizard, patch.object(frappe.db, "commit") as commit:
			answer = self.answer("set_up_site", **self.arguments)
			again = self.answer("set_up_site", **self.arguments)
			wizard.assert_not_called()
			commit.assert_not_called()
		self.assertEqual((answer["status"], answer["wizard"], answer["differs"]), ("applied", "alreadyComplete", []))
		self.assertEqual((answer["defaultCurrency"], answer["companyName"]), ("set", "set"))
		self.assertEqual(answer["schedulerEnabled"], self.answer("list_jobs")["schedulerEnabled"])
		self.assertEqual((again["defaultCurrency"], again["companyName"]), ("unchanged", "unchanged"))
		self.assertEqual(frappe.db.get_single_value("LMS Settings", "default_currency"), self.site["currency"])
		self.assertEqual(frappe.db.get_single_value(*branding.SITE_NAME), "Example Academy")
		self.assertEqual(frappe.db.get_single_value(*branding.SYSTEM_NAME), "Example Academy")
		self.assertEqual(self.answer("set_up_site", **self.site)["companyName"], "notGiven")

	def test_the_values_of_a_complete_site_are_reported_and_kept(self):
		answer = self.answer("set_up_site", **{**self.arguments, "timezone": "Pacific/Auckland"})
		self.assertEqual(answer["differs"], ["timezone"])
		self.assertEqual(site_operations._site_values(), self.site)

	def test_absent_records_are_made_from_what_is_given(self):
		details = {"symbol": "Q", "fraction": "Q-cent", "fraction_units": 100, "smallest_currency_fraction_value": 0.01, "number_format": "#,###.##"}
		answer = {
			"currency": site_operations._ensure_enabled("Currency", "QQQ", {"currency_name": "QQQ", **details}),
			"language": site_operations._ensure_enabled("Language", "qq", {"language_code": "qq", "language_name": "Qua"}),
		}
		self.assertEqual(answer, {"currency": "created", "language": "created"})
		self.assertEqual(frappe.db.get_value("Currency", "QQQ", ["symbol", "enabled"]), ("Q", 1))
		self.assertEqual(site_operations._ensure_enabled("Language", "qq", {}), "present")
		frappe.db.set_value("Language", "qq", "enabled", 0)
		self.assertEqual(site_operations._ensure_enabled("Language", "qq", {}), "enabled")
		self.assertEqual(frappe.db.get_value("Language", "qq", "enabled"), 1)

	def test_a_refusal_writes_nothing(self):
		other = "USD"
		name = frappe.db.get_value("Language", "de", "language_name")
		cases = [
			("invalidLanguage", {"language": "../en"}),
			("invalidLanguage", {"language": None}),
			("invalidLanguage", {"language": "EN"}),
			("invalidLanguage", {"language": egress.CROWDIN_LANGUAGE}),
			("unknownLanguage", {"language": "qq"}),
			("ambiguousLanguageName", {"language": "qq", "language_name": f"  {name} "}),
			("ambiguousLanguageName", {"language": "qq", "language_name": name}),
			("unknownCountry", {"country": "Atlantis"}),
			("unknownCountry", {"country": "Country"}),
			("unknownCountry", {"country": "germany"}),
			("unknownTimezone", {"timezone": "Mars/Base"}),
			("invalidCurrency", {"currency": "eur"}),
			("unknownCurrency", {"currency": "QQQ"}),
			("invalidCurrencyDetails", {"currency": "QQQ", "currency_details": {"symbol": "Q", "owner": "x"}}),
			("invalidCurrencyDetails", {"currency": "QQQ", "currency_details": {"symbol": "Q", "number_format": "#"}}),
			("invalidCurrencyDetails", {"currency": "QQQ", "currency_details": {"symbol": "Q", "fraction_units": True}}),
			("invalidCompanyName", {"company_name": "<b>x</b>"}),
			("invalidCompanyName", {"company_name": "  "}),
			("invalidCompanyName", {"company_name": "Frappe"}),
			("invalidCurrencyDetails", {"currency": "QQQ", "currency_details": {"symbol": "Q", "symbol_on_right": 2}}),
			("currencyMismatch", {"currency": other}),
			# Nothing of the call is written, the language it would have made included.
			("currencyMismatch", {"currency": other, "language": "qq", "language_name": "Qua"}),
		]
		for reason, changed in cases:
			with patch.object(frappe.db, "set_single_value") as write, patch.object(frappe, "get_doc") as make:
				answer = self.answer("set_up_site", **{**self.arguments, **changed})
				write.assert_not_called()
				make.assert_not_called()
			self.assertEqual((answer["status"], answer["reason"]), ("refused", reason), changed)
		self.assertFalse(frappe.db.exists("Language", "qq"))
		get_meta, without = frappe.get_meta, Mock(has_field=Mock(return_value=False))
		with patch.object(frappe, "get_meta", side_effect=lambda name, *a, **k: without if name == "LMS Settings" else get_meta(name, *a, **k)):
			self.assertEqual(self.answer("set_up_site", **self.arguments)["reason"], "noCurrencyField")

	def test_the_caller_s_own_currency_hides_no_mismatch(self):
		frappe.defaults.set_global_default("currency", "USD")
		frappe.defaults.set_user_default("currency", "EUR")
		answer = self.answer("set_up_site", **self.arguments)
		self.assertEqual((answer["reason"], answer["siteCurrency"], answer["globalCurrency"]), ("currencyMismatch", "EUR", "USD"))

	def test_a_new_site_runs_the_wizard_without_a_user(self):
		complete = iter([False, False, True])
		with (
			patch.object(frappe, "is_setup_complete", side_effect=lambda: next(complete)),
			patch("frappe.desk.page.setup_wizard.setup_wizard.setup_complete") as wizard,
		):
			answer = self.answer("set_up_site", **self.arguments)
		self.assertEqual(answer["wizard"], "completed")
		given = wizard.call_args.args[0]
		self.assertEqual(set(given), {"language", "country", "timezone", "currency"})
		self.assertEqual(given["language"], frappe.db.get_value("Language", self.site["language"], "language_name"))

	def test_a_wizard_that_does_not_complete_or_store_is_a_fault(self):
		# Another run holds the wizard's lock: it answers "ok" and the site is not set up.
		with (
			patch.object(frappe, "is_setup_complete", return_value=False),
			patch("frappe.desk.page.setup_wizard.setup_wizard.setup_complete", return_value={"status": "ok"}),
		):
			answer, code, done = self.run_function("set_up_site", **self.arguments)
		self.assertEqual((answer["status"], code, done), ("fault", 1, ["rollback"]))
		complete = iter([False, False, True])
		with (
			patch.object(frappe, "is_setup_complete", side_effect=lambda: next(complete)),
			patch("frappe.desk.page.setup_wizard.setup_wizard.setup_complete"),
		):
			code = self.run_function("set_up_site", **{**self.arguments, "timezone": "Pacific/Auckland"})[1]
		self.assertEqual(code, 1)


class TestJobs(Operations):
	def setUp(self):
		super().setUp()
		self.assertTrue(frappe.db.exists("Scheduled Job Type", {"method": JOB}))
		frappe.db.set_value("Scheduled Job Type", {"method": JOB}, "stopped", 0)

	def tearDown(self):
		super().tearDown()
		frappe.clear_cache(doctype="System Settings")

	def test_the_given_jobs_are_stopped_once_and_no_other(self):
		before = self.answer("list_jobs")
		self.assertIn(JOB, before["running"])
		answer = self.answer("stop_jobs", jobs=[JOB, "no.such.job", JOB])
		self.assertEqual(answer, {"status": "stopped", "jobsStopped": [JOB], "jobsAbsent": ["no.such.job"], "changed": 1})
		self.assertEqual(self.answer("stop_jobs", jobs=[JOB])["changed"], 0)
		after = self.answer("list_jobs")
		self.assertEqual(set(before["running"]) - set(after["running"]), {JOB})
		self.assertIn(JOB, after["stopped"])

	def test_a_list_that_is_none_stops_nothing(self):
		for jobs in (JOB, [JOB, 3], [""], [JOB, "someone@example.com"], None, {"a": 1}):
			self.assertEqual(self.answer("stop_jobs", jobs=jobs), {"status": "refused", "reason": "invalidJobs"})
		self.assertEqual(self.run_function("stop_jobs")[1], 2)
		self.assertIn(JOB, self.answer("list_jobs")["running"])

	def test_the_scheduler_is_enabled_unless_the_config_forbids_it(self):
		conf = {key: value for key, value in frappe.local.conf.items() if key != "disable_scheduler"}
		with patch.object(frappe.local, "conf", frappe._dict(conf)):
			frappe.db.set_single_value("System Settings", "enable_scheduler", 0)
			frappe.clear_cache(doctype="System Settings")
			self.assertEqual(self.answer("enable_scheduler"), {"status": "enabled", "changed": True})
			self.assertEqual(self.answer("enable_scheduler"), {"status": "enabled", "changed": False})
			self.assertTrue(self.answer("list_jobs")["schedulerEnabled"])
			with patch.object(frappe, "get_site_config", return_value=frappe._dict()):
				self.assertEqual(self.answer("resume"), {"status": "resumed", "schedulerEnabled": True, "suspensionKeys": []})
			# As `bench set-maintenance-mode off` and `bench scheduler resume` leave them, and as a suspension does.
			for config, status in (
				({"maintenance_mode": 0, "pause_scheduler": False}, "resumed"),
				({"maintenance_mode": 1, "pause_scheduler": 0}, "closed"),
				({"maintenance_mode": 0, "pause_scheduler": True}, "closed"),
			):
				with patch.object(frappe, "get_site_config", return_value=frappe._dict(config)):
					answer = self.answer("resume")
				self.assertEqual((answer["status"], answer["suspensionKeys"]), (status, ["maintenance_mode", "pause_scheduler"]))
			with patch.object(frappe, "get_site_config", return_value=frappe._dict(allow_reads_during_maintenance=1)):
				answer = self.answer("resume")
			self.assertEqual((answer["status"], answer["suspensionKeys"]), ("resumed", ["allow_reads_during_maintenance"]))
		with patch.object(frappe.local, "conf", frappe._dict({**conf, "disable_scheduler": 1})):
			self.assertEqual(self.answer("enable_scheduler")["status"], "disabledByConfig")
			with patch.object(frappe, "get_site_config", return_value=frappe._dict()):
				self.assertEqual(self.answer("resume"), {"status": "resumed", "schedulerEnabled": False, "suspensionKeys": []})


class TestQuiesce(Operations):
	def setUp(self):
		super().setUp()
		self.clock = 0.0

	def moment(self, waiting=(), starting=(), running=(), current=()):
		"""What one reading finds: jobs in the queue, in rq's intermediate queue, in its registry of started
		jobs, and as a worker's current job (each worker is seen in every queue)."""
		return {"waiting": list(waiting), "starting": starting, "running": running, "current": current}

	@contextmanager
	def workers(self, *moments, taken=(), gone=(), slow=0, config=None):
		"""Moment after moment, a reading each, the last one stays; taken: waiting jobs a worker takes first;
		gone: waiting ids whose records are gone; slow: the seconds a reading takes; config: what reads the
		site's config (closed all the time, without it)."""
		readings = [0]
		self.removed = []

		def now():
			return moments[min(readings[0], len(moments) - 1)]

		def queue(name):
			found = now() if name == "short" else self.moment()
			registry = Mock(key="wip", parse_job_id=lambda entry: entry.decode().split(":")[0])
			registry.connection.zrangebyscore.return_value = [f"{job.id}:run".encode() for job in found["running"]]
			def remove(job):
				self.removed.append(job)
				return 0 if job in taken else 1

			result = Mock(remove=remove, started_job_registry=registry)
			result.get_job_ids.return_value = [job.id for job in found["waiting"]]
			result.intermediate_queue.get_job_ids.return_value = [job.id for job in found["starting"]]
			return result

		def fetch(ids, **_how):
			"""rq's Job.fetch_many: the records of the ids asked for, None where one is gone."""
			records = {job.id: job for job in now()["waiting"] if job not in gone}
			self.fetched += ids
			return [records.get(job_id) for job_id in ids]

		def sleep(seconds):
			readings[0] += 1
			self.clock += seconds + slow

		self.fetched = []
		closed = frappe._dict(maintenance_mode=1, pause_scheduler=1)

		module = "frappe.utils.background_jobs"
		with (
			patch(f"{module}.get_queue_list", return_value=["short", "long"]),
			patch(f"{module}.get_queue", side_effect=queue),
			patch("rq.job.Job.fetch_many", side_effect=fetch),
			patch.object(frappe, "get_site_config", side_effect=config or (lambda *args, **kwargs: closed)),
			patch(f"{module}.get_workers", side_effect=lambda _queue: [Mock(get_current_job_id=lambda job=job: job and job.id) for job in (None, *now()["current"])]),
			patch.object(site_operations, "time", Mock(sleep=Mock(side_effect=sleep), monotonic=lambda: self.clock, time=time.time)) as clock,
		):
			yield clock.sleep

	def job(self, name, site=None, method="app.module.method"):
		site = site or frappe.local.site
		return Mock(id=f"{site}||{name}", kwargs={"site": site, "method": method})

	def test_the_queue_is_dropped_and_the_running_jobs_waited_for(self):
		mine, other = self.job("a"), self.job("b", site="other.example")
		# One whose method is gone after an update has no method to say.
		gone, waiting, foreign = self.job("d"), self.job("e"), self.job("f", site="other.example")
		gone.kwargs = {}
		first = self.moment(waiting=[gone, foreign, waiting], running=[mine, other], current=[mine])
		with self.workers(first, self.moment(running=[mine, other]), self.moment(running=[other], current=[other])) as sleep:
			answer = self.answer("quiesce", wait_seconds=60)
		self.assertEqual((answer["status"], answer["purged"], answer["running"]), ("quiet", 2, 0))
		self.assertEqual(answer["purgedMethods"], {"app.module.method": 1, "unknown": 1})
		gone.delete.assert_called_once()
		waiting.delete.assert_called_once()
		foreign.delete.assert_not_called()
		# Another site's record is not even read.
		self.assertNotIn(foreign.id, self.fetched)
		# Two readings with a job, three without.
		self.assertEqual(sleep.call_count, 4)

	def test_an_id_without_its_record_is_taken_out_and_is_no_job(self):
		left = self.job("a")
		with self.workers(self.moment(waiting=[left]), self.moment(), gone=[left]) as sleep:
			answer = self.answer("quiesce")
		self.assertEqual((answer["status"], answer["purged"]), ("quiet", 0))
		self.assertEqual(self.removed, [left.id])
		self.assertEqual(sleep.call_count, 2)

	def test_a_site_that_is_not_closed_is_refused_and_keeps_its_queue(self):
		job = self.job("a")
		for config in ({}, {"maintenance_mode": 1}, {"pause_scheduler": 1}, {"maintenance_mode": 1, "pause_scheduler": 0},
			{"maintenance_mode": 0, "pause_scheduler": 1}):
			with self.workers(self.moment(waiting=[job]), config=lambda *args, config=config, **kwargs: frappe._dict(config)):
				self.assertEqual(self.answer("quiesce", wait_seconds=60), {"status": "refused", "reason": "notClosed"}, config)
			self.assertEqual((self.removed, self.fetched), ([], []))
		job.delete.assert_not_called()

	def test_a_key_that_goes_off_ends_the_drops(self):
		first, second = self.job("a"), self.job("b")
		closed = frappe._dict(maintenance_mode=1, pause_scheduler=1)
		# Closed when asked, after the first pause and before the first job's drop, then opened.
		for opened in (frappe._dict(maintenance_mode=0, pause_scheduler=1), frappe._dict(maintenance_mode=1)):
			configs = iter([closed, closed, closed])
			with self.workers(
				self.moment(), self.moment(waiting=[first]), self.moment(waiting=[second]),
				config=lambda *args, configs=configs, opened=opened, **kwargs: next(configs, opened),
			):
				answer = self.answer("quiesce", wait_seconds=60)
			self.assertEqual((answer["status"], answer["closed"], answer["purged"]), ("running", False, 1))
		second.delete.assert_not_called()
		# Opened while a reading drops what it found: the jobs not reached yet stay.
		kept = self.job("c")
		configs = iter([closed, closed])
		with self.workers(
			self.moment(waiting=[self.job("d"), kept]), config=lambda *args, **kwargs: next(configs, frappe._dict())
		):
			answer = self.answer("quiesce", wait_seconds=60)
		self.assertEqual((answer["status"], answer["closed"], answer["purged"]), ("running", False, 1))
		kept.delete.assert_not_called()
		self.assertNotIn(kept, self.removed)
		# Closed again at once: the call ends all the same.
		kept = self.job("e")
		configs = iter([closed, closed, frappe._dict()])
		with self.workers(self.moment(waiting=[self.job("f"), kept]), config=lambda *args, **kwargs: next(configs, closed)):
			answer = self.answer("quiesce", wait_seconds=60)
		self.assertEqual((answer["status"], answer["closed"], answer["purged"]), ("running", False, 1))
		kept.delete.assert_not_called()
		# Opened after the readings that were quiet: the answer does not say quiet.
		configs = iter([closed, closed, closed])
		with self.workers(self.moment(), config=lambda *args, **kwargs: next(configs, frappe._dict())):
			answer = self.answer("quiesce")
		self.assertEqual((answer["status"], answer["closed"]), ("running", False))

	def test_slow_readings_still_give_up_a_dead_worker_s_entry(self):
		with self.workers(self.moment(starting=[self.job("a")]), slow=4):
			answer = self.answer("quiesce")
		self.assertEqual((answer["status"], answer["running"]), ("quiet", 0))

	def test_the_dropped_methods_are_named_and_nothing_else_of_them(self):
		jobs = [
			self.job("a"),
			self.job("b"),
			self.job("c", method=frappe.get_all),
			self.job("d", method="someone@example.com"),
			self.job("e", method=None),
		]
		jobs[0].kwargs["kwargs"] = {"user": "someone@example.com"}
		with self.workers(self.moment(waiting=jobs), self.moment()):
			answer = self.answer("quiesce")
		self.assertEqual(answer["purgedMethods"], {"app.module.method": 2, "frappe.get_all": 1, "unknown": 2})
		self.assertEqual((answer["status"], answer["purged"]), ("quiet", 5))
		self.assertNotIn("@", json.dumps(answer))

	def test_a_job_that_is_starting_is_seen(self):
		job, nothing = self.job("a"), self.moment()
		# Taken from the queue, not yet anybody's current job: rq's intermediate queue, then its registry.
		for window in (self.moment(starting=[job]), self.moment(running=[job]), self.moment(starting=[job], running=[job])):
			with self.workers(window, window, nothing) as sleep:
				self.assertEqual(self.answer("quiesce", wait_seconds=30)["status"], "quiet")
			self.assertEqual(sleep.call_count, 4)
			with self.workers(window):
				answer = self.answer("quiesce")
			# Only what a registry names runs; an entry of the intermediate queue alone is given up (below).
			self.assertEqual(answer["status"], "running" if window["running"] else "quiet")
		# Nowhere at all for a moment, between the pop and the registry.
		with self.workers(nothing, self.moment(running=[job])):
			answer = self.answer("quiesce")
		self.assertEqual((answer["status"], answer["running"]), ("running", 1))

	def test_a_job_queued_after_the_last_drop_is_dropped_too(self):
		late = self.job("late")
		with self.workers(self.moment(), self.moment(), self.moment(waiting=[late]), self.moment()) as sleep:
			answer = self.answer("quiesce")
		self.assertEqual((answer["status"], answer["purged"]), ("quiet", 1))
		self.assertEqual(sleep.call_count, 5)
		# A site that goes on queueing is not quiet, and the call ends.
		with self.workers(self.moment(waiting=[late])):
			answer = self.answer("quiesce")
		self.assertEqual((answer["status"], answer["running"]), ("running", 0))
		self.assertLessEqual(sleep.call_count, site_operations.SETTLE_SECONDS + 1)

	def test_a_waiting_job_a_worker_takes_first_is_no_empty_reading(self):
		job, nothing = self.job("a"), self.moment()
		# Seen in the queue, gone before the drop, and in no registry yet.
		with self.workers(nothing, nothing, self.moment(waiting=[job]), self.moment(running=[job]), taken=[job]):
			answer = self.answer("quiesce")
		self.assertEqual((answer["status"], answer["purged"], answer["running"]), ("running", 0, 1))

	def test_an_entry_a_dead_worker_left_is_given_up(self):
		with self.workers(self.moment(starting=[self.job("a")])) as sleep:
			self.assertEqual(self.answer("quiesce")["status"], "quiet")
		self.assertEqual(sleep.call_count, site_operations.STARTING_SECONDS + site_operations.QUIET_READINGS - 1)

	def test_a_job_that_goes_on_is_counted_once_and_the_wait_ends(self):
		first, second = self.job("a"), self.job("c")
		with self.workers(self.moment(starting=[first], running=[first, second], current=[first])) as sleep:
			answer = self.answer("quiesce")
			self.assertEqual((answer["status"], answer["running"]), ("running", 2))
			sleep.assert_not_called()
			self.assertEqual(self.answer("quiesce", wait_seconds=5)["status"], "running")
			self.assertEqual(sleep.call_count, 5)
		self.assertIs(answer["closed"], True)

	def test_a_job_a_worker_took_meanwhile_keeps_its_record(self):
		job = self.job("a")
		with self.workers(self.moment(waiting=[job], running=[job]), taken=[job]):
			answer = self.answer("quiesce")
		job.delete.assert_not_called()
		self.assertEqual((answer["status"], answer["purged"], answer["running"]), ("running", 0, 1))

	def test_a_wait_that_is_none_drops_nothing(self):
		waiting = self.job("a")
		with self.workers(self.moment(waiting=[waiting])):
			for wait in (-1, True, "5", 1.5, site_operations.MAX_WAIT_SECONDS + 1):
				self.assertEqual(self.answer("quiesce", wait_seconds=wait)["reason"], "invalidWait")
			waiting.delete.assert_not_called()

	def test_the_site_s_queued_job_is_dropped_and_another_site_s_stays(self):
		"""The real Redis and rq, on a queue no worker listens to."""
		from frappe.utils.background_jobs import get_redis_conn
		from rq import Queue

		queue = Queue(f"sopho-test:{frappe.generate_hash(length=10)}", connection=get_redis_conn())
		self.addCleanup(queue.delete, delete_jobs=True)

		def enqueued(site):
			return queue.enqueue_call(
				"frappe.ping",
				kwargs={"site": site, "method": "frappe.ping"},
				job_id=f"{site}||{frappe.generate_hash(length=10)}",
			)

		mine, theirs = enqueued(frappe.local.site), enqueued("other.example")
		closed = frappe._dict(maintenance_mode=1, pause_scheduler=1)
		module = "frappe.utils.background_jobs"
		with (
			patch(f"{module}.get_queue_list", return_value=["short"]),
			patch(f"{module}.get_queue", return_value=queue),
			patch.object(frappe, "get_site_config", return_value=closed),
		):
			answer = self.answer("quiesce")
		self.assertEqual((answer["status"], answer["purged"], answer["purgedMethods"]), ("quiet", 1, {"frappe.ping": 1}))
		self.assertEqual(queue.get_job_ids(), [theirs.id])
		self.assertFalse(queue.connection.exists(mine.key))
		self.assertTrue(queue.connection.exists(theirs.key))

	def test_rq_s_own_records_are_read(self):
		"""The real Redis: a job as a worker leaves it between the queue and its fork, and after the worker's death."""
		from frappe.utils.background_jobs import get_queue
		from rq.executions import Execution
		from rq.job import Job

		queue = get_queue("long")
		job = Job.create("frappe.ping", id=f"{frappe.local.site}||{frappe.generate_hash(length=10)}", connection=queue.connection, origin=queue.name)
		job.save()
		intermediate, registry = queue.intermediate_queue, queue.started_job_registry

		def clean():
			intermediate.remove(job.id)
			for entry in queue.connection.zrange(registry.key, 0, -1):
				if entry.decode().startswith(job.id):
					queue.connection.zrem(registry.key, entry)
			job.delete()

		self.addCleanup(clean)
		queue.connection.rpush(intermediate.key, job.id)
		running, starting = site_operations._taken_jobs(frappe.local.site)
		self.assertEqual((job.id in running, job.id in starting), (False, True))
		self.assertNotIn(job.id, site_operations._taken_jobs("other.example")[1])
		with queue.connection.pipeline() as pipeline:
			execution = Execution.create(job, 90, pipeline=pipeline)
			pipeline.execute()
		running, starting = site_operations._taken_jobs(frappe.local.site)
		self.assertEqual((job.id in running, job.id in starting), (True, False))
		intermediate.remove(job.id)
		# The worker died: nobody extends the entry.
		queue.connection.zadd(registry.key, {execution.composite_key: time.time() - 1})
		self.assertNotIn(job.id, set().union(*site_operations._taken_jobs(frappe.local.site)))
		# Reading cleaned nothing: that is rq's.
		self.assertIsNotNone(queue.connection.zscore(registry.key, execution.composite_key))


class TestAfterRestoreAndUpdate(Operations):
	def test_a_restored_site_is_checked_and_a_repeat_answers_alike(self):
		from frappe.utils.password import set_encrypted_password

		key = frappe.generate_hash(length=8)
		set_encrypted_password("Email Account", f"sopho-ops-{key}", "secret", "password")
		answer = self.answer("after_restore")
		self.assertEqual((answer["status"], answer["filesAfterCopy"]), ("checked", None))
		self.assertGreaterEqual(answer["passwordsChecked"], 1)
		self.assertEqual(answer["uploads"]["status"], "applied")
		self.assertEqual(answer["info"]["capabilities"], ["privacy.v1", "siteOps.v1"])
		self.assertNotIn(key, json.dumps(answer))
		self.assertFalse(self.answer("after_restore")["uploads"]["changed"])

	def test_patches_that_did_not_run_are_counted(self):
		def pending():
			answers = [self.answer(function) for function in ("after_restore", "after_update")]
			self.assertEqual(answers[0]["patchesPendingByApp"], answers[1]["patchesPendingByApp"])
			self.assertEqual(answers[0]["patchesPending"], answers[1]["patchesPending"])
			return answers[0]["patchesPending"], answers[0]["patchesPendingByApp"]

		total, by_app = pending()
		self.assertEqual((total, set(by_app)), (0, set(frappe.get_installed_apps())))
		patch_name = "sopho_lms.patches.v1.course_keys"
		self.assertTrue(frappe.db.exists("Patch Log", {"patch": patch_name}))
		# A skipped patch has not run.
		frappe.db.set_value("Patch Log", {"patch": patch_name}, "skipped", 1)
		self.assertEqual(pending(), (1, {**by_app, "sopho_lms": 1}))
		frappe.db.delete("Patch Log", {"patch": patch_name})
		self.assertEqual(pending(), (1, {**by_app, "sopho_lms": 1}))
		from frappe.modules.patch_handler import get_patches_from_app

		listed = lambda app: ["finally:" + patch_name] if app == "sopho_lms" else get_patches_from_app(app)
		with patch("frappe.modules.patch_handler.get_patches_from_app", side_effect=listed):
			self.assertEqual(pending()[0], 1)
			frappe.get_doc({"doctype": "Patch Log", "patch": patch_name}).insert(ignore_permissions=True)
			self.assertEqual(pending()[0], 0)
		path = frappe.get_app_path

		def elsewhere(found):
			return lambda app, *rest: found() if (app, *rest) == ("lms", "patches.txt") else path(app, *rest)

		def not_on_the_bench():
			raise ModuleNotFoundError("No module named 'lms'")

		with patch.object(frappe, "get_app_path", side_effect=elsewhere(lambda: "/none")):
			self.assertEqual(pending(), (0, {**by_app, "lms": 0}))
		# Not there on the bench, or not to be read (a folder in the file's place): not known.
		for found in (not_on_the_bench, lambda: "/tmp"):
			with patch.object(frappe, "get_app_path", side_effect=elsewhere(found)):
				self.assertEqual(pending(), (None, {**by_app, "lms": None}))
		with patch.object(frappe, "get_all", side_effect=RuntimeError()):
			self.assertEqual(site_operations._pending_patches(), {"patchesPending": None, "patchesPendingByApp": dict.fromkeys(by_app)})

	def test_secrets_of_another_key_are_counted(self):
		from cryptography.fernet import Fernet
		from frappe.utils.password import set_encrypted_password

		key = frappe.generate_hash(length=8)
		set_encrypted_password("Email Account", f"sopho-ops-{key}", "secret", "password")
		good = site_operations._read_passwords(True)
		messages = list(frappe.local.message_log or [])
		with patch("frappe.utils.password.get_encryption_key", return_value=Fernet.generate_key().decode()):
			checked, unreadable = site_operations._read_passwords(True)
		self.assertEqual((checked, unreadable), (good[0], good[0]))
		self.assertEqual(list(frappe.local.message_log or []), messages)
		with patch.object(site_operations, "_read_passwords", return_value=(0, 0)):
			self.assertIsNone(self.answer("after_restore")["passwordsReadable"])
		with patch.object(site_operations, "_read_passwords", return_value=(3, 1)):
			self.assertIs(self.answer("after_restore")["passwordsReadable"], False)

	def test_a_missing_key_is_said_and_none_is_made(self):
		from frappe.utils.password import set_encrypted_password

		set_encrypted_password("Email Account", f"sopho-ops-{frappe.generate_hash(length=8)}", "secret", "password")
		config = frappe._dict({key: value for key, value in frappe.get_site_config().items() if key != "encryption_key"})
		with (
			patch.object(frappe, "get_site_config", return_value=config),
			patch.object(frappe.local, "conf", frappe._dict(config)),
			patch("frappe.installer.update_site_config") as write,
		):
			answer = self.answer("after_restore")
			write.assert_not_called()
		self.assertEqual((answer["encryptionKey"], answer["passwordsReadable"]), ("missing", False))
		self.assertEqual((answer["passwordsChecked"], answer["passwordsUnreadable"]), (0, 0))
		self.assertGreaterEqual(answer["passwordsStored"], 1)
		self.assertEqual(self.answer("after_restore")["encryptionKey"], "present")

	def test_files_newer_than_the_copy_are_counted_in_the_site_s_time(self):
		now = int(datetime.now(timezone.utc).timestamp())
		before = self.answer("after_restore", files_copied_unix=now - 60)["filesAfterCopy"]
		frappe.get_doc({"doctype": "File", "file_name": f"{frappe.generate_hash(length=8)}.txt", "content": "x"}).insert()
		self.assertEqual(self.answer("after_restore", files_copied_unix=now - 60)["filesAfterCopy"], before + 1)
		self.assertEqual(self.answer("after_restore", files_copied_unix=now + 3600)["filesAfterCopy"], 0)
		for wrong in (-1, "0", True, 1.5, 10**12):
			self.assertEqual(self.answer("after_restore", files_copied_unix=wrong)["reason"], "invalidFilesCopied")

	def test_a_step_that_fails_is_reported_and_undone(self):
		title = frappe.db.get_single_value(*branding.SITE_NAME)

		def fails():
			frappe.db.set_single_value(*branding.SITE_NAME, "half done")
			raise RuntimeError("someone@example.com")

		with patch.object(factory, "apply_uploads", side_effect=fails), patch.object(factory, "info", side_effect=fails):
			answer = self.answer("after_restore")
			updated = self.answer("after_update")
		self.assertEqual(answer["uploads"], {"status": "failed", "error": "RuntimeError"})
		self.assertEqual((answer["info"], updated["info"]), ({"error": "RuntimeError"}, {"error": "RuntimeError"}))
		self.assertEqual(frappe.db.get_single_value(*branding.SITE_NAME, cache=False), title)

	def test_a_transaction_the_database_lost_is_a_fault(self):
		rollback = frappe.db.rollback

		def lost(*args, save_point=None, **kwargs):
			if save_point == "sopho_site_operation":
				raise frappe.db.OperationalError(1305, "SAVEPOINT does not exist")
			return rollback(*args, save_point=save_point, **kwargs)

		with patch.object(factory, "apply_uploads", side_effect=RuntimeError()), patch.object(frappe.db, "rollback", side_effect=lost):
			self.assertEqual(self.run_function("after_restore")[1], 1)

	def test_an_updated_site_has_the_jobs_stopped_again_and_says_what_runs(self):
		frappe.db.set_value("Scheduled Job Type", {"method": JOB}, "stopped", 0)
		answer = self.answer("after_update", jobs=[JOB, "no.such.job"])
		self.assertEqual((answer["status"], answer["cacheCleared"]), ("checked", True))
		self.assertEqual((answer["jobsStopped"], answer["jobsAbsent"]), ([JOB], ["no.such.job"]))
		self.assertNotIn(JOB, answer["jobsRunning"])
		self.assertIn("sopho_lms", answer["apps"])
		self.assertEqual(self.answer("after_update", jobs=[JOB]), {**answer, "jobsAbsent": []})
		self.assertEqual(self.answer("after_update", jobs="x"), {"status": "refused", "reason": "invalidJobs"})
		with patch.object(frappe, "clear_cache", side_effect=RuntimeError()):
			self.assertIs(self.answer("after_update")["cacheCleared"], False)
