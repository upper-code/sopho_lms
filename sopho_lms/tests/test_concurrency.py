# SPDX-FileCopyrightText: Frappe Technologies Pvt. Ltd. and contributors
# SPDX-FileCopyrightText: 2026 Egor Surov
# SPDX-License-Identifier: AGPL-3.0-or-later
#
# The way the races run their threads (Race.race and the like: a connection each, a barrier, the errors
# collected) is adapted from the tests of Frappe LMS (lms/tests/test_locked_reads.py, branch
# version-16; AGPL-3.0-or-later by its package.json). Modified in 2026: an order of the locks, answers per
# thread, this app's calls. See THIRD-PARTY-NOTICES.md.

"""Two score requests for one member and placement on their own connections (MariaDB, REPEATABLE
READ), as two connector requests arriving together (connector.record_result). The workers commit, so this class makes its own
fixtures, commits them, and deletes them in tearDown -- run it on a disposable test site."""

import os
import threading
from unittest.mock import patch

import frappe
from frappe.realtime import clear_realtime_log
from frappe.tests import IntegrationTestCase

from sopho_lms import connector, erased_files, overrides, privacy
from sopho_lms.tests.network import NoNetwork

TIMEOUT = 60
HOLD_SECONDS = 1.5


def _discard_after_commit():
	# Dropping the flush callback also leaves its pending events on this connection.
	frappe.db.after_commit.reset()
	clear_realtime_log()


def sent(given, timestamp):
	return {
		"score_given": given,
		"score_maximum": 100,
		"activity_progress": "Completed",
		"grading_progress": "FullyGraded",
		"timestamp": timestamp,
	}


class Race(NoNetwork, IntegrationTestCase):
	"""race(): two record_result calls on their own connections. No tests of its own."""

	def race(self, first, second, placements=None, operation=None) -> tuple[dict, dict]:
		"""`first` takes the member's lock and holds it, uncommitted, while `second` -- whose
		snapshot was taken before -- waits for it. Returns both answers. placements: the
		placement of each (default self.placement for both)."""
		first_placement, second_placement = placements or (self.placement, self.placement)
		site = frappe.local.site
		both_read = threading.Barrier(2)
		first_holds_lock = threading.Event()
		answers, errors = {}, []

		def run(label, score):
			try:
				frappe.init(site=site)
				frappe.connect()
				try:
					frappe.set_user("Administrator")
					# The snapshot of each transaction predates the other's commit.
					frappe.db.sql("select name from `tabSopho External Result` limit 1")
					both_read.wait(timeout=TIMEOUT)
					if label == "second":
						first_holds_lock.wait(timeout=TIMEOUT)
					placement = first_placement if label == "first" else second_placement
					if operation:
						answers[label] = operation(score)
					else:
						answers[label] = connector.record_result(placement, self.member, score, source="Test")
					if label == "first":
						first_holds_lock.set()
						threading.Event().wait(HOLD_SECONDS)
					frappe.db.commit()  # nosemgrep
				except Exception as e:
					frappe.db.rollback()
					errors.append((label, e))
					first_holds_lock.set()
				finally:
					frappe.destroy()
			except Exception as e:
				errors.append((label, e))
				both_read.abort()

		threads = [threading.Thread(target=run, args=args) for args in (("first", first), ("second", second))]
		for thread in threads:
			thread.start()
		for thread in threads:
			thread.join(timeout=TIMEOUT)
			self.assertFalse(thread.is_alive(), "a worker did not finish")
		self.assertEqual(errors, [])
		frappe.db.rollback()
		return answers["first"], answers["second"]

class TestConcurrentScores(Race):
	def setUp(self):
		super().setUp()
		frappe.set_user("Administrator")
		key = frappe.generate_hash(length=6)
		self.member = f"sopho-race-{key}@example.com"
		frappe.get_doc(
			{"doctype": "User", "email": self.member, "first_name": "Race", "send_welcome_email": 0, "user_type": "Website User"}
		).insert(ignore_permissions=True)
		placement = frappe.get_doc(
			{"doctype": "Sopho Placement", "title": f"race {key}", "active": 0, "required": 1, "pass_percent": 60}
		)
		placement.insert(ignore_permissions=True)
		self.placement = placement.name
		frappe.db.commit()  # nosemgrep: the workers below run on other connections

	def tearDown(self):
		frappe.db.rollback()
		frappe.db.delete("Sopho External Result", {"placement": self.placement})
		frappe.delete_doc("Sopho Placement", self.placement, force=True, ignore_permissions=True)
		subject = frappe.db.get_value("Sopho Subject", {"user": self.member}, "name")
		frappe.delete_doc("User", self.member, force=True, ignore_permissions=True)
		if subject:
			# The delete retires the subject (privacy.py); a test's own one goes.
			frappe.db.delete("Sopho Subject", {"name": subject})
		frappe.db.commit()  # nosemgrep
		super().tearDown()

	def rows(self):
		return frappe.get_all(
			"Sopho External Result",
			filters={"placement": self.placement, "member": self.member},
			fields=["score_given", "applied", "passed"],
			order_by="score_timestamp asc",
		)

	def test_an_older_score_waiting_on_the_lock_sees_the_newer_one(self):
		"""T2 (30, fail) arrives first and holds the lock; T1 (90, pass) waits, then must see
		T2 and be stale -- with plain reads it saw its old snapshot and was applied too."""
		first, second = self.race(sent(30, "2026-12-04T10:00:02Z"), sent(90, "2026-12-04T10:00:01Z"))
		self.assertEqual(first["status"], "accepted")
		self.assertEqual((second["status"], second["applied"], second["passed"]), ("stale", False, True))
		self.assertEqual(
			[(row.score_given, row.applied, row.passed) for row in self.rows()],
			[(90.0, 0, 1), (30.0, 1, 0)],
		)

	def test_a_twin_waiting_on_the_lock_is_a_duplicate(self):
		first, second = self.race(sent(80, "2026-12-04T10:00:00Z"), sent(80, "2026-12-04T10:00:00.000Z"))
		self.assertEqual(first["status"], "accepted")
		self.assertEqual(second["status"], "duplicate")
		self.assertEqual(len(self.rows()), 1)


class TestConcurrentScoresOfOneLesson(Race):
	"""Two required placements of one lesson, passed by two results that arrive together: the
	second sees the first's pass (a locking read after the member's lock) and completes the
	lesson -- with a plain read it answered from its older snapshot, "other_sopho_pending", and
	the lesson stayed open with both exams passed. Real LMS fixtures, committed and removed."""

	def setUp(self):
		from lms.lms.test_helpers import BaseTestUtils as lms

		super().setUp()
		frappe.set_user("Administrator")
		key = frappe.generate_hash(length=6)
		self.author = lms._create_user(f"sopho-race-author-{key}@example.com", "Author", "R", ["Course Creator"]).name
		self.member = lms._create_user(f"sopho-race-member-{key}@example.com", "Member", "R", ["LMS Student"]).name
		self.course = lms._create_course(title=f"Sopho race {key}", instructor=self.author).name
		self.chapter = lms._create_chapter(f"Race chapter {key}", self.course).name
		lms._create_chapter_reference(self.course, self.chapter)
		self.lesson = lms._create_lesson(f"Race lesson {key}", self.chapter, self.course).name
		lms._create_lesson_reference(self.chapter, self.lesson)
		lms._create_enrollment(self.member, self.course)
		self.placements = []
		for title in ("one", "two"):
			doc = frappe.get_doc(
				{"doctype": "Sopho Placement", "title": f"race {title} {key}", "lesson": self.lesson, "required": 1, "active": 1, "pass_percent": 60}
			)
			doc.insert(ignore_permissions=True)
			self.placements.append(doc.name)
		self.placement = self.placements[0]
		self.extra_courses = []
		# Another course with a lesson, for a placement pointed there.
		self.course2 = lms._create_course(title=f"Sopho race other {key}", instructor=self.author).name
		self.chapter2 = lms._create_chapter(f"Race other chapter {key}", self.course2).name
		self.lesson2 = lms._create_lesson(f"Race other lesson {key}", self.chapter2, self.course2).name
		frappe.db.commit()  # nosemgrep: the workers below run on other connections

	def tearDown(self):
		frappe.db.rollback()
		frappe.db.delete("Sopho External Result", {"member": self.member})
		frappe.db.delete("Sopho Completion Mark", {"member": self.member})
		frappe.db.delete("Sopho Placement", {"name": ("in", self.placements)})
		frappe.db.delete("LMS Course Progress", {"member": self.member})
		frappe.db.delete("LMS Enrollment", {"member": self.member})
		frappe.db.delete("Lesson Reference", {"parent": ("in", (self.chapter, self.chapter2))})
		frappe.db.delete("Chapter Reference", {"parent": self.course})
		frappe.db.delete("Course Lesson", {"name": ("in", (self.lesson, self.lesson2))})
		frappe.db.delete("Course Chapter", {"name": ("in", (self.chapter, self.chapter2))})
		courses = (self.course, self.course2, *self.extra_courses)
		frappe.db.delete("Sopho Course Key", {"course": ("in", courses)})
		frappe.db.delete("Course Instructor", {"parent": ("in", courses)})
		frappe.db.delete("LMS Course", {"name": ("in", courses)})
		frappe.db.delete("Sopho Subject", {"user": ("in", (self.member, self.author))})
		for user in (self.member, self.author):
			frappe.db.delete("Has Role", {"parent": user})
			frappe.db.delete("User", {"name": user})
		frappe.db.commit()  # nosemgrep
		super().tearDown()

	def _package(self):
		from lms.lms.test_helpers import BaseTestUtils as lms

		frappe.db.delete("Sopho Placement", {"name": ("in", self.placements)})
		lms._create_chapter_reference(self.course, self.chapter2, idx=2)
		frappe.db.set_value("Course Chapter", self.chapter2, "course", self.course)
		frappe.db.set_value("Course Lesson", self.lesson2, "course", self.course)
		lms._create_lesson_reference(self.chapter2, self.lesson2)
		frappe.db.set_value("Course Chapter", self.chapter, "is_scorm_package", 1)
		frappe.db.commit()  # nosemgrep

	def _player(self, details):
		frappe.set_user(self.member)
		return overrides.save_progress(self.lesson, self.course, details)

	def test_scorm_http(self):
		import json

		from frappe.sessions import hash_sid

		from sopho_lms import lms_compat
		from sopho_lms.tests.test_cross_site import call, drop_session, make_session

		self._package()
		sid = make_session(self.member)
		self.addCleanup(drop_session, sid)
		token = frappe.cache.hget("session", hash_sid(sid)).csrf_token

		def post(endpoint, **args):
			method = ".".join(lms_compat.USED[endpoint])
			answer = call(
				"POST", f"/api/method/{method}", "same-origin", sid=sid,
				data=json.dumps({"course": self.course, **args}),
				headers={"Content-Type": "application/json", "X-Frappe-CSRF-Token": token},
			)
			self.assertEqual(answer["status"], 200, answer["body"][:300])
			return json.loads(answer["body"])["message"]

		self.assertTrue(post("mark_lesson_progress", chapter_number=1, lesson_number=1))
		self.assertEqual(post("save_progress", lesson=self.lesson, scorm_details={"scorm_content": "http"}), 50)
		frappe.db.rollback()
		self.assertEqual(frappe.db.get_value("LMS Course Progress", {"lesson": self.lesson}, "scorm_content"), "http")
		frappe.db.delete("LMS Course Progress", {"member": self.member})
		frappe.db.commit()  # nosemgrep
		self.assertEqual(post("save_progress", lesson=self.lesson), 50)
		frappe.db.rollback()
		self.assertEqual(frappe.db.get_value("LMS Course Progress", {"lesson": self.lesson}, "status"), "Complete")

	def test_scorm_package_replacement(self):
		from pathlib import Path
		from tempfile import TemporaryDirectory

		from sopho_lms import lms_compat
		from sopho_lms.tests.test_cross_site import call

		self._package()
		self._player({"scorm_content": "resume-after-replacement"})
		frappe.db.commit()  # nosemgrep
		self._player({"is_complete": True})
		frappe.db.commit()  # nosemgrep
		root = Path(frappe.get_site_path("private", "scorm", self.course))
		root.mkdir(parents=True, exist_ok=True)
		for version in ("original", "replacement"):
			with TemporaryDirectory(dir=root) as folder:
				base = f"/scorm/{self.course}/{Path(folder).name}"
				frappe.db.set_value("Course Chapter", self.chapter, "scorm_package_path", base)
				frappe.db.commit()  # nosemgrep
				(Path(folder) / "index.html").write_text(f"<html><body>{version}</body></html>")
				(Path(folder) / "asset.js").write_text("void 0")
				url = lms_compat.get("scorm_play_url")(base + "/index.html", self.lesson)
				for path in (url, url.removesuffix("index.html") + "asset.js"):
					answer = call("GET", path, "cross-site", headers={"Accept": "*/*"})
					self.assertEqual(answer["status"], 200)
					headers = answer["headers"]
					self.assertEqual(headers["Referrer-Policy"], "no-referrer")
					self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
					self.assertEqual(
						headers["Content-Security-Policy"],
						"sandbox allow-scripts allow-forms allow-popups allow-popups-to-escape-sandbox "
						"allow-modals allow-downloads allow-pointer-lock allow-presentation",
					)
					if path == url:
						self.assertEqual(headers["Cache-Control"], "private, no-store")
						self.assertIn(version, answer["body"])
						self.assertIn("resume-after-replacement", answer["body"])
						self.assertIn("passed", answer["body"])
		frappe.set_user("Administrator")

	def test_scorm_privacy(self):
		self._package()
		self._player({"scorm_content": "saved-state"})
		frappe.db.commit()  # nosemgrep
		frappe.set_user("Administrator")
		sub = privacy.ensure_subject(self.member)
		rows = privacy.export_subject(sub)["data"]["LMS Course Progress"]
		self.assertEqual(rows[0]["scorm_content"], "saved-state")
		frappe.db.commit()  # nosemgrep

		def erase_or_resume(erase):
			if erase:
				return privacy.erase_subject(sub)["status"]
			try:
				self._player({"scorm_content": "late-save"})
			except frappe.PermissionError:
				return "refused"
			return "accepted"

		self.assertEqual(self.race(True, False, operation=erase_or_resume), ("erased", "refused"))
		self.assertFalse(frappe.db.exists("LMS Course Progress", {"lesson": self.lesson}))
		frappe.db.delete("Sopho Subject", {"name": sub})
		frappe.db.commit()  # nosemgrep

	def test_scorm_access(self):
		self._package()
		details = {"scorm_content": "blocked"}
		frappe.set_user(self.author)
		self.assertEqual(overrides.save_progress(self.lesson, self.course, details), 0)
		frappe.set_user("Administrator")
		frappe.db.set_value("LMS Course", self.course, "enforce_lesson_completion", 1)
		frappe.db.set_value("Course Chapter", self.chapter2, "is_scorm_package", 1)
		frappe.db.commit()  # nosemgrep
		frappe.set_user(self.member)
		with self.assertRaises(frappe.PermissionError):
			overrides.save_progress(self.lesson2, self.course, details)
		self.assertFalse(frappe.db.exists("LMS Course Progress", {"course": self.course}))
		frappe.set_user("Administrator")

	def test_scorm_other_lesson(self):
		from lms.lms.test_helpers import BaseTestUtils as lms

		reference = lms._create_lesson_reference(self.chapter, self.lesson2)
		frappe.db.set_value("Lesson Reference", reference.name, "idx", 2)
		frappe.db.set_value("Course Lesson", self.lesson2, {"chapter": self.chapter, "course": self.course})
		frappe.db.set_value("Course Chapter", self.chapter, "is_scorm_package", 1)
		frappe.db.commit()  # nosemgrep
		frappe.set_user(self.member)
		with self.assertRaises(frappe.PermissionError):
			overrides.save_progress(self.lesson2, self.course, {"scorm_content": "invalid"})
		self.assertTrue(overrides.mark_lesson_progress(self.course, 1, 2))
		frappe.set_user("Administrator")

	def test_scorm_races(self):
		self._package()
		save = {"is_complete": False, "scorm_content": "resumed"}
		passed = {"is_complete": True, "scorm_content": ""}
		for existing in (False, True):
			for first, second in ((save, passed), (passed, save)):
				frappe.db.delete("LMS Course Progress", {"member": self.member})
				enrollment = {"member": self.member, "course": self.course}
				frappe.db.set_value("LMS Enrollment", enrollment, {"progress": 0, "current_lesson": self.lesson})
				frappe.db.commit()  # nosemgrep
				if existing:
					self._player({"is_complete": False, "scorm_content": "old"})
					frappe.db.commit()  # nosemgrep
					frappe.set_user("Administrator")
				self.race(first, second, operation=self._player)
				rows = frappe.get_all(
					"LMS Course Progress", filters={"member": self.member}, fields=["status", "scorm_content"]
				)
				self.assertEqual(rows, [{"status": "Complete", "scorm_content": "resumed"}])
				self.assertEqual(
					frappe.db.get_value("LMS Enrollment", enrollment, ["progress", "current_lesson"]),
					(50, self.lesson2),
				)

	def test_scorm_resume_and_rollback(self):
		from sopho_lms import lms_compat

		self._package()
		save = {"is_complete": False, "scorm_content": "ordinary"}
		self._player(save)
		frappe.db.commit()  # nosemgrep
		passed = {"is_complete": True, "scorm_content": "ignored"}
		with patch.object(frappe.db, "set_value", wraps=frappe.db.set_value) as write:
			def fail_restore(doctype, name, field, *args, **kwargs):
				if doctype == "LMS Course Progress" and field == "scorm_content":
					raise RuntimeError("restore failed")
				return write._mock_wraps(doctype, name, field, *args, **kwargs)

			write.side_effect = fail_restore
			with self.assertRaisesRegex(RuntimeError, "restore failed"):
				self._player(passed)
		frappe.db.rollback()
		self.assertFalse(getattr(frappe.local, "_realtime_log", None))
		initial = lms_compat.get("scorm_initial_values")
		self.assertEqual(initial(self.member, self.lesson)["cmi.core.lesson_status"], "incomplete")
		self._player(passed)
		frappe.db.commit()  # nosemgrep
		self.assertEqual(initial(self.member, self.lesson)["cmi.suspend_data"], "ordinary")
		with patch.object(frappe, "publish_realtime") as publish:
			self.assertEqual(self._player(passed), 50)
			self.assertTrue(overrides.mark_lesson_progress(self.course, 1, 1))
			self._player(dict(save, scorm_content=""))
			self.assertEqual(initial(self.member, self.lesson)["cmi.suspend_data"], "ordinary")
			self._player(dict(save, scorm_content="new"))
			publish.assert_not_called()
		frappe.db.commit()  # nosemgrep
		self.assertEqual(initial(self.member, self.lesson)["cmi.suspend_data"], "new")
		frappe.set_user("Administrator")

	def test_scorm_transaction_boundary(self):
		self._package()
		frappe.set_user(self.member)
		details = {"is_complete": False, "scorm_content": "😀Я" * 32000}
		self._player(details)
		with self.assertRaises(frappe.ValidationError):
			self._player(details)
		frappe.db.commit()  # nosemgrep
		with self.assertRaises(frappe.ValidationError):
			self._player(dict(details, scorm_content=details["scorm_content"] + "a"))
		self.assertEqual(
			frappe.db.get_value("LMS Course Progress", {"lesson": self.lesson}, "scorm_content"),
			details["scorm_content"],
		)
		log = []
		frappe.db.after_rollback.add(lambda: log.append(True))
		with self.assertRaises(frappe.ValidationError):
			self._player(details)
		self.assertEqual(log, [])
		frappe.db.rollback()
		self.assertEqual(log, [True])
		frappe.set_user("Administrator")

	def test_two_required_exams_passed_together_complete_the_lesson(self):
		first, second = self.race(
			sent(90, "2026-12-04T10:00:00Z"), sent(80, "2026-12-04T10:00:00Z"), placements=self.placements
		)
		self.assertEqual((first["passed"], first["completion"]), (True, "other_sopho_pending"))
		self.assertEqual((second["passed"], second["completion"]), (True, "completed"))
		self.assertEqual(
			frappe.db.get_value("LMS Course Progress", {"lesson": self.lesson, "member": self.member}, "status"),
			"Complete",
		)
		# The first result's mark was run after its commit and found nothing left to do.
		self.assertFalse(frappe.db.exists("Sopho Completion Mark", {"member": self.member}))

	def test_a_placement_is_not_moved_away_from_a_result_being_written(self):
		"""A result holds a shared lock on its placement until it commits; a save that points the
		placement at another course's lesson waits for it, sees the result and is refused -- the
		placement stays with the course its result was scored in."""
		site = frappe.local.site
		result_written = threading.Event()
		outcome, errors = {}, []

		def write_result():
			try:
				frappe.init(site=site)
				frappe.connect()
				try:
					frappe.set_user("Administrator")
					connector.record_result(self.placement, self.member, sent(40, "2026-12-04T10:00:00Z"), source="Test")
					result_written.set()
					threading.Event().wait(HOLD_SECONDS)
					frappe.db.commit()  # nosemgrep
				finally:
					frappe.destroy()
			except Exception as e:
				errors.append(e)
				result_written.set()

		def move():
			try:
				frappe.init(site=site)
				frappe.connect()
				try:
					frappe.set_user("Administrator")
					result_written.wait(timeout=TIMEOUT)
					doc = frappe.get_doc("Sopho Placement", self.placement)
					doc.lesson = self.lesson2
					try:
						doc.save(ignore_permissions=True)
						frappe.db.commit()  # nosemgrep
						outcome["moved"] = True
					except frappe.ValidationError:
						frappe.db.rollback()
						outcome["moved"] = False
				finally:
					frappe.destroy()
			except Exception as e:
				errors.append(e)

		threads = [threading.Thread(target=write_result), threading.Thread(target=move)]
		for thread in threads:
			thread.start()
		for thread in threads:
			thread.join(timeout=TIMEOUT)
			self.assertFalse(thread.is_alive(), "a worker did not finish")
		self.assertEqual(errors, [])
		frappe.db.rollback()
		self.assertEqual(outcome, {"moved": False})
		self.assertEqual(
			frappe.db.get_value("Sopho Placement", self.placement, ["lesson", "course"]), (self.lesson, self.course)
		)
		self.assertEqual(frappe.db.get_value("Sopho External Result", {"placement": self.placement}, "course"), self.course)

	def test_a_course_renamed_while_a_result_is_written_takes_the_result(self):
		"""A course's rename (placements.follow_renamed_course, after Frappe's update of LMS's rows)
		takes the course's placements exclusively: it waits for a result being written (which holds
		its placement shared), then renames that result's course too -- none is left with the old
		name, which a new course could take."""
		site = frappe.local.site
		result_written = threading.Event()
		renamed, errors = {}, []
		old, new = self.course, f"{self.course}-renamed"

		def write_result():
			try:
				frappe.init(site=site)
				frappe.connect()
				try:
					frappe.set_user("Administrator")
					# Under the pass mark: no completion, so no LMS row the rename holds is waited for.
					connector.record_result(self.placement, self.member, sent(40, "2026-12-04T10:00:00Z"), source="Test")
					result_written.set()
					threading.Event().wait(HOLD_SECONDS)
					frappe.db.commit()  # nosemgrep
				finally:
					frappe.destroy()
			except Exception as e:
				errors.append(e)
				result_written.set()

		def rename():
			try:
				frappe.init(site=site)
				frappe.connect()
				try:
					frappe.set_user("Administrator")
					result_written.wait(timeout=TIMEOUT)
					renamed["name"] = frappe.rename_doc(
						"LMS Course", old, new, force=True, show_alert=False, rebuild_search=False
					)
					frappe.db.commit()  # nosemgrep
				finally:
					frappe.destroy()
			except Exception as e:
				errors.append(e)

		threads = [threading.Thread(target=write_result), threading.Thread(target=rename)]
		for thread in threads:
			thread.start()
		for thread in threads:
			thread.join(timeout=TIMEOUT)
			self.assertFalse(thread.is_alive(), "a worker did not finish")
		frappe.db.rollback()
		if renamed.get("name"):
			self.course = renamed["name"]
		self.assertEqual(errors, [])
		self.assertEqual(renamed, {"name": new})
		self.assertEqual(set(frappe.get_all("Sopho Placement", {"name": ("in", self.placements)}, pluck="course")), {new})
		self.assertEqual(frappe.get_all("Sopho External Result", {"member": self.member}, pluck="course"), [new])
		frappe.db.delete("Comment", {"reference_doctype": "LMS Course", "reference_name": new})
		frappe.db.commit()  # nosemgrep

	def test_a_course_renamed_after_the_snapshot_is_read_again(self):
		"""This transaction's snapshot predates a rename committed on another connection, and a new
		course of the old name made after it: a new placement takes the new name (not the
		snapshot's), and a pass is recorded with it and not answered "moved" -- the lesson's course
		read again with shared locks (placements.locked_lesson_course) -- nor "not_enrolled" by the
		new course of the old name: completed by a mark in a fresh transaction."""
		from sopho_lms.placements import lesson_course
		from sopho_lms.results import MARKED, apply_score

		site = frappe.local.site
		frappe.db.rollback()
		old, new = self.course, f"{self.course}-later"
		# The new course of the old name, removed by tearDown.
		self.extra_courses.append(old)
		# The snapshot: taken by the first read.
		self.assertEqual(lesson_course(self.lesson), old)
		errors = []

		def rename():
			try:
				frappe.init(site=site)
				frappe.connect()
				try:
					frappe.set_user("Administrator")
					frappe.rename_doc("LMS Course", old, new, force=True, show_alert=False, rebuild_search=False)
					frappe.get_doc(
						{"doctype": "LMS Course", "title": "Sopho race again", "short_introduction": "x", "description": "x"}
					).insert(ignore_permissions=True, set_name=old)
					frappe.db.commit()  # nosemgrep
				finally:
					frappe.destroy()
			except Exception as e:
				errors.append(e)

		thread = threading.Thread(target=rename)
		thread.start()
		thread.join(timeout=TIMEOUT)
		self.assertFalse(thread.is_alive(), "the rename did not finish")
		self.course = new
		self.assertEqual(errors, [])
		self.assertEqual(lesson_course(self.lesson), old)
		doc = frappe.get_doc(
			{"doctype": "Sopho Placement", "title": "after the rename", "lesson": self.lesson, "required": 0, "active": 1}
		).insert(ignore_permissions=True)
		self.placements.append(doc.name)
		self.assertEqual(doc.course, new)
		for placement in self.placements[:2]:
			answer = apply_score(placement, self.member, sent(90, "2026-12-04T10:00:00Z"), source="Test")
			self.assertTrue(answer["passed"])
			self.assertEqual(frappe.db.get_value("Sopho External Result", answer["result"], "course"), new)
			# Not taken for a move; the lesson is completed after the commit, in a fresh transaction.
			self.assertIn(answer["completion"], MARKED)
		frappe.db.commit()  # nosemgrep: the marks run after it, each in a transaction of its own
		self.assertEqual(
			frappe.db.get_value("LMS Course Progress", {"lesson": self.lesson, "member": self.member}, ["status", "course"]),
			("Complete", new),
		)
		frappe.db.delete("Comment", {"reference_doctype": "LMS Course", "reference_name": new})
		frappe.db.commit()  # nosemgrep

	def test_a_lesson_moved_after_the_snapshot_is_not_completed_in_its_old_course(self):
		"""This transaction's snapshot predates the lesson's move to another course, committed on
		another connection (its placements have no results: nothing holds it). A pass of its
		placement is the placement's course's, and completes nothing: the writer reads the lesson's
		course again with shared locks and answers "moved" -- completed from the snapshot, its old
		course's enrolment would have taken it; left to a mark, a lesson without other required
		exams would have been completed in the new course with a pass of the old one."""
		from lms.lms.test_helpers import BaseTestUtils as lms

		from sopho_lms.placements import lesson_course
		from sopho_lms.results import apply_score

		for placement in self.placements:
			frappe.db.set_value("Sopho Placement", placement, "required", 0)
		frappe.db.set_value("Sopho Placement", self.placements[1], "active", 0)
		lms._create_enrollment(self.member, self.course2)
		frappe.db.commit()  # nosemgrep
		site = frappe.local.site
		frappe.db.rollback()
		# The snapshot: taken by the first read.
		self.assertEqual(lesson_course(self.lesson), self.course)
		errors = []

		def move():
			try:
				frappe.init(site=site)
				frappe.connect()
				try:
					frappe.set_user("Administrator")
					# Around LMS's documents (a raw write): through them the move is refused while an
					# active current issue of the old course holds the lesson
					# (placements.refuse_moving_held_lessons).
					frappe.db.set_value("Course Lesson", self.lesson, {"chapter": self.chapter2, "course": self.course2})
					frappe.db.commit()  # nosemgrep
				finally:
					frappe.destroy()
			except Exception as e:
				errors.append(e)

		thread = threading.Thread(target=move)
		thread.start()
		thread.join(timeout=TIMEOUT)
		self.assertFalse(thread.is_alive(), "the move did not finish")
		self.assertEqual(errors, [])
		self.assertEqual(lesson_course(self.lesson), self.course)
		answer = apply_score(self.placement, self.member, sent(90, "2026-12-04T10:00:00Z"), source="Test")
		self.assertTrue(answer["passed"])
		self.assertEqual(answer["completion"], "moved")
		self.assertEqual(frappe.db.get_value("Sopho External Result", answer["result"], "course"), self.course)
		frappe.db.commit()  # nosemgrep
		self.assertEqual(frappe.db.get_value("Course Lesson", self.lesson, "course"), self.course2)
		self.assertFalse(frappe.db.exists("LMS Course Progress", {"lesson": self.lesson, "member": self.member}))
		self.assertFalse(frappe.db.exists("Sopho Completion Mark", {"member": self.member}))

	def test_a_lesson_does_not_move_away_from_a_first_result_being_written(self):
		"""The chapter's move to another course reads the lesson's placements and their results
		with locking reads: it waits for a first result being written, sees it and is refused --
		a plain read from its older snapshot let it through, and the pinned placement would hold
		the lesson in the new course."""
		site = frappe.local.site
		read_before = threading.Barrier(2)
		result_written = threading.Event()
		outcome, errors = {}, []

		def write_result():
			try:
				frappe.init(site=site)
				frappe.connect()
				try:
					frappe.set_user("Administrator")
					read_before.wait(timeout=TIMEOUT)
					connector.record_result(self.placement, self.member, sent(40, "2026-12-04T10:00:00Z"), source="Test")
					result_written.set()
					threading.Event().wait(HOLD_SECONDS)
					frappe.db.commit()  # nosemgrep
				finally:
					frappe.destroy()
			except Exception as e:
				errors.append(e)
				result_written.set()

		def move():
			try:
				frappe.init(site=site)
				frappe.connect()
				try:
					frappe.set_user("Administrator")
					# The snapshot predates the result's commit.
					frappe.db.sql("select name from `tabSopho External Result` limit 1")
					read_before.wait(timeout=TIMEOUT)
					result_written.wait(timeout=TIMEOUT)
					chapter = frappe.get_doc("Course Chapter", self.chapter)
					chapter.course = self.course2
					try:
						chapter.save(ignore_permissions=True)
						frappe.db.commit()  # nosemgrep
						outcome["moved"] = True
					except frappe.ValidationError:
						frappe.db.rollback()
						outcome["moved"] = False
				finally:
					frappe.destroy()
			except Exception as e:
				errors.append(e)

		threads = [threading.Thread(target=write_result), threading.Thread(target=move)]
		for thread in threads:
			thread.start()
		for thread in threads:
			thread.join(timeout=TIMEOUT)
			self.assertFalse(thread.is_alive(), "a worker did not finish")
		self.assertEqual(errors, [])
		frappe.db.rollback()
		self.assertEqual(outcome, {"moved": False})
		self.assertEqual(frappe.db.get_value("Course Chapter", self.chapter, "course"), self.course)

	def test_a_placement_left_behind_is_not_switched_on_from_an_older_snapshot(self):
		"""A pinned placement switched off, its lesson moved to another course: switching it on
		from a transaction whose snapshot predates the move reads the lesson's course with locking
		reads, sees the move and is refused -- a plain read answered with the old course and let
		the placement hold the lesson in the new one."""
		connector.record_result(self.placement, self.member, sent(40, "2026-12-04T10:00:00Z"), source="Test")
		for placement in self.placements:
			frappe.db.set_value("Sopho Placement", placement, "active", 0)
		frappe.db.commit()  # nosemgrep
		site = frappe.local.site
		snapshot_taken = threading.Barrier(2)
		moved = threading.Event()
		outcome, errors = {}, []

		def move():
			try:
				frappe.init(site=site)
				frappe.connect()
				try:
					frappe.set_user("Administrator")
					snapshot_taken.wait(timeout=TIMEOUT)
					lesson = frappe.get_doc("Course Lesson", self.lesson)
					lesson.chapter = self.chapter2
					lesson.save(ignore_permissions=True)
					frappe.db.commit()  # nosemgrep
				finally:
					moved.set()
					frappe.destroy()
			except Exception as e:
				errors.append(e)

		def switch_on():
			try:
				frappe.init(site=site)
				frappe.connect()
				try:
					frappe.set_user("Administrator")
					frappe.db.sql("select name, course from `tabCourse Lesson` where name = %s", self.lesson)
					frappe.db.sql("select name, course from `tabCourse Chapter` where name = %s", self.chapter)
					snapshot_taken.wait(timeout=TIMEOUT)
					moved.wait(timeout=TIMEOUT)
					doc = frappe.get_doc("Sopho Placement", self.placement)
					doc.active = 1
					try:
						doc.save(ignore_permissions=True)
						frappe.db.commit()  # nosemgrep
						outcome["switched_on"] = True
					except frappe.ValidationError:
						frappe.db.rollback()
						outcome["switched_on"] = False
				finally:
					frappe.destroy()
			except Exception as e:
				errors.append(e)

		threads = [threading.Thread(target=move), threading.Thread(target=switch_on)]
		for thread in threads:
			thread.start()
		for thread in threads:
			thread.join(timeout=TIMEOUT)
			self.assertFalse(thread.is_alive(), "a worker did not finish")
		self.assertEqual(errors, [])
		frappe.db.rollback()
		self.assertEqual(frappe.db.get_value("Course Lesson", self.lesson, "course"), self.course2)
		self.assertEqual(outcome, {"switched_on": False})
		self.assertEqual(frappe.db.get_value("Sopho Placement", self.placement, "active"), 0)

	def test_re_judging_next_to_a_result_of_the_same_member(self):
		"""A re-judging run and a result of the same member at once: both take the member's User row
		first, so neither deadlocks the other; the lesson completes and no mark is left."""
		from sopho_lms import rejudge

		connector.record_result(self.placements[0], self.member, sent(50, "2026-12-04T09:00:00Z"), source="Test")
		frappe.db.set_value("Sopho Placement", self.placements[1], "active", 0)
		frappe.db.commit()  # nosemgrep
		doc = frappe.get_doc("Sopho Placement", self.placements[0])
		doc.pass_percent = 40
		doc.save(ignore_permissions=True)
		_discard_after_commit()  # the job is run below, on its own connection
		frappe.db.commit()  # nosemgrep

		site = frappe.local.site
		start = threading.Barrier(2)
		outcome, errors = {}, []

		def work(label):
			try:
				frappe.init(site=site)
				frappe.connect()
				try:
					frappe.set_user("Administrator")
					start.wait(timeout=TIMEOUT)
					if label == "rejudge":
						outcome[label] = rejudge.run(self.placements[0])
					else:
						outcome[label] = connector.record_result(
							self.placements[0], self.member, sent(30, "2026-12-04T10:00:00Z"), source="Test"
						)["status"]
						frappe.db.commit()  # nosemgrep
				finally:
					frappe.destroy()
			except Exception as e:
				errors.append((label, e))
				start.abort()

		threads = [threading.Thread(target=work, args=(label,)) for label in ("rejudge", "result")]
		for thread in threads:
			thread.start()
		for thread in threads:
			thread.join(timeout=TIMEOUT)
			self.assertFalse(thread.is_alive(), "a worker did not finish")
		self.assertEqual(errors, [])
		frappe.db.rollback()
		self.assertEqual(outcome, {"rejudge": "Done", "result": "accepted"})
		self.assertEqual(
			frappe.db.get_value("LMS Course Progress", {"lesson": self.lesson, "member": self.member}, "status"),
			"Complete",
		)
		self.assertFalse(frappe.db.exists("Sopho Completion Mark", {"member": self.member}))


class TestReissueRaces(NoNetwork, IntegrationTestCase):
	"""Reissue groups (reissue.py) and course keys (course_key.py) on their own connections (MariaDB,
	REPEATABLE READ): each pair of writers meets on the rows the design says they meet on, and
	ends in one consistent state -- one holder per group, the course a placement is made with its
	lesson's. Real LMS fixtures, committed and removed: run on a disposable test site."""

	def setUp(self):
		from lms.lms.test_helpers import BaseTestUtils as lms

		from sopho_lms import reissue

		super().setUp()
		frappe.set_user("Administrator")
		self.flag = reissue.FLAG
		key = frappe.generate_hash(length=6)
		self.key = key
		self.author = lms._create_user(f"sopho-ri-author-{key}@example.com", "Author", "R", ["Course Creator"]).name
		self.member = lms._create_user(f"sopho-ri-member-{key}@example.com", "Member", "R", ["LMS Student"]).name
		self.course = lms._create_course(title=f"Sopho reissue race {key}", instructor=self.author).name
		self.course2 = lms._create_course(title=f"Sopho reissue race other {key}", instructor=self.author).name
		self.courses = [self.course, self.course2]
		self.chapter = lms._create_chapter(f"Reissue chapter {key}", self.course).name
		self.chapter2 = lms._create_chapter(f"Reissue other chapter {key}", self.course2).name
		lms._create_chapter_reference(self.course, self.chapter)
		self.lesson = lms._create_lesson(f"Reissue lesson {key}", self.chapter, self.course).name
		self.lesson2 = lms._create_lesson(f"Reissue lesson two {key}", self.chapter, self.course).name
		lms._create_lesson_reference(self.chapter, self.lesson)
		lms._create_enrollment(self.member, self.course)
		with self.reissuing():
			self.a = connector.create_placement(self.lesson, f"exam {key}", self.author)["placement"]["name"]
			self.b = connector.create_placement(self.lesson, f"exam b {key}", self.author, replaces=self.a, next_issue=False)["placement"]["name"]
		frappe.db.commit()  # nosemgrep: the workers below run on other connections

	def tearDown(self):
		frappe.db.rollback()
		lessons = (self.lesson, self.lesson2)
		placements = frappe.get_all("Sopho Placement", {"lesson": ("in", lessons)}, pluck="name") + frappe.get_all(
			"Sopho Placement", {"course": ("in", self.courses)}, pluck="name"
		)
		frappe.db.delete("Comment", {"reference_doctype": "Sopho Placement", "reference_name": ("in", placements or [""])})
		frappe.db.delete("Sopho External Result", {"member": self.member})
		frappe.db.delete("Sopho Completion Mark", {"member": self.member})
		frappe.db.delete("Sopho Placement", {"name": ("in", placements or [""])})
		frappe.db.delete("Sopho Course Key", {"course": ("in", self.courses)})
		frappe.db.delete("LMS Course Progress", {"member": self.member})
		frappe.db.delete("LMS Enrollment", {"member": self.member})
		frappe.db.delete("Lesson Reference", {"parent": ("in", (self.chapter, self.chapter2))})
		frappe.db.delete("Chapter Reference", {"parent": ("in", self.courses)})
		frappe.db.delete("Course Lesson", {"name": ("in", lessons)})
		frappe.db.delete("Course Chapter", {"name": ("in", (self.chapter, self.chapter2))})
		frappe.db.delete("Course Instructor", {"parent": ("in", self.courses)})
		frappe.db.delete("LMS Course", {"name": ("in", self.courses)})
		frappe.db.delete("Comment", {"reference_doctype": "LMS Course", "reference_name": ("in", self.courses)})
		frappe.db.delete("Sopho Subject", {"user": ("in", (self.member, self.author))})
		for user in (self.member, self.author):
			frappe.db.delete("Has Role", {"parent": user})
			frappe.db.delete("User", {"name": user})
		frappe.db.commit()  # nosemgrep
		super().tearDown()

	def reissuing(self):
		from unittest.mock import patch

		return patch.dict(frappe.local.conf, {self.flag: 1})

	def pair(self, first, second) -> dict:
		"""`first` runs on its connection and holds its locks, uncommitted, for HOLD_SECONDS while
		`second` -- whose snapshot was taken before -- runs on another and waits where they meet; both
		commit. {"first": answer | exception, "second": ...}: a writer's refusal or a deadlock MariaDB
		broke is an outcome, not an error of the test."""
		site = frappe.local.site
		both_read = threading.Barrier(2)
		first_holds = threading.Event()
		outcome, errors = {}, []

		def run(label, action):
			try:
				frappe.init(site=site)
				frappe.connect()
				try:
					frappe.set_user("Administrator")
					frappe.local.conf[self.flag] = 1
					# The snapshot of each transaction predates the other's commit.
					frappe.db.sql("select name from `tabSopho Placement` limit 1")
					both_read.wait(timeout=TIMEOUT)
					if label == "second":
						first_holds.wait(timeout=TIMEOUT)
					try:
						outcome[label] = action()
						if label == "first":
							first_holds.set()
							threading.Event().wait(HOLD_SECONDS)
						frappe.db.commit()  # nosemgrep
					except Exception as e:
						frappe.db.rollback()
						outcome[label] = e
					finally:
						first_holds.set()
				finally:
					frappe.destroy()
			except Exception as e:
				errors.append((label, e))
				both_read.abort()

		threads = [threading.Thread(target=run, args=args) for args in (("first", first), ("second", second))]
		for thread in threads:
			thread.start()
		for thread in threads:
			thread.join(timeout=TIMEOUT)
			self.assertFalse(thread.is_alive(), "a worker did not finish")
		self.assertEqual(errors, [])
		frappe.db.rollback()
		return outcome

	def holders(self) -> list[str]:
		from sopho_lms import reissue

		return [row.name for row in reissue.members(self.a) if reissue.is_holder(row)]

	def state(self, name: str) -> str | None:
		return frappe.db.get_value("Sopho Placement", name, "reissue_state") or None

	def confirm(self):
		return connector.confirm_replacement(self.b, self.a)["status"]

	def score(self, placement):
		return lambda: connector.record_result(placement, self.member, sent(90, "2026-12-04T10:00:00Z"), source="Test")

	def test_a_confirmation_next_to_the_reissues_first_score(self):
		"""B's first score is written (holding B shared) while the tool's confirmation comes: the
		confirmation waits for it, and B's pass counts once B is the holder."""
		outcome = self.pair(self.score(self.b), self.confirm)
		self.assertEqual((outcome["first"]["status"], outcome["first"]["completion"], outcome["second"]), ("accepted", None, "confirmed"))
		self.assertEqual(self.holders(), [self.b])
		self.assertEqual(connector.recompute_completion(self.member, self.lesson), "completed")

	def test_a_score_of_the_reissue_after_its_confirmation_completes_the_lesson(self):
		outcome = self.pair(self.confirm, self.score(self.b))
		self.assertEqual((outcome["first"], outcome["second"]["completion"]), ("confirmed", "completed"))

	def test_completion_by_the_holder_next_to_a_confirmation(self):
		"""A pass of A while its reissue is confirmed: completed whichever comes first -- the holder
		read under a shared lock is A or B, active either way."""
		outcome = self.pair(self.score(self.a), self.confirm)
		self.assertEqual((outcome["first"]["completion"], outcome["second"]), ("completed", "confirmed"))
		frappe.db.delete("LMS Course Progress", {"member": self.member})
		frappe.db.delete("Sopho External Result", {"member": self.member})
		frappe.db.commit()  # nosemgrep

	def test_a_score_of_the_replaced_exam_waits_for_its_confirmation(self):
		outcome = self.pair(self.confirm, self.score(self.a))
		self.assertEqual((outcome["first"], outcome["second"]["completion"]), ("confirmed", "completed"))

	def test_two_notices_at_once(self):
		"""The second waits for the first and answers "already" with the placement as committed now --
		not its snapshot's Pending one."""

		def confirm():
			return connector.confirm_replacement(self.b, self.a)

		outcome = self.pair(confirm, confirm)
		self.assertEqual((outcome["first"]["status"], outcome["second"]["status"]), ("confirmed", "already"))
		self.assertEqual(outcome["second"]["placement"], outcome["first"]["placement"])
		self.assertTrue(outcome["second"]["placement"]["holder"])
		self.assertEqual(self.holders(), [self.b])

	def ordinary(self, title, lesson=None) -> str:
		name = connector.create_placement(lesson or self.lesson, title, self.author)["placement"]["name"]
		frappe.db.commit()  # nosemgrep
		return name

	def test_a_delete_next_to_a_first_reissue(self):
		"""X's delete whose snapshot predates X's first reissue, run after the reissue committed: its
		locking read sees the group and the delete is refused (a plain read answered from the snapshot,
		and the group lost its root). The delete first: the reissue, waiting for X's row, finds no X."""
		x = self.ordinary("x")
		site = frappe.local.site
		snapshot_taken, reissued = threading.Event(), threading.Event()
		outcome, errors = {}, []

		def delete():
			try:
				frappe.init(site=site)
				frappe.connect()
				try:
					frappe.set_user("Administrator")
					frappe.db.sql("select `name`, `reissue_group` from `tabSopho Placement` where `name` = %s", (x,))
					snapshot_taken.set()
					reissued.wait(timeout=TIMEOUT)
					try:
						frappe.delete_doc("Sopho Placement", x, ignore_permissions=True, force=True)
						frappe.db.commit()  # nosemgrep
						outcome["delete"] = "deleted"
					except frappe.ValidationError as e:
						frappe.db.rollback()
						outcome["delete"] = type(e).__name__
				finally:
					frappe.destroy()
			except Exception as e:
				errors.append(e)
				snapshot_taken.set()

		thread = threading.Thread(target=delete)
		thread.start()
		snapshot_taken.wait(timeout=TIMEOUT)
		with self.reissuing():
			self.assertEqual(
				connector.create_placement(self.lesson, "x2", self.author, replaces=x, next_issue=False)["status"], "created"
			)
		frappe.db.commit()  # nosemgrep
		reissued.set()
		thread.join(timeout=TIMEOUT)
		self.assertFalse(thread.is_alive(), "the delete did not finish")
		self.assertEqual(errors, [])
		self.assertEqual(outcome, {"delete": "ValidationError"})
		self.assertTrue(frappe.db.exists("Sopho Placement", x))

		y = self.ordinary("y")

		def reissue_y():
			return connector.create_placement(self.lesson, "y2", self.author, replaces=y, next_issue=False)["status"]

		def delete_y():
			frappe.delete_doc("Sopho Placement", y, ignore_permissions=True, force=True)
			return "deleted"

		outcome = self.pair(delete_y, reissue_y)
		self.assertEqual((outcome["first"], outcome["second"]), ("deleted", "unknown_placement"))
		self.assertFalse(frappe.db.exists("Sopho Placement", {"replaces": y}))

	def test_first_reissues_of_two_exams_at_once(self):
		"""Two placements reissued for the first time together: no locking read of an empty group range
		(whose gap lock their writes could deadlock on) -- both made."""
		x, y = self.ordinary("x"), self.ordinary("y")

		def reissue(name):
			return lambda: connector.create_placement(self.lesson, "again", self.author, replaces=name, next_issue=False)["status"]

		outcome = self.pair(reissue(x), reissue(y))
		self.assertEqual((outcome["first"], outcome["second"]), ("created", "created"))

	def test_first_keys_of_two_courses_at_once(self):
		frappe.db.delete("Sopho Course Key", {"course": ("in", self.courses)})
		frappe.db.set_value("Course Lesson", self.lesson2, {"chapter": self.chapter2, "course": self.course2})
		frappe.db.commit()  # nosemgrep
		outcome = self.pair(lambda: connector.reserve_context_key(self.lesson), lambda: connector.reserve_context_key(self.lesson2))
		self.assertEqual((outcome["first"]["status"], outcome["second"]["status"]), ("ok", "ok"))
		self.assertEqual(frappe.db.count("Sopho Course Key", {"course": ("in", self.courses)}), 2)

	def test_a_merge_next_to_a_key_reservation(self):
		"""A key reserved for a course while it is merged into another: the merge locks both courses'
		rows, waits for the reservation and sees its key -- refused."""
		from lms.lms.test_helpers import BaseTestUtils as lms

		target = lms._create_course(title=f"Sopho reissue merge target {self.key}", instructor=self.author).name
		self.courses.append(target)
		frappe.db.set_value("Course Lesson", self.lesson2, {"chapter": self.chapter2, "course": self.course2})
		frappe.db.commit()  # nosemgrep

		def merge():
			return frappe.rename_doc("LMS Course", self.course2, target, merge=True, force=True, show_alert=False, rebuild_search=False)

		outcome = self.pair(lambda: connector.reserve_context_key(self.lesson2), merge)
		self.assertEqual(outcome["first"]["status"], "ok")
		self.assertIsInstance(outcome["second"], frappe.ValidationError)
		self.assertTrue(frappe.db.exists("LMS Course", self.course2))
		self.assertEqual(frappe.db.get_value("Sopho Course Key", {"course": self.course2}, "key"), outcome["first"]["context_key"])

	def test_a_first_key_after_a_rename(self):
		"""A course without a key renamed while a placement is inserted in its lesson: the key is made
		for the new name -- Frappe's link check, a plain read from the older snapshot, is not asked."""
		new = f"{self.course2}-renamed"
		frappe.db.set_value("Course Lesson", self.lesson2, {"chapter": self.chapter2, "course": self.course2})
		frappe.db.commit()  # nosemgrep

		def rename():
			return frappe.rename_doc("LMS Course", self.course2, new, force=True, show_alert=False, rebuild_search=False)

		def insert():
			return frappe.get_doc({"doctype": "Sopho Placement", "title": "desk", "lesson": self.lesson2}).insert(
				ignore_permissions=True
			).name

		outcome = self.pair(rename, insert)
		self.courses.append(new)
		self.assertEqual(outcome["first"], new)
		self.assertIsInstance(outcome["second"], str, outcome)
		self.assertEqual(frappe.db.get_value("Sopho Placement", outcome["second"], "course"), new)
		self.assertEqual(frappe.db.count("Sopho Course Key", {"course": new}), 1)

	def test_a_notice_next_to_a_cancel(self):
		from sopho_lms import reissue

		outcome = self.pair(lambda: reissue.cancel(self.b), self.confirm)
		self.assertEqual((outcome["first"], outcome["second"]), ("cancelled", "confirmed"))
		self.assertEqual((self.holders(), self.state(self.b)), ([self.b], None))

	def test_a_cancel_after_the_notice_finds_nothing_pending(self):
		from sopho_lms import reissue

		outcome = self.pair(self.confirm, lambda: reissue.cancel(self.b))
		self.assertEqual((outcome["first"], outcome["second"]), ("confirmed", "not_pending"))
		self.assertEqual(self.holders(), [self.b])

	def test_two_deep_linking_returns_for_one_placement(self):
		def reissue_a():
			return connector.create_placement(self.lesson, "again", self.author, replaces=self.a, next_issue=False)["status"]

		outcome = self.pair(reissue_a, reissue_a)
		self.assertEqual((outcome["first"], outcome["second"]), ("created", "created"))
		pending = frappe.get_all("Sopho Placement", {"replaces": self.a, "reissue_state": "Pending"}, pluck="name")
		self.assertEqual(len(pending), 3)
		self.assertEqual(self.holders(), [self.a])

	def test_a_notice_next_to_a_deep_linking_return_for_another(self):
		def reissue_a():
			return connector.create_placement(self.lesson, "c", self.author, replaces=self.a, next_issue=False)["status"]

		outcome = self.pair(self.confirm, reissue_a)
		self.assertEqual((outcome["first"], outcome["second"]), ("confirmed", "not_holder"))
		self.assertEqual(self.holders(), [self.b])

	def test_a_deep_linking_return_for_another_next_to_a_notice(self):
		def reissue_a():
			return connector.create_placement(self.lesson, "c", self.author, replaces=self.a, next_issue=False)

		outcome = self.pair(reissue_a, self.confirm)
		self.assertEqual((outcome["first"]["status"], outcome["second"]), ("created", "confirmed"))
		self.assertEqual(self.holders(), [self.b])
		self.assertEqual(self.state(outcome["first"]["placement"]["name"]), "Unconfirmed")

	def test_an_authors_save_of_the_replaced_exam_next_to_the_notice(self):
		"""The author's save of A commits first: B takes the new pass mark. The notice first: the
		save, loaded before it, is refused (its modified differs) and B keeps the old one."""

		def save():
			doc = frappe.get_doc("Sopho Placement", self.a)
			doc.pass_percent = 70
			doc.save(ignore_permissions=True)
			return "saved"

		outcome = self.pair(save, self.confirm)
		self.assertEqual((outcome["first"], outcome["second"]), ("saved", "confirmed"))
		self.assertEqual(frappe.db.get_value("Sopho Placement", self.b, "pass_percent"), 70)

	def test_the_notice_next_to_an_authors_save_of_the_replaced_exam(self):
		site = frappe.local.site
		loaded, confirmed = threading.Event(), threading.Event()
		outcome, errors = {}, []

		def author():
			try:
				frappe.init(site=site)
				frappe.connect()
				try:
					frappe.set_user("Administrator")
					doc = frappe.get_doc("Sopho Placement", self.a)
					loaded.set()
					confirmed.wait(timeout=TIMEOUT)
					doc.pass_percent = 70
					try:
						doc.save(ignore_permissions=True)
						frappe.db.commit()  # nosemgrep
						outcome["save"] = "saved"
					except frappe.ValidationError as e:
						frappe.db.rollback()
						outcome["save"] = type(e).__name__
				finally:
					frappe.destroy()
			except Exception as e:
				errors.append(e)
				loaded.set()

		def tool():
			try:
				frappe.init(site=site)
				frappe.connect()
				try:
					frappe.set_user("Administrator")
					loaded.wait(timeout=TIMEOUT)
					outcome["confirm"] = self.confirm()
					frappe.db.commit()  # nosemgrep
				finally:
					confirmed.set()
					frappe.destroy()
			except Exception as e:
				errors.append(e)

		threads = [threading.Thread(target=author), threading.Thread(target=tool)]
		for thread in threads:
			thread.start()
		for thread in threads:
			thread.join(timeout=TIMEOUT)
			self.assertFalse(thread.is_alive(), "a worker did not finish")
		self.assertEqual(errors, [])
		frappe.db.rollback()
		self.assertEqual(outcome, {"confirm": "confirmed", "save": "TimestampMismatchError"})
		self.assertEqual(frappe.db.get_value("Sopho Placement", self.b, "pass_percent"), 60)

	def test_a_deep_linking_return_next_to_a_lesson_move(self):
		"""The placement is made first (holding the lesson shared): the move waits, sees it and is
		refused -- an active current issue holds its lesson in its course."""

		def place():
			return connector.create_placement(self.lesson2, "exam two", self.author)["status"]

		def move():
			lesson = frappe.get_doc("Course Lesson", self.lesson2)
			lesson.chapter = self.chapter2
			lesson.save(ignore_permissions=True)
			return "moved"

		outcome = self.pair(place, move)
		self.assertEqual(outcome["first"], "created")
		self.assertIsInstance(outcome["second"], frappe.ValidationError)
		self.assertEqual(frappe.db.get_value("Course Lesson", self.lesson2, "course"), self.course)

	def test_a_lesson_move_next_to_a_deep_linking_return(self):
		"""The move first: the placement waits for the lesson's row, then is made in the course the
		lesson moved to -- never with the course its snapshot had."""

		def place():
			return connector.create_placement(self.lesson2, "exam two", self.author)

		def move():
			lesson = frappe.get_doc("Course Lesson", self.lesson2)
			lesson.chapter = self.chapter2
			lesson.save(ignore_permissions=True)
			return "moved"

		outcome = self.pair(move, place)
		self.assertEqual((outcome["first"], outcome["second"]["status"]), ("moved", "created"))
		self.assertEqual(outcome["second"]["placement"]["course"], self.course2)
		self.assertTrue(frappe.db.exists("Sopho Course Key", {"course": self.course2}))

	def test_a_desk_insert_next_to_a_rename(self):
		"""A course renamed while a placement is inserted from the desk: the placement and the
		course's key end with the new name, one key for the course, whichever comes first."""
		new = f"{self.course}-renamed"
		key = frappe.db.get_value("Sopho Course Key", {"course": self.course}, "key")

		def insert():
			return frappe.get_doc({"doctype": "Sopho Placement", "title": "desk", "lesson": self.lesson2}).insert(
				ignore_permissions=True
			).name

		def rename():
			return frappe.rename_doc("LMS Course", self.course, new, force=True, show_alert=False, rebuild_search=False)

		for order in ((rename, insert), (insert, rename)):
			outcome = self.pair(*order)
			if outcome["first"] == new or outcome["second"] == new:
				self.courses.append(new)
			name = outcome["second"] if order[0] is rename else outcome["first"]
			self.assertIsInstance(name, str, outcome)
			self.assertEqual(frappe.db.get_value("Sopho Placement", name, "course"), new)
			self.assertEqual(frappe.get_all("Sopho Course Key", {"course": new}, pluck="key"), [key])
			self.assertFalse(frappe.db.exists("Sopho Course Key", {"course": self.course}))
			# Back, for the other order.
			frappe.rename_doc("LMS Course", new, self.course, force=True, show_alert=False, rebuild_search=False)
			frappe.db.commit()  # nosemgrep

	def test_two_key_reservations_at_once(self):
		frappe.db.delete("Sopho Course Key", {"course": self.course2})
		frappe.db.commit()  # nosemgrep
		lesson = self.lesson2
		frappe.db.set_value("Course Lesson", lesson, {"chapter": self.chapter2, "course": self.course2})
		frappe.db.commit()  # nosemgrep

		def reserve():
			return connector.reserve_context_key(lesson)

		outcome = self.pair(reserve, reserve)
		self.assertEqual(outcome["first"]["status"], "ok")
		self.assertEqual(outcome["first"], outcome["second"])
		self.assertEqual(frappe.db.count("Sopho Course Key", {"course": self.course2}), 1)

	def test_a_result_and_a_confirmation_that_deadlock_lose_one_whole_transaction(self):
		"""The documented cycle, forced: a result of B (the current issue, so its holder is read) holds
		B shared; the confirmation of C replacing B holds the group's root A and waits for B; the result
		then reads its holder, which needs A -- MariaDB breaks the deadlock. The loser's transaction is
		gone whole (the connector answers transaction_lost, to the result's writer or to the
		confirmation), its caller sends it again, and the end is one holder, the result recorded once, the lesson complete."""
		from unittest.mock import patch

		from sopho_lms import reissue

		with self.reissuing():
			self.assertEqual(connector.confirm_replacement(self.b, self.a)["status"], "confirmed")
			c = connector.create_placement(self.lesson, "c", self.author, replaces=self.b, next_issue=False)["placement"]["name"]
		frappe.db.commit()  # nosemgrep
		at_holder, tool_has_root = threading.Event(), threading.Event()
		original_holder, original_members = reissue.locked_holder, reissue.members

		def holder(root):
			if threading.current_thread().name == "writer":
				at_holder.set()
				tool_has_root.wait(timeout=TIMEOUT)
			return original_holder(root)

		def members(root, lock=False):
			if lock and threading.current_thread().name == "tool":
				at_holder.wait(timeout=TIMEOUT)
				frappe.db.sql("select `name` from `tabSopho Placement` where `name` = %s for update", (root,))
				tool_has_root.set()
			return original_members(root, lock=lock)

		site = frappe.local.site
		outcome, errors = {}, []

		def run(label, action):
			try:
				frappe.init(site=site)
				frappe.connect()
				try:
					frappe.set_user("Administrator")
					frappe.local.conf[self.flag] = 1
					try:
						outcome[label] = action()
						if lost_transaction(outcome[label]):
							frappe.db.rollback()
						else:
							frappe.db.commit()  # nosemgrep
					except frappe.QueryDeadlockError as e:
						frappe.db.rollback()
						outcome[label] = e
					finally:
						at_holder.set()
						tool_has_root.set()
				finally:
					frappe.destroy()
			except Exception as e:
				errors.append((label, e))

		with patch.object(reissue, "locked_holder", holder), patch.object(reissue, "members", members):
			threads = [
				threading.Thread(target=run, args=("writer", self.score(self.b)), name="writer"),
				threading.Thread(target=run, args=("tool", lambda: connector.confirm_replacement(c, self.b)), name="tool"),
			]
			for thread in threads:
				thread.start()
			for thread in threads:
				thread.join(timeout=TIMEOUT)
				self.assertFalse(thread.is_alive(), "a worker did not finish")
		self.assertEqual(errors, [])
		frappe.db.rollback()
		lost = [label for label, answer in outcome.items() if lost_transaction(answer)]
		self.assertEqual(len(lost), 1, outcome)
		# Both are calls of the interface: the loser is answered the marker object, never an exception.
		self.assertEqual(outcome[lost[0]], {"status": "transaction_lost"}, outcome)
		# The loser's caller sends it again.
		with self.reissuing():
			if lost == ["writer"]:
				self.assertEqual(self.score(self.b)()["status"], "accepted")
			else:
				self.assertEqual(outcome["writer"]["status"], "accepted")
				self.assertEqual(connector.confirm_replacement(c, self.b)["status"], "confirmed")
			if lost == ["writer"]:
				self.assertEqual(outcome["tool"]["status"], "confirmed")
		frappe.db.commit()  # nosemgrep
		self.assertEqual(self.holders(), [c])
		self.assertEqual(frappe.db.count("Sopho External Result", {"member": self.member}), 1)
		self.assertEqual(connector.recompute_completion(self.member, self.lesson), "already_complete")

	def test_a_result_and_a_switching_on_that_deadlock_lose_one_whole_transaction(self):
		"""The documented cycle, forced: a passing result of A holds its result row and the lesson's
		row shared (results.apply_score, before the completion), then reads the lesson's required
		placements with shared locks (gate.required_placements(lock=True)); the author's save switching
		on P, another placement of the lesson, holds P exclusively (pinned_course), then reads P's results
		(a locking read that may scan past the writer's new row) and the lesson's row with an exclusive
		lock (SophoPlacement.locked_lesson_course) -- it meets the writer at either, and MariaDB breaks
		the deadlock. The loser's
		transaction is gone whole (the writer is answered transaction_lost, the save fails), its caller repeats
		it, and the end is P switched on, the result recorded once, the lesson complete."""
		from unittest.mock import patch

		from sopho_lms import placements
		from sopho_lms.sopho_lms.doctype.sopho_placement.sopho_placement import SophoPlacement

		p = connector.create_placement(self.lesson, "p", self.author, required=False)["placement"]["name"]
		frappe.db.set_value("Sopho Placement", p, "active", 0)
		frappe.db.commit()  # nosemgrep
		save_has_placement, writer_has_lesson = threading.Event(), threading.Event()
		original = placements.locked_lesson_course
		writer_waited, errors = [], []

		def lesson_course(lesson, shared=False):
			label = threading.current_thread().name
			if label == "writer" and shared and not writer_waited:
				# The result's first read of the lesson (its row inserted, before the completion): the
				# save starts once it holds the lesson shared, and the completion goes on once the save
				# holds P (no gap of the results' index between them: the result is written first).
				writer_waited.append(True)
				answer = original(lesson, shared=shared)
				writer_has_lesson.set()
				if not save_has_placement.wait(timeout=TIMEOUT):
					errors.append(("writer", "the save never held P"))
				return answer
			return original(lesson, shared=shared)

		original_pinned = SophoPlacement.pinned_course

		def pinned_course(doc):
			# The save's exclusive lock of P, then the writer goes on to the completion.
			frappe.db.get_value("Sopho Placement", doc.name, "name", for_update=True)
			save_has_placement.set()
			return original_pinned(doc)

		def switch_on():
			if not writer_has_lesson.wait(timeout=TIMEOUT):
				errors.append(("author", "the writer never held the lesson"))
			doc = frappe.get_doc("Sopho Placement", p)
			doc.active = 1
			doc.save(ignore_permissions=True)
			return "saved"

		site = frappe.local.site
		outcome = {}

		def run(label, action):
			try:
				frappe.init(site=site)
				frappe.connect()
				try:
					frappe.set_user("Administrator")
					try:
						outcome[label] = action()
						if lost_transaction(outcome[label]):
							frappe.db.rollback()
						else:
							frappe.db.commit()  # nosemgrep
					except Exception as e:
						frappe.db.rollback()
						outcome[label] = e
					finally:
						save_has_placement.set()
						writer_has_lesson.set()
				finally:
					frappe.destroy()
			except Exception as e:
				errors.append((label, e))

		with patch.object(placements, "locked_lesson_course", lesson_course), patch.object(SophoPlacement, "pinned_course", pinned_course):
			threads = [
				threading.Thread(target=run, args=("writer", self.score(self.a)), name="writer"),
				threading.Thread(target=run, args=("author", switch_on), name="author"),
			]
			for thread in threads:
				thread.start()
			for thread in threads:
				thread.join(timeout=TIMEOUT)
				self.assertFalse(thread.is_alive(), "a worker did not finish")
		self.assertEqual(errors, [])
		frappe.db.rollback()
		lost = [label for label, answer in outcome.items() if lost_transaction(answer)]
		self.assertEqual(len(lost), 1, outcome)
		# The writer calls the interface: answered the marker, never an exception (the author's save
		# is no interface call: its deadlock is raised).
		self.assertNotIsInstance(outcome.get("writer"), Exception, outcome)
		# The loser left nothing behind before its caller repeats it.
		if lost == ["writer"]:
			self.assertEqual(outcome["writer"], {"status": "transaction_lost"})
			self.assertEqual(outcome["author"], "saved")
			self.assertEqual(frappe.db.count("Sopho External Result", {"member": self.member}), 0)
			self.assertEqual(frappe.db.count("LMS Course Progress", {"member": self.member, "lesson": self.lesson}), 0)
			self.assertEqual(self.score(self.a)()["status"], "accepted")
		else:
			self.assertIsInstance(outcome["author"], frappe.QueryDeadlockError)
			self.assertEqual(outcome["writer"]["status"], "accepted")
			self.assertEqual(frappe.db.get_value("Sopho Placement", p, "active"), 0)
			self.assertEqual(switch_on(), "saved")
		frappe.db.commit()  # nosemgrep
		self.assertEqual(frappe.db.get_value("Sopho Placement", p, "active"), 1)
		self.assertEqual(frappe.db.count("Sopho External Result", {"member": self.member}), 1)
		self.assertEqual(connector.recompute_completion(self.member, self.lesson), "already_complete")

	def together(self, actions: dict, meet) -> dict:
		"""Each action on its own connection, all of them held at `meet` (a function patched to wait for
		the others at a barrier once it has first run in each) before any goes on: the interleaving a lock of an empty
		range would deadlock on. {label: answer | exception}."""
		site = frappe.local.site
		barrier = threading.Barrier(len(actions))
		outcome, errors = {}, []
		module, name = meet
		original = getattr(module, name)

		met = set()

		def waiting(*args, **kwargs):
			answer = original(*args, **kwargs)
			label = threading.current_thread().name
			if label in actions and label not in met:
				# Once per action: its first pass through `meet`.
				met.add(label)
				try:
					barrier.wait(timeout=10)
				except threading.BrokenBarrierError:
					# Not every action reached this point together: the interleaving was not made.
					errors.append((threading.current_thread().name, "the barrier was not reached by all"))
			return answer

		def run(label):
			try:
				frappe.init(site=site)
				frappe.connect()
				try:
					frappe.set_user("Administrator")
					frappe.local.conf[self.flag] = 1
					try:
						outcome[label] = actions[label]()
						frappe.db.commit()  # nosemgrep
					except Exception as e:
						frappe.db.rollback()
						outcome[label] = e
				finally:
					frappe.destroy()
			except Exception as e:
				errors.append((label, e))

		from unittest.mock import patch

		with patch.object(module, name, waiting):
			threads = [threading.Thread(target=run, args=(label,), name=label) for label in actions]
			for thread in threads:
				thread.start()
			for thread in threads:
				thread.join(timeout=TIMEOUT)
				self.assertFalse(thread.is_alive(), "a worker did not finish")
		self.assertEqual(errors, [])
		frappe.db.rollback()
		return outcome

	def test_first_keys_read_missing_together(self):
		"""Two courses' first keys and three creators of one course's, every creator past its read of the
		missing key before any inserts: none deadlocks (no locking read of a missing key), one key per
		course, every creator of one course answered the same key."""
		from lms.lms.test_helpers import BaseTestUtils as lms

		from sopho_lms import course_key

		course3 = lms._create_course(title=f"Sopho reissue third {self.key}", instructor=self.author).name
		self.courses.append(course3)
		chapter3 = lms._create_chapter(f"Reissue third chapter {self.key}", course3).name
		lesson3 = lms._create_lesson(f"Reissue lesson three {self.key}", chapter3, course3).name
		self.addCleanup(frappe.db.commit)
		self.addCleanup(frappe.db.delete, "Course Chapter", {"name": chapter3})
		self.addCleanup(frappe.db.delete, "Course Lesson", {"name": lesson3})
		frappe.db.delete("Sopho Course Key", {"course": ("in", self.courses)})
		frappe.db.set_value("Course Lesson", self.lesson2, {"chapter": self.chapter2, "course": self.course2})
		frappe.db.commit()  # nosemgrep

		def reserve(lesson):
			return lambda: connector.reserve_context_key(lesson)

		outcome = self.together({"one": reserve(self.lesson), "two": reserve(self.lesson2)}, (course_key, "locked_course_key"))
		self.assertEqual({label: answer["status"] for label, answer in outcome.items()}, {"one": "ok", "two": "ok"})
		outcome = self.together({f"c{i}": reserve(lesson3) for i in range(3)}, (course_key, "locked_course_key"))
		self.assertEqual(len({answer["context_key"] for answer in outcome.values()}), 1, outcome)
		self.assertEqual(frappe.db.count("Sopho Course Key", {"course": ("in", self.courses)}), 3)

	def test_first_reissues_lock_together(self):
		"""Two placements' first reissues by two authors (one author's are queued on their subject's row),
		both past their group's lock before either writes: no locking read of an empty group range, no
		deadlock."""
		from lms.lms.test_helpers import BaseTestUtils as lms

		from sopho_lms import reissue

		x, y = self.ordinary("x"), self.ordinary("y")
		second = lms._create_user(f"sopho-ri-author2-{self.key}@example.com", "Author", "Two", ["Course Creator"]).name
		frappe.get_doc(
			{"doctype": "Course Instructor", "parent": self.course, "parenttype": "LMS Course", "parentfield": "instructors", "instructor": second}
		).insert(ignore_permissions=True)
		frappe.db.commit()  # nosemgrep
		self.addCleanup(frappe.db.commit)
		self.addCleanup(frappe.db.delete, "User", {"name": second})
		self.addCleanup(frappe.db.delete, "Has Role", {"parent": second})
		self.addCleanup(frappe.db.delete, "Sopho Subject", {"user": second})

		def again(name, author):
			return lambda: connector.create_placement(self.lesson, "again", author, replaces=name, next_issue=False)["status"]

		outcome = self.together({"x": again(x, self.author), "y": again(y, second)}, (reissue, "members"))
		self.assertEqual(outcome, {"x": "created", "y": "created"})

	def test_a_mark_sees_the_current_issue_switched_off_after_its_snapshot(self):
		"""A mark run in a transaction whose snapshot predates the current issue's switching off: the
		lesson's placements read with shared locks show it off -- the mark completes nothing."""
		from sopho_lms import completion
		from sopho_lms.results import complete_safely

		with self.reissuing():
			connector.confirm_replacement(self.b, self.a)
			connector.record_result(self.a, self.member, sent(90, "2026-12-04T10:00:00Z"), source="Test")
		frappe.db.delete("LMS Course Progress", {"member": self.member})
		completion.add_mark(self.member, self.lesson)
		_discard_after_commit()
		frappe.db.commit()  # nosemgrep
		site = frappe.local.site
		snapshot_taken, switched = threading.Event(), threading.Event()
		outcome, errors = {}, []

		def sweep():
			try:
				frappe.init(site=site)
				frappe.connect()
				try:
					frappe.set_user("Administrator")
					frappe.get_all("Sopho Completion Mark", fields=["member", "lesson"])
					frappe.db.sql("select `name`, `active` from `tabSopho Placement` where `name` = %s", (self.b,))
					snapshot_taken.set()
					switched.wait(timeout=TIMEOUT)
					outcome["mark"] = completion._run_mark(self.member, self.lesson, complete_safely)
					frappe.db.commit()  # nosemgrep
				finally:
					frappe.destroy()
			except Exception as e:
				errors.append(e)
				snapshot_taken.set()

		thread = threading.Thread(target=sweep)
		thread.start()
		snapshot_taken.wait(timeout=TIMEOUT)
		frappe.db.set_value("Sopho Placement", self.b, "active", 0)
		frappe.db.commit()  # nosemgrep
		switched.set()
		thread.join(timeout=TIMEOUT)
		self.assertFalse(thread.is_alive(), "the mark did not finish")
		self.assertEqual(errors, [])
		self.assertEqual(outcome, {"mark": "inactive"})
		self.assertFalse(frappe.db.exists("LMS Course Progress", {"member": self.member, "lesson": self.lesson}))


def lost_transaction(answer) -> bool:
	"""A connector call's lost transaction (its whole answer) or a deadlock raised by anything else
	(an author's save)."""
	return isinstance(answer, Exception) or answer == {"status": "transaction_lost"}


class TestErasedFiles(NoNetwork, IntegrationTestCase):
	"""The deletion of an erased file (erased_files.py) against an upload of equal content on another
	connection, which the framework gives the erased File's address. The rows are committed."""

	def setUp(self):
		super().setUp()
		frappe.set_user("Administrator")
		self.key = frappe.generate_hash(length=8)
		doc = frappe.get_doc({"doctype": "File", "file_name": f"race-{self.key}.txt", "content": self.key, "is_private": 1}).insert()
		self.url, self.path = doc.file_url, doc.get_full_path()
		frappe.db.commit()  # nosemgrep
		privacy._delete_file(doc.name)
		# Killed between the commit and the deletion.
		_discard_after_commit()
		frappe.db.commit()  # nosemgrep
		self.assertEqual(self.recorded(), 1)

	def tearDown(self):
		frappe.db.rollback()
		frappe.db.sql("delete from `tabFile` where `file_url` = %s or `thumbnail_url` = %s", (self.url, self.url))
		frappe.db.sql(f"delete from `tab{erased_files.ERASED_FILE}` where `file` = %s", (erased_files._encoded(self.url),))
		frappe.db.commit()  # nosemgrep
		if os.path.exists(self.path):
			os.remove(self.path)
		super().tearDown()

	def recorded(self):
		frappe.db.rollback()
		return frappe.db.count(erased_files.ERASED_FILE, {"file": erased_files._encoded(self.url)})

	def upload(self, hold: float, commit: bool, started=None, field="file_url"):
		"""The upload's insert, held uncommitted for so long, on a connection of its own."""
		site, errors = frappe.local.site, []

		def run():
			try:
				frappe.init(site=site)
				frappe.connect()
				try:
					frappe.db.sql(f"insert into `tabFile` (`name`, `{field}`) values (%s, %s)", (f"r-{self.key}", self.url))
					if started:
						started.set()
					threading.Event().wait(hold)
					frappe.db.commit() if commit else frappe.db.rollback()  # nosemgrep
				finally:
					frappe.destroy()
			except Exception as error:
				errors.append(error)

		thread = threading.Thread(target=run)
		thread.start()
		return thread, errors

	def test_an_upload_that_is_not_committed_yet_keeps_its_file(self):
		for field in ("file_url", "thumbnail_url"):
			with self.subTest(field):
				if not self.recorded():
					frappe.db.sql("delete from `tabFile` where `name` = %s", (f"r-{self.key}",))
					erased_files.record(self.url)
					_discard_after_commit()
					frappe.db.commit()  # nosemgrep
				started = threading.Event()
				thread, errors = self.upload(HOLD_SECONDS, True, started, field)
				self.assertTrue(started.wait(TIMEOUT))
				erased_files.delete_recorded()
				thread.join(TIMEOUT)
				self.assertEqual(errors, [])
				self.assertTrue(os.path.exists(self.path))
				self.assertEqual(self.recorded(), 0)

	def test_an_upload_whose_row_comes_while_the_file_is_aside_gets_it_back(self):
		threads = []
		real = os.rename

		def meanwhile(old, new):
			real(old, new)
			started = threading.Event()
			threads.append(self.upload(HOLD_SECONDS, True, started))
			self.assertTrue(started.wait(TIMEOUT))

		with patch("sopho_lms.erased_files.os.rename", side_effect=meanwhile):
			erased_files.delete_recorded()
		threads[0][0].join(TIMEOUT)
		self.assertEqual(threads[0][1], [])
		self.assertTrue(os.path.exists(self.path))
		self.assertEqual(self.recorded(), 0)

	def insert_again(self, reached: str, meanwhile, commit=True):
		"""File.insert of the same content by a transaction that began before the erasure, so that the framework
		gives it the erased File's address; meanwhile runs here while it stands after the named hook."""
		site, result, errors = frappe.local.site, [], []
		began, erased, stands, go = (threading.Event() for _event in range(4))
		real = getattr(erased_files, reached)

		def hook(doc, method=None):
			real(doc)
			if threading.current_thread() is thread:
				stands.set()
				go.wait(TIMEOUT)

		def run():
			try:
				frappe.init(site=site)
				frappe.connect()
				try:
					frappe.set_user("Administrator")
					frappe.db.sql("select count(*) from `tabFile`")
					began.set()
					erased.wait(TIMEOUT)
					doc = frappe.get_doc({"doctype": "File", "file_name": f"again-{self.key}.txt", "content": self.key, "is_private": 1}).insert()
					result.append((doc.name, doc.file_url, privacy._file_path(doc.file_url)))
					frappe.db.commit() if commit else frappe.db.rollback()  # nosemgrep
				finally:
					frappe.destroy()
			except Exception as error:
				errors.append(error)
				stands.set()

		# The File row again, committed, then the upload's snapshot, then the erasure.
		doc = frappe.get_doc({"doctype": "File", "file_name": f"race-{self.key}.txt", "content": self.key, "is_private": 1}).insert()
		self.url, self.path = doc.file_url, doc.get_full_path()
		frappe.db.commit()  # nosemgrep
		thread = threading.Thread(target=run)
		with patch.object(erased_files, reached, side_effect=hook):
			thread.start()
			self.assertTrue(began.wait(TIMEOUT))
			privacy._delete_file(doc.name)
			_discard_after_commit()
			frappe.db.commit()  # nosemgrep
			erased.set()
			self.assertTrue(stands.wait(TIMEOUT))
			try:
				meanwhile(go)
			finally:
				go.set()
			thread.join(TIMEOUT)
		self.assertEqual(errors, [])
		((name, url, path),) = result
		frappe.db.rollback()
		self.addCleanup(self.forget, name, path)
		return url

	def forget(self, name, path):
		frappe.db.sql("delete from `tabFile` where `name` = %s", (name,))
		frappe.db.commit()  # nosemgrep
		if os.path.exists(path):
			os.remove(path)

	def content(self, url=None):
		with open(privacy._file_path(url or self.url)) as data:
			return data.read()

	def test_a_real_upload_that_was_given_the_erased_address(self):
		erased_files.delete_recorded()
		# After its insert, not committed: the deletion waits for it.
		url = self.insert_again("keep_uploaded_file", lambda go: (threading.Timer(HOLD_SECONDS, go.set).start(), erased_files.delete_recorded()))
		self.assertEqual((url, self.content(), self.recorded()), (self.url, self.key, 0))

	def test_a_real_upload_whose_file_goes_before_its_insert(self):
		erased_files.delete_recorded()
		inserted = threading.Event()
		real = frappe.model.document.Document.db_insert

		def insert(document, *args, **kwargs):
			if document.doctype == "File" and threading.current_thread() is not threading.main_thread():
				# The framework has looked at the disk for the last time; the deletion runs whole before the row.
				gone.append(run_deletion())
			answer = real(document, *args, **kwargs)
			inserted.set()
			return answer

		def run_deletion():
			wanted.set()
			return done.wait(TIMEOUT)

		gone, wanted, done = [], threading.Event(), threading.Event()

		def meanwhile(go):
			go.set()
			self.assertTrue(wanted.wait(TIMEOUT))
			erased_files.delete_recorded()
			self.assertFalse(os.path.exists(self.path))
			done.set()

		with patch.object(frappe.model.document.Document, "db_insert", autospec=True, side_effect=insert):
			url = self.insert_again("remember_uploaded_file", meanwhile)
		self.assertEqual((gone, inserted.is_set()), ([True], True))
		self.assertEqual((url, self.content(), self.recorded()), (self.url, self.key, 0))

	def before_the_hooks_look(self, meanwhile, commit=True):
		"""insert_again, with meanwhile run between the framework's look at the disk and the hook's."""
		real = erased_files.remember_uploaded_file
		looked, done = threading.Event(), threading.Event()

		def remember(doc, method=None):
			if threading.current_thread() is not threading.main_thread():
				looked.set()
				done.wait(TIMEOUT)
			real(doc)

		def run():
			looked.wait(TIMEOUT)
			meanwhile()
			done.set()

		other = threading.Thread(target=run)
		with patch.object(erased_files, "remember_uploaded_file", side_effect=remember):
			other.start()
			url = self.insert_again("keep_uploaded_file", lambda go: go.set(), commit)
		other.join(TIMEOUT)
		return url

	def test_a_real_upload_whose_address_another_file_took(self):
		"""Told by the content, also of a file of the same size, and by the row being gone for everybody but
		this upload's snapshot. Rolled back, the upload takes nobody's file along."""
		erased_files.delete_recorded()
		for theirs in ("another's file", "x" * len(self.key)):
			for commit in (True, False):
				with self.subTest(theirs, commit=commit):

					def take(theirs=theirs):
						with open(self.path, "w") as out:
							out.write(theirs)

					url = self.before_the_hooks_look(take, commit)
					self.assertNotEqual(url, self.url)
					self.assertEqual(self.content(), theirs)
					self.assertEqual(os.path.exists(privacy._file_path(url)), commit)
					if commit:
						self.assertEqual(self.content(url), self.key)
						frappe.db.sql("delete from `tabFile` where `file_url` = %s", (url,))
						frappe.db.commit()  # nosemgrep
						os.remove(privacy._file_path(url))
					os.remove(self.path)

	def test_the_source_of_a_copy_is_judged_by_its_row_of_now(self):
		erased_files.delete_recorded()
		doc = frappe.get_doc({"doctype": "File", "file_name": f"source-{self.key}.txt", "content": self.key, "is_private": 1}).insert()
		path = doc.get_full_path()
		self.addCleanup(self.forget, doc.name, path)
		frappe.db.commit()  # nosemgrep
		copy = frappe.copy_doc(doc)
		copy.flags.copy_from_existing_file = True
		with open(path, "w") as out:
			out.write("another's")
		frappe.db.sql("select count(*) from `tabFile`")  # This transaction's snapshot.
		self.assertTrue(erased_files._is_given(copy, path))  # Another reading of its file, for all it can tell.
		frappe.db.rollback()
		frappe.db.sql("select count(*) from `tabFile`")
		site, errors = frappe.local.site, []

		def move():
			try:
				frappe.init(site=site)
				frappe.connect()
				try:
					frappe.db.sql("update `tabFile` set `file_url` = '/private/files/elsewhere.txt' where `name` = %s", (doc.name,))
					frappe.db.commit()  # nosemgrep
				finally:
					frappe.destroy()
			except Exception as error:
				errors.append(error)

		thread = threading.Thread(target=move)
		thread.start()
		thread.join(TIMEOUT)
		self.assertEqual(errors, [])
		self.assertFalse(erased_files._is_given(copy, path))
		# Also a copy by the address alone, which has no hash.
		copy.content_hash = None
		self.assertFalse(erased_files._is_given(copy, path))
		frappe.db.rollback()

	def test_a_real_upload_whose_file_went_before_the_hooks_look(self):
		erased_files.delete_recorded()
		url = self.before_the_hooks_look(lambda: os.remove(self.path))
		self.assertEqual((url, self.content()), (self.url, self.key))

	def test_an_upload_that_is_rolled_back_keeps_nothing(self):
		started = threading.Event()
		thread, errors = self.upload(HOLD_SECONDS, False, started)
		self.assertTrue(started.wait(TIMEOUT))
		erased_files.delete_recorded()
		thread.join(TIMEOUT)
		self.assertEqual(errors, [])
		self.assertFalse(os.path.exists(self.path))
		self.assertEqual(self.recorded(), 0)

	def test_two_runs_at_once(self):
		site, errors, inside = frappe.local.site, [], threading.Event()
		moves = []
		real = os.rename

		def rename(old, new):
			real(old, new)
			moves.append(1)
			inside.set()
			threading.Event().wait(HOLD_SECONDS)

		def run():
			frappe.init(site=site)
			frappe.connect()
			try:
				erased_files.delete_recorded()
			except Exception as error:
				errors.append(error)
			finally:
				frappe.destroy()

		with patch("sopho_lms.erased_files.os.rename", side_effect=rename):
			thread = threading.Thread(target=run)
			thread.start()
			self.assertTrue(inside.wait(TIMEOUT))
			# Waits for the first run's records, and finds them gone.
			erased_files.delete_recorded()
			self.assertFalse(os.path.exists(self.path))
			thread.join(TIMEOUT)
		self.assertEqual((errors, moves), ([], [1]))
		self.assertEqual(self.recorded(), 0)

	def test_the_isolation_level_and_the_other_callbacks_are_left_alone(self):
		ran = []
		frappe.db.after_commit.add(erased_files.delete_recorded)
		frappe.db.after_commit.add(lambda: ran.append(1))
		with patch.object(erased_files, "_named", side_effect=frappe.QueryTimeoutError("held")), patch.object(frappe, "log_error"):
			frappe.db.commit()  # nosemgrep
		self.assertEqual(ran, [1])
		self.assertEqual(frappe.db.sql("select @@session.tx_isolation")[0][0], "REPEATABLE-READ")
		# Also of the transaction the callback leaves behind: what another commits meanwhile is not seen.
		count = "select count(*) from `tabFile` where `file_url` = %s"
		self.assertEqual(frappe.db.sql(count, (self.url,))[0][0], 0)
		thread, errors = self.upload(0, True)
		thread.join(TIMEOUT)
		self.assertEqual((errors, frappe.db.sql(count, (self.url,))[0][0]), ([], 0))
		self.assertEqual(self.recorded(), 1)
		self.assertTrue(os.path.exists(self.path))
