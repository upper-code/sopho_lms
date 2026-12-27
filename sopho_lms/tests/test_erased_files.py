# SPDX-FileCopyrightText: 2026 Egor Surov
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The files an erasure still has to delete (erased_files.py), and the files in the company's export
(privacy.export_company). The races with an upload are in test_concurrency."""

import json
import os
import shutil
import tempfile
from unittest.mock import patch

import frappe

from sopho_lms import commands, erased_files, factory, privacy
from sopho_lms.tests.test_privacy import PrivacyFixtures


class TestErasedFiles(PrivacyFixtures):
	def upload(self, name=None, content="my essay", private=0):
		doc = self.file(name or f"essay-{self.key}.txt", content, private=private)
		frappe.db.set_value("File", doc.name, "owner", self.learner)
		return doc, privacy._file_path(doc.file_url)

	def erase(self, sub):
		"""Through the command, whose commits are none here: (the answer, the exit code)."""
		return commands.call("erase_subject", {"sub": sub}, commit=lambda: None, rollback=lambda: None, isolate=False)

	def rows(self, sub):
		return frappe.db.sql(f"select * from `tab{erased_files.ERASED_FILE}` where `subject` = %s", (sub,), as_dict=True)

	def test_a_run_that_stopped_after_the_commit_is_completed_by_a_repeat(self):
		_doc, path = self.upload()
		sub = self.subject()
		answer, code = self.erase(sub)
		self.assertEqual((answer["status"], answer["filesLeft"], code), ("erased", 1, 0))
		# Killed before its callbacks.
		frappe.db.after_commit.reset()
		self.assertTrue(os.path.exists(path))
		self.assertEqual(self.erase(sub)[0]["status"], "alreadyErased")
		self.delete_recorded_files()
		self.assertFalse(os.path.exists(path))
		self.assertEqual(self.rows(sub), [])
		answer, code = self.erase(sub)
		self.assertEqual((answer["status"], answer["filesLeft"], code), ("alreadyErased", 0, 0))
		# From Python the number cannot be known: the caller has not committed.
		self.assertIsNone(factory.erase_subject(sub)["filesLeft"])

	def test_markers_and_the_sweep_complete_it_too(self):
		_doc, path = self.upload()
		sub = self.subject()
		self.erase(sub)
		frappe.db.after_commit.reset()
		answer, _code = commands.call("apply_markers", {"markers": []}, commit=lambda: None, rollback=lambda: None, isolate=False)
		self.assertGreaterEqual(answer["filesLeft"], 1)
		self.assertEqual(sum(answer[key] for key in ("restricted", "erased", "invalid")), 0)
		self.delete_recorded_files()
		self.assertFalse(os.path.exists(path))
		frappe.db.after_commit.reset()
		factory.sweep_orphan_files(dry_run=True)
		self.assertNotIn(erased_files.delete_recorded, frappe.db.after_commit._functions)

	def test_a_file_that_cannot_be_deleted_stays_recorded_and_is_reported(self):
		_doc, path = self.upload(f"{self.email}.txt")
		sub = self.subject()
		self.erase(sub)
		with patch("sopho_lms.erased_files.os.rename", side_effect=PermissionError(13, "no", path)), patch.object(
			frappe, "log_error"
		) as logged:
			self.delete_recorded_files()
		self.assertTrue(os.path.exists(path))
		self.assertNotIn(self.email, str(logged.call_args_list))
		self.assertEqual([row.attempts for row in self.rows(sub)], [1])
		card = factory.info()["erasedFiles"]
		self.assertGreaterEqual(card["left"], 1)
		self.assertEqual(card["oldestDays"], 0)
		self.assertFalse([problem for problem in privacy.check() if "erased file" in problem])
		frappe.db.sql(f"update `tab{erased_files.ERASED_FILE}` set `creation` = `creation` - interval 3 day where `subject` = %s", (sub,))
		problems = [problem for problem in privacy.check() if "erased file" in problem]
		self.assertEqual(len(problems), 1)
		self.assertNotIn(self.email, problems[0])
		self.assertEqual(factory.info()["erasedFiles"]["oldestDays"], 3)
		self.delete_recorded_files()
		self.assertFalse(os.path.exists(path))

	def test_the_address_is_nowhere_in_clear_and_survives_another_erasure(self):
		_doc, path = self.upload(f"{self.author}.txt")
		sub = self.subject()
		self.erase(sub)
		self.erase(self.subject(self.author))
		(row,) = self.rows(sub)
		self.assertEqual(privacy._file_path(erased_files._decoded(row.file)), path)
		self.assertNotIn(self.author, json.dumps(row, default=str))
		self.assertEqual(row.owner, "Administrator")
		self.assertNotIn(erased_files.ERASED_FILE, privacy._company_doctypes())
		frappe.set_user(self._create_user(f"sopho-p-sm-{self.key}@example.com", "S", "M", ["System Manager", "Moderator"]).name)
		self.assertFalse(frappe.has_permission(erased_files.ERASED_FILE, "read"))
		frappe.set_user("Administrator")
		with self.assertRaises(frappe.PermissionError):
			frappe.get_doc({"doctype": erased_files.ERASED_FILE}).insert()
		self.assertFalse([problem for problem in privacy.check() if erased_files.ERASED_FILE in problem])
		frappe.get_doc({"doctype": "Custom DocPerm", "parent": erased_files.ERASED_FILE, "role": "Moderator", "read": 1}).insert()
		self.addCleanup(frappe.clear_cache, doctype=erased_files.ERASED_FILE)
		frappe.clear_cache(doctype=erased_files.ERASED_FILE)
		self.assertTrue([problem for problem in privacy.check() if erased_files.ERASED_FILE in problem])

	def test_another_file_under_the_name_is_never_deleted(self):
		doc, path = self.upload()
		sub = self.subject()
		self.erase(sub)
		# The file went, the process died before it forgot the row, and the name was taken again.
		os.remove(path)
		with open(path, "w") as out:
			out.write("new one!")  # The same length.
		self.delete_recorded_files()
		self.assertTrue(os.path.exists(path))
		self.assertEqual(len(self.rows(sub)), 1)
		# Its File row is there: nothing is left to do.
		frappe.db.sql("insert into `tabFile` (`name`, `file_url`) values (%s, %s)", (f"t-{self.key}", doc.file_url))
		self.delete_recorded_files()
		self.assertTrue(os.path.exists(path))
		self.assertEqual(self.rows(sub), [])

	def test_a_file_taken_over_or_left_aside_by_a_killed_run(self):
		doc, path = self.upload()
		sub = self.subject()
		self.erase(sub)
		(row,) = self.rows(sub)
		aside = os.path.join(os.path.dirname(path), erased_files.ASIDE + row.name)
		# An upload of equal content that had seen the file: its row comes while the file is aside.
		def upload(_seconds):
			self.assertFalse(os.path.exists(path))
			self.assertTrue(os.path.exists(aside))
			frappe.db.sql("insert into `tabFile` (`name`, `file_url`) values (%s, %s)", (f"t-{self.key}", doc.file_url))

		with patch("sopho_lms.erased_files.time.sleep", side_effect=upload):
			self.delete_recorded_files()
		self.assertTrue(os.path.exists(path))
		self.assertFalse(os.path.exists(aside))
		self.assertEqual(self.rows(sub), [])
		# Killed between the move and the deletion: the next run finds it.
		frappe.db.sql("delete from `tabFile` where `name` = %s", (f"t-{self.key}",))
		erased_files.record(doc.file_url, sub)
		(row,) = self.rows(sub)
		aside = os.path.join(os.path.dirname(path), erased_files.ASIDE + row.name)
		os.rename(path, aside)
		self.delete_recorded_files()
		self.assertFalse(os.path.lexists(aside) or os.path.lexists(path))
		self.assertEqual(self.rows(sub), [])

	def test_a_failed_reading_of_the_rows_puts_the_file_back(self):
		_doc, path = self.upload()
		sub = self.subject()
		self.erase(sub)
		with patch.object(erased_files, "_named", side_effect=[False, frappe.QueryTimeoutError("held")]), patch.object(
			frappe, "log_error"
		) as logged:
			self.delete_recorded_files()
		logged.assert_called_once()
		self.assertTrue(os.path.exists(path))
		self.assertEqual(len(self.rows(sub)), 1)

	def test_a_shared_file_a_link_and_a_path_outside_are_not_touched(self):
		doc, path = self.upload()
		copy = frappe.get_doc({"doctype": "File", "file_name": "copy.txt", "content": "my essay", "is_private": 0,
			"attached_to_doctype": "LMS Course", "attached_to_name": self.course}).insert(ignore_permissions=True)
		self.assertEqual(copy.file_url, doc.file_url)
		link = os.path.join(os.path.dirname(path), f"link-{self.key}.txt")
		os.symlink(path, link)
		self.created_files.append(link)
		sub = self.subject()
		erased_files.record(f"/files/{os.path.basename(link)}", sub)
		erased_files.record("/files/../../site_config.json", sub)
		erased_files.record(f"/files/none-{self.key}.txt", sub)
		self.assertEqual(self.rows(sub), [])
		self.erase(sub)
		self.delete_recorded_files()
		self.assertTrue(os.path.exists(path))
		self.assertTrue(os.path.islink(link))
		self.assertEqual(self.rows(sub), [])

	def test_a_copy_of_the_files_with_whole_seconds_is_the_same_file(self):
		_doc, path = self.upload()
		found = os.lstat(path)
		mark = erased_files._mark(found)
		os.utime(path, ns=(found.st_atime_ns, found.st_mtime_ns // 10**9 * 10**9))
		self.assertTrue(erased_files._is_marked(path, mark))
		os.utime(path, ns=(found.st_atime_ns, found.st_mtime_ns + 1))
		self.assertFalse(erased_files._is_marked(path, mark))
		self.assertFalse(erased_files._is_marked(path, ""))

	def test_without_the_table_the_files_go_and_the_number_is_not_known(self):
		_doc, path = self.upload()
		sub = self.subject()
		with patch.object(erased_files, "_has_table", return_value=False):
			answer, _code = self.erase(sub)
			self.assertEqual((answer["status"], answer["filesLeft"]), ("erased", None))
			self.delete_recorded_files()
			self.assertIsNone(factory.info()["erasedFiles"])
		self.assertFalse(os.path.exists(path))

	def test_a_rolled_back_erasure_keeps_the_files(self):
		_doc, path = self.upload()
		sub = self.subject()
		frappe.db.savepoint("before_erasure")
		self.erase(sub)
		frappe.db.rollback(save_point="before_erasure")
		self.assertEqual(self.rows(sub), [])
		self.delete_recorded_files()
		self.assertTrue(os.path.exists(path))


class TestCompanyFiles(PrivacyFixtures):
	def folder(self, kind="private"):
		"""A folder of the test's own among the site's files."""
		path = frappe.get_site_path(kind, "files", f"folder-{self.key}")
		os.makedirs(path)
		self.addCleanup(shutil.rmtree, path, ignore_errors=True)
		return path

	def export(self):
		parent = tempfile.mkdtemp()
		self.addCleanup(shutil.rmtree, parent, ignore_errors=True)
		target = os.path.join(parent, "export")
		report = factory.export_company(target)
		if report["status"] == "exported":
			with open(os.path.join(target, "manifest.json")) as data:
				manifest = json.load(data)
			for key in ("files", "bytes", "skipped", "complete"):
				self.assertEqual(manifest[key], report[key], key)
		return report, target

	def test_what_is_not_copied_is_counted_without_names(self):
		before, _target = self.export()
		folder = self.folder()
		with open(os.path.join(folder, "kept.txt"), "w") as out:
			out.write("kept")
		os.symlink("/etc", os.path.join(folder, "etc"))
		os.mkfifo(os.path.join(folder, "pipe"))
		with open(os.path.join(folder, "gone.txt"), "w") as out:
			out.write("gone")
		real = os.open

		def vanish(path, *args, **kwargs):
			if path == "gone.txt":
				os.unlink(os.path.join(folder, "gone.txt"))
			return real(path, *args, **kwargs)

		with patch("sopho_lms.privacy.os.open", side_effect=vanish):
			report, target = self.export()
		self.assertEqual(
			{key: report["skipped"][key] - before["skipped"][key] for key in report["skipped"]},
			{"links": 1, "special": 1, "vanished": 1, "erased": 0},
		)
		self.assertEqual(report["files"] - before["files"], 1)
		self.assertIs(report["complete"], False)
		self.assertNotIn("gone", json.dumps(report))
		self.assertEqual(os.listdir(os.path.join(target, "files", "private", os.path.basename(folder))), ["kept.txt"])

	def test_a_files_folder_that_is_a_link_is_refused_before_anything_is_written(self):
		real = os.path.islink
		for part in (("public", "files"), ("private",)):
			folder = frappe.get_site_path(*part)
			with patch("sopho_lms.privacy.os.path.islink", side_effect=lambda path, folder=folder: path == folder or real(path)):
				report, target = self.export()
			self.assertEqual(report["status"], "filesFolderIsLink")
			self.assertFalse(os.path.exists(target))

	def test_a_directory_among_the_files_is_refused(self):
		folder = self.folder()
		self.assertEqual(factory.export_company(os.path.abspath(os.path.join(folder, "export")))["status"], "invalidDirectory")

	def test_an_erased_persons_file_waiting_for_its_deletion_is_left_out(self):
		doc = self.file(f"theirs-{self.key}.txt", "theirs")
		erased_files.record(doc.file_url, None)
		report, _target = self.export()
		self.assertEqual(report["skipped"]["erased"], 0)  # A File row still names it.
		frappe.db.sql("delete from `tabFile` where `name` = %s", (doc.name,))
		report, target = self.export()
		self.assertEqual(report["skipped"]["erased"], 1)
		self.assertFalse(os.path.exists(os.path.join(target, "files", "private", os.path.basename(doc.file_url))))
