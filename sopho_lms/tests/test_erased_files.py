# SPDX-FileCopyrightText: 2026 Egor Surov
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The files an erasure still has to delete (erased_files.py), and the files in the company's export
(privacy.export_company). The races with an upload are in test_concurrency."""

import contextlib
import errno
import hashlib
import io
import json
import os
import shutil
import tempfile
from datetime import timedelta
from unittest.mock import Mock, patch

import frappe

from sopho_lms import commands, erased_files, factory, privacy
from sopho_lms.tests.test_privacy import PrivacyFixtures


def failed_job(method) -> str:
	"""What the framework logs of it, with the frames' locals too."""
	try:
		method()
	except Exception:
		with patch.dict(frappe.conf, developer_mode=1):
			return frappe.get_traceback(with_context=True) + frappe.get_traceback()


def change_time(path):
	found = os.lstat(path)
	os.utime(path, ns=(found.st_atime_ns, found.st_mtime_ns + 5 * 10**9))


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

	def shift(self, sub, *fields, days):
		"""The records of the subject, made or tried so many days earlier."""
		frappe.db.sql(
			f"update `tab{erased_files.ERASED_FILE}` set {', '.join(f'`{field}` = `{field}` - interval {days} day' for field in fields)} "
			"where `subject` = %s",
			(sub,),
		)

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

		def fail():
			with patch("sopho_lms.erased_files.os.rename", side_effect=PermissionError(13, "no", path)), patch.object(
				frappe, "log_error"
			) as logged:
				self.delete_recorded_files()
			self.assertTrue(os.path.exists(path))
			self.assertNotIn(self.email, str(logged.call_args_list))
			(row,) = self.rows(sub)
			return row

		first = fail()
		self.assertEqual(first.first_failure, first.last_failure)
		card = factory.info()["erasedFiles"]
		self.assertGreaterEqual(card["left"], 1)
		self.assertEqual(card["oldestDays"], 0)
		self.assertFalse([problem for problem in privacy.check() if "erased file" in problem])
		# One failure, whenever it was, is no problem: the site may have been closed since.
		self.shift(sub, "creation", "first_failure", "last_failure", days=9)
		self.assertFalse([problem for problem in privacy.check() if "erased file" in problem])
		again = fail()
		self.assertEqual(again.first_failure, first.first_failure - timedelta(days=9))
		self.assertGreater(again.last_failure, first.last_failure)
		problems = [problem for problem in privacy.check() if "erased file" in problem]
		self.assertEqual(len(problems), 1)
		self.assertNotIn(self.email, problems[0])
		self.assertEqual(factory.info()["erasedFiles"]["oldestDays"], 9)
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
			document.update({"file_url": doc.file_url, "content_hash": doc.content_hash, "file_size": len(content)})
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
			new = self.upload_again(doc, lambda: change_time(path))
		self.assertEqual((new.file_url, self.read(path)), (doc.file_url, "my essay"))

	def test_addresses_are_compared_as_the_disk_does(self):
		doc, _path = self.upload()
		other = doc.file_url.replace("essay", "ESSAY")
		frappe.db.set_value("File", doc.name, {"file_url": other, "thumbnail_url": other, "content_hash": "x"})
		self.assertFalse(erased_files._named(doc.file_url))
		self.assertTrue(erased_files._are_all_for(doc.file_url, _path))
		self.assertFalse(erased_files._are_all_for(other, _path))

	def test_a_copied_attachment_whose_file_went_is_refused(self):
		doc, path = self.upload()

		def copy():
			return doc.create_attachment_copy("LMS Course", self.course, ignore_permissions=True)

		self.assertEqual(copy().file_url, doc.file_url)
		# A row whose hash is of another reading of the file: the row it is copied from is there.
		doc.db_set("content_hash", "another reading")
		self.assertEqual(copy().file_url, doc.file_url)
		# The row it is copied from is gone, and the name is another upload's, of the same size.
		frappe.db.sql("delete from `tabFile` where `file_url` = %s", (doc.file_url,))
		with open(path, "w") as out:
			out.write("my_essay")
		with self.assertRaises(OSError):
			copy()
		# Also when that one has its row.
		self.take_over(doc.file_url)
		with self.assertRaises(OSError) as raised:
			copy()
		self.assertNotIn(doc.file_url, str(raised.exception))
		self.assertEqual(self.read(path), "my_essay")
		# Gone before the hook's look, and between it and the insert.
		doc.content_hash = erased_files._digest(path)
		os.rename(path, path + ".away")
		with self.assertRaises(OSError) as raised:
			copy()
		self.assertNotIn(doc.file_url, str(raised.exception))
		os.rename(path + ".away", path)
		real = frappe.model.document.Document.db_insert

		def insert(document, *args, **kwargs):
			if document.doctype == "File":
				os.remove(path)
			return real(document, *args, **kwargs)

		with patch.object(frappe.model.document.Document, "db_insert", autospec=True, side_effect=insert), self.assertRaises(OSError) as raised:
			copy()
		self.assertNotIn(doc.file_url, str(raised.exception))

	def attach(self, url, doctype, name):
		"""As LMS attaches an editor's picture (lms.lms.utils.attach_file_to_doc): by the address alone."""
		doc = frappe.get_doc(
			{"doctype": "File", "file_url": url, "is_private": 1, "attached_to_doctype": doctype, "attached_to_name": name}
		)
		doc.flags.copy_from_existing_file = True
		return doc.insert(ignore_permissions=True)

	def test_a_copy_by_the_address_alone_is_attached(self):
		from lms.lms.utils import attach_file_to_doc

		doc, path = self.upload(content=f"picture {self.key}", private=1)
		before = sorted(os.listdir(os.path.dirname(path)))
		new = self.attach(doc.file_url, "LMS Course", self.course)
		self.assertEqual((new.file_url, new.content_hash), (doc.file_url, None))
		# A copy of such a row carries no hash either.
		self.assertEqual(new.create_attachment_copy("User", self.author, ignore_permissions=True).file_url, doc.file_url)
		# The contact form's own call, by the sender.
		frappe.set_user(self.learner)
		attach_file_to_doc(doc.file_url, "User", self.learner)
		frappe.set_user("Administrator")
		attached = {"file_url": doc.file_url, "attached_to_doctype": "User", "attached_to_name": self.learner}
		self.assertTrue(frappe.db.exists("File", attached))
		self.assertEqual((sorted(os.listdir(os.path.dirname(path))), self.read(path)), (before, f"picture {self.key}"))

	def test_a_copy_by_the_address_alone_without_its_source_is_refused(self):
		doc, path = self.upload(content=f"picture {self.key}", private=1)
		url = doc.file_url
		real = frappe.model.document.Document.db_insert

		def insert(document, *args, **kwargs):
			if document.doctype == "File":
				os.rename(path, path + ".away")
			return real(document, *args, **kwargs)

		# The file goes between the hook's look and the row.
		with patch.object(frappe.model.document.Document, "db_insert", autospec=True, side_effect=insert), self.assertRaises(OSError) as raised:
			self.attach(url, "LMS Course", self.course)
		self.assertNotIn(url, str(raised.exception))
		os.rename(path + ".away", path)
		# The source is gone and no row names what has the address now: nobody's attachment.
		frappe.db.sql("delete from `tabFile` where `file_url` = %s", (url,))
		with open(path, "w") as out:
			out.write("another's")
		with self.assertRaises(OSError) as raised:
			self.attach(url, "LMS Course", self.course)
		self.assertNotIn(url, str(raised.exception))
		self.assertFalse(frappe.db.exists("File", {"file_url": url}))
		self.assertEqual(self.read(path), "another's")
		# Another upload has the name, with its row: its private file the framework keeps from who may not read it.
		os.remove(path)
		theirs = self.file(os.path.basename(path), f"another's {self.key}")
		self.assertEqual(theirs.file_url, url)
		frappe.db.set_value("File", theirs.name, "owner", self.author)
		frappe.set_user(self.learner)
		with self.assertRaises(frappe.PermissionError):
			self.attach(url, "User", self.learner)
		# For who may read it the address is all there is to go by: attached, as by the framework alone.
		frappe.set_user("Administrator")
		self.assertEqual(self.attach(url, "LMS Course", self.course).file_url, url)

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
		# Nor when the row cannot tell which it is for: without the hash, with that of another reading, or a
		# thumbnail's.
		theirs = erased_files._digest(path)
		for values in ({"content_hash": None}, {"content_hash": "other"}, {"content_hash": theirs, "thumbnail_url": doc.file_url}):
			frappe.db.set_value("File", f"t-{self.key}", values)
			self.delete_recorded_files()
			self.assertEqual((self.read(path), self.read(aside)), ("another's", "my essay"))
		frappe.db.set_value("File", f"t-{self.key}", "thumbnail_url", None)
		# Nor when the name is a link, also to equal content.
		os.rename(path, path + ".other")
		self.created_files.append(path + ".other")
		os.symlink(path + ".other", path)
		self.assertFalse(erased_files._put_back(aside, path))
		self.assertFalse(erased_files._are_all_for(doc.file_url, path))
		self.delete_recorded_files()
		self.assertEqual((os.path.islink(path), self.read(aside), len(self.rows(sub))), (True, "my essay", 1))
		os.rename(path + ".other", path)
		# Every row is for the file that has the name: the one aside goes.
		self.delete_recorded_files()
		self.assertEqual((self.read(path), os.path.lexists(aside), self.rows(sub)), ("another's", False, []))

	def test_a_file_aside_that_is_not_the_erased_one_is_not_deleted(self):
		_doc, path = self.upload()
		sub = self.subject()
		self.erase(sub)
		aside = self.aside(sub, path)
		os.rename(path, aside)
		change_time(aside)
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

	def test_what_is_aside_and_is_no_file_is_left_alone(self):
		_doc, path = self.upload()
		sub = self.subject()
		self.erase(sub)
		aside = self.aside(sub, path)
		self.created_files.append(aside)
		for make in (lambda: os.symlink(path, aside), lambda: os.mkfifo(aside), lambda: os.mkdir(aside)):
			make()
			self.assertIsNone(erased_files._digest(aside))
			self.delete_recorded_files()
			self.assertEqual((os.path.lexists(aside), self.read(path), len(self.rows(sub))), (True, "my essay", 1))
			os.rmdir(aside) if os.path.isdir(aside) and not os.path.islink(aside) else os.unlink(aside)
		# A folder under the name of the one aside.
		os.rename(path, aside)
		os.mkdir(path)
		back = erased_files._put_back(aside, path)
		os.rmdir(path)
		self.assertEqual((back, self.read(aside)), (False, "my essay"))

	def test_an_upload_that_cannot_be_written_again_takes_no_file_along(self):
		doc, path = self.upload()
		content = b"my essay"
		with open(path, "w") as out:
			out.write("another's")
		frappe.db.sql("delete from `tabFile` where `name` = %s", (doc.name,))
		no = OSError(28, "no")
		for fails in (
			{"_is_given": {"return_value": False}, "_write": {"side_effect": no}},
			{"_is_given": {"return_value": False}, "_digest": {"side_effect": no}},
			{"_is_given": {"side_effect": no}},
		):
			new = frappe.get_doc({"doctype": "File", "file_name": "new.txt", "file_url": doc.file_url, "content_hash": doc.content_hash})
			new._content = content
			new.flags.update({"new_file": True, "original_content": content})
			with patch.multiple(erased_files, **{name: Mock(**how) for name, how in fails.items()}), self.assertRaises(OSError):
				erased_files.remember_uploaded_file(new)
			new.on_rollback()
			self.assertEqual(self.read(path), "another's")

	def test_equal_content_of_another_upload_stays_after_a_rollback(self):
		doc, path = self.upload()
		new = frappe.get_doc({"doctype": "File", "file_name": "new.txt", "file_url": doc.file_url, "content_hash": doc.content_hash})
		new._content = b"my essay"
		new.flags.update({"new_file": True, "in_insert": True, "uploaded_file_seen": (0, 0, 0, 0)})
		frappe.db.sql("delete from `tabFile` where `name` = %s", (doc.name,))
		erased_files.keep_uploaded_file(new)
		new.on_rollback()
		self.assertEqual((new.file_url, self.read(path)), (doc.file_url, "my essay"))

	def test_a_file_exchanged_while_it_is_judged_is_not_taken(self):
		doc, path = self.upload()
		real = erased_files._is_given

		def given(new, at):
			answer = real(new, at)
			os.rename(path, path + ".away")
			with open(path, "w") as out:
				out.write("another's")
			return answer

		self.created_files.append(path + ".away")
		with patch.object(erased_files, "_is_given", side_effect=given):
			new = self.file(f"new-{self.key}.txt", "my essay", private=0)
		self.assertNotEqual(new.file_url, doc.file_url)
		self.assertEqual((self.read(path), self.read(new.get_full_path())), ("another's", "my essay"))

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
		self.assertTrue(all(row.first_failure and row.first_failure == row.last_failure for row in self.rows(sub)))
		self.assertEqual(len(self.rows(sub)), 1)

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
		self.assertEqual([row.mark for row in self.rows(sub)], [erased_files.LINK])
		self.delete_recorded_files()
		self.assertTrue(os.path.exists(path))
		self.assertTrue(os.path.islink(link))

	def test_a_link_is_not_touched_and_counted_until_it_is_gone(self):
		folder = os.path.realpath(frappe.get_site_path("public", "files"))
		outside = tempfile.mkdtemp()
		self.addCleanup(shutil.rmtree, outside, ignore_errors=True)
		target = os.path.join(outside, "theirs.txt")
		with open(target, "w") as out:
			out.write("theirs")
		names = [f"link-{self.key}.txt", f"nowhere-{self.key}.txt", f"loop-{self.key}.txt", f"folder-{self.key}"]
		links = [os.path.join(folder, name) for name in names]
		for link, to in zip(links, (target, "/nowhere", names[2], outside), strict=True):
			os.symlink(to, link)
			self.addCleanup(lambda link=link: os.path.lexists(link) and os.unlink(link))
		sub = self.subject()
		for name in (*names[:3], f"{names[3]}/theirs.txt", f"{names[2]}/none.txt"):
			erased_files.record(f"/files/{name}", sub)
		# A File row that names a link does not settle it.
		self.take_over(f"/files/{names[0]}")
		for _run in range(2):
			self.assertEqual({row.mark for row in self.rows(sub)}, {erased_files.LINK})
			self.assertEqual((len(self.rows(sub)), erased_files.left(sub)), (5, 5))
			self.delete_recorded_files()
		self.assertTrue(os.path.exists(target) and all(os.path.islink(link) for link in links))
		# The disk behind the folder's link is away: what was on it is not gone.
		os.rename(outside, outside + ".away")
		self.delete_recorded_files()
		self.assertEqual((len(self.rows(sub)), erased_files.left(sub)), (5, 5))
		os.rename(outside + ".away", outside)
		self.assertTrue(os.path.exists(target))
		# The links are gone, but for the loop (two records); in the place of one there is a file: never deleted for this mark.
		for link in (*links[:2], links[3]):
			os.unlink(link)
		with open(links[0], "w") as out:
			out.write("theirs")
		self.addCleanup(os.remove, links[0])
		self.assertEqual(erased_files.left(sub), 2)
		self.delete_recorded_files()
		self.assertEqual((self.read(links[0]), len(self.rows(sub))), ("theirs", 2))
		for mark in ("", erased_files.LINK, "::", "6", "x:1:y"):
			self.assertFalse(erased_files._is_marked(links[0], mark), mark)

	def test_an_address_with_another_spelling_finds_the_files_rows(self):
		doc, path = self.upload()
		sub = self.subject()
		# "none/.." may be another folder behind a link: nothing.
		for url in (f"/files/none/../{os.path.basename(path)}", "/files/..", "/files/", "/files/."):
			erased_files.record(url, sub)
		self.assertEqual(self.rows(sub), [])
		for url in (doc.file_url.replace("/files/", "/files//"), doc.file_url.replace("/files/", "/files/./")):
			erased_files.record(url, sub)
		self.assertEqual({erased_files._decoded(row.file) for row in self.rows(sub)}, {doc.file_url})
		self.delete_recorded_files()
		self.assertEqual((os.path.exists(path), self.rows(sub)), (True, []))

	def test_a_file_that_moves_while_it_is_looked_for_is_counted(self):
		_doc, path = self.upload()
		sub = self.subject()
		self.erase(sub)
		aside = self.aside(sub, path)
		for first, then in ((path, aside), (aside, path)):
			real, moved = os.lstat, []

			def lstat(name, *args, first=first, then=then, real=real, moved=moved, **kwargs):
				try:
					return real(name, *args, **kwargs)
				finally:
					if name == path and not moved:
						moved.append(1)
						os.rename(first, then)

			with patch("sopho_lms.erased_files.os.lstat", side_effect=lstat):
				self.assertEqual(erased_files.left(sub), 1)

	def test_a_file_whose_name_became_a_link_stays_recorded(self):
		_doc, path = self.upload()
		sub = self.subject()
		self.erase(sub)
		os.rename(path, path + ".moved")
		self.created_files.append(path + ".moved")
		os.symlink(path + ".moved", path)
		self.delete_recorded_files()
		self.assertEqual((erased_files.left(sub), os.path.islink(path)), (1, True))
		os.unlink(path)
		os.rename(path + ".moved", path)
		self.delete_recorded_files()
		self.assertEqual((os.path.exists(path), self.rows(sub)), (False, []))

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

	def test_no_log_or_answer_names_a_file_that_cannot_be_looked_at(self):
		doc, path = self.upload(f"{self.email}.txt")
		self.erase(self.subject())
		real = os.lstat

		def lstat(name, *args, **kwargs):
			if os.fspath(name) == path:
				raise PermissionError(13, "no", path)
			return real(name, *args, **kwargs)

		with patch("sopho_lms.erased_files.os.lstat", side_effect=lstat):
			with patch.object(frappe, "log_error", wraps=frappe.log_error) as logged:
				card = factory.info()
				self.delete_recorded_files()
				self.assertIsNone(commands._files_left(None))
			self.assertEqual((card["erasedFiles"], card["privacyProblems"]), (None, None))
			self.assertGreaterEqual(logged.call_count, 3)
			messages = [call.kwargs["message"] for call in logged.call_args_list]
			self.assertTrue(all(message.splitlines()[0] == "PermissionError 13" for message in messages), messages)
			self.assertNotIn(self.email, str(logged.call_args_list))
			# The card's parts say where they failed: frames alone, no source lines.
			(card_log,) = [message for message in messages if "erased_files.py" in message and ", card\n" in message]
			self.assertRegex(card_log, r"erased_files\.py:\d+, _is_on_disk\n")
			self.assertNotIn("return ", card_log)
			# The daily clean-up of the payment archive: the framework logs a failed job's traceback.
			with (
				patch.object(privacy, "_has_table", return_value=True),
				patch.object(privacy, "payment_retention_years", return_value=0),
				patch.object(privacy, "_delete_rows", side_effect=lambda _doctype, _names, _counts, files: files.add("a-file")),
				patch.object(privacy, "_delete_file", side_effect=lambda _name: erased_files.record(doc.file_url)),
				patch.object(frappe.db, "sql_list", return_value=["a-payment"]),
			):
				text = failed_job(privacy.expire_archived_payments)
			self.assertIn("PermissionError 13", text)
			self.assertNotIn(self.email, text)
		self.assertFalse(frappe.get_all("Error Log", {"error": ("like", f"%{self.email}%")}))

	def test_the_files_go_after_everything_that_cannot_be_repeated(self):
		ran = []

		def purge(what):
			def run(*_args, strict=False):
				# strict: in the erasure's transaction, before its commit.
				if not strict:
					ran.append(what)
				return 0

			return run

		with (
			patch.object(privacy, "purge_site_queues", side_effect=purge("queues")),
			patch.object(privacy, "purge_job_records", side_effect=purge("jobs")),
			patch.object(privacy, "drop_search_indexes", side_effect=lambda: ran.append("indexes")),
			patch.object(erased_files, "_unrecorded", side_effect=lambda: ran.append("files") or []),
			patch.object(erased_files, "_end_transaction"),
		):
			for user in (self.learner, self.author):
				self.upload(f"theirs-{frappe.generate_hash(length=8)}.txt")
				self.erase(self.subject(user))
			erased_files.delete_after_commit()
			frappe.db.after_commit.run()
		self.assertEqual(ran, ["queues", "jobs", "queues", "jobs", "indexes", "files"])

	def test_the_deletion_is_put_behind_every_other_callback(self):
		from frappe.utils import CallbackManager

		self.assertTrue(
			hasattr(frappe.db.after_commit, "_functions"),
			"frappe.utils.CallbackManager has no _functions any more: erased_files.run_last, which every erasure runs, "
			"needs another way to put a callback last (lms_compat.FRAPPE_INTERNALS)",
		)
		queue, ran = CallbackManager(), []

		def last():
			ran.append("last")

		with patch.object(frappe.db, "after_commit", queue):
			queue.add(lambda: ran.append("first"))
			erased_files.run_last(last)
			queue.add(lambda: ran.append("second"))
			erased_files.run_last(last)
		queue.run()
		self.assertEqual(ran, ["first", "second", "last"])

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

		def ran(hours):
			frappe.db.set_value("Scheduled Job Type", job, "last_execution", frappe.utils.add_to_date(frappe.utils.now_datetime(), hours=-hours))

		# The first run after the suspension is under way.
		ran(0)
		self.assertEqual(erased_files.check(), [])
		ran(5)
		self.assertEqual(erased_files.check(), [])
		ran(7)
		self.assertEqual(len(erased_files.check()), 1)
		# It did try.
		frappe.db.sql(
			f"update `tab{erased_files.ERASED_FILE}` set `first_failure` = %s, `last_failure` = %s where `subject` = %s",
			(*[frappe.utils.now_datetime()] * 2, sub),
		)
		self.assertEqual(erased_files.check(), [])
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
		# Whole seconds, and microseconds.
		for times in (whole, (found.st_atime_ns, found.st_mtime_ns // 1000 * 1000)):
			for content, same in (("my essay", True), ("my_essay", False)):  # The same length.
				with open(path, "w") as out:
					out.write(content)
				os.utime(path, ns=times)
				exact = times[1] == found.st_mtime_ns and times != whole
				self.assertEqual(erased_files._is_marked(path, row.mark), same or exact)
				self.assertFalse(erased_files._is_marked(path, row.mark.rpartition(":")[0] + ":") and not exact)
		with open(path, "w") as out:
			out.write("my essay")
		os.utime(path, ns=(found.st_atime_ns, found.st_mtime_ns + 10**9))
		self.assertFalse(erased_files._is_marked(path, row.mark))

	def test_the_mark_is_of_the_disk_not_of_the_row(self):
		doc, path = self.upload()
		frappe.db.set_value("File", doc.name, "content_hash", "another reading")
		sub = self.subject()
		self.erase(sub)
		(row,) = self.rows(sub)
		self.assertEqual(row.mark.rpartition(":")[2], erased_files._digest(path))
		frappe.db.delete(erased_files.ERASED_FILE, {"subject": sub})
		with patch.object(erased_files, "_digest", side_effect=PermissionError(13, "no", path)):
			erased_files.record(doc.file_url, sub)
		(row,) = self.rows(sub)
		self.assertTrue(row.mark.endswith(":"))

	def test_putting_back_ends(self):
		_doc, path = self.upload()
		aside = path + ".aside"
		os.rename(path, aside)
		self.created_files.append(aside)
		os.symlink("/nowhere", path)
		self.assertFalse(erased_files._put_back(aside, path))
		self.assertTrue(os.path.islink(path) and os.path.exists(aside))
		os.unlink(path)
		before = erased_files._identity(aside)
		# Aside and back it is the same file.
		self.assertTrue(erased_files._put_back(aside, path))
		self.assertEqual(erased_files._identity(path), before)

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


class TestUploads(PrivacyFixtures):
	"""File.insert as the framework does it: with the hooks of erased_files as without them."""

	def jpeg(self):
		from PIL import Image

		out = io.BytesIO()
		image = Image.frombytes("RGB", (10, 8), self.key.encode() * 30)
		exif = image.getexif()
		exif[0x010E] = self.key
		image.save(out, "JPEG", exif=exif)
		return out.getvalue()

	@contextlib.contextmanager
	def without_hooks(self):
		with patch.object(erased_files, "remember_uploaded_file"), patch.object(erased_files, "keep_uploaded_file"):
			yield

	def attached(self, name, content, private):
		"""What attachments of one address to three documents give: (which address each has, how many files were made)."""
		folder = frappe.get_site_path("private" if private else "public", "files")
		url = f"/{'private/' if private else ''}files/{name}"
		with open(os.path.join(folder, name), "wb") as out:
			out.write(content)
		self.created_files.append(os.path.join(folder, name))
		before = set(os.listdir(folder))
		# All empty files have one hash.
		frappe.db.delete("File", {"content_hash": hashlib.md5(b"", usedforsecurity=False).hexdigest()})
		docs = [
			frappe.get_doc(
				{"doctype": "File", "file_url": url, "is_private": private, "attached_to_doctype": doctype, "attached_to_name": to}
			).insert(ignore_permissions=True)
			for doctype, to in (("LMS Course", self.course), ("User", self.learner), ("User", self.author))
		]
		made = sorted(set(os.listdir(folder)) - before)
		self.created_files += [os.path.join(folder, new) for new in made]
		with open(os.path.join(folder, name), "rb") as data:
			self.assertEqual(data.read(), content)
		self.assertTrue(all(doc.file_url == frappe.db.get_value("File", doc.name, "file_url") for doc in docs))
		return [doc.file_url == url for doc in docs], len(made)

	def test_an_attachment_by_its_address_is_what_the_framework_makes_it(self):
		frappe.db.set_single_value("System Settings", "strip_exif_metadata_from_uploaded_images", 1)
		contents = {
			"bom.csv": "\ufeffname;mark\n{key};5\n".encode(),
			"cp1251.csv": "имя;оценка\n{key};5\n".encode("cp1251"),
			"exif.jpg": None,
			"plain.txt": b"{key}",
			"empty.txt": b"",
		}
		for private in (0, 1):
			for name, text in contents.items():
				with self.subTest(name, private=private):
					found = []
					for hooks in (False, True):
						key = frappe.generate_hash(length=8)
						self.key = key
						content = text.replace(b"{key}", key.encode()) if text is not None else self.jpeg()
						with contextlib.nullcontext() if hooks else self.without_hooks():
							found.append(self.attached(f"{key}-{name}", content, private))
					self.assertEqual(found[1], found[0])

	def edited(self, key) -> list:
		"""What a rename, a change to private and back and saves of a File whose file is gone come to."""
		doc = self.file(f"{key}.txt", key, private=0)
		seen = []

		def look(step):
			path = privacy._file_path(doc.file_url)
			self.created_files.append(path)
			seen.append((step, doc.file_url.replace(key, ""), doc.file_name.replace(key, ""), os.path.exists(path)))

		doc = frappe.get_doc("File", doc.name)
		doc.file_name = f"renamed-{key}.txt"
		doc.save()
		look("file_name")
		doc = frappe.get_doc("File", frappe.rename_doc("File", doc.name, f"r-{key}", force=True))
		look("name")
		for private in (1, 0):
			doc.is_private = private
			doc.save()
			look(private)
		os.remove(privacy._file_path(doc.file_url))
		for ignore in (False, True):
			doc = frappe.get_doc("File", doc.name)
			doc.flags.ignore_validate = ignore
			try:
				doc.save()
				seen.append("saved")
			except OSError:
				seen.append("refused")
		return seen

	def test_an_edit_is_the_frameworks_alone(self):
		"""The hooks take part in an insert only."""
		found = []
		for hooks in (False, True):
			with contextlib.nullcontext() if hooks else self.without_hooks():
				found.append(self.edited(frappe.generate_hash(length=8)))
		self.assertEqual(found[1], found[0])
		self.assertEqual(found[1][-2:], ["refused", "saved"])

	def test_an_ordinary_upload_does_not_read_its_file_again(self):
		content = os.urandom(3 * 1024 * 1024)
		with patch.object(erased_files, "_digest", wraps=erased_files._digest) as digest, patch.object(erased_files, "_write") as write:
			first = self.file(f"large-{self.key}.bin", content)
			digest.assert_not_called()
			# One that takes over an address: once.
			second = self.file(f"again-{self.key}.bin", content)
		self.assertEqual(second.file_url, first.file_url)
		digest.assert_called_once()
		write.assert_not_called()

	def test_an_empty_upload_is_written_again_too(self):
		real = frappe.model.document.Document.db_insert

		def insert(document, *args, **kwargs):
			if document.doctype == "File":
				os.remove(document.get_full_path())
			return real(document, *args, **kwargs)

		doc = self.file(f"empty-{self.key}.txt", "x")
		path = doc.get_full_path()
		os.truncate(path, 0)
		doc.db_set("content_hash", None)
		with patch.object(frappe.model.document.Document, "db_insert", autospec=True, side_effect=insert):
			new = frappe.get_doc({"doctype": "File", "file_url": doc.file_url, "is_private": 1}).insert()
		self.assertEqual((new.file_url, os.path.getsize(path)), (doc.file_url, 0))

	def test_an_error_of_the_hook_names_no_file(self):
		doc = self.file(f"{self.email}.txt", "x")
		doc.flags.in_insert = True
		doc._content = b"y"
		with patch.object(erased_files, "_digest", side_effect=PermissionError(13, "no", doc.get_full_path())), self.assertRaises(PermissionError) as raised:
			erased_files.keep_uploaded_file(doc)
		self.assertEqual((raised.exception.errno, raised.exception.filename), (errno.EACCES, None))
		self.assertNotIn(self.email, str(raised.exception))
		self.assertTrue(raised.exception.__suppress_context__)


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
			{"links": 1, "special": 1, "vanished": 1, "missing": 0, "changed": 0, "unclear": 0, "erased": 0},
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
		change_time(path)
		self.assertEqual(skipped(), (0, 1, False, False))

	def test_files_that_only_their_rows_know_are_counted_once(self):
		before, _target = self.export()
		folder = self.folder()
		base = f"/private/files/{os.path.basename(folder)}"
		os.symlink("/nowhere", os.path.join(folder, "link.txt"))
		os.symlink("/etc", os.path.join(folder, "etc"))
		self.write(folder, "there.txt")
		self.write(folder, "early.txt")
		os.symlink("/nowhere", os.path.join(folder, "brief.txt"))
		os.symlink("/nowhere", os.path.join(folder, "brief"))
		os.mkdir(os.path.join(folder, "a-folder.txt"))
		aside = self.write(folder, "aside.txt")
		erased_files.record(f"{base}/aside.txt")
		(name,) = frappe.db.sql_list(
			f"select `name` from `tab{erased_files.ERASED_FILE}` where `file` = %s", (erased_files._encoded(f"{base}/aside.txt"),)
		)
		os.rename(aside, erased_files._aside(aside, name))
		urls = [
			f"{base}/gone.txt", f"{base}/gone.txt", f"{base}/./gone.txt", f"{base}//gone.txt", f"{base}/no/such.txt", f"{base}/a-folder.txt", f"{base}/late/x.txt",  # Four files.
			*(f"{base}/{name}" for name in ("brief.txt", "brief/1.txt", "brief/2.txt", "link.txt", "etc/none", "there.txt", "early.txt", "aside.txt")),
			"/files/../x", "/assets/lms/x.png", "https://example.com/files/x.png", "", None,
		]
		for number, url in enumerate(urls):
			frappe.db.sql("insert into `tabFile` (`name`, `file_url`) values (%s, %s)", (f"m-{self.key}-{number}", url))
		frappe.db.sql("insert into `tabFile` (`name`, `file_url`, `is_folder`) values (%s, %s, 1)", (f"m-{self.key}-f", f"{base}/folder"))
		real = privacy._company_doctypes

		def meanwhile():
			os.remove(os.path.join(folder, "early.txt"))
			return real()

		real_missing = erased_files.missing

		def missing(urls):
			# Counted among the links by the copy, gone when the rows are looked at; and one that came since.
			os.unlink(os.path.join(folder, "brief.txt"))
			os.unlink(os.path.join(folder, "brief"))
			os.symlink("/nowhere", os.path.join(folder, "late"))
			return real_missing(urls)

		with patch.object(privacy, "_company_doctypes", side_effect=meanwhile), patch.object(erased_files, "missing", side_effect=missing):
			report, _target = self.export()
		self.assertEqual(
			{key: report["skipped"][key] - before["skipped"][key] for key in report["skipped"]},
			{"links": 4, "special": 0, "vanished": 1, "missing": 4, "changed": 0, "unclear": 1, "erased": 0},
		)
		self.assertIs(report["complete"], False)
		self.assertNotIn("gone", json.dumps(report))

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
