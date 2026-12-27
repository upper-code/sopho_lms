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
		# Without any permission row the framework lets System Managers in.
		with patch.object(frappe, "get_meta", return_value=frappe._dict(permissions=[])):
			self.assertEqual(len(erased_files.check()), 1)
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

	def take_over(self, url):
		"""The row of an upload of equal content, which the framework gives the erased File's address."""
		frappe.db.sql("insert into `tabFile` (`name`, `file_url`) values (%s, %s)", (f"t-{self.key}", url))

	def aside(self, sub, path):
		(row,) = self.rows(sub)
		return erased_files._aside(path, row.name)

	def test_a_file_that_is_taken_over_while_it_is_aside_goes_back(self):
		doc, path = self.upload()
		sub = self.subject()
		self.erase(sub)
		aside = self.aside(sub, path)
		real = os.rename

		def rename(old, new):
			real(old, new)
			self.take_over(doc.file_url)

		with patch("sopho_lms.erased_files.os.rename", side_effect=rename):
			self.delete_recorded_files()
		self.assertTrue(os.path.exists(path))
		self.assertFalse(os.path.exists(aside))
		self.assertEqual(self.rows(sub), [])

	def upload_again(self, doc, before_insert, content="my essay"):
		"""An upload of the same content whose framework saw doc's file, with before_insert run between that
		look and the row."""
		real = frappe.model.document.Document.db_insert

		def insert(document, *args, **kwargs):
			if document.doctype == "File" and not document.flags.sopho_seen:
				document.flags.sopho_seen = True
				before_insert()
			return real(document, *args, **kwargs)

		def save(document, **_kwargs):
			document.update({"file_url": doc.file_url, "content_hash": doc.content_hash})
			document._content = content

		with patch("frappe.core.doctype.file.file.File.save_file", autospec=True, side_effect=save), patch.object(
			frappe.model.document.Document, "db_insert", autospec=True, side_effect=insert
		):
			new = frappe.get_doc({"doctype": "File", "file_name": "copy.txt", "content": content, "is_private": 0}).insert()
		self.created_files.append(privacy._file_path(new.file_url))
		return new

	def read(self, path):
		with open(path) as data:
			return data.read()

	def test_an_upload_that_saw_the_file_before_it_went_writes_it_again(self):
		doc, path = self.upload()
		sub = self.subject()
		self.erase(sub)

		def delete():
			self.delete_recorded_files()
			self.assertFalse(os.path.exists(path))

		new = self.upload_again(doc, delete)
		self.assertEqual((new.file_url, self.read(path)), (doc.file_url, "my essay"))
		self.assertEqual(self.rows(sub), [])
		# The name is another upload's by then: neither gets the other's content.
		def taken():
			with open(path, "w") as out:
				out.write("another's")

		new = self.upload_again(doc, taken)
		self.assertNotEqual(new.file_url, doc.file_url)
		self.assertEqual(frappe.db.get_value("File", new.name, "file_url"), new.file_url)
		self.assertEqual((self.read(privacy._file_path(new.file_url)), self.read(path)), ("my essay", "another's"))
		self.assertFalse([name for name in os.listdir(os.path.dirname(path)) if name.startswith(erased_files.DRAFT)])

	def test_a_file_that_goes_while_the_upload_looks_at_it_is_written_again(self):
		doc, path = self.upload()
		real = erased_files._digest

		def digest(name):
			if name == path and os.path.exists(path):
				os.remove(path)
			return real(name)

		with patch.object(erased_files, "_digest", side_effect=digest):
			new = self.upload_again(doc, lambda: None)
		self.assertEqual((new.file_url, self.read(path)), (doc.file_url, "my essay"))

	def test_addresses_are_compared_as_the_disk_does(self):
		doc, _path = self.upload()
		other = doc.file_url.replace("essay", "ESSAY")
		frappe.db.set_value("File", doc.name, {"file_url": other, "thumbnail_url": other, "content_hash": "x"})
		self.assertFalse(erased_files._named(doc.file_url))
		self.assertTrue(erased_files._is_for_others(doc.file_url, "x"))
		self.assertFalse(erased_files._is_for_others(other, "x"))

	def test_a_copied_attachment_whose_file_went_is_refused(self):
		doc, path = self.upload()
		copy = doc.create_attachment_copy("LMS Course", self.course, ignore_permissions=True)
		self.assertEqual(copy.file_url, doc.file_url)
		copy._content = None
		copy.flags.in_insert = True
		# The row it was copied from is gone, and the name is another upload's.
		frappe.db.sql("delete from `tabFile` where `name` = %s", (doc.name,))
		with open(path, "w") as out:
			out.write("another's")
		with self.assertRaises(OSError):
			erased_files.keep_uploaded_file(copy)
		os.remove(path)
		with self.assertRaises(OSError):
			erased_files.keep_uploaded_file(copy)

	def test_two_files_of_one_name_both_stay(self):
		"""While a file that an upload took over is aside, another upload gets the free name."""
		doc, path = self.upload()
		sub = self.subject()
		self.erase(sub)
		aside = self.aside(sub, path)
		os.rename(path, aside)
		with open(path, "w") as out:
			out.write("another's")
		frappe.db.sql(
			"insert into `tabFile` (`name`, `file_url`, `content_hash`) values (%s, %s, %s)", (f"t-{self.key}", doc.file_url, doc.content_hash)
		)
		self.delete_recorded_files()
		self.assertEqual((self.read(path), self.read(aside)), ("another's", "my essay"))
		self.assertEqual(len(self.rows(sub)), 1)
		# Nor when the row cannot tell which it is for: without the hash, or a thumbnail's.
		for values in ({"content_hash": None}, {"content_hash": "other", "thumbnail_url": doc.file_url}):
			frappe.db.set_value("File", f"t-{self.key}", values)
			self.delete_recorded_files()
			self.assertEqual((self.read(path), self.read(aside)), ("another's", "my essay"))
		frappe.db.set_value("File", f"t-{self.key}", "thumbnail_url", None)
		# No row is for the content aside: it goes.
		self.delete_recorded_files()
		self.assertEqual((self.read(path), os.path.lexists(aside), self.rows(sub)), ("another's", False, []))

	def test_a_file_aside_that_is_not_the_erased_one_is_not_deleted(self):
		_doc, path = self.upload()
		sub = self.subject()
		self.erase(sub)
		aside = self.aside(sub, path)
		os.rename(path, aside)
		os.utime(aside)
		# Not handed over with the company's data, and not hidden either.
		url = f"/files/{os.path.basename(aside)}"
		self.assertEqual(erased_files.awaiting()[url], "unclear")
		self.delete_recorded_files()
		self.assertTrue(os.path.exists(path))
		self.assertEqual(len(self.rows(sub)), 1)

	def test_a_file_system_without_hard_links(self):
		_doc, path = self.upload()
		other = path + ".other"
		self.created_files.append(other)
		with patch("sopho_lms.erased_files.os.link", side_effect=OSError(95, "not supported")):
			self.assertFalse(erased_files._publish(path, path))
			with patch("sopho_lms.erased_files.os.replace", side_effect=OSError(5, "no")), self.assertRaises(OSError):
				erased_files._publish(path, other)
			self.assertEqual((self.read(path), os.path.lexists(other)), ("my essay", False))
			self.assertTrue(erased_files._publish(path, other))
		self.assertEqual((os.path.lexists(path), self.read(other)), (False, "my essay"))

	def test_a_run_that_was_killed_in_between_is_completed(self):
		doc, path = self.upload()
		sub = self.subject()
		self.erase(sub)
		# After the move.
		os.rename(path, self.aside(sub, path))
		self.delete_recorded_files()
		self.assertEqual((os.path.lexists(path), self.rows(sub)), (False, []))
		# After the move, and an upload took the file over: neither the sweep nor the next run lose it.
		with open(path, "w") as out:
			out.write("my essay")
		erased_files.record(doc.file_url, sub)
		aside = self.aside(sub, path)
		os.rename(path, aside)
		self.take_over(doc.file_url)
		os.symlink("/etc/hosts", path)
		factory.sweep_orphan_files()
		self.assertTrue(os.path.exists(aside))
		os.unlink(path)
		factory.sweep_orphan_files()
		self.assertTrue(os.path.exists(aside))
		self.delete_recorded_files()
		self.assertEqual((os.path.exists(path), os.path.lexists(aside), self.rows(sub)), (True, False, []))
		# While it put the file back: both names, one file.
		frappe.db.sql("delete from `tabFile` where `name` = %s", (f"t-{self.key}",))
		erased_files.record(doc.file_url, sub)
		aside = self.aside(sub, path)
		os.link(path, aside)
		self.delete_recorded_files()
		self.assertEqual((os.path.lexists(path), os.path.lexists(aside), self.rows(sub)), (False, False, []))

	def test_a_failed_reading_of_the_rows_puts_the_file_back_and_counts(self):
		_doc, path = self.upload()
		sub = self.subject()
		self.erase(sub)
		with patch.object(erased_files, "_named", side_effect=[False, frappe.QueryTimeoutError("held")]), patch.object(
			frappe, "log_error"
		) as logged:
			self.delete_recorded_files()
		logged.assert_called_once()
		self.assertTrue(os.path.exists(path))
		self.assertEqual([row.attempts for row in self.rows(sub)], [1])

	def test_a_shared_file_a_link_and_a_path_outside_are_not_touched(self):
		doc, path = self.upload(f"({self.email}).txt")
		# The erasure rewrites the address in the row that stays: the file is that row's all the same.
		self.take_over(doc.file_url)
		link = os.path.join(os.path.dirname(path), f"link-{self.key}.txt")
		os.symlink(path, link)
		self.created_files.append(link)
		sub = self.subject()
		erased_files.record(f"/files/{os.path.basename(link)}", sub)
		erased_files.record("/files/../../site_config.json", sub)
		erased_files.record(f"/files/none-{self.key}.txt", sub)
		erased_files.record(f"/files/{'x' * 300}", sub)
		self.erase(sub)
		self.assertNotEqual(frappe.db.get_value("File", f"t-{self.key}", "file_url"), doc.file_url)
		self.assertEqual(self.rows(sub), [])
		self.delete_recorded_files()
		self.assertTrue(os.path.exists(path))
		self.assertTrue(os.path.islink(link))

	def test_a_file_that_cannot_be_looked_at_is_a_fault(self):
		_doc, path = self.upload()
		real = os.lstat

		def lstat(name, *args, **kwargs):
			if name == path:
				raise PermissionError(13, "no")
			return real(name, *args, **kwargs)

		with patch("sopho_lms.erased_files.os.lstat", side_effect=lstat):
			answer, code = self.erase(self.subject())
		self.assertEqual((answer["status"], answer["error"], code), ("fault", "PermissionError", 1))

	def test_the_command_counts_after_its_commit(self):
		def commit():
			with patch.object(erased_files, "_end_transaction"):
				callbacks = list(frappe.db.after_commit._functions)
				frappe.db.after_commit.reset()
				if erased_files.delete_recorded in callbacks:
					erased_files.delete_recorded()

		def call(function, arguments):
			return commands.call(function, arguments, commit=commit, rollback=lambda: None, isolate=False)[0]

		doc, path = self.upload()
		sub = self.subject()
		first = call("erase_subject", {"sub": sub})
		self.assertEqual((first["status"], first["counts"]["File"], first["filesLeft"]), ("erased", 1, 0))
		# A run that stopped: something is left until the commit of the next call.
		before = erased_files.left()
		for function, arguments, after in (
			("erase_subject", {"sub": sub}, 0), ("apply_markers", {"markers": []}, before)
		):
			with open(path, "w") as out:
				out.write("my essay")
			erased_files.record(doc.file_url, sub)
			frappe.db.after_commit.reset()
			self.assertEqual((erased_files.left(sub), erased_files.left()), (1, before + 1))
			self.assertEqual(call(function, arguments)["filesLeft"], after)
		with patch.object(erased_files, "left", side_effect=RuntimeError):
			self.assertIsNone(call("apply_markers", {"markers": []})["filesLeft"])
		self.assertNotIn("filesLeft", call("sweep_orphan_files", {"dry_run": True}))

	def test_a_file_no_run_has_tried_is_a_problem_only_without_its_job(self):
		self.upload()
		sub = self.subject()
		self.erase(sub)
		frappe.db.sql(f"update `tab{erased_files.ERASED_FILE}` set `creation` = `creation` - interval 9 day where `subject` = %s", (sub,))
		job = {"method": erased_files.DAILY_JOB}
		frappe.db.set_value("Scheduled Job Type", job, "last_execution", frappe.utils.add_days(frappe.utils.now_datetime(), -8))
		self.assertEqual(erased_files.check(), [])
		frappe.db.set_value("Scheduled Job Type", job, "last_execution", frappe.utils.now_datetime())
		self.assertEqual(len(erased_files.check()), 1)
		frappe.db.set_value("Scheduled Job Type", job, "stopped", 1)
		self.assertEqual(len(erased_files.check()), 1)
		frappe.db.delete("Scheduled Job Type", job)
		self.assertEqual(len(erased_files.check()), 1)

	def test_a_copy_of_the_files_with_whole_seconds_is_told_by_the_content(self):
		_doc, path = self.upload()
		sub = self.subject()
		self.erase(sub)
		(row,) = self.rows(sub)
		found = os.lstat(path)
		whole = (found.st_atime_ns, found.st_mtime_ns // 10**9 * 10**9)
		os.utime(path, ns=whole)
		self.assertTrue(erased_files._is_marked(path, row.mark))
		with open(path, "w") as out:
			out.write("my_essay")  # The same length.
		os.utime(path, ns=whole)
		self.assertFalse(erased_files._is_marked(path, row.mark))
		with open(path, "w") as out:
			out.write("my essay")
		os.utime(path, ns=(found.st_atime_ns, found.st_mtime_ns + 1))
		self.assertFalse(erased_files._is_marked(path, row.mark))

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

	def write(self, folder, name, text="x"):
		path = os.path.join(folder, name)
		with open(path, "w") as out:
			out.write(text)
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
			{"links": 1, "special": 1, "vanished": 1, "changed": 0, "unclear": 0, "erased": 0},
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
		path = privacy._file_path(doc.file_url)
		target_path = os.path.join("files", "private", os.path.basename(doc.file_url))

		def skipped():
			report, target = self.export()
			copied = os.path.exists(os.path.join(target, target_path))
			return report["skipped"]["erased"], report["skipped"]["unclear"], report["complete"], copied

		self.assertEqual(skipped(), (0, 0, True, True))  # A File row still names it.
		frappe.db.sql("delete from `tabFile` where `name` = %s", (doc.name,))
		self.assertEqual(skipped(), (1, 0, True, False))
		(name,) = frappe.db.sql_list(f"select `name` from `tab{erased_files.ERASED_FILE}` where `file` = %s", (erased_files._encoded(doc.file_url),))
		os.rename(path, erased_files._aside(path, name))
		self.assertEqual(skipped(), (1, 0, True, False))
		# Moved aside by a deletion that the export's reading of the rows does not know.
		with patch.object(erased_files, "awaiting", return_value={}):
			self.assertEqual(skipped(), (0, 1, False, False))
		# Whose it is cannot be told: not handed over, and not hidden either.
		os.rename(erased_files._aside(path, name), path)
		os.utime(path)
		self.assertEqual(skipped(), (0, 1, False, False))

	def test_only_recorded_files_are_taken_for_moved_aside(self):
		before, _target = self.export()
		folder = self.folder()
		self.write(folder, erased_files.ASIDE + "notes")
		os.mkdir(os.path.join(folder, erased_files.ASIDE + "folder"))
		self.write(os.path.join(folder, erased_files.ASIDE + "folder"), "in.txt")
		report, _target = self.export()
		self.assertEqual((report["files"] - before["files"], report["skipped"]), (2, before["skipped"]))

	def test_a_file_that_goes_before_its_folder_is_copied_is_counted(self):
		path = self.write(self.folder(), "early.txt")
		real = privacy._company_doctypes

		def meanwhile():
			os.remove(path)
			return real()

		with patch.object(privacy, "_company_doctypes", side_effect=meanwhile):
			report, _target = self.export()
		self.assertEqual((report["skipped"]["vanished"], report["complete"]), (1, False))

	def test_a_file_that_shrinks_and_a_missing_folder_make_it_incomplete(self):
		folder = self.folder()
		path = self.write(folder, "log.txt", "x" * 100)
		real = shutil.copyfileobj

		def shrink(source, out, *args):
			if os.fstat(source.fileno()).st_size == 100:
				os.truncate(path, 10)
			real(source, out, *args)

		with patch("sopho_lms.privacy.shutil.copyfileobj", side_effect=shrink):
			report, _target = self.export()
		self.assertEqual((report["skipped"]["changed"], report["complete"]), (1, False))
		real_open = os.open

		def missing(name, *args, **kwargs):
			if name == "files":
				raise FileNotFoundError(2, "no")
			return real_open(name, *args, **kwargs)

		with patch("sopho_lms.privacy.os.open", side_effect=missing):
			report, _target = self.export()
		self.assertEqual((report["files"], report["skipped"]["vanished"], report["complete"]), (0, 2, False))
