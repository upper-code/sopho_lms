# SPDX-FileCopyrightText: 2026 Egor Surov
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Placements in real LMS courses: who manages them, what a change of one does to learners.

Course fixtures come from LMS's own test helpers; each test runs in their savepoint."""

import json
from types import SimpleNamespace
from unittest.mock import patch

import frappe
from lms.lms.test_helpers import BaseTestUtils

from sopho_lms import lms_compat, overrides, rejudge

from sopho_lms.completion import as_member, run_marks
from sopho_lms.gate import is_scorm_lesson
from sopho_lms.results import apply_score
from sopho_lms.tests.network import NoNetwork


def sent(given, timestamp, maximum=100):
	return {
		"score_given": given,
		"score_maximum": maximum,
		"activity_progress": "Completed",
		"grading_progress": "FullyGraded",
		"timestamp": timestamp,
	}


class TestPlacements(NoNetwork, BaseTestUtils):
	def setUp(self):
		super().setUp()
		key = frappe.generate_hash(length=6)
		self.author = self._create_user(f"sopho-author-{key}@example.com", "Author", "T", ["Course Creator"]).name
		self.other = self._create_user(f"sopho-other-{key}@example.com", "Other", "T", ["Course Creator"]).name
		self.member = self._create_user(f"sopho-member-{key}@example.com", "Member", "T", ["LMS Student"]).name
		self.course = self._create_course(title=f"Sopho test {key}", instructor=self.author).name
		self.chapter = self._create_chapter(f"Chapter {key}", self.course).name
		self._create_chapter_reference(self.course, self.chapter)
		self.lesson = self._create_lesson(f"Lesson {key}", self.chapter, self.course).name
		self._create_lesson_reference(self.chapter, self.lesson)
		self._create_enrollment(self.member, self.course)

	def tearDown(self):
		# What the test queued for after a commit goes with its writes (a savepoint rollback
		# leaves the queue alone, and a later commit would run it).
		frappe.db.after_commit.reset()
		super().tearDown()

	def placement(self, user=None, **values):
		frappe.set_user(user or self.author)
		try:
			doc = frappe.get_doc(
				{
					"doctype": "Sopho Placement",
					"title": "exam",
					"lesson": self.lesson,
					"required": 1,
					"active": 1,
					"completion_rule": "Passed",
					"pass_percent": 80,
					**values,
				}
			)
			doc.insert()
			return doc
		finally:
			frappe.set_user("Administrator")

	def progress(self):
		return frappe.db.get_value("LMS Course Progress", {"lesson": self.lesson, "member": self.member}, "status")

	def test_only_an_author_of_the_course_manages_its_placements(self):
		with self.assertRaises(frappe.PermissionError):
			self.placement(user=self.other)
		placement = self.placement()

		frappe.set_user(self.other)
		doc = frappe.get_doc("Sopho Placement", placement.name)
		self.assertFalse(frappe.has_permission("Sopho Placement", "write", doc, user=self.other))
		self.assertFalse(frappe.has_permission("Sopho Placement", "read", doc, user=self.other))
		self.assertNotIn(placement.name, frappe.get_list("Sopho Placement", pluck="name"))
		doc.pass_percent = 0
		with self.assertRaises(frappe.PermissionError):
			doc.save()

		frappe.set_user(self.author)
		self.assertIn(placement.name, frappe.get_list("Sopho Placement", pluck="name"))
		doc = frappe.get_doc("Sopho Placement", placement.name)
		doc.pass_percent = 70
		doc.save()

	def test_no_placement_in_a_scorm_lesson(self):
		frappe.db.set_value("Course Chapter", self.chapter, "is_scorm_package", 1)
		self.assertTrue(is_scorm_lesson(self.lesson))
		with self.assertRaises(frappe.ValidationError):
			self.placement()

	def test_a_lesson_with_a_placement_does_not_become_scorm(self):
		self.placement()
		chapter = frappe.get_doc("Course Chapter", self.chapter)
		chapter.is_scorm_package = 1
		with self.assertRaises(frappe.ValidationError):
			chapter.save()

	def test_unfinished_rows_go_when_the_placement_starts_requiring(self):
		frappe.db.sql(
			"""insert into `tabLMS Course Progress` (name, creation, modified, owner, modified_by, docstatus, idx,
			lesson, chapter, course, member, status)
			values (%s, now(), now(), 'Administrator', 'Administrator', 0, 0, %s, %s, %s, %s, 'Partially Complete')""",
			("sopho-test-" + frappe.generate_hash(length=6), self.lesson, self.chapter, self.course, self.member),
		)
		self.placement()
		self.assertIsNone(self.progress())

	def test_a_lower_pass_mark_completes_retroactively_and_a_higher_one_takes_nothing(self):
		placement = self.placement(pass_percent=80)
		answer = apply_score(placement.name, self.member, sent(70, "2026-12-04T10:00:00Z"), source="Test")
		self.assertFalse(answer["passed"])
		self.assertIsNone(self.progress())

		frappe.set_user(self.author)
		doc = frappe.get_doc("Sopho Placement", placement.name)
		doc.pass_percent = 65
		doc.save()
		frappe.set_user("Administrator")
		# Queued for the background, not judged in the author's request.
		self.assertEqual(frappe.db.get_value("Sopho Placement", placement.name, "rejudge_status"), "Queued")
		self.assertEqual(frappe.db.get_value("Sopho External Result", answer["result"], "passed"), 0)
		self.assertEqual(rejudge.run(placement.name, commit=False), "Done")
		self.assertEqual(frappe.db.get_value("Sopho External Result", answer["result"], "passed"), 1)
		self.assertIsNone(self.progress())
		self.assertEqual(run_marks([(self.member, self.lesson)], commit=False), {(self.member, self.lesson): "completed"})
		self.assertEqual(self.progress(), "Complete")
		self.assertFalse(frappe.db.exists("Sopho Completion Mark", {"member": self.member}))

		doc.reload()
		doc.pass_percent = 90
		doc.save()
		self.assertEqual(frappe.db.get_value("Sopho External Result", answer["result"], "passed"), 1)
		self.assertEqual(self.progress(), "Complete")

	def test_two_placements_complete_together(self):
		first = self.placement(pass_percent=57)
		second = self.placement(pass_percent=58)
		one = apply_score(first.name, self.member, sent(57, "2026-12-04T10:00:00Z"), source="Test")
		two = apply_score(second.name, self.member, sent(29, "2026-12-04T10:00:00Z", maximum=50), source="Test")
		self.assertEqual((one["passed"], one["completion"]), (True, "other_sopho_pending"))
		self.assertEqual((two["passed"], two["completion"]), (True, "completed"))
		self.assertEqual(self.progress(), "Complete")

	def test_completing_as_the_member_keeps_the_callers_request(self):
		frappe.set_user(self.author)
		frappe.local.form_dict = frappe._dict(cmd="caller.method", keep="me")
		frappe.local.session.data = frappe._dict(csrf_token="caller-token")
		perms = frappe.get_user()
		with as_member(self.member):
			self.assertEqual(frappe.session.user, self.member)
			self.assertEqual(frappe.get_user().name, self.member)
		self.assertEqual(frappe.session.user, self.author)
		self.assertEqual(frappe.form_dict, {"cmd": "caller.method", "keep": "me"})
		self.assertEqual(frappe.session.data, {"csrf_token": "caller-token"})
		self.assertIs(frappe.get_user(), perms)

	def test_a_missing_lms_internal_fails_only_lessons_with_a_placement(self):
		"""LMS drops two helpers sopho_lms uses: a plain lesson still completes through the
		override, a lesson with a placement fails instead of completing unchecked."""
		key = frappe.generate_hash(length=4)
		plain = self._create_lesson(f"Plain {key}", self.chapter, self.course).name
		self.placement()
		gone = ("lms.lms.doctype.course_lesson.course_lesson", "no_such_function")
		with patch.dict(lms_compat.USED, {"get_lesson_course": gone, "get_course_progress": gone}):
			self.assertTrue(lms_compat.check())
			frappe.set_user(self.member)
			overrides.save_progress(plain)
			with self.assertRaises(AttributeError):
				overrides.save_progress(self.lesson)
			frappe.set_user("Administrator")
		self.assertEqual(
			frappe.db.get_value("LMS Course Progress", {"lesson": plain, "member": self.member}, "status"), "Complete"
		)
		self.assertIsNone(self.progress())

	def test_re_judging_goes_in_chunks_and_a_new_loosening_starts_over(self):
		placement = self.placement(pass_percent=90)
		members = [self.member] + [
			self._create_user(f"sopho-rj-{i}-{frappe.generate_hash(length=6)}@example.com", "R", "J", ["LMS Student"]).name
			for i in range(3)
		]
		for given, member in zip((50, 60, 70, 80), members, strict=True):
			apply_score(placement.name, member, sent(given, "2026-12-04T10:00:00Z"), source="Test")
		frappe.set_user(self.author)
		doc = frappe.get_doc("Sopho Placement", placement.name)
		doc.pass_percent = 75
		doc.save()
		state = frappe.db.get_value("Sopho Placement", placement.name, ["rejudge_generation", "rejudge_status"], as_dict=True)
		self.assertEqual((state.rejudge_generation, state.rejudge_status), (1, "Queued"))

		# One chunk of two, then a newer loosening: the run starts over with the current rule.
		first = frappe.db.get_value(
			"Sopho Placement", placement.name, ["rejudge_status", "rejudge_generation", "rejudge_cursor", "rejudge_checked", "rejudge_passed"], as_dict=True
		)
		finished = rejudge._chunk(placement.name, first, 2, commit=False)
		self.assertFalse(finished)
		self.assertEqual(frappe.db.get_value("Sopho Placement", placement.name, ["rejudge_status", "rejudge_checked"]), ("Running", 2))
		doc.reload()
		doc.pass_percent = 55
		doc.save()
		frappe.set_user("Administrator")
		self.assertEqual(rejudge.run(placement.name, commit=False, chunk=2), "Done")
		self.assertEqual(frappe.db.get_value("Sopho Placement", placement.name, "rejudge_generation"), 2)
		passed = frappe.get_all("Sopho External Result", filters={"placement": placement.name, "passed": 1}, pluck="member")
		self.assertEqual(sorted(passed), sorted(members[1:]))

	def test_a_stale_form_does_not_overwrite_the_re_judging_state(self):
		placement = self.placement(pass_percent=80)
		frappe.set_user(self.author)
		doc = frappe.get_doc("Sopho Placement", placement.name)
		doc.pass_percent = 70
		doc.save()
		stale = frappe.get_doc("Sopho Placement", placement.name)
		rejudge.run(placement.name, commit=False)
		stale.title = "renamed"
		stale.save()
		frappe.set_user("Administrator")
		self.assertEqual(frappe.db.get_value("Sopho Placement", placement.name, "rejudge_status"), "Done")

	def test_a_completion_that_fails_is_marked_and_brought_up_to_date_later(self):
		placement = self.placement()
		failing = patch("sopho_lms.completion.complete_lesson_for", side_effect=frappe.QueryTimeoutError("lock wait"))
		with failing:
			answer = apply_score(placement.name, self.member, sent(90, "2026-12-04T10:00:00Z"), source="Test")
		self.assertEqual((answer["passed"], answer["completion"]), (True, "failed"))
		self.assertIsNone(self.progress())
		mark = {"member": self.member, "lesson": self.lesson}
		self.assertTrue(frappe.db.exists("Sopho Completion Mark", mark))
		# The sweep's path: the marks whose time has come, each run on its own. A run that fails
		# again keeps the mark and puts it off, longer each time -- it is never dropped.
		frappe.db.set_value("Sopho Completion Mark", mark, "next_attempt", "2026-01-01 00:00:00", update_modified=False)
		with failing:
			self.assertEqual(run_marks(commit=False), {(self.member, self.lesson): "failed"})
		first = frappe.db.get_value("Sopho Completion Mark", mark, ["attempts", "next_attempt"], as_dict=True)
		self.assertEqual(first.attempts, 1)
		self.assertEqual(run_marks(commit=False), {})
		with failing:
			self.assertEqual(run_marks([(self.member, self.lesson)], commit=False), {(self.member, self.lesson): "failed"})
		second = frappe.db.get_value("Sopho Completion Mark", mark, ["attempts", "next_attempt"], as_dict=True)
		self.assertEqual(second.attempts, 2)
		self.assertGreater(second.next_attempt, first.next_attempt)
		frappe.db.set_value("Sopho Completion Mark", mark, "next_attempt", "2026-01-01 00:00:00", update_modified=False)
		self.assertEqual(run_marks(commit=False), {(self.member, self.lesson): "completed"})
		self.assertEqual(self.progress(), "Complete")
		self.assertFalse(frappe.db.exists("Sopho Completion Mark", {"member": self.member}))
		self.assertEqual(run_marks([(self.member, self.lesson)], commit=False), {(self.member, self.lesson): None})

	def test_a_lock_wait_timeout_reading_the_lessons_course_again_keeps_the_result_or_loses_it_whole(self):
		"""A result's writer whose snapshot has the lesson in another course than the placement reads
		it again with shared locks, under a savepoint: a lock wait timeout there leaves the completion
		to a mark and keeps the result -- unless the database rolled the whole transaction back with it
		(innodb_rollback_on_timeout): the rollback to the savepoint fails, and the result is recorded
		again from the start (TransactionLost), never answered "accepted" without its row."""
		from sopho_lms import results

		placement = self.placement()
		frappe.db.set_value("Sopho Placement", placement.name, "course", f"renamed-{frappe.generate_hash(length=6)}")
		timeout = patch("sopho_lms.placements.locked_lesson_course", side_effect=frappe.QueryTimeoutError("lock wait"))
		with timeout:
			answer = apply_score(placement.name, self.member, sent(90, "2026-12-04T10:00:00Z"), source="Test")
		self.assertEqual((answer["status"], answer["passed"], answer["completion"]), ("accepted", True, "failed"))
		self.assertTrue(frappe.db.exists("Sopho External Result", answer["result"]))
		self.assertTrue(frappe.db.exists("Sopho Completion Mark", {"member": self.member, "lesson": self.lesson}))

		real_rollback = frappe.db.rollback

		def rollback(*args, save_point=None, **kwargs):
			if save_point == results.SAVEPOINT:
				raise Exception("SAVEPOINT sopho_completion does not exist")
			return real_rollback(*args, save_point=save_point, **kwargs)

		with (
			timeout,
			patch.object(frappe.db, "rollback", rollback),
			patch.object(results, "_lose_transaction") as lost,
			self.assertRaises(results.TransactionLost),
		):
			apply_score(placement.name, self.member, sent(95, "2026-12-04T10:05:00Z"), source="Test", retry_lost_transaction=False)
		lost.assert_called_once_with()

	def test_a_lesson_whose_course_was_not_known_in_the_snapshot_is_left_to_a_mark(self):
		"""The snapshot had LMS's two records of the lesson's course apart (no course), and they agree
		now: the completion compares the snapshot's course with the one committed now (after the
		member's lock) and leaves the lesson to a mark ("failed"), not "no_course", which no mark
		follows."""
		from sopho_lms.completion import complete_lesson_for

		self.placement()
		with patch("sopho_lms.placements.lesson_course", return_value=None):
			self.assertEqual(complete_lesson_for(self.member, self.lesson), "failed")
		frappe.db.set_value("Course Lesson", self.lesson, "course", None)
		self.assertEqual(complete_lesson_for(self.member, self.lesson), "no_course")

	def test_a_mark_for_a_pass_of_another_course_completes_nothing(self):
		"""A mark whose pass was scored in another course than the lesson's now (the lesson moved after
		the mark was made, or while its writer's lock wait ran out) is dropped as "moved"."""
		from sopho_lms.completion import add_mark

		placement = self.placement(required=0)
		answer = apply_score(placement.name, self.member, sent(90, "2026-12-04T10:00:00Z"), source="Test")
		frappe.db.delete("LMS Course Progress", {"member": self.member})
		frappe.db.set_value("Sopho External Result", answer["result"], "course", "elsewhere")
		add_mark(self.member, self.lesson)
		self.assertEqual(run_marks([(self.member, self.lesson)], commit=False), {(self.member, self.lesson): "moved"})
		self.assertIsNone(self.progress())
		self.assertFalse(frappe.db.exists("Sopho Completion Mark", {"member": self.member}))
		frappe.db.set_value("Sopho External Result", answer["result"], "course", self.course)
		add_mark(self.member, self.lesson)
		self.assertEqual(run_marks([(self.member, self.lesson)], commit=False), {(self.member, self.lesson): "completed"})

	def test_a_live_lesson_placement_does_not_hold_the_lesson_or_the_certificate(self):
		"""A placement that is not required (a live lesson: attendance, no score) holds nothing."""
		from sopho_lms.certificate import guard_certificate

		self.placement(required=0, completion_rule="Attempted")
		frappe.set_user(self.member)
		try:
			overrides.save_progress(self.lesson, self.course)
		finally:
			frappe.set_user("Administrator")
		self.assertEqual(self.progress(), "Complete")
		guard_certificate(frappe.get_doc({"doctype": "LMS Certificate", "member": self.member, "course": self.course}))

	def test_the_page_says_exam_passed_and_lesson_completed_from_lms(self):
		from sopho_lms.www.sopho import placement as page

		first = self.placement()
		self.placement(title="second exam")
		apply_score(first.name, self.member, sent(90, "2026-12-04T10:00:00Z"), source="Test")

		def context():
			frappe.set_user(self.member)
			frappe.local.form_dict = frappe._dict(placement=first.name)
			try:
				return page.get_context(frappe._dict())
			finally:
				frappe.set_user("Administrator")

		shown = context()
		self.assertEqual((shown.result.passed, shown.lesson_complete), (True, False))
		frappe.db.set_value("Sopho Placement", {"lesson": self.lesson, "name": ("!=", first.name)}, "active", 0)
		frappe.db.delete("Sopho Completion Mark", {"member": self.member})
		self.assertEqual(run_marks([(self.member, self.lesson)], commit=False), {(self.member, self.lesson): None})
		self.assertEqual(frappe.db.get_value("LMS Course Progress", {"lesson": self.lesson, "member": self.member}), None)
		from sopho_lms.connector import recompute_completion

		self.assertEqual(recompute_completion(self.member, self.lesson), "completed")
		self.assertEqual(context().lesson_complete, True)

	def test_the_results_page_pages_in_a_stable_order(self):
		from sopho_lms.www.sopho import results as page

		first = self.placement(title="first")
		second = self.placement(title="second")
		for placement in (first, second):
			apply_score(placement.name, self.member, sent(90, "2026-12-04T10:00:00Z"), source="Test")

		def shown(number):
			# The learner's own page; a course's is its gradebook (test_gradebook).
			frappe.set_user(self.member)
			frappe.local.form_dict = frappe._dict(page=str(number))
			try:
				with patch.object(page, "PAGE_LENGTH", 1):
					context = page.get_context(frappe._dict())
				return [row.placement for row in context.rows], context.has_next
			finally:
				frappe.set_user("Administrator")

		expected = sorted((first.name, second.name))
		self.assertEqual(shown(1), ([expected[0]], True))
		self.assertEqual(shown(2), ([expected[1]], False))

	def test_a_second_run_of_one_generation_moves_nothing_twice(self):
		placement = self.placement(pass_percent=90)
		apply_score(placement.name, self.member, sent(70, "2026-12-04T10:00:00Z"), source="Test")
		frappe.set_user(self.author)
		doc = frappe.get_doc("Sopho Placement", placement.name)
		doc.pass_percent = 60
		doc.save()
		frappe.set_user("Administrator")
		fields = ["rejudge_status", "rejudge_generation", "rejudge_cursor"]
		stale = frappe.db.get_value("Sopho Placement", placement.name, fields, as_dict=True)
		self.assertEqual(rejudge.run(placement.name, commit=False), "Done")
		done = frappe.db.get_value("Sopho Placement", placement.name, ["rejudge_cursor", "rejudge_checked"], as_dict=True)
		# The slower run of the same generation finds the cursor moved: it writes nothing.
		self.assertIs(rejudge._chunk(placement.name, stale, 10, commit=False), False)
		self.assertEqual(
			frappe.db.get_value("Sopho Placement", placement.name, ["rejudge_cursor", "rejudge_checked"], as_dict=True), done
		)
		# Nor does its late failure undo the other run's Done.
		with patch.object(frappe.db, "commit"):
			self.assertEqual(rejudge._fail(placement.name, stale.rejudge_generation), "Failed")
		self.assertEqual(frappe.db.get_value("Sopho Placement", placement.name, "rejudge_status"), "Done")

	def loosened(self, pass_percent=90, given=70):
		placement = self.placement(pass_percent=pass_percent)
		apply_score(placement.name, self.member, sent(given, "2026-12-04T10:00:00Z"), source="Test")
		frappe.set_user(self.author)
		doc = frappe.get_doc("Sopho Placement", placement.name)
		doc.pass_percent = 60
		doc.save()
		frappe.set_user("Administrator")
		return placement

	def test_a_member_renamed_before_the_lock_is_judged_under_the_new_name(self):
		placement = self.loosened()
		names = frappe.get_all("Sopho External Result", filters={"placement": placement.name}, pluck="name")
		generation = frappe.db.get_value("Sopho Placement", placement.name, "rejudge_generation")
		renamed = "sopho-renamed-" + frappe.generate_hash(length=6) + "@example.com"
		frappe.rename_doc("User", self.member, renamed, force=True)
		self.assertEqual(rejudge._judge_member(placement.name, generation, self.member, names, commit=False), 1)
		self.assertEqual(frappe.db.get_value("Sopho External Result", names[0], ["member", "passed"]), (renamed, 1))

	def test_the_sweep_leaves_a_waiting_or_live_job_and_replaces_an_abandoned_one(self):
		from datetime import datetime, timedelta, timezone

		from rq.job import JobStatus

		placement = self.loosened()
		frappe.db.set_value(
			"Sopho Placement", placement.name, "rejudge_updated", "2026-01-01 00:00:00", update_modified=False
		)

		def sweep_with(job):
			with patch("frappe.utils.background_jobs.get_job", return_value=job), patch.object(rejudge, "enqueue_now") as enqueue:
				rejudge.resume(commit=False)
			return enqueue.called

		class Job:
			def __init__(self, status, beat, started=None):
				self.status, self.last_heartbeat, self.started_at, self.deleted = status, beat, started, False

			def get_status(self, refresh=True):
				return self.status

			def delete(self):
				self.deleted = True

		now = datetime.now(timezone.utc)
		waiting = Job(JobStatus.QUEUED, None)
		self.assertFalse(sweep_with(waiting))
		# Live: a recent heartbeat, or -- a worker that does not fork beats none -- started
		# within the job's timeout (naive UTC, as RQ may store it).
		live = Job(JobStatus.STARTED, now)
		self.assertFalse(sweep_with(live))
		quiet = Job(JobStatus.STARTED, None, started=(now - timedelta(minutes=20)).replace(tzinfo=None))
		self.assertFalse(sweep_with(quiet))
		self.assertFalse(waiting.deleted or live.deleted or quiet.deleted)
		abandoned = Job(JobStatus.STARTED, now - timedelta(hours=1))
		self.assertTrue(sweep_with(abandoned))
		self.assertTrue(abandoned.deleted)
		silent = Job(JobStatus.STARTED, None)
		self.assertTrue(sweep_with(silent))
		self.assertTrue(silent.deleted)
		self.assertTrue(sweep_with(None))

	def test_a_run_past_its_deadline_takes_no_more_members(self):
		placement = self.loosened()
		state = frappe.db.get_value(
			"Sopho Placement", placement.name, ["rejudge_status", "rejudge_generation", "rejudge_cursor"], as_dict=True
		)
		self.assertIs(rejudge._chunk(placement.name, state, 10, commit=False, deadline=0), False)
		self.assertEqual(frappe.get_all("Sopho External Result", filters={"placement": placement.name, "passed": 1}), [])
		self.assertEqual(frappe.db.get_value("Sopho Placement", placement.name, "rejudge_cursor"), state.rejudge_cursor)

	def test_a_run_stopped_by_its_deadline_moves_past_what_it_judged(self):
		placement = self.placement(pass_percent=90)
		failing = self.member
		passing = self._create_user(f"sopho-dl-{frappe.generate_hash(length=6)}@example.com", "D", "L", ["LMS Student"]).name
		apply_score(placement.name, failing, sent(10, "2026-12-04T10:00:00Z"), source="Test")
		apply_score(placement.name, passing, sent(70, "2026-12-04T10:00:00Z"), source="Test")
		frappe.set_user(self.author)
		doc = frappe.get_doc("Sopho Placement", placement.name)
		doc.pass_percent = 60
		doc.save()
		frappe.set_user("Administrator")
		rows = frappe.get_all(
			"Sopho External Result", filters={"placement": placement.name}, fields=["name", "member"], order_by="name asc"
		)
		fields = ["rejudge_status", "rejudge_generation", "rejudge_cursor"]
		state = frappe.db.get_value("Sopho Placement", placement.name, fields, as_dict=True)
		# The deadline passes after the first member: the cursor moves past that member's row.
		clock = iter([0, 10])
		with patch.object(rejudge, "time", SimpleNamespace(monotonic=lambda: next(clock))):
			self.assertIs(rejudge._chunk(placement.name, state, 10, commit=False, deadline=5), False)
		self.assertEqual(frappe.db.get_value("Sopho Placement", placement.name, "rejudge_cursor"), rows[0].name)
		# The next run goes on from there and judges the other member.
		self.assertEqual(rejudge.run(placement.name, commit=False), "Done")
		self.assertEqual(
			frappe.get_all("Sopho External Result", filters={"placement": placement.name, "passed": 1}, pluck="member"),
			[passing],
		)

	def other_course_lesson(self):
		key = frappe.generate_hash(length=6)
		course = self._create_course(title=f"Sopho other {key}", instructor=self.author).name
		chapter = self._create_chapter(f"Other chapter {key}", course).name
		self._create_chapter_reference(course, chapter)
		lesson = self._create_lesson(f"Other lesson {key}", chapter, course).name
		self._create_lesson_reference(chapter, lesson)
		return course, chapter, lesson

	def test_a_placement_scored_without_a_course_stays_with_its_lesson(self):
		"""Results stored without a course (the lesson's course was not known when they came) pin
		the placement to its lesson: it takes the lesson's course once known, and is not pointed
		at a lesson of a known course."""
		placement = self.placement()
		frappe.db.set_value("Sopho Placement", placement.name, "course", None)
		apply_score(placement.name, self.member, sent(10, "2026-12-04T10:00:00Z"), source="Test")
		self.assertIsNone(frappe.db.get_value("Sopho External Result", {"placement": placement.name}, "course"))
		_, _, lesson = self.other_course_lesson()
		doc = frappe.get_doc("Sopho Placement", placement.name)
		doc.lesson = lesson
		with self.assertRaisesRegex(frappe.ValidationError, "stays there"):
			doc.save(ignore_permissions=True)
		doc.reload()
		doc.title = "renamed"
		doc.save(ignore_permissions=True)
		self.assertEqual(doc.course, self.course)

	def test_a_lesson_held_by_a_pinned_placement_does_not_move_to_another_course(self):
		placement = self.placement()
		apply_score(placement.name, self.member, sent(10, "2026-12-04T10:00:00Z"), source="Test")
		other, other_chapter, _ = self.other_course_lesson()
		chapter = frappe.get_doc("Course Chapter", self.chapter)
		chapter.course = other
		with self.assertRaisesRegex(frappe.ValidationError, "Switch them off"):
			chapter.save(ignore_permissions=True)
		lesson = frappe.get_doc("Course Lesson", self.lesson)
		lesson.chapter = other_chapter
		with self.assertRaisesRegex(frappe.ValidationError, "Switch them off"):
			lesson.save(ignore_permissions=True)
		# Switched off, it holds nothing: the lesson moves.
		frappe.db.set_value("Sopho Placement", placement.name, "active", 0)
		chapter.reload()
		chapter.course = other
		chapter.save(ignore_permissions=True)

	def test_the_outlines_move_is_checked_like_a_save(self):
		"""LMS's drag and drop writes the lesson's chapter and course past the Course Lesson hooks
		(lms.lms.api.update_lesson_index): the override refuses what a save would, and leaves the
		outline as it was."""
		placement = self.placement()
		apply_score(placement.name, self.member, sent(10, "2026-12-04T10:00:00Z"), source="Test")
		other, other_chapter, _ = self.other_course_lesson()

		def outline():
			return (
				frappe.db.get_value("Course Lesson", self.lesson, ["chapter", "course"]),
				frappe.get_all("Lesson Reference", filters={"lesson": self.lesson}, pluck="parent"),
			)

		before = outline()
		with self.assertRaisesRegex(frappe.ValidationError, "Switch them off"):
			overrides.update_lesson_index(self.lesson, self.chapter, other_chapter, 0)
		self.assertEqual(outline(), before)
		# Within its course it moves.
		second = self._create_chapter(f"Second chapter {frappe.generate_hash(length=6)}", self.course).name
		self._create_chapter_reference(self.course, second)
		overrides.update_lesson_index(self.lesson, self.chapter, second, 0)
		self.assertEqual(frappe.db.get_value("Course Lesson", self.lesson, "chapter"), second)
		# Switched off, it holds nothing: the lesson moves to the other course ...
		frappe.db.set_value("Sopho Placement", placement.name, "active", 0)
		overrides.update_lesson_index(self.lesson, second, other_chapter, 0)
		self.assertEqual(frappe.db.get_value("Course Lesson", self.lesson, "course"), other)
		# ... and the placement left behind is not switched on there.
		doc = frappe.get_doc("Sopho Placement", placement.name)
		doc.active = 1
		with self.assertRaisesRegex(frappe.ValidationError, "cannot be switched on"):
			doc.save(ignore_permissions=True)
		doc.reload()
		doc.title = "renamed while off"
		doc.save(ignore_permissions=True)
		self.assertEqual(doc.course, self.course)

	def test_the_outlines_move_into_a_scorm_chapter_is_refused(self):
		self.placement()
		key = frappe.generate_hash(length=6)
		scorm = self._create_chapter(f"SCORM chapter {key}", self.course).name
		self._create_chapter_reference(self.course, scorm)
		frappe.db.set_value("Course Chapter", scorm, "is_scorm_package", 1)
		with self.assertRaisesRegex(frappe.ValidationError, "SCORM"):
			overrides.update_lesson_index(self.lesson, self.chapter, scorm, 0)
		self.assertEqual(frappe.db.get_value("Course Lesson", self.lesson, "chapter"), self.chapter)

	def test_saving_a_lesson_left_in_another_course_than_its_chapter_says_so(self):
		placement = self.placement()
		apply_score(placement.name, self.member, sent(10, "2026-12-04T10:00:00Z"), source="Test")
		other, _, _ = self.other_course_lesson()
		# The chapter re-pointed around the checks: the lesson's own course is stale.
		frappe.db.set_value("Course Chapter", self.chapter, "course", other)
		lesson = frappe.get_doc("Course Lesson", self.lesson)
		lesson.title = f"{lesson.title} edited"
		with self.assertRaisesRegex(frappe.ValidationError, "recorded in another course than its chapter"):
			lesson.save(ignore_permissions=True)

	def test_a_pass_that_met_an_open_quiz_is_looked_at_once_more(self):
		placement = self.placement()
		pending = patch("sopho_lms.completion.complete_lesson_for", return_value="lms_requirements_pending")
		with pending:
			answer = apply_score(placement.name, self.member, sent(90, "2026-12-04T10:00:00Z"), source="Test")
			self.assertEqual(answer["completion"], "lms_requirements_pending")
			mark = {"member": self.member, "lesson": self.lesson}
			self.assertTrue(frappe.db.exists("Sopho Completion Mark", mark))
			# The first run (after the commit) puts it off; the sweep's next run settles it.
			self.assertEqual(run_marks([(self.member, self.lesson)], commit=False), {(self.member, self.lesson): "lms_requirements_pending"})
			self.assertEqual(frappe.db.get_value("Sopho Completion Mark", mark, "attempts"), 1)
			# A second after-commit run of the pair (two results in one transaction) before that
			# time leaves the mark to the sweep.
			self.assertEqual(run_marks([(self.member, self.lesson)], commit=False), {(self.member, self.lesson): "lms_requirements_pending"})
			self.assertEqual(frappe.db.get_value("Sopho Completion Mark", mark, "attempts"), 1)
			frappe.db.set_value("Sopho Completion Mark", mark, "next_attempt", "2026-01-01 00:00:00", update_modified=False)
			self.assertEqual(run_marks(commit=False), {(self.member, self.lesson): "lms_requirements_pending"})
			self.assertFalse(frappe.db.exists("Sopho Completion Mark", mark))

	def test_a_run_is_queued_after_the_commit_and_never_fails_the_save(self):
		from rq.job import JobStatus

		placement = self.loosened()
		self.assertTrue(frappe.db.after_commit._functions)

		class Job:
			def __init__(self, status):
				self.status = status

			def get_status(self, refresh=True):
				return self.status

		def queued_with(jobs):
			with patch("frappe.utils.background_jobs.get_job", side_effect=lambda name: jobs.get(name)), patch(
				"frappe.enqueue"
			) as enqueue:
				done = rejudge.enqueue_now(placement.name)
			return done, [call.kwargs["job_id"] for call in enqueue.call_args_list]

		main, second = rejudge.job_ids(placement.name)
		self.assertEqual(queued_with({}), (True, [main]))
		self.assertEqual(queued_with({main: Job(JobStatus.QUEUED)}), (True, []))
		# A run being worked on may be past its last look at the state: one more goes next to it.
		self.assertEqual(queued_with({main: Job(JobStatus.STARTED)}), (True, [second]))
		self.assertEqual(queued_with({main: Job(JobStatus.STARTED), second: Job(JobStatus.STARTED)}), (False, []))
		# Redis unreachable: logged, not raised -- the sweep enqueues it later.
		with patch("frappe.utils.background_jobs.get_job", side_effect=ConnectionError("redis")):
			self.assertFalse(rejudge.enqueue_now(placement.name))

	def test_a_run_past_its_budget_queues_the_next_one(self):
		placement = self.loosened()
		with patch.object(rejudge, "RUN_BUDGET_SECONDS", -1), patch.object(rejudge, "enqueue_now") as enqueue, patch.object(
			frappe.db, "rollback"
		):
			self.assertEqual(rejudge.run(placement.name), "Running")
		enqueue.assert_called_once_with(placement.name)

	# --- The course page's controls (placements.update_placement): a save of the document.

	def update(self, user, placement, **values):
		from sopho_lms.placements import update_placement

		frappe.set_user(user)
		try:
			modified = values.pop("modified", None) or str(frappe.db.get_value("Sopho Placement", placement, "modified"))
			return update_placement(placement, modified, **values)
		finally:
			frappe.set_user("Administrator")

	def test_an_author_switches_a_placement_off_and_on_and_changes_its_rule(self):
		from sopho_lms.placements import update_placement

		self.assertEqual(set(frappe.allowed_http_methods_for_whitelisted_func[update_placement]), {"POST"})
		self.assertNotIn(update_placement, frappe.guest_methods)
		placement = self.placement().name
		answer = self.update(self.author, placement, active="0", required="1")
		self.assertEqual((answer["active"], answer["required"]), (0, 1))
		answer = self.update(self.author, placement, active="1", completion_rule="Attempted", pass_percent="50")
		self.assertEqual((answer["active"], answer["completion_rule"], answer["pass_percent"]), (1, "Attempted", 50))
		self.assertEqual(frappe.db.get_value("Sopho Placement", placement, "modified_by"), self.author)
		json.dumps(answer)

	def test_only_the_rules_of_a_save_decide(self):
		placement = self.placement().name
		# Another teacher, and a learner: not an author of the course. They hear what a placement that
		# does not exist answers: no answer tells which placements exist.
		for user in (self.other, self.member):
			with self.assertRaises(frappe.DoesNotExistError) as refused:
				self.update(user, placement, active="0")
			with self.assertRaises(frappe.DoesNotExistError) as missing:
				self.update(user, "no-such-placement", active="0", modified="2026-01-01 00:00:00")
			self.assertEqual(str(refused.exception), str(missing.exception))
		moderator = self._create_user(f"sopho-mod-{frappe.generate_hash(length=6)}@example.com", "Mod", "T", ["Moderator"]).name
		self.assertEqual(self.update(moderator, placement, required="0")["required"], 0)
		# validate: the pass percentage.
		with self.assertRaises(frappe.ValidationError):
			self.update(self.author, placement, pass_percent="120")
		for bad in ({"active": "yes"}, {"completion_rule": "Graded"}, {"pass_percent": "x"}, {"pass_percent": "nan"}):
			with self.assertRaises(frappe.ValidationError):
				self.update(self.author, placement, **bad)
		with self.assertRaises(frappe.DoesNotExistError):
			self.update(self.author, "no-such-placement", active="0")

	def test_a_page_shown_before_another_change_does_not_overwrite_it(self):
		placement = self.placement().name
		shown = str(frappe.db.get_value("Sopho Placement", placement, "modified"))
		self.update(self.author, placement, pass_percent="70")
		with self.assertRaises(frappe.TimestampMismatchError):
			self.update(self.author, placement, active="0", modified=shown)
		self.assertEqual(frappe.db.get_value("Sopho Placement", placement, "active"), 1)
		for bad in ("not a time", shown + "Z", "2026-12-14T00:00:00+04:00"):
			with self.assertRaises(frappe.ValidationError):
				self.update(self.author, placement, active="0", modified=bad)
		# Who may not save it hears that first.
		with self.assertRaises(frappe.DoesNotExistError):
			self.update(self.other, placement, active="0", modified="not a time")

	def test_the_course_page_shows_the_controls_to_who_may_save(self):
		from sopho_lms.www.sopho.course import outline

		placement = self.placement().name
		rows = [place for chapter in outline(self.course, self.author) for lesson in chapter.lessons for place in lesson.placements]
		self.assertEqual([(row.name, row.manage) for row in rows], [(placement, True)])
		self.assertTrue(rows[0].modified)
		frappe.set_user(self.other)
		try:
			rows = [place for chapter in outline(self.course, self.other) for lesson in chapter.lessons for place in lesson.placements]
		finally:
			frappe.set_user("Administrator")
		self.assertEqual([row.manage for row in rows], [False])
