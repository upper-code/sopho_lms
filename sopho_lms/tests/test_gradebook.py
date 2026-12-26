# SPDX-FileCopyrightText: 2026 Egor Surov
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The course's gradebook (gradebook.py, www/sopho/gradebook): its columns, cells, rows, filters,
pages and CSV as functions, in LMS's test savepoint (TestGradebook, TestGradebookScale); its rights,
headers and privacy through Frappe's WSGI application, with committed fixtures deleted after the
class (TestGradebookHttp: run on a disposable test site)."""

import csv
import io
import json
import os
import time
import threading
import tracemalloc
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import quote

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import add_to_date, now_datetime
from lms.lms.test_helpers import BaseTestUtils

from sopho_lms import factory, gradebook, lms_compat, placements, privacy
from sopho_lms.gate import PLACEMENT, RESULT, missing_placements
from sopho_lms.results import UNKNOWN, apply_score, stale_course_names, summaries
from sopho_lms.tests.network import NoNetwork
from sopho_lms.tests.test_cross_site import call, drop_session, make_session

HTML = {"Accept": "text/html"}


def sent(given, timestamp, maximum=100, grading="FullyGraded", activity="Completed"):
	score = {
		"score_maximum": maximum,
		"activity_progress": activity,
		"grading_progress": grading,
		"timestamp": timestamp,
	}
	if given is not None:
		score["score_given"] = given
	return score


@contextmanager
def counted(queries: list):
	"""Every query run inside, appended to `queries` (as IntegrationTestCase.assertQueryCount)."""
	original = frappe.db.__class__.sql

	def sql(self, *args, **kwargs):
		queries.append(str(args[0])[:200] if args else "")
		return original(self, *args, **kwargs)

	frappe.db.__class__.sql = sql
	try:
		yield queries
	finally:
		frappe.db.__class__.sql = original


@contextmanager
def held(statements: list, go: threading.Event | None = None, then: tuple | None = None):
	"""The statements run on a connection of its own, its transaction left open inside; with `go`,
	`then` (a statement and its values) runs there once `go` is set -- waiting for a lock, maybe.
	Rolled back on the way out. What failed there: the context's value."""
	site = frappe.local.site
	ready, release = threading.Event(), threading.Event()
	failed = []

	def run():
		try:
			frappe.init(site=site)
			frappe.connect()
			try:
				for sql, values in statements:
					frappe.db.sql(sql, values)
				ready.set()
				if go is not None and then is not None and go.wait(60):
					frappe.db.sql(*then)
				release.wait(120)
				frappe.db.rollback()
			finally:
				frappe.destroy()
		except Exception as error:
			failed.append(error)
			ready.set()

	thread = threading.Thread(target=run, daemon=True)
	thread.start()
	assert ready.wait(60), "the other connection did not start"
	try:
		yield failed
	finally:
		release.set()
		thread.join(timeout=60)
	assert not thread.is_alive(), "the other connection did not finish"


def parsed_csv(body) -> list[list[str]]:
	text = body.decode("utf-8") if isinstance(body, bytes) else body
	return list(csv.reader(io.StringIO(text.lstrip("﻿"))))


class GradebookFixtures(NoNetwork, BaseTestUtils):
	"""A course of two chapters (lessons in the outline's order), an author, learners."""

	def setUp(self):
		super().setUp()
		key = frappe.generate_hash(length=6)
		self.key = key
		self.author = self._create_user(f"sopho-gb-author-{key}@example.com", "Author", "T", ["Course Creator"]).name
		self.course = self._create_course(title=f"Gradebook {key}", instructor=self.author).name
		first = self._create_chapter(f"Chapter A {key}", self.course).name
		second = self._create_chapter(f"Chapter B {key}", self.course).name
		self._create_chapter_reference(self.course, first, idx=1)
		self._create_chapter_reference(self.course, second, idx=2)
		self.lessons = []
		for chapter, title in ((first, "one"), (second, "two")):
			lesson = self._create_lesson(f"Lesson {title} {key}", chapter, self.course).name
			self._create_lesson_reference(chapter, lesson)
			self.lessons.append(lesson)

	def tearDown(self):
		frappe.db.after_commit.reset()
		super().tearDown()

	def learner(self, name, enrol=True, roles=("LMS Student",)):
		email = f"sopho-gb-{name.lower()}-{self.key}@example.com"
		user = self._create_user(email, name, f"L{self.key}", list(roles)).name
		if enrol:
			self._create_enrollment(user, self.course)
		return user

	def placement(self, lesson=None, title="exam", **values):
		doc = frappe.get_doc(
			{
				"doctype": PLACEMENT,
				"title": title,
				"lesson": lesson or self.lessons[0],
				"required": 1,
				"active": 1,
				"completion_rule": "Passed",
				"pass_percent": 60,
				**values,
			}
		)
		doc.insert(ignore_permissions=True)
		return doc.name

	def score(self, placement, member, given, minute=0, **values):
		stamp = f"2026-12-04T10:{minute:02d}:00Z"
		return apply_score(placement, member, sent(given, stamp, **values), source="Test")

	def page(self, user=None, **form):
		from sopho_lms.www.sopho import gradebook as page

		frappe.set_user(user or self.author)
		frappe.local.form_dict = frappe._dict(course=self.course, **form)
		# The page takes a search from a POST's body only.
		request = getattr(frappe.local, "request", None)
		frappe.local.request = SimpleNamespace(
			method="POST", form={"search": form["search"]} if "search" in form else {}, args={}
		)
		try:
			return page.get_context(frappe._dict())
		finally:
			frappe.local.request = request
			frappe.set_user("Administrator")

	def export(self, user=None, **form):
		frappe.set_user(user or self.author)
		try:
			response = gradebook.export_csv(course=self.course, **form)
			return response, parsed_csv(b"".join(response.response))
		finally:
			frappe.set_user("Administrator")


class TestGradebook(GradebookFixtures):
	def test_columns_follow_the_outline_then_the_earlier_ones(self):
		second = self.placement(self.lessons[1], title="second")
		first = self.placement(self.lessons[0], title="first")
		off = self.placement(self.lessons[0], title="off")
		quiet = self.placement(self.lessons[0], title="quiet, switched off")
		gone = self.placement(self.lessons[1], title="lesson gone")
		moved = self.placement(self.lessons[1], title="moved")
		member = self.learner("Ann")
		for placement in (off, gone, moved):
			self.score(placement, member, 90)
		frappe.db.set_value(PLACEMENT, off, "active", 0)
		frappe.db.set_value(PLACEMENT, quiet, "active", 0)
		frappe.db.set_value(PLACEMENT, gone, "lesson", None)
		frappe.db.set_value(PLACEMENT, moved, "course", "another course")

		cols = gradebook.columns(self.course)
		self.assertEqual([col.name for col in cols if not col.historic], [first, second])
		earlier = {col.name: col.reason for col in cols if col.historic}
		self.assertEqual(earlier, {off: "switched_off", gone: "lesson_deleted", moved: "moved"})
		self.assertNotIn(quiet, [col.name for col in cols])

	def test_a_cell_keeps_the_pass_and_the_received_score_apart(self):
		exam = self.placement()
		member = self.learner("Bob")
		self.score(exam, member, 90, minute=1)
		self.score(exam, member, 30, minute=2)
		cell = self.page().rows[0].cells[0]
		# The pass is irreversible; the current score is the last one, the best the highest.
		self.assertEqual((cell.passed, cell.current, cell.best, cell.count, cell.state), (True, 30, 90, 2, "scored"))
		self.assertEqual(str(cell.at), "2026-12-04 10:02:00")

	def test_no_score_zero_unknown_awaiting_and_failed_are_told_apart(self):
		exams = [self.placement(title=f"e{index}") for index in range(6)]
		member = self.learner("Cid")
		self.score(exams[0], member, 0)
		self.score(exams[1], member, None, activity="Submitted")
		name = self.score(exams[2], member, 0)["result"]
		frappe.db.set_value(RESULT, name, {"score_state": UNKNOWN, "payload": ""})
		self.score(exams[3], member, 70, grading="Pending")
		self.score(exams[4], member, None, grading="Failed")
		cells = {exams[i]: cell for i, cell in enumerate(self.page().rows[0].cells)}
		self.assertEqual((cells[exams[0]].state, cells[exams[0]].current), ("scored", 0))
		self.assertEqual((cells[exams[1]].state, cells[exams[1]].current, cells[exams[1]].best), ("not_scored", None, None))
		self.assertEqual((cells[exams[2]].state, cells[exams[2]].current), ("unknown", None))
		self.assertEqual((cells[exams[3]].state, cells[exams[3]].current, cells[exams[3]].passed), ("awaiting_grading", 70, False))
		self.assertEqual(cells[exams[4]].state, "grading_failed")
		# No result at all: "no score received", not "not started".
		self.assertEqual((cells[exams[5]].state, cells[exams[5]].count), ("none_received", 0))
		self.assertEqual(gradebook.state_label("none_received"), "no score received")

	def test_rows_are_the_students_and_the_unenrolled_with_results(self):
		exam = self.placement()
		student = self.learner("Dan")
		outsider = self.learner("Eve", enrol=False)
		mentor = self.learner("Fay", enrol=False)
		frappe.get_doc({"doctype": "LMS Enrollment", "member": mentor, "course": self.course, "member_type": "Mentor"}).insert(
			ignore_permissions=True
		)
		self.learner("Gus", enrol=False)
		self.score(exam, outsider, 80)
		frappe.db.set_value("User", student, "enabled", 0)
		shown = {row.member: row for row in self.page().rows}
		self.assertEqual(set(shown), {student, outsider})
		self.assertEqual((shown[student].enrolled, shown[student].enabled), (True, False))
		self.assertEqual((shown[outsider].enrolled, shown[outsider].progress), (False, None))
		self.assertEqual([row.member for row in self.page(status="unenrolled").rows], [outsider])
		self.assertEqual([row.member for row in self.page(status="disabled").rows], [student])
		self.assertEqual([row.member for row in self.page(status="passed").rows], [outsider])
		self.assertEqual([row.member for row in self.page(status="not_passed").rows], [student])

	def test_the_name_search_and_the_batch_filter(self):
		self.placement()
		one = self.learner("Hal")
		two = self.learner("Ida")
		self._create_evaluator(self.author)
		batch = self._create_batch(self.course, instructor=self.author, title=f"Batch {self.key}", evaluator=self.author).name
		self._create_batch_enrollment(two, batch)
		self.assertEqual([row.member for row in self.page(search="hal").rows], [one])
		# LIKE's wildcards are searched for as text.
		self.assertEqual(self.page(search="%").rows, [])
		self.assertEqual([row.member for row in self.page(batch=batch).rows], [two])
		self.assertEqual([b.name for b in self.page().batches], [batch])
		other = self._create_course(title=f"Other {self.key}", instructor=self.author).name
		foreign = self._create_batch(other, instructor=self.author, title=f"Foreign {self.key}", evaluator=self.author).name
		with self.assertRaises(frappe.PermissionError):
			self.page(batch=foreign)
		with self.assertRaises(frappe.PermissionError):
			self.export(batch=foreign)

	def test_pages_are_stable(self):
		self.placement()
		names = ["Kim", "Kim", "Abe", "Zed", "Kim", "Moe", ""]
		members = []
		for index, name in enumerate(names):
			email = f"sopho-gb-page{index}-{self.key}@example.com"
			members.append(self._create_user(email, name or "x", "", ["LMS Student"]).name)
			self._create_enrollment(members[-1], self.course)
			if not name:
				frappe.db.set_value("User", members[-1], "full_name", "")
		seen = []
		with patch.object(gradebook, "PAGE_LENGTH", 3):
			for number in (1, 2, 3):
				context = self.page(page=str(number))
				seen += [row.member for row in context.rows]
				self.assertEqual(context.has_next, number < 3)
			again = [row.member for row in self.page(page="2").rows]
		self.assertEqual(sorted(seen), sorted(members))
		self.assertEqual(len(seen), len(set(seen)))
		self.assertEqual(again, seen[3:6])
		full = {m: frappe.db.get_value("User", m, "full_name") or m for m in members}
		self.assertEqual(seen, sorted(members, key=lambda m: (full[m].lower(), m)))

	def test_a_restricted_learner_shows_nothing_but_the_mark(self):
		exam = self.placement()
		kept = self.learner("Jon")
		self.score(exam, kept, 90)
		self.assertTrue(self.page().rows[0].cells[0].passed)
		frappe.db.set_value(privacy.SUBJECT, {"user": kept}, "restricted", 1)
		row = self.page().rows[0]
		self.assertEqual((row.member, row.restricted, row.cells), (kept, True, []))
		self.assertNotIn("progress", row)
		self.assertEqual([r.member for r in self.page(status="restricted").rows], [kept])
		# Found by the name shown, not by the address, which is not.
		self.assertEqual([r.member for r in self.page(search="Jon").rows], [kept])
		self.assertEqual(self.page(search=f"sopho-gb-jon-{self.key}").rows, [])
		# Not narrowed by what is restricted, and never in the CSV.
		for status in ("passed", "enrolled", "not_passed", "disabled", "unenrolled"):
			self.assertEqual(self.page(status=status).rows, [], status)
		response, table = self.export()
		self.assertEqual(len(table), 1)
		self.assertNotIn(kept, response.get_data(as_text=True))

	def test_an_erased_learner_has_no_rows(self):
		exam = self.placement()
		gone = self.learner("Kai")
		stays = self.learner("Lea")
		for member in (gone, stays):
			self.score(exam, member, 90)
		subject = privacy.subject_for(gone)["subject"]
		self.assertEqual(factory.erase_subject(subject)["status"], "erased")
		self.assertEqual([row.member for row in self.page().rows], [stays])
		self.assertEqual(len(self.export()[1]), 2)

	def test_the_csv_guards_formulas_and_carries_no_subject(self):
		for start in ("=", "+", "-", "@", "\t", "\r", "\n", "\uff1d", "\uff0b", "\uff0d", "\uff20"):
			self.assertEqual(gradebook.guard(f"{start}1+1"), f"'{start}1+1")
		# The first character after spaces, a no-break space, a byte order mark, line breaks.
		for before in (" ", "  ", "\u00a0", "\ufeff", "\u200b", "\u3000", "\r\n", " \n\u00a0"):
			for start in ("=", "+", "\uff1d", "@"):
				self.assertEqual(gradebook.guard(f"{before}{start}1"), f"'{before}{start}1", repr(before + start))
		# A tab, CR or LF after spaces is a formula's start of its own.
		for start in (" \tAlice", " \r1", "\u00a0\nx"):
			self.assertEqual(gradebook.guard(start), "'" + start, repr(start))
		for kept in ("Ann", " Ann", "\u00a0Ann", "75.0", "a=1", ""):
			self.assertEqual(gradebook.guard(kept), kept)
		self.assertEqual(gradebook.guard(None), "")
		exam = self.placement(title="=HYPERLINK(\"http://x\")")
		member = self.learner("Mia")
		frappe.db.set_value("User", member, "full_name", "=cmd|' /C calc'!A0")
		self.score(exam, member, 75)
		response, table = self.export()
		self.assertEqual(table[1][0], "'=cmd|' /C calc'!A0")
		self.assertTrue(table[0][4].startswith("'="), table[0])
		self.assertEqual(table[1][1], member)
		self.assertEqual(table[1][4:10], ["75.0", "75.0", "graded", "yes", "1", "2026-12-04 10:00:00"])
		self.assertEqual(response.headers["Cache-Control"], "no-store")
		self.assertTrue(response.headers["Content-Disposition"].startswith("attachment;"))
		self.assertNotIn(privacy.subject_for(member)["subject"], response.get_data(as_text=True))

	def test_the_csv_is_refused_past_its_limits_and_audited_without_content(self):
		exam = self.placement()
		member = self.learner("Ned")
		self.score(exam, member, 75)
		with patch.object(gradebook, "CSV_CELL_LIMIT", 5), self.assertRaises(gradebook.ExportTooLarge):
			self.export()
		with patch.object(gradebook, "CSV_BYTE_LIMIT", 50), self.assertRaises(gradebook.ExportTooLarge):
			self.export()
		self.assertFalse(frappe.db.exists("Access Log", {"reference_document": self.course}))
		self.export(status="enrolled", search="ned")
		logs = frappe.get_all("Access Log", {"reference_document": self.course}, ["*"])
		self.assertEqual(len(logs), 1)
		log = logs[0]
		self.assertEqual((log.user, log.export_from, log.file_type, log.report_name), (self.author, "LMS Course", "CSV", "Sopho gradebook"))
		self.assertEqual(json.loads(log.filters), {"batch": None, "status": "enrolled", "search": True, "rows": 1, "exams": 1})
		text = json.dumps(log, default=str).lower()
		for value in (member, frappe.db.get_value("User", member, "full_name")):
			self.assertNotIn(value.lower(), text)

	def test_who_sees_the_gradebook(self):
		self.placement()
		self.learner("Oli")
		other = self._create_user(f"sopho-gb-other-{self.key}@example.com", "Other", "T", ["Course Creator"]).name
		self._create_course(title=f"Theirs {self.key}", instructor=other)
		evaluator = self._create_user(f"sopho-gb-eval-{self.key}@example.com", "Eva", "T", ["Batch Evaluator"]).name
		moderator = self._create_user(f"sopho-gb-mod-{self.key}@example.com", "Mod", "T", ["Moderator"]).name
		student = self.learner("Pia")
		self.assertTrue(self.page().rows)
		self.assertTrue(self.page(user=moderator).rows)
		for user in (other, evaluator, student):
			with self.assertRaises(frappe.PermissionError, msg=user):
				self.page(user=user)
			with self.assertRaises(frappe.PermissionError, msg=user):
				self.export(user=user)
		self.course = f"no such course {self.key}"
		with self.assertRaises(frappe.PageDoesNotExistError):
			self.page()

	def test_summaries_by_several_members_in_two_queries(self):
		exams = [self.placement(title=f"s{index}") for index in range(3)]
		members = [self.learner(name) for name in ("Quin", "Rae", "Sol")]
		for member in members:
			for exam in exams:
				self.score(exam, member, 50)
		queries = []
		with counted(queries):
			found = summaries(course=self.course, members=members[:2])
		self.assertEqual(len(queries), 2, queries)
		self.assertEqual({row.member for row in found}, set(members[:2]))
		self.assertEqual(len(found), 6)
		self.assertEqual({(row.current.activity_progress, row.current.grading_progress) for row in found}, {("Completed", "FullyGraded")})
		self.assertEqual(summaries(course=self.course, members=[]), [])

	def test_the_results_page_sends_a_course_to_its_gradebook(self):
		from sopho_lms.www.sopho import results as page

		frappe.local.form_dict = frappe._dict(course=self.course)
		frappe.local.flags.redirect_location = None
		with self.assertRaises(frappe.Redirect):
			page.get_context(frappe._dict())
		self.assertEqual(frappe.local.flags.redirect_location, f"/sopho/gradebook/{quote(self.course, safe='')}")

	def test_rejudging_banners_are_on_the_gradebook(self):
		exam = self.placement()
		frappe.db.set_value(PLACEMENT, exam, "rejudge_status", "Running")
		self.assertEqual([row.name for row in self.page().rejudging], [exam])

	def test_lms_compat_knows_the_fields_read(self):
		self.assertEqual(lms_compat._check_fields_read(), [])
		with patch.dict(lms_compat.FIELDS_READ, {"LMS Enrollment": ("no_such_field",)}):
			self.assertEqual(len(lms_compat._check_fields_read()), 1)


	def test_a_restricted_learners_results_make_no_column(self):
		off = self.placement(title="off")
		kept = self.learner("Uma")
		self.score(off, kept, 90)
		frappe.db.set_value(PLACEMENT, off, "active", 0)
		self.assertEqual([col.name for col in gradebook.columns(self.course)], [off])
		frappe.db.set_value(privacy.SUBJECT, {"user": kept}, "restricted", 1)
		self.assertEqual(gradebook.columns(self.course), [])
		response, table = self.export()
		self.assertEqual(len(table[0]), gradebook.csv_width([]))
		log = frappe.get_all("Access Log", {"reference_document": self.course}, ["filters"])[0]
		self.assertEqual(json.loads(log.filters)["exams"], 0)

	def test_a_placement_whose_lesson_left_the_course_is_an_earlier_column(self):
		exam = self.placement()
		member = self.learner("Val")
		self.score(exam, member, 90)
		other = self._create_course(title=f"Elsewhere {self.key}", instructor=self.author).name
		chapter = self._create_chapter(f"Elsewhere {self.key}", other).name
		# The lesson's own rows name the other course; this course's outline still lists it.
		frappe.db.set_value("Course Lesson", self.lessons[0], {"course": other, "chapter": chapter})
		cols = gradebook.columns(self.course)
		self.assertEqual([(col.name, col.historic, col.reason) for col in cols], [(exam, True, "moved")])
		self.assertEqual([row.member for row in self.page(status="not_passed").rows], [])
		# A placement there without results is no column at all.
		frappe.db.delete("Sopho External Result", {"placement": exam})
		self.assertEqual(gradebook.columns(self.course), [])

	def test_what_is_shown_is_read_again_before_it_leaves(self):
		off = self.placement(title="off")
		shown = self.learner("Abi")
		behind = self.learner("Bea")
		self.score(off, behind, 90)
		frappe.db.set_value(PLACEMENT, off, "active", 0)
		cols = gradebook.columns(self.course)
		found = gradebook.learners(self.course, gradebook.parse_filters(self.course), [], limit=10)
		self.assertEqual({row.member for row in found}, {shown, behind})
		self.assertTrue(gradebook.unchanged(self.course, found, cols))
		# The same address, another user (erased and made again): its row's creation differs.
		stale = [frappe._dict(row, creation="2000-01-01 00:00:00") if row.member == shown else row for row in found]
		self.assertFalse(gradebook.unchanged(self.course, stale, cols))
		# The only learner behind an earlier column restricted meanwhile: the column may not leave.
		only_shown = [row for row in found if row.member == shown]
		frappe.db.set_value(privacy.SUBJECT, {"user": behind}, "restricted", 1)
		self.assertFalse(gradebook.unchanged(self.course, only_shown, cols))
		with patch.object(gradebook, "SOURCES_CHECKED_FIRST", 0):
			self.assertFalse(gradebook.unchanged(self.course, only_shown, cols))
		self.assertTrue(gradebook.unchanged(self.course, only_shown, gradebook.columns(self.course)))
		# The learner behind it erased and their address given to a new user: another row's creation.
		frappe.db.set_value(privacy.SUBJECT, {"user": behind}, "restricted", 0)
		self.assertTrue(gradebook.unchanged(self.course, only_shown, cols))
		real_live = gradebook._live

		def renewed(members, budget=None):
			live, restricted = real_live(members, budget)
			return {member: "2030-01-01 00:00:00" if member == behind else made for member, made in live.items()}, restricted

		for first in (gradebook.SOURCES_CHECKED_FIRST, 0):
			with patch.object(gradebook, "_live", renewed), patch.object(gradebook, "SOURCES_CHECKED_FIRST", first):
				self.assertFalse(gradebook.unchanged(self.course, only_shown, cols))

	def test_the_re_reads_own_work_is_no_wait(self):
		"""A large CSV without a row held anywhere is not refused: the budget counts the locking
		reads' waits, not the unlocked query of the earlier columns' sources nor each batch's own
		work -- here made slow (2.5 s for the sources; 80 reads of 30 ms, 2.4 s by themselves) far
		past LOCK_WAIT_SECONDS in all, as tens of thousands of learners would take."""
		off = self.placement(title="off")
		members = [self.learner(f"Big{index:02d}") for index in range(40)]
		self.score(off, members[0], 90)
		frappe.db.set_value(PLACEMENT, off, "active", 0)
		real_sources, real_sql = gradebook._sources, frappe.db.__class__.sql
		reads = []

		def slow_sources(*args, **kwargs):
			time.sleep(gradebook.LOCK_WAIT_SECONDS + 0.5)
			return real_sources(*args, **kwargs)

		def sql(db, query, *args, **kwargs):
			if "lock in share mode" in str(query) or "for share" in str(query):
				reads.append(query)
				time.sleep(gradebook.READ_WORK_SECONDS * 0.6)
			return real_sql(db, query, *args, **kwargs)

		with (
			patch.object(gradebook, "CSV_PAGE_LENGTH", 1),
			patch.object(gradebook, "_sources", slow_sources),
			patch.object(frappe.db.__class__, "sql", sql),
		):
			started = time.monotonic()
			response, table = self.export()
		self.assertEqual(len(table), len(members) + 1)
		self.assertEqual(len(reads), 2 * len(members))
		self.assertGreater(time.monotonic() - started, 2 * gradebook.LOCK_WAIT_SECONDS + 0.5)

	def test_a_score_without_a_grading_progress_awaits_grading(self):
		exam = self.placement()
		member = self.learner("Wes")
		name = self.score(exam, member, 80)["result"]
		frappe.db.set_value(RESULT, name, "grading_progress", None)
		self.assertEqual(self.page().rows[0].cells[0].state, "awaiting_grading")

	def test_filters_of_another_type_or_an_unknown_status_are_refused(self):
		self.placement()
		self.learner("Xia")
		for form in ({"batch": ["x"]}, {"status": "everyone"}, {"status": 1}, {"search": {"a": 1}}):
			with self.assertRaises(frappe.ValidationError, msg=form):
				self.export(**form)
		self.assertFalse(frappe.db.exists("Access Log", {"reference_document": self.course}))

	def test_the_header_alone_is_held_to_the_size_limit(self):
		self.placement(title="x" * 100)
		with patch.object(gradebook, "CSV_BYTE_LIMIT", 100), self.assertRaises(gradebook.ExportTooLarge):
			self.export()

	def test_summaries_read_only_the_current_rows(self):
		"""Shared timestamps: another pair's current timestamp in a learner's history reads no extra row."""
		exams = [self.placement(title=f"t{index}") for index in range(2)]
		one, two = self.learner("Yan"), self.learner("Zoe")
		self.score(exams[0], one, 40, minute=1)
		self.score(exams[0], one, 50, minute=2)
		self.score(exams[0], two, 60, minute=1)
		self.score(exams[1], two, 70, minute=2)
		self.score(exams[1], one, 80, minute=1)
		read = []
		original = frappe.db.__class__.sql

		def sql(self_, *args, **kwargs):
			answer = original(self_, *args, **kwargs)
			read.append(len(answer))
			return answer

		with patch.object(frappe.db.__class__, "sql", sql):
			found = summaries(course=self.course, members=[one, two])
		self.assertEqual(read, [4, 4])
		current = {(row.member, row.placement): row.current.percent for row in found}
		self.assertEqual(current, {(one, exams[0]): 50, (one, exams[1]): 80, (two, exams[0]): 60, (two, exams[1]): 70})

	def test_a_renamed_course_keeps_its_placements_and_results(self):
		exam = self.placement()
		member = self.learner("Ren")
		self.score(exam, member, 90)
		old = self.course
		new = frappe.rename_doc("LMS Course", old, f"renamed-{self.key}", force=True, show_alert=False, rebuild_search=False)
		self.course = new
		self.assertEqual(frappe.db.get_value(PLACEMENT, exam, "course"), new)
		self.assertEqual(set(frappe.get_all(RESULT, {"placement": exam}, pluck="course")), {new})
		# The gradebook goes with the course; the lesson's gate keeps the pass scored before.
		self.assertEqual([col.name for col in gradebook.columns(new)], [exam])
		row = self.page().rows[0]
		self.assertEqual((row.member, row.cells[0].passed), (member, True))
		self.assertEqual(missing_placements(self.lessons[0], member), [])
		self.assertEqual(gradebook.columns(old), [])
		# A result after the rename is the renamed course's as well.
		self.score(exam, member, 70, minute=5)
		self.assertEqual(set(frappe.get_all(RESULT, {"placement": exam}, pluck="course")), {new})

	def test_a_deleted_courses_rows_are_not_those_of_a_new_course_of_its_name(self):
		from sopho_lms.www.sopho import results as results_page

		exam = self.placement()
		off = self.placement(self.lessons[1], title="off")
		member = self.learner("Del")
		self.score(exam, member, 90)
		self.score(off, member, 80)
		frappe.db.set_value(PLACEMENT, off, "active", 0)
		title, creation = frappe.db.get_value("LMS Course", self.course, ["title", "creation"])
		# A course named as the label would be before the delete (named before such names were
		# refused, its row written past the checks here): the delete then salts its label.
		plain = placements.deleted_course_label(self.course, creation)
		squatter = frappe.get_doc({"doctype": "LMS Course", "title": f"Squatter {self.key}", "short_introduction": "x", "description": "x"})
		squatter.name = plain
		squatter.db_insert()
		squatter = squatter.name
		frappe.delete_doc("LMS Course", self.course, ignore_permissions=True)
		label = frappe.db.get_value(PLACEMENT, exam, "course")
		self.assertNotEqual(label, squatter)
		self.assertTrue(label.startswith(plain.split(" ")[0] + " " + plain.split(" ")[1] + "-"), label)
		self.assertEqual(gradebook.columns(squatter), [])
		frappe.delete_doc("LMS Course", squatter, ignore_permissions=True)
		self.assertTrue(placements.is_deleted_course(label))
		self.assertTrue(label.endswith(self.course))
		self.assertEqual({frappe.db.get_value(PLACEMENT, name, "course") for name in (exam, off)}, {label})
		self.assertEqual(set(frappe.get_all(RESULT, {"member": member}, pluck="course")), {label})
		# A late result, and a save of the placement through the ORM, keep the label as it is (Frappe's
		# HTML sanitizer leaves a value without "<" and ">" alone).
		self.score(exam, member, 95, minute=7)
		frappe.get_doc(PLACEMENT, exam).save(ignore_permissions=True)
		self.assertEqual(set(frappe.get_all(RESULT, {"member": member}, pluck="course")), {label})
		self.assertEqual(frappe.db.get_value(PLACEMENT, exam, "course"), label)
		# Never a course's name -- as the database compares names (a fullwidth "＃" is a "#" there):
		# refused to a new course and to a renamed one.
		other = self._create_course(title=f"Another {self.key}", instructor=self.author).name
		for name in (label, "\uff03" + label[1:]):
			self.assertTrue(placements.names_a_deleted_course(name), name)
			with self.assertRaises(frappe.NameError):
				frappe.get_doc({"doctype": "LMS Course", "name": name, "title": f"Taken {self.key}"}).insert(
					ignore_permissions=True, set_name=name
				)
			# A request's failure rolls back the whole rename; here, its savepoint.
			frappe.db.savepoint("sopho_rename")
			with self.assertRaises(frappe.NameError):
				frappe.rename_doc("LMS Course", other, name, force=True, show_alert=False, rebuild_search=False)
			frappe.db.rollback(save_point="sopho_rename")
		self.assertFalse(placements.names_a_deleted_course(other))
		# A new course of the old title takes the old name -- and none of the old course's learners.
		again = self._create_course(title=title, instructor=self.author).name
		self.assertEqual(again, self.course)
		self.assertEqual(gradebook.columns(again), [])
		self.assertEqual(self.page().rows, [])
		self.assertEqual(len(self.export()[1]), 1)
		self.assertEqual([row for row in stale_course_names() if row.course in (again, label)], [])
		# The learner's own results stay, under a deleted course.
		frappe.set_user(member)
		try:
			shown = results_page.rows(summaries(member=member))
		finally:
			frappe.set_user("Administrator")
		self.assertEqual({row.course_title for row in shown}, {"a deleted course"})
		# Erasure finds them by the learner.
		self.assertEqual(factory.erase_subject(privacy.subject_for(member)["subject"])["status"], "erased")
		self.assertFalse(frappe.db.exists(RESULT, {"member": member}))

	def test_course_names_no_course_of_theirs_holds_are_reported(self):
		from sopho_lms.patches.v1 import stale_course_names as patch

		exam = self.placement()
		member = self.learner("Old")
		name = self.score(exam, member, 90)["result"]
		gone = f"gone-{self.key}"

		def mine():
			return {(row.doctype, row.course, row.kind, row.rows) for row in stale_course_names() if row.course in (self.course, gone)}

		self.assertEqual(mine(), set())
		# Older than the course of its name: the name went to a new course after it.
		frappe.db.set_value(RESULT, name, "creation", "2000-01-01 00:00:00", update_modified=False)
		frappe.db.set_value(PLACEMENT, exam, "course", gone)
		self.assertEqual(mine(), {(RESULT, self.course, "reused", 1), (PLACEMENT, gone, "free", 1)})
		# A deleted course's label is never reported.
		frappe.db.set_value(RESULT, name, "course", placements.deleted_course_label(self.course, None))
		self.assertEqual(mine(), {(PLACEMENT, gone, "free", 1)})
		patch.execute()

	def test_no_course_is_named_with_the_mark(self):
		"""A name the database takes for one that starts with the mark is refused to a new course and
		to a renamed one, a stored label or not -- so a name with the mark is a label. A merge into a
		course is not refused for the name: its target is named already."""
		other = self._create_course(title=f"Plain {self.key}", instructor=self.author).name
		for name in (f"#deleted 1 mine-{self.key}", f"#DELETED x-{self.key}", f"\uff03deleted y-{self.key}"):
			self.assertTrue(placements.names_a_deleted_course(name), name)
			with self.assertRaises(frappe.NameError):
				frappe.get_doc({"doctype": "LMS Course", "name": name, "title": f"Marked {self.key}"}).insert(
					ignore_permissions=True, set_name=name
				)
			frappe.db.savepoint("sopho_rename")
			with self.assertRaises(frappe.NameError):
				frappe.rename_doc("LMS Course", other, name, force=True, show_alert=False, rebuild_search=False)
			frappe.db.rollback(save_point="sopho_rename")
		for name in (f"deleted-{self.key}", f"#deletedx-{self.key}", other):
			self.assertFalse(placements.names_a_deleted_course(name), name)
		# A course named so before this rule (its row written past the checks here): a merge into it is
		# not refused for its name. A merge of courses either of which has Sopho material is refused
		# (course_key.refuse_merging_keyed_courses: one course would answer to two context keys).
		legacy = frappe.get_doc({"doctype": "LMS Course", "title": f"Legacy {self.key}", "short_introduction": "x", "description": "x"})
		legacy.name = f"#deleted legacy-{self.key}"
		legacy.db_insert()
		bare = self._create_course(title=f"Bare {self.key}", instructor=self.author).name
		merged = frappe.rename_doc("LMS Course", bare, legacy.name, merge=True, force=True, show_alert=False, rebuild_search=False)
		self.assertEqual(merged, legacy.name)
		exam = self.placement()
		self.assertTrue(frappe.db.exists("Sopho Course Key", {"course": self.course}))
		frappe.db.savepoint("sopho_merge")
		with self.assertRaises(frappe.ValidationError):
			frappe.rename_doc("LMS Course", self.course, legacy.name, merge=True, force=True, show_alert=False, rebuild_search=False)
		frappe.db.rollback(save_point="sopho_merge")
		self.assertEqual(frappe.db.get_value(PLACEMENT, exam, "course"), self.course)
		# A course with a key and no placement (reserved before a Deep Linking request) is not merged
		# either.
		from sopho_lms.course_key import ensure_course_key

		ensure_course_key(other)
		with self.assertRaises(frappe.ValidationError):
			frappe.rename_doc("LMS Course", other, legacy.name, merge=True, force=True, show_alert=False, rebuild_search=False)

	def test_rows_no_course_holds_get_a_label_before_a_course_takes_their_name(self):
		"""Placements and results left with the name of a course no longer there (before renames and
		deletes were followed): a new course of that name, or one renamed to it, sees none of them --
		they get a label first. A rename that changes only the case keeps the course's own rows."""
		exam = self.placement()
		member = self.learner("Orp")
		self.score(exam, member, 90)
		gone = f"gone-{self.key}"
		frappe.db.set_value(PLACEMENT, exam, "course", gone)
		frappe.db.sql(f"update `tab{RESULT}` set `course` = %s where `placement` = %s", (gone, exam))
		new = frappe.get_doc(
			{"doctype": "LMS Course", "title": f"Gone again {self.key}", "short_introduction": "x", "description": "x"}
		).insert(ignore_permissions=True, set_name=gone.upper()).name
		label = frappe.db.get_value(PLACEMENT, exam, "course")
		self.assertTrue(placements.is_deleted_course(label), label)
		self.assertTrue(label.startswith(placements.DELETED_COURSE_MARK + "unknown-") and label.endswith(" " + gone.upper()), label)
		self.assertEqual(set(frappe.get_all(RESULT, {"placement": exam}, pluck="course")), {label})
		self.assertEqual(gradebook.columns(new), [])
		# Renamed to a name such rows hold.
		again = f"gone-too-{self.key}"
		frappe.db.set_value(PLACEMENT, exam, "course", again)
		frappe.db.sql(f"update `tab{RESULT}` set `course` = %s where `placement` = %s", (again, exam))
		renamed = frappe.rename_doc("LMS Course", new, again, force=True, show_alert=False, rebuild_search=False)
		label = frappe.db.get_value(PLACEMENT, exam, "course")
		self.assertTrue(label.startswith(placements.DELETED_COURSE_MARK + "unknown-") and label.endswith(" " + again), label)
		self.assertEqual(gradebook.columns(renamed), [])
		# A course of a name taken already: an insert that ignores the duplicate leaves the existing
		# course's rows alone.
		own_exam = self.placement(self.lessons[1], title="taken")
		self.score(own_exam, member, 85)
		frappe.get_doc({"doctype": "LMS Course", "title": f"Taken {self.key}", "short_introduction": "x", "description": "x"}).insert(
			ignore_permissions=True, set_name=self.course, ignore_if_duplicate=True
		)
		self.assertEqual(frappe.db.get_value(PLACEMENT, own_exam, "course"), self.course)
		self.assertEqual(set(frappe.get_all(RESULT, {"placement": own_exam}, pluck="course")), {self.course})
		# The case alone changed: the course's own rows follow it.
		own = self.placement(self.lessons[1], title="own")
		self.score(own, member, 80)
		upper = frappe.rename_doc("LMS Course", self.course, self.course.upper(), force=True, show_alert=False, rebuild_search=False)
		self.course = upper
		self.assertEqual(frappe.db.get_value(PLACEMENT, own, "course"), upper)
		self.assertEqual(set(frappe.get_all(RESULT, {"placement": own}, pluck="course")), {upper})

	def test_an_earlier_columns_sources_are_counted_in_the_database(self):
		off = self.placement(title="off")
		members = sorted(self.learner(f"Src{index}") for index in range(7))
		for member in members:
			self.score(off, member, 50)
		frappe.db.set_value(PLACEMENT, off, "active", 0)
		first = gradebook._sources(self.course, [off], first=True)[off]
		rest = gradebook._sources(self.course, [off], first=False)[off]
		self.assertEqual(list(first), members[: gradebook.SOURCES_CHECKED_FIRST])
		self.assertEqual(list(rest), members[gradebook.SOURCES_CHECKED_FIRST :])
		self.assertEqual(str(first[members[0]]), str(frappe.db.get_value("User", members[0], "creation")))
		# A restricted learner is no source.
		frappe.db.set_value(privacy.SUBJECT, {"user": members[0]}, "restricted", 1)
		self.assertNotIn(members[0], gradebook._sources(self.course, [off], first=True)[off])
		self.assertEqual(gradebook._sources(self.course, [], first=True), {})

	def test_refusals_carry_a_title_and_a_fixed_message(self):
		for error, status in ((gradebook.ExportChanged(), 409), (gradebook.ExportTooLarge(), 413), (gradebook.FilterRefused(), 417)):
			self.assertEqual(error.http_status_code, status)
			self.assertTrue(error.title and error.message, error)
			self.assertIsInstance(error, frappe.ValidationError)
		self.placement()
		with self.assertRaises(gradebook.FilterRefused) as caught:
			self.export(status="<b>x</b>")
		self.assertNotIn("<b>", caught.exception.message + caught.exception.title)

	def test_the_search_leaves_form_dict(self):
		"""Frappe's Error Log and frappe.log record form_dict on a fault."""
		self.placement()
		member = self.learner("Sam")
		self.assertEqual([row.member for row in self.page(search="sam").rows], [member])
		self.assertNotIn("search", frappe.local.form_dict)
		frappe.local.form_dict = frappe._dict(course=self.course, search="sam")
		self.assertEqual(len(self.export(search="sam")[1]), 2)
		self.assertNotIn("search", frappe.local.form_dict)


class TestGradebookScale(GradebookFixtures):
	LEARNERS = 2000
	EXAMS = 10
	# Switched off after every learner's results: earlier columns, each read again before sending.
	EARLIER = 2

	def test_two_thousand_learners_and_ten_exams(self):
		exams = [self.placement(title=f"exam {index}") for index in range(self.EXAMS + self.EARLIER)]
		now = now_datetime()
		base = {"creation": now, "modified": now, "owner": "Administrator", "modified_by": "Administrator", "docstatus": 0}
		users, enrolments, results = [], [], []
		for index in range(self.LEARNERS):
			email = f"sopho-gb-scale-{index:04d}-{self.key}@example.com"
			users.append((email, email, f"Scale{index:04d}", f"Scale{index:04d} {self.key}", 1, "Website User", *base.values()))
			enrolments.append((frappe.generate_hash(length=12), email, self.course, "Student", index % 100, *base.values()))
			for number, exam in enumerate(exams):
				percent = (index + number) % 101
				stamp = add_to_date(now, minutes=-number)
				results.append(
					(frappe.generate_hash(length=12), email, exam, self.course, percent, 100, percent, "Scored", int(percent >= 60), 1,
						"Completed", "FullyGraded", stamp, "Test", now, *base.values())
				)
		tail = list(base)
		frappe.db.bulk_insert("User", ["name", "email", "first_name", "full_name", "enabled", "user_type", *tail], users)
		frappe.db.bulk_insert("LMS Enrollment", ["name", "member", "course", "member_type", "progress", *tail], enrolments)
		frappe.db.bulk_insert(
			RESULT,
			["name", "member", "placement", "course", "score_given", "score_maximum", "score_percent", "score_state", "passed",
				"applied", "activity_progress", "grading_progress", "score_timestamp", "source", "received_at", *tail],
			results,
		)
		for exam in exams[self.EXAMS :]:
			frappe.db.set_value(PLACEMENT, exam, "active", 0)
		self.assertEqual(sum(col.historic for col in gradebook.columns(self.course)), self.EARLIER)

		counts = {}
		# Once before counting: the roles, the doctypes' meta and the like are cached after it.
		self.page()
		for number in (1, self.LEARNERS // gradebook.PAGE_LENGTH):
			queries = []
			started = time.monotonic()
			with counted(queries):
				context = self.page(page=str(number))
			counts[number] = (len(queries), round(time.monotonic() - started, 2))
			self.assertEqual(len(context.rows), gradebook.PAGE_LENGTH)
			self.assertEqual(len(context.rows[0].cells), self.EXAMS + self.EARLIER)
		# The same queries for the first and the last page: none per learner or per cell.
		self.assertEqual(counts[1][0], counts[self.LEARNERS // gradebook.PAGE_LENGTH][0], counts)
		self.assertLessEqual(counts[1][0], 30, counts)

		tracemalloc.start()
		started = time.monotonic()
		queries = []
		with counted(queries):
			response, table = self.export()
		elapsed = time.monotonic() - started
		peak = tracemalloc.get_traced_memory()[1]
		tracemalloc.stop()
		size = len(b"".join(response.response))
		print(
			f"\ngradebook scale: page queries {counts}, CSV {len(table) - 1} rows, {size} bytes, "
			f"{elapsed:.1f}s, {len(queries)} queries, peak {peak / 1024 / 1024:.1f} MiB"
		)
		self.assertEqual(len(table), self.LEARNERS + 1)
		self.assertEqual(len(table[0]), gradebook.csv_width(gradebook.columns(self.course)))
		self.assertLess(elapsed, 60)
		self.assertLess(peak, 128 * 1024 * 1024)
		# Per 250 learners: theirs, their results (two), their certificates, and the check before sending (two).
		self.assertLessEqual(len(queries), 20 + 6 * (self.LEARNERS // gradebook.CSV_PAGE_LENGTH + 1))


class TestGradebookHttp(NoNetwork, IntegrationTestCase):
	"""Rights, headers and privacy through Frappe's WSGI application."""

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		try:
			cls.make_fixtures()
		except Exception:
			cls.remove_fixtures()
			raise

	@classmethod
	def make_fixtures(cls):
		make = BaseTestUtils
		key = frappe.generate_hash(length=8)
		cls.key = key
		cls.users = []

		def user(name, roles, first=None):
			email = f"sopho-gbh-{name}-{key}@example.com"
			cls.users.append(make._create_user(email, first or f"{name.title()}{key}", f"Q{key}", roles).name)
			return cls.users[-1]

		cls.author = user("author", ["Course Creator"])
		cls.other = user("other", ["Course Creator"])
		cls.moderator = user("moderator", ["Moderator"])
		cls.evaluator = user("evaluator", ["Batch Evaluator"])
		cls.learner = user("learner", ["LMS Student"])
		cls.disabled = user("disabled", ["LMS Student"])
		cls.outsider = user("outsider", ["LMS Student"])
		cls.restricted = user("restricted", ["LMS Student"])
		cls.formula = user("formula", ["LMS Student"], first="=HYPERLINK(1)")
		cls.course = make._create_course(title=f"Gradebook HTTP {key}", instructor=cls.author).name
		cls.other_course = make._create_course(title=f"Theirs HTTP {key}", instructor=cls.other).name
		chapter = make._create_chapter(f"Chapter {key}", cls.course).name
		make._create_chapter_reference(cls.course, chapter)
		cls.chapter = chapter
		cls.lesson = make._create_lesson(f"Lesson {key}", chapter, cls.course).name
		make._create_lesson_reference(chapter, cls.lesson)
		make._create_evaluator(cls.evaluator)
		cls.batch = make._create_batch(cls.course, instructor=cls.author, title=f"Batch {key}", evaluator=cls.evaluator).name
		cls.foreign_batch = make._create_batch(cls.other_course, instructor=cls.other, title=f"Foreign {key}", evaluator=cls.evaluator).name
		for member in (cls.learner, cls.disabled, cls.restricted, cls.formula):
			make._create_enrollment(member, cls.course)
		make._create_batch_enrollment(cls.learner, cls.batch)
		cls.placement = frappe.get_doc(
			{"doctype": PLACEMENT, "title": f"Exam {key}", "lesson": cls.lesson, "required": 1, "active": 1,
				"completion_rule": "Passed", "pass_percent": 60}
		).insert(ignore_permissions=True).name
		for index, member in enumerate((cls.learner, cls.disabled, cls.outsider, cls.restricted, cls.formula)):
			apply_score(cls.placement, member, sent(70 + index, f"2026-12-04T10:0{index}:00Z"), source="Test")
		frappe.db.set_value("User", cls.disabled, "enabled", 0)
		frappe.db.set_value(privacy.SUBJECT, {"user": cls.restricted}, "restricted", 1)
		frappe.db.commit()
		cls.sids = {}

	@classmethod
	def tearDownClass(cls):
		cls.remove_fixtures()
		super().tearDownClass()

	@classmethod
	def remove_fixtures(cls):
		frappe.set_user("Administrator")
		frappe.db.rollback()
		for sid in getattr(cls, "sids", {}).values():
			drop_session(sid)
		course = getattr(cls, "course", None)
		courses = [c for c in (course, getattr(cls, "other_course", None)) if c]
		users = getattr(cls, "users", [])
		if courses:
			frappe.db.delete("Access Log", {"reference_document": ("in", courses)})
		if users:
			frappe.db.delete(RESULT, {"member": ("in", users)})
			frappe.db.delete("Sopho Completion Mark", {"member": ("in", users)})
			frappe.db.delete("LMS Course Progress", {"member": ("in", users)})
		if getattr(cls, "placement", None):
			frappe.db.delete(PLACEMENT, {"name": cls.placement})
		batches = [b for b in (getattr(cls, "batch", None), getattr(cls, "foreign_batch", None)) if b]
		if batches:
			frappe.db.delete("LMS Batch Enrollment", {"batch": ("in", batches)})
			frappe.db.delete("LMS Batch", {"name": ("in", batches)})
			frappe.db.delete("Batch Course", {"parent": ("in", batches)})
			frappe.db.delete("Course Instructor", {"parent": ("in", batches)})
		if courses:
			frappe.db.delete("LMS Enrollment", {"course": ("in", courses)})
			frappe.db.delete("LMS Certificate", {"course": ("in", courses)})
		for doctype, attribute in (("Course Lesson", "lesson"), ("Course Chapter", "chapter")):
			if getattr(cls, attribute, None):
				frappe.db.delete(doctype, {"name": getattr(cls, attribute)})
		if getattr(cls, "chapter", None):
			frappe.db.delete("Lesson Reference", {"parent": cls.chapter})
		for name in courses:
			frappe.db.delete("Sopho Course Key", {"course": name})
			frappe.db.delete("Chapter Reference", {"parent": name})
			frappe.db.delete("Course Instructor", {"parent": name})
			frappe.db.delete("LMS Course", {"name": name})
		if users:
			frappe.db.delete("Course Evaluator", {"evaluator": ("in", users)})
		subjects = frappe.get_all(privacy.SUBJECT, {"user": ("in", users)}, pluck="name") if users else []
		for name in users:
			frappe.delete_doc("User", name, ignore_permissions=True, force=True, delete_permanently=True)
		for subject in subjects:
			frappe.db.delete(privacy.SUBJECT, {"name": subject})
		frappe.db.commit()

	def sid(self, user):
		if user not in self.sids:
			self.sids[user] = make_session(user)
		return self.sids[user]

	def csrf(self, sid):
		from frappe.sessions import hash_sid

		return frappe.cache.hget("session", hash_sid(sid)).csrf_token

	def page(self, user=None, query=None, path=None):
		sid = self.sid(user) if user else None
		return call("GET", path or f"/sopho/gradebook/{self.course}", "same-origin", query=query, sid=sid, headers=HTML)

	def export(self, user, data=None, token=True, headers=None):
		"""As the page's button sends it: a form with the session's CSRF token in its body."""
		sid = self.sid(user)
		form = {"course": self.course, **(data or {})}
		if token:
			form["csrf_token"] = self.csrf(sid) if token is True else token
		return call("POST", "/api/method/sopho_lms.gradebook.export_csv", "same-origin", data=form, sid=sid, headers=headers)

	def error_logs(self, since, word: str) -> int:
		"""Error Log rows written since `since` whose text holds the word (deferred ones saved first)."""
		from frappe.deferred_insert import save_to_db

		save_to_db()
		frappe.db.commit()
		rows = frappe.get_all("Error Log", {"creation": (">=", since)}, ["*"])
		return sum(word in json.dumps(row, default=str) for row in rows)

	def audits(self) -> int:
		frappe.db.rollback()
		return frappe.db.count("Access Log", {"reference_document": self.course})

	def people(self, *users):
		values = []
		for name in users:
			row = frappe.db.get_value("User", name, ["first_name", "full_name"], as_dict=True)
			values += [name, row.first_name]
		return values

	def test_the_rights(self):
		for user in (self.author, self.moderator, "Administrator"):
			answer = self.page(user)
			self.assertEqual(answer["status"], 200, (user, answer["body"][:300]))
			self.assertIn('data-sopho="gradebook"', answer["body"])
			self.assertEqual(self.export(user)["status"], 200, user)
		for user in (self.other, self.evaluator, self.learner):
			answer = self.page(user)
			self.assertEqual(answer["status"], 403, user)
			for word in self.people(self.outsider, self.formula):
				self.assertNotIn(word, answer["body"], user)
			answer = self.export(user)
			self.assertEqual(answer["status"], 403, user)
			self.assertNotIn(self.learner, answer["body"], user)
		guest = self.page()
		self.assertEqual(guest["status"], 302)
		self.assertTrue(guest["headers"]["Location"].startswith("/login?redirect-to=/sopho/gradebook/"))
		answer = call("POST", "/api/method/sopho_lms.gradebook.export_csv", "same-origin", data={"course": self.course})
		self.assertEqual(answer["status"], 403)
		self.assertNotIn(self.learner, answer["body"])
		# Only the course's batches; a GET of the export, or a POST without the CSRF token, is refused.
		self.assertEqual(self.page(self.author, query={"batch": self.foreign_batch})["status"], 403)
		self.assertEqual(self.export(self.author, {"batch": self.foreign_batch})["status"], 403)
		before = self.audits()
		self.assertNotEqual(self.export(self.author, token=False)["status"], 200)
		answer = self.export(self.author, token="not-the-token")
		self.assertNotEqual(answer["status"], 200)
		self.assertNotIn(self.learner, answer["body"])
		self.assertEqual(self.audits(), before)
		# The token in the header, as Frappe's own client sends it, works as well.
		sid = self.sid(self.author)
		answer = call("POST", "/api/method/sopho_lms.gradebook.export_csv", "same-origin", data={"course": self.course},
			sid=sid, headers={"X-Frappe-CSRF-Token": self.csrf(sid)})
		self.assertEqual(answer["status"], 200)
		sid = self.sid(self.author)
		answer = call("GET", "/api/method/sopho_lms.gradebook.export_csv", "same-origin", query={"course": self.course}, sid=sid)
		self.assertNotEqual(answer["status"], 200)
		self.assertNotIn(self.learner, answer["body"])
		# Another site's request runs no export.
		answer = call("POST", "/api/method/sopho_lms.gradebook.export_csv", "cross-site", data={"course": self.course}, sid=sid,
			headers={"X-Frappe-CSRF-Token": self.csrf(sid)})
		self.assertEqual(answer["status"], 403)

	def test_the_page_and_its_privacy(self):
		answer = self.page(self.author)
		body = answer["body"]
		self.assertIn("no-store", answer["headers"]["Cache-Control"])
		self.assertIn(self.learner, body)
		self.assertIn(self.outsider, body)
		self.assertIn('data-sopho="unenrolled"', body)
		self.assertIn('data-sopho="disabled"', body)
		restricted = frappe.db.get_value("User", self.restricted, "full_name")
		row = body[body.index('data-restricted="1"'):]
		row = row[: row.index("</tr>")]
		self.assertIn(restricted, row)
		self.assertNotIn("73.0", row)
		self.assertNotIn("data-passed", row)
		self.assertEqual(body.count('data-restricted="1"'), 1)
		# Their name and the mark only: not their address.
		self.assertNotIn(self.restricted, body)
		# The batch filter leaves the restricted row out.
		filtered = self.page(self.author, query={"batch": self.batch})["body"]
		self.assertIn(self.learner, filtered)
		self.assertNotIn(restricted, filtered)
		# The results page of a course is its gradebook now.
		moved = self.page(self.author, path="/sopho/results", query={"course": self.course})
		self.assertIn(moved["status"], (301, 302))
		self.assertEqual(moved["headers"]["Location"], f"/sopho/gradebook/{self.course}")
		self.assertIn(f"/sopho/gradebook/{self.course}", call("GET", f"/sopho/course/{self.course}", "same-origin",
			sid=self.sid(self.author), headers=HTML)["body"])
		self.assertIn('href="/sopho/gradebook"', self.page(self.author, path="/sopho/results")["body"])

	def test_the_pages_load_the_apps_look(self):
		"""Every page of the app, and Frappe's error page answered on its paths, links the app's
		stylesheet and the theme's script (page_style.py); the app's own pages carry no inline style
		and load nothing from another host. Frappe's /me gets the theme's script alone."""
		import re

		from sopho_lms import page_style

		sheet = f'href="{page_style.stylesheet_url()}"'
		script = f'<script src="{page_style.theme_script_url()}"></script>'
		def head(body):
			return body.split("</head>", 1)[0]

		pages = [
			(self.author, "/sopho/gradebook", 200),
			(self.author, f"/sopho/gradebook/{self.course}", 200),
			(self.author, "/sopho/course", 200),
			(self.author, f"/sopho/course/{self.course}", 200),
			(self.author, "/sopho/results", 200),
			(self.learner, f"/sopho/p/{self.placement}", 200),
			(self.learner, "/sopho/privacy", 200),
			(None, "/sopho/privacy", 200),
			(None, "/sopho/source", 200),
		]
		for user, path, status in pages:
			answer = self.page(user, path=path)
			body = answer["body"]
			self.assertEqual(answer["status"], status, (path, body[:300]))
			self.assertIn(sheet, body, path)
			self.assertIn(script, head(body), path)
			self.assertIn('class="sopho-page"', body, path)
			# Frappe's base template's one hidden element aside, no style of the page's own.
			own = body.replace('<div id="all-symbols" style="display:none"></div>', "")
			self.assertNotIn("<style", own, path)
			self.assertIsNone(re.search(r"\sstyle\s*=", own), path)
			# Every resource the page loads is the site's own (a link to the tool is no resource).
			for tag, value in re.findall(r"<(link|script|img|iframe)\b[^>]*?\s(?:href|src)=\"([^\"]*)\"", body):
				self.assertTrue(value.startswith("/") and not value.startswith("//"), (path, tag, value))
		# Frappe's error pages on these paths: 403 and 404 (message.html, 404.html), a refused filter
		# (417, error.html, which replaces the block head_include).
		refusals = (
			(self.other, f"/sopho/gradebook/{self.course}", None, 403),
			(self.author, "/sopho/gradebook/no-such-course", None, 404),
			(self.author, f"/sopho/gradebook/{self.course}", {"status": "everyone"}, 417),
		)
		for user, path, query, status in refusals:
			answer = self.page(user, path=path, query=query)
			self.assertEqual(answer["status"], status, path)
			self.assertIn(sheet, answer["body"], path)
			self.assertIn(script, head(answer["body"]), path)
		# Frappe's account pages from /me: the theme's script in <head>, nothing else of the app.
		for path in ("/me", f"/update-profile/{self.learner}", "/update-password", "/third_party_apps"):
			account = self.page(self.learner, path=path)
			self.assertEqual(account["status"], 200, (path, account["body"][:300]))
			self.assertIn(script, head(account["body"]), path)
			self.assertNotIn(sheet, account["body"], path)
		self.assertNotIn(script, self.page(self.learner, path="/lms")["body"])

	def test_html_in_a_name_is_shown_as_text_on_every_page(self):
		"""A course, chapter, lesson, exam or batch title and a learner's name are what authors and
		learners type: the pages (and their breadcrumbs, the page's title) show them as text."""
		def evil(label):
			return f"<img src=x onerror=alert(1) alt={label}>"

		def shown(label):
			return f"&lt;img src=x onerror=alert(1) alt={label}&gt;"

		titles = {
			"course": ("LMS Course", self.course, "title"),
			"chapter": ("Course Chapter", self.chapter, "title"),
			"lesson": ("Course Lesson", self.lesson, "title"),
			"exam": (PLACEMENT, self.placement, "title"),
			"batch": ("LMS Batch", self.batch, "title"),
		}
		learner = ("User", self.learner)
		# What each page must show of them, as text: its names, its <title> (the heading) and its
		# breadcrumbs (the course, and the page's own name).
		pages = {
			"/sopho/gradebook": (self.author, ["course"], None, []),
			f"/sopho/gradebook/{self.course}": (self.author, ["course", "exam", "learner", "batch"], "course", ["course"]),
			"/sopho/course": (self.author, ["course"], None, []),
			f"/sopho/course/{self.course}": (self.author, ["course", "chapter", "lesson", "exam"], "course", ["course"]),
			f"/sopho/p/{self.placement}": (self.learner, ["course", "lesson", "exam"], "exam", ["course", "exam"]),
			"/sopho/results": (self.learner, ["course", "exam"], None, []),
		}
		before = {label: frappe.db.get_value(doctype, name, field) for label, (doctype, name, field) in titles.items()}
		name_before = frappe.db.get_value(*learner, ["first_name", "full_name"], as_dict=True)
		frappe.db.commit()
		try:
			for label, (doctype, name, field) in titles.items():
				frappe.db.set_value(doctype, name, field, evil(label), update_modified=False)
			frappe.db.set_value(*learner, {"first_name": evil("learner"), "full_name": evil("learner")}, update_modified=False)
			frappe.db.commit()
			for path, (user, labels, heading, crumb_labels) in pages.items():
				answer = self.page(user, path=path)
				body = answer["body"]
				self.assertEqual(answer["status"], 200, (path, body[:300]))
				self.assertNotIn("<img src=x", body, path)
				self.assertNotIn("onerror=alert(1)>", body, path)
				for label in labels:
					self.assertIn(shown(label), body, (path, label))
				if heading:
					title = body[body.index("<title>"):body.index("</title>")]
					self.assertIn(shown(heading), title, path)
					h1 = body[body.index("<h1"):body.index("</h1>")]
					self.assertIn(shown(heading), h1, path)
				if crumb_labels:
					crumbs = body[body.index('class="sopho-crumbs"'):]
					crumbs = crumbs[: crumbs.index("</nav>")]
					for label in crumb_labels:
						self.assertIn(shown(label), crumbs, (path, label))
		finally:
			for label, (doctype, name, field) in titles.items():
				frappe.db.set_value(doctype, name, field, before[label], update_modified=False)
			frappe.db.set_value(*learner, name_before, update_modified=False)
			frappe.db.commit()

	def test_a_404_of_these_paths_is_not_one_of_the_page_cache(self):
		"""Frappe keeps one page-cache entry for every 404 (website_page::404): a 404 under /sopho/ is
		neither served from it (it carries the app's look) nor kept in it (another path's 404 would
		carry it). The test site's own switches (developer_mode, disable_website_cache) would keep the
		cache off and the test would prove nothing, so Frappe's can_cache is put back to what it
		decides without them: the request's no_cache flag and a query string still count."""
		from frappe.website import path_resolver
		from frappe.website import utils as website_utils
		from frappe.website.page_renderers import not_found_page
		from frappe.website.utils import WEBSITE_PAGE_CACHE_PREFIX

		from sopho_lms import page_style

		def can_cache(no_cache=False):
			if getattr(frappe.local, "no_cache", False):
				return False
			if frappe.request and frappe.request.query_string:
				return False
			return not no_cache

		key = f"{WEBSITE_PAGE_CACHE_PREFIX}404"
		sheet = f'href="{page_style.stylesheet_url()}"'
		plain_path = f"/no-such-page-of-the-site-{frappe.generate_hash(length=8)}"
		frappe.cache.delete_value(key)
		# Frappe keeps the URLs it answered 404 to in a second cache (a hash): what the test adds there
		# goes again, and none of the app's paths is among it.
		def known_urls():
			return {url.decode() if isinstance(url, bytes) else url for url in frappe.cache.hkeys("website_404")}

		known = known_urls()
		try:
			with patch.object(website_utils, "can_cache", can_cache), patch.object(
				path_resolver, "can_cache", can_cache
			), patch.object(not_found_page, "can_cache", can_cache):
				first = self.page(self.author, path=plain_path)
				self.assertEqual(first["status"], 404)
				# The plain 404 is in the cache now: the test runs, it is never skipped.
				self.assertTrue(frappe.cache.get_value(key), "the page cache took no 404: the test does not test")
				ours = self.page(self.author, path="/sopho/gradebook/no-such-course")
				self.assertEqual(ours["status"], 404)
				self.assertIn(sheet, ours["body"])
				frappe.cache.delete_value(key)
				ours = self.page(self.author, path="/sopho/gradebook/no-such-course")
				self.assertIn(sheet, ours["body"])
				self.assertFalse(frappe.cache.get_value(key), "a Sopho 404 is not kept in the cache")
				urls = known_urls()
				self.assertTrue(any(url.endswith(plain_path) for url in urls), "the cache of 404 URLs took none: the test does not test")
				self.assertEqual([url for url in urls if "/sopho/" in url], [], "a Sopho 404 is not one of the known URLs")
				plain = self.page(self.author, path=plain_path)
				self.assertNotIn(sheet, plain["body"])
		finally:
			frappe.cache.delete_value(key)
			for url in known_urls() - known:
				if url.endswith(plain_path) or "/sopho/" in url:
					frappe.cache.hdel("website_404", url)

	def test_the_csv_through_http_and_its_traces(self):
		# A fresh snapshot for each count: the request commits on its own connection.
		frappe.db.rollback()
		before = self.table_counts()
		files = self.files()
		learner_name = frappe.db.get_value("User", self.learner, "first_name")
		searched = self.export(self.author, {"search": learner_name})
		self.assertEqual([line[1] for line in parsed_csv(searched["body"])[1:]], [self.learner])
		answer = self.export(self.author)
		self.assertEqual(answer["status"], 200, answer["body"][:300])
		self.assertEqual(answer["headers"]["Cache-Control"], "no-store")
		self.assertTrue(answer["headers"]["Content-Type"].startswith("text/csv"))
		self.assertTrue(answer["headers"]["Content-Disposition"].startswith("attachment;"))
		table = parsed_csv(answer["body"])
		emails = {line[1] for line in table[1:]}
		self.assertEqual(emails, {self.learner, self.disabled, self.outsider, self.formula})
		for word in self.people(self.restricted):
			self.assertNotIn(word, answer["body"])
		subjects = frappe.get_all(privacy.SUBJECT, {"user": ("in", self.users)}, pluck="subject")
		for subject in subjects:
			self.assertNotIn(subject, answer["body"])
		by_email = {line[1]: line for line in table[1:]}
		self.assertTrue(by_email[self.formula][0].startswith("'=HYPERLINK(1)"))
		self.assertEqual(by_email[self.disabled][3], "disabled")
		self.assertEqual(by_email[self.outsider][2], "not enrolled")
		# No file, and no row but the audit's -- which names no learner.
		from frappe.deferred_insert import save_to_db

		save_to_db()
		frappe.db.commit()
		after = self.table_counts()
		changed = {table: (before.get(table), count) for table, count in after.items() if before.get(table) != count}
		self.assertEqual(changed.pop("tabAccess Log"), (before["tabAccess Log"], before["tabAccess Log"] + 2))
		# Any other table that moved meanwhile (the bench's own background work) names none of them.
		people = self.people(self.learner, self.disabled, self.outsider, self.formula, self.restricted)
		for table in changed:
			self.assertEqual(self.naming(table, people), 0, (table, changed))
		self.assertEqual(self.files(), files)
		logs = frappe.get_all("Access Log", {"reference_document": self.course}, ["*"], order_by="creation desc", limit=2)
		text = json.dumps(logs, default=str)
		for word in self.people(self.learner, self.disabled, self.outsider, self.formula, self.restricted):
			self.assertNotIn(word, text)
		self.assertEqual(sorted((json.loads(log.filters)["rows"], json.loads(log.filters)["search"]) for log in logs),
			[(1, True), (4, False)])

	def test_the_search_comes_only_in_a_posts_body(self):
		name = frappe.db.get_value("User", self.outsider, "first_name")
		sid = self.sid(self.author)
		posted = call("POST", f"/sopho/gradebook/{self.course}", "same-origin", data={"search": name, "csrf_token": self.csrf(sid)},
			sid=sid, headers=HTML)
		self.assertEqual(posted["status"], 200, posted["body"][:300])
		self.assertIn(self.outsider, posted["body"])
		self.assertNotIn(self.learner, posted["body"])
		self.assertIn("no-store", posted["headers"]["Cache-Control"])
		# A search in the URL is not taken: neither by a GET nor by a POST.
		typed = self.page(self.author, query={"search": name})["body"]
		self.assertIn(self.learner, typed)
		posted = call("POST", f"/sopho/gradebook/{self.course}", "same-origin", query={"search": name},
			data={"csrf_token": self.csrf(sid)}, sid=sid, headers=HTML)
		self.assertEqual(posted["status"], 200)
		self.assertIn(self.learner, posted["body"])
		answer = call("POST", "/api/method/sopho_lms.gradebook.export_csv", "same-origin", query={"search": name},
			data={"course": self.course, "csrf_token": self.csrf(sid)}, sid=sid)
		self.assertIn(answer["status"], (400, 417), answer["body"][:200])
		# The page's forms post to the page itself, without the query.
		self.assertIn(f'action="/sopho/gradebook/{self.course}"', posted["body"])
		# Nor a POST without the session's token.
		refused = call("POST", f"/sopho/gradebook/{self.course}", "same-origin", data={"search": name}, sid=sid, headers=HTML)
		self.assertNotEqual(refused["status"], 200)

	def test_a_restriction_committed_while_the_csv_is_made_stops_it(self):
		site = frappe.local.site
		real_rows = gradebook.rows

		def elsewhere(sql, values):
			"""The statement committed on a connection of its own; its failure fails the test."""
			failed = []

			def run():
				try:
					frappe.init(site=site)
					frappe.connect()
					try:
						frappe.db.sql(sql, values)
						frappe.db.commit()
					finally:
						frappe.destroy()
				except Exception as error:
					failed.append(error)

			thread = threading.Thread(target=run, daemon=True)
			thread.start()
			thread.join(timeout=60)
			self.assertFalse(thread.is_alive(), "the other connection did not finish")
			self.assertEqual(failed, [])

		def rows(*args, **kwargs):
			answer = real_rows(*args, **kwargs)
			elsewhere(f"update `tab{privacy.SUBJECT}` set `restricted` = 1 where `user` = %s", (self.learner,))
			return answer

		frappe.db.rollback()
		before = frappe.db.count("Access Log", {"reference_document": self.course})
		frappe.set_user(self.author)
		try:
			with patch.object(gradebook, "rows", rows), self.assertRaises(gradebook.ExportChanged):
				gradebook.export_csv(course=self.course)
		finally:
			frappe.set_user("Administrator")
			frappe.db.rollback()
			elsewhere(f"update `tab{privacy.SUBJECT}` set `restricted` = 0 where `user` = %s", (self.learner,))
		frappe.db.rollback()
		self.assertFalse(privacy.is_restricted(self.learner))
		self.assertEqual(frappe.db.count("Access Log", {"reference_document": self.course}), before)

	def test_a_learners_row_held_elsewhere_refuses_in_a_bounded_time(self):
		"""An erasure holds the person's User row while it rewrites the User table: the re-read waits
		LOCK_WAIT_SECONDS, then refuses (409) -- no fault, no Error Log row, no audit."""
		frappe.db.rollback()
		since = now_datetime()
		audits = self.audits()
		with held([("select `name` from `tabUser` where `name` = %s for update", (self.learner,))]) as failed:
			for answer_of in (
				lambda: self.page(self.author),
				lambda: self.export(self.author),
				lambda: self.export(self.author, headers=HTML),
			):
				started = time.monotonic()
				answer = answer_of()
				waited = time.monotonic() - started
				self.assertEqual(answer["status"], 409, answer["body"][:300])
				# The budget and one read's own work, then the answer: not a budget per batch or per read.
				self.assertGreater(waited, gradebook.LOCK_WAIT_SECONDS - 0.2)
				self.assertLess(waited, gradebook.LOCK_WAIT_SECONDS + 1.5)
				self.assertNotIn(self.learner, answer["body"])
				self.assertNotIn("Server Error", answer["body"])
				self.assertNotIn("Uncaught Exception", answer["body"])
		self.assertEqual(failed, [])
		self.assertEqual(self.page(self.author)["status"], 200)
		self.assertEqual(self.audits(), audits)
		self.assertEqual(self.error_logs(since, "gradebook"), 0)
		self.assertEqual(self.error_logs(since, "Lock wait"), 0)

	def test_a_read_waiting_is_cut_short_at_the_budget(self):
		"""On MariaDB the locking read itself is cut short at the rest of the budget
		(max_statement_time), not after InnoDB's WAIT of whole seconds: with a budget of 0.4 s the
		answer is refused well before the one second WAIT would end."""
		if frappe.db.db_type == "postgres":
			self.skipTest("max_statement_time is MariaDB's")
		frappe.db.rollback()
		frappe.set_user(self.author)
		try:
			with (
				held([("select `name` from `tabUser` where `name` = %s for update", (self.learner,))]) as failed,
				patch.object(gradebook, "LOCK_WAIT_SECONDS", 0.4),
			):
				started = time.monotonic()
				with self.assertRaises(gradebook.ExportChanged):
					gradebook.export_csv(course=self.course)
				waited = time.monotonic() - started
		finally:
			frappe.set_user("Administrator")
			frappe.db.rollback()
		self.assertEqual(failed, [])
		self.assertLess(waited, 0.95)

	def test_a_deadlock_with_the_re_read_refuses_the_answer(self):
		"""The other transaction holds a learner's subject and asks for their User row, which the
		re-read holds (shared) and wants the subject after: a cycle, which MariaDB breaks -- the
		re-read's transaction is the smaller one (the other has written rows) and loses."""
		frappe.db.rollback()
		go = threading.Event()
		main = threading.current_thread()
		real_sql = frappe.db.__class__.sql
		raised = []

		def sql(db, query, *args, **kwargs):
			if threading.current_thread() is not main or f"from `tab{privacy.SUBJECT}` where `user` in" not in str(query):
				return real_sql(db, query, *args, **kwargs)
			go.set()
			time.sleep(1)
			try:
				return real_sql(db, query, *args, **kwargs)
			except Exception as error:
				raised.append(type(error))
				raise

		now = now_datetime()
		heavy = [
			(
				"insert into `tabAccess Log` (`name`, `reference_document`, `creation`, `modified`) values " + ", ".join(["(%s, %s, %s, %s)"] * 50),
				[value for index in range(50) for value in (f"sopho-gb-deadlock-{self.key}-{index}", self.course, now, now)],
			),
			(f"select `name` from `tab{privacy.SUBJECT}` where `user` = %s for update", (self.learner,)),
		]
		then = ("select `name` from `tabUser` where `name` = %s for update", (self.learner,))
		frappe.set_user(self.author)
		try:
			with held(heavy, go=go, then=then) as failed, patch.object(frappe.db.__class__, "sql", sql):
				with self.assertRaises(gradebook.ExportChanged):
					gradebook.export_csv(course=self.course)
		finally:
			frappe.set_user("Administrator")
			frappe.db.rollback()
		self.assertTrue(go.is_set())
		# A deadlock, broken by MariaDB at once -- not the re-read's own wait running out.
		self.assertEqual(raised, [frappe.QueryDeadlockError])
		self.assertEqual(failed, [])
		self.assertFalse(frappe.db.exists("Access Log", {"name": ("like", f"sopho-gb-deadlock-{self.key}-%")}))

	def test_a_refusal_of_the_csv_form_is_a_page_with_the_way_back(self):
		back = f'href="/sopho/gradebook/{quote(self.course, safe="")}"'
		refused = self.export(self.author, {"status": "everyone"}, headers=HTML)
		self.assertEqual(refused["status"], 417)
		self.assertTrue(refused["headers"]["Content-Type"].startswith("text/html"))
		self.assertIn("no-store", refused["headers"]["Cache-Control"])
		self.assertIn(back, refused["body"])
		self.assertIn("filters were refused", refused["body"])
		self.assertNotIn("everyone", refused["body"])
		with patch.object(gradebook, "CSV_CELL_LIMIT", 1):
			large = self.export(self.author, headers=HTML)
		self.assertEqual(large["status"], 413)
		self.assertIn("Too large for one CSV", large["body"])
		self.assertIn(back, large["body"])
		# A script asking for JSON gets Frappe's JSON error.
		answer = self.export(self.author, {"status": "everyone"})
		self.assertEqual(answer["status"], 417)
		self.assertIn("exc_type", answer["body"])
		# The page's own refusal: its title, not "Server Error".
		page = self.page(self.author, query={"status": "everyone"})
		self.assertEqual(page["status"], 417)
		self.assertIn("filters were refused", page["body"])
		self.assertNotIn("Server Error", page["body"])

	def test_a_search_on_a_fault_leaves_no_trace_in_the_error_log(self):
		frappe.db.rollback()
		since = now_datetime()
		# A learner's name: the export reaches their rows (and the fault) only when the search finds them.
		searched = frappe.db.get_value("User", self.outsider, "first_name")
		marker = f"boom-{self.key}"

		def boom(*args, **kwargs):
			raise RuntimeError(marker)

		with patch.object(gradebook, "rows", boom):
			answer = self.export(self.author, {"search": searched})
		self.assertEqual(answer["status"], 500)
		# The page's own fault, at its first reads.
		sid = self.sid(self.author)
		with patch.object(gradebook, "course_batches", boom):
			page = call("POST", f"/sopho/gradebook/{self.course}", "same-origin",
				data={"search": searched, "csrf_token": self.csrf(sid)}, sid=sid, headers=HTML)
		self.assertGreaterEqual(page["status"], 500)
		self.assertNotIn(searched, page["body"])
		self.assertGreater(self.error_logs(since, marker), 0)
		self.assertEqual(self.error_logs(since, searched), 0)

	def test_a_search_in_a_json_body_is_taken(self):
		name = frappe.db.get_value("User", self.outsider, "first_name")
		sid = self.sid(self.author)
		headers = {**HTML, "Content-Type": "application/json", "X-Frappe-CSRF-Token": self.csrf(sid)}
		posted = call("POST", f"/sopho/gradebook/{self.course}", "same-origin", data=json.dumps({"search": name}), sid=sid,
			headers=headers)
		self.assertEqual(posted["status"], 200, posted["body"][:300])
		self.assertIn(self.outsider, posted["body"])
		self.assertNotIn(self.learner, posted["body"])
		# Not with a search in the URL as well: the URL's is never taken, nor the body's beside it --
		# a JSON body's or a form's alike.
		posted = call("POST", f"/sopho/gradebook/{self.course}", "same-origin", query={"search": name},
			data=json.dumps({"search": name}), sid=sid, headers=headers)
		self.assertEqual(posted["status"], 200)
		self.assertIn(self.learner, posted["body"])
		posted = call("POST", f"/sopho/gradebook/{self.course}", "same-origin", query={"search": name},
			data={"search": name, "csrf_token": self.csrf(sid)}, sid=sid, headers=HTML)
		self.assertEqual(posted["status"], 200)
		self.assertIn(self.learner, posted["body"])

	def table_counts(self) -> dict:
		tables = frappe.db.sql(
			"select table_name from information_schema.tables where table_schema = database() and table_type = 'BASE TABLE'",
			pluck=True,
		)
		return {table: frappe.db.sql(f"select count(*) from `{table}`")[0][0] for table in tables}

	def naming(self, table: str, words) -> int:
		"""Rows of the table whose text columns hold one of the words."""
		columns = frappe.db.sql(
			"""select column_name from information_schema.columns where table_schema = database() and table_name = %s
			and data_type in ('char', 'varchar', 'text', 'mediumtext', 'longtext', 'tinytext', 'json')""",
			(table,),
			pluck=True,
		)
		if not columns:
			return 0
		text = "concat_ws(' ', " + ", ".join(f"`{column}`" for column in columns) + ")"
		condition = " or ".join(f"{text} like %s" for _word in words)
		return frappe.db.sql(f"select count(*) from `{table}` where {condition}", [f"%{word}%" for word in words])[0][0]

	def files(self) -> set:
		found = set()
		for folder in ("public/files", "private/files"):
			path = frappe.get_site_path(*folder.split("/"))
			if os.path.isdir(path):
				for root, _dirs, names in os.walk(path):
					found |= {os.path.join(root, name) for name in names}
		return found
