# SPDX-FileCopyrightText: 2026 Egor Surov
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Reissue groups (reissue.py), the course's context key (course_key.py) and the operator's commands
after a restore (restore_ops.py): interface 2 (docs/connector-interface.md, "Reissue"). Real LMS
fixtures, each test in its savepoint; the races are in test_concurrency (TestReissueRaces)."""

from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from sopho_lms import connector, gradebook, reissue, restore_ops
from sopho_lms.certificate import guard_certificate, sopho_course_summary
from sopho_lms.gate import PLACEMENT, RESULT, SophoCertificateBlocked, lesson_gate_open, missing_placements
from sopho_lms.tests.network import NoNetwork
from sopho_lms.tests.test_connector import Fixtures, as_json


def sent(given, timestamp="2026-12-04T10:00:00Z"):
	return {
		"score_given": given,
		"score_maximum": 100,
		"activity_progress": "Completed",
		"grading_progress": "FullyGraded",
		"timestamp": timestamp,
	}


class ReissueFixtures(Fixtures):
	"""Fixtures with the site's flag sopho_reissue on (and off, flag(False))."""

	def setUp(self):
		super().setUp()
		self.flag(True)

	def flag(self, on: bool):
		patcher = patch.dict(frappe.local.conf, {reissue.FLAG: 1 if on else 0})
		patcher.start()
		self.addCleanup(patcher.stop)

	def reissue(self, replaces: str, title="exam, reissued", author=None, next_issue=False) -> dict:
		answer = as_json(
			connector.create_placement(self.lesson, title, author or self.author, replaces=replaces, next_issue=next_issue)
		)
		self.assertEqual(answer["status"], "created", answer)
		return answer["placement"]

	def row(self, name: str) -> dict:
		return connector.get_placement(name)

	def holders(self, root: str) -> list[str]:
		return [row.name for row in reissue.members(root) if reissue.is_holder(row)]


class TestReissue(ReissueFixtures):
	def test_off_by_default(self):
		self.flag(False)
		place = self.placement()
		self.assertEqual(
			connector.create_placement(self.lesson, "again", self.author, replaces=place["name"], next_issue=False), {"status": "reissue_disabled"}
		)
		self.assertEqual(connector.reissue_context(place["name"], self.author), {"status": "reissue_disabled"})
		self.assertEqual(len(connector.placements_for(lesson=self.lesson)), 1)

	def test_a_reissue_waits_for_the_tools_confirmation(self):
		a = self.placement()
		frappe.db.set_value(PLACEMENT, a["name"], "pass_percent", 75)
		b = self.reissue(a["name"])
		self.assertEqual(
			(b["reissue_state"], b["active"], b["required"], b["pass_percent"], b["replaces"], b["reissue_group"], b["holder"]),
			("Pending", True, False, 75.0, a["name"], a["name"], False),
		)
		self.assertEqual(self.row(a["name"])["reissue_group"], a["name"])
		self.assertEqual(self.holders(a["name"]), [a["name"]])
		# A Pending reissue: an instructor only (the first launch the tool confirms by).
		self.assertEqual(connector.launch_context(b["name"], self.member)["reason"], "reissue_pending")
		self.assertEqual(connector.launch_context(b["name"], self.author)["role"], "instructor")
		self.flag(False)
		self.assertEqual(connector.launch_context(b["name"], self.author)["reason"], "reissue_pending")
		self.flag(True)
		self.assertEqual(missing_placements(self.lesson, self.member), [a["name"]])
		# Not reissued again while it waits: only the current issue is.
		self.assertEqual(
			connector.create_placement(self.lesson, "x", self.author, replaces=b["name"], next_issue=False), {"status": "not_holder"}
		)
		answer = as_json(connector.confirm_replacement(b["name"], a["name"]))
		self.assertEqual(answer["status"], "confirmed")
		self.assertEqual(
			(answer["placement"]["holder"], answer["placement"]["required"], answer["placement"]["active"]), (True, True, True)
		)
		old = self.row(a["name"])
		self.assertEqual((old["replaced_by"], old["required"], old["active"], old["holder"]), (b["name"], False, True, False))
		self.assertTrue(old["replaced_at"].endswith("Z"))
		self.assertEqual(connector.confirm_replacement(b["name"], a["name"])["status"], "already")
		self.assertEqual(missing_placements(self.lesson, self.member), [b["name"]])
		# A retake of the replaced exam in its open window completes the lesson: the current issue is active.
		answer = connector.record_result(a["name"], self.member, sent(90))
		self.assertEqual((answer["passed"], answer["completion"]), (True, "completed"))
		self.assertTrue(lesson_gate_open(self.lesson, self.member))
		self.assertEqual(connector.launch_context(a["name"], self.member)["role"], "learner")

	def test_two_reissues_the_first_confirmed_wins(self):
		a = self.placement()
		b, c = self.reissue(a["name"], "b"), self.reissue(a["name"], "c")
		self.assertEqual(connector.confirm_replacement(c["name"], a["name"])["status"], "confirmed")
		lost = self.row(b["name"])
		self.assertEqual((lost["reissue_state"], lost["active"]), ("Unconfirmed", False))
		self.assertEqual(connector.launch_context(b["name"], self.author)["reason"], "reissue_unconfirmed")
		self.assertEqual(connector.confirm_replacement(b["name"], a["name"]), {"status": "mismatch"})
		self.assertEqual(self.holders(a["name"]), [c["name"]])
		# A placement of another exam, unknown names.
		other = self.placement()
		self.assertEqual(connector.confirm_replacement(c["name"], other["name"]), {"status": "mismatch"})
		self.assertEqual(connector.confirm_replacement("no-such", a["name"]), {"status": "unknown_placement"})
		self.assertEqual(connector.confirm_replacement(c["name"], "no-such"), {"status": "unknown_placement"})

	def test_a_chain_is_confirmed_edge_by_edge(self):
		a = self.placement()
		b = self.reissue(a["name"], "b")
		self.assertEqual(connector.confirm_replacement(b["name"], a["name"])["status"], "confirmed")
		c = self.reissue(b["name"], "c")
		self.assertEqual(c["reissue_group"], a["name"])
		# No transitive inference: C replaces B, not A.
		self.assertEqual(connector.confirm_replacement(c["name"], a["name"]), {"status": "mismatch"})
		self.assertEqual(connector.confirm_replacement(c["name"], b["name"])["status"], "confirmed")
		self.assertEqual(self.holders(a["name"]), [c["name"]])
		# A notice for an edge whose predecessor still waits (a replay out of order after a restore of
		# the site): temporary.
		d = self.reissue(c["name"], "d")
		e = frappe.get_doc({"doctype": PLACEMENT, "title": "e", "lesson": self.lesson, "active": 1, "required": 0})
		e.update({"reissue_group": a["name"], "replaces": d["name"], "reissue_state": "Pending"})
		e.flags.sopho_group_write = True
		e.insert(ignore_permissions=True)
		self.assertEqual(connector.confirm_replacement(e.name, d["name"]), {"status": "predecessor_pending"})
		self.assertEqual(connector.confirm_replacement(d["name"], c["name"])["status"], "confirmed")
		self.assertEqual(connector.confirm_replacement(e.name, d["name"])["status"], "confirmed")

	def test_a_cancelled_reissue_is_confirmed_by_the_tool(self):
		from sopho_lms.placements import cancel_reissue

		a = self.placement()
		b = self.reissue(a["name"])
		frappe.set_user(self.other)
		try:
			with self.assertRaises(frappe.DoesNotExistError):
				cancel_reissue(b["name"])
		finally:
			frappe.set_user("Administrator")
		frappe.set_user(self.author)
		try:
			self.assertEqual(cancel_reissue(b["name"])["status"], "cancelled")
			self.assertEqual(cancel_reissue(b["name"])["status"], "not_pending")
			with self.assertRaises(frappe.DoesNotExistError):
				cancel_reissue("no-such")
		finally:
			frappe.set_user("Administrator")
		cancelled = self.row(b["name"])
		self.assertEqual((cancelled["reissue_state"], cancelled["active"]), ("Cancelled", False))
		self.assertEqual(connector.launch_context(b["name"], self.author)["reason"], "reissue_cancelled")
		self.assertEqual(connector.confirm_replacement(b["name"], a["name"])["status"], "confirmed")
		self.assertEqual(self.holders(a["name"]), [b["name"]])
		self.assertEqual(self.row(b["name"])["active"], True)

	def test_a_reissue_is_of_the_current_issue_in_its_lesson_and_course(self):
		a = self.placement()
		key = frappe.generate_hash(length=4)
		lesson = self._create_lesson(f"Second lesson {key}", self.chapter, self.course).name
		self.assertEqual(
			connector.create_placement(lesson, "x", self.author, replaces=a["name"], next_issue=False)["status"], "invalid"
		)
		self.assertEqual(connector.create_placement(self.lesson, "x", self.author, replaces="no-such", next_issue=False), {"status": "unknown_placement"})
		self.assertEqual(connector.create_placement(self.lesson, "x", self.author, replaces=7, next_issue=False)["status"], "invalid")
		self.assertEqual(connector.create_placement(self.lesson, "x", self.other, replaces=a["name"], next_issue=False), {"status": "forbidden"})
		self.assertEqual(connector.reissue_context(a["name"], self.other), {"status": "forbidden"})
		context = as_json(connector.reissue_context(a["name"], self.author))
		self.assertEqual((context["status"], context["next_issue"], context["placement"]["name"]), ("ok", False, a["name"]))
		# The lesson moved to another course since the placement was made (around LMS): one course
		# per group -- refused.
		other = self._create_course(title=f"Sopho reissue other {key}", instructor=self.author).name
		frappe.db.set_value("Course Chapter", self.chapter, "course", other)
		frappe.db.set_value("Course Lesson", self.lesson, "course", other)
		self.assertEqual(connector.create_placement(self.lesson, "x", self.author, replaces=a["name"], next_issue=False), {"status": "moved"})
		self.assertEqual(connector.reissue_context(a["name"], self.author), {"status": "moved"})


class TestGroupInvariants(ReissueFixtures):
	def test_an_ordinary_insert_clears_the_group_fields(self):
		"""The desk's and REST's insert (any path but the reissue operations): the group's fields
		are cleared -- a placement cannot make itself another exam's issue or its holder."""
		a = self.placement()
		doc = frappe.get_doc(
			{
				"doctype": PLACEMENT,
				"title": "forged",
				"lesson": self.lesson,
				"active": 1,
				"required": 1,
				"reissue_group": a["name"],
				"replaces": a["name"],
				"replaced_by": a["name"],
				"reissue_state": "Pending",
				"lost_at": "2026-12-01 00:00:00",
			}
		).insert(ignore_permissions=True)
		for field in reissue.GROUP_FIELDS:
			self.assertFalse(doc.get(field), field)
			self.assertFalse(frappe.db.get_value(PLACEMENT, doc.name, field), field)
		# Through REST, as an author (Course Creator), too.
		frappe.set_user(self.author)
		try:
			from frappe.client import insert

			made = insert({"doctype": PLACEMENT, "title": "rest", "lesson": self.lesson, "reissue_group": a["name"], "reissue_state": "Cancelled"})
		finally:
			frappe.set_user("Administrator")
		self.assertEqual(
			frappe.db.get_value(PLACEMENT, made["name"], ["reissue_group", "reissue_state"]), (None, None)
		)

	def test_a_save_keeps_the_stored_group_fields_and_freezes_an_earlier_issue(self):
		a = self.placement()
		b = self.reissue(a["name"])
		stale = frappe.get_doc(PLACEMENT, a["name"])
		connector.confirm_replacement(b["name"], a["name"])
		# A form loaded before the confirmation is refused (its modified differs).
		stale.title = "stale"
		with self.assertRaises(frappe.TimestampMismatchError):
			stale.save(ignore_permissions=True)
		doc = frappe.get_doc(PLACEMENT, a["name"])
		# The group's fields a form sends back are the database's.
		doc.replaced_by = None
		doc.active = 0
		doc.save(ignore_permissions=True)
		self.assertEqual(frappe.db.get_value(PLACEMENT, a["name"], ["replaced_by", "active"]), (b["name"], 0))
		for field, value in (("pass_percent", 10), ("required", 1), ("completion_rule", "Attempted"), ("title", "new")):
			doc = frappe.get_doc(PLACEMENT, a["name"])
			doc.set(field, value)
			with self.assertRaises(frappe.ValidationError, msg=field):
				doc.save(ignore_permissions=True)
		# A Pending reissue: frozen whole (its active too: cancelling it is the author's way).
		c = self.reissue(b["name"])
		doc = frappe.get_doc(PLACEMENT, c["name"])
		doc.active = 0
		with self.assertRaises(frappe.ValidationError):
			doc.save(ignore_permissions=True)
		# The current issue: an author's to change, but never its lesson.
		doc = frappe.get_doc(PLACEMENT, b["name"])
		doc.pass_percent = 50
		doc.save(ignore_permissions=True)
		key = frappe.generate_hash(length=4)
		doc.lesson = self._create_lesson(f"Another lesson {key}", self.chapter, self.course).name
		with self.assertRaises(frappe.ValidationError):
			doc.save(ignore_permissions=True)

	def test_no_issue_is_deleted(self):
		a = self.placement()
		b = self.reissue(a["name"])
		for name in (a["name"], b["name"]):
			with self.assertRaises(frappe.ValidationError):
				frappe.delete_doc(PLACEMENT, name, ignore_permissions=True, force=True)
		plain = self.placement()
		frappe.delete_doc(PLACEMENT, plain["name"], ignore_permissions=True, force=True)

	def test_a_lesson_held_by_a_current_issue_of_its_course_does_not_move(self):
		"""An active current issue holds its lesson in its course, required or not, results or
		not; an earlier issue (its active kept for a retake) does not."""
		a = self.placement()
		frappe.db.set_value(PLACEMENT, a["name"], "required", 0)
		key = frappe.generate_hash(length=4)
		other = self._create_course(title=f"Sopho reissue move {key}", instructor=self.author).name
		chapter = self._create_chapter(f"Move chapter {key}", other).name
		lesson = frappe.get_doc("Course Lesson", self.lesson)
		lesson.chapter = chapter
		with self.assertRaises(frappe.ValidationError):
			lesson.save(ignore_permissions=True)
		b = self.reissue(a["name"])
		connector.confirm_replacement(b["name"], a["name"])
		frappe.db.set_value(PLACEMENT, b["name"], "active", 0)
		self.assertTrue(self.row(a["name"])["active"])
		lesson = frappe.get_doc("Course Lesson", self.lesson)
		lesson.chapter = chapter
		lesson.save(ignore_permissions=True)
		self.assertEqual(frappe.db.get_value("Course Lesson", self.lesson, "course"), other)
		# Switched on again in a lesson now of another course: refused (every switching on checks).
		doc = frappe.get_doc(PLACEMENT, b["name"])
		doc.active = 1
		with self.assertRaises(frappe.ValidationError):
			doc.save(ignore_permissions=True)


class TestGroupRule(ReissueFixtures):
	def test_a_pass_of_any_countable_issue_meets_the_requirement_everywhere(self):
		a = self.placement()
		self.assertEqual(connector.record_result(a["name"], self.member, sent(90, "2026-12-04T09:00:00Z"))["completion"], "completed")
		frappe.db.delete("LMS Course Progress", {"member": self.member})
		b = self.reissue(a["name"])
		connector.confirm_replacement(b["name"], a["name"])
		# The gate, completion, the certificate and its summary: one exam, passed by A's pass.
		self.assertTrue(lesson_gate_open(self.lesson, self.member))
		self.assertEqual(connector.recompute_completion(self.member, self.lesson), "completed")
		certificate = frappe.get_doc({"doctype": "LMS Certificate", "member": self.member, "course": self.course})
		guard_certificate(certificate)
		summary = sopho_course_summary(self.member, self.course)
		self.assertEqual([(item.title, item.passed, item.best_percent) for item in summary["items"]], [("exam, reissued", True, 90.0)])
		# A later, lower result of the current issue is the current one; the best stays.
		connector.record_result(b["name"], self.member, sent(40, "2026-12-05T09:00:00Z"))
		item = sopho_course_summary(self.member, self.course)["items"][0]
		self.assertEqual((item.passed, item.current_percent, item.best_percent), (True, 40.0, 90.0))
		# The gradebook: one column for the exam, named by its current issue.
		cols = gradebook.columns(self.course)
		self.assertEqual([(col.name, col.historic, sorted(col.members)) for col in cols], [(b["name"], False, sorted([a["name"], b["name"]]))])
		found = gradebook.learners(self.course, gradebook.parse_filters(self.course), gradebook.current_exams(cols), limit=10)
		cell = gradebook.rows(self.course, cols, found)[0].cells[0]
		self.assertEqual((cell.passed, cell.count, cell.best, cell.current), (True, 2, 90.0, 40.0))
		passed = gradebook.parse_filters(self.course, status="passed")
		self.assertEqual(gradebook.count_learners(self.course, passed, gradebook.current_exams(cols)), 1)

	def test_unconfirmed_and_cancelled_issues_count_for_nothing(self):
		a = self.placement()
		b, c = self.reissue(a["name"], "b"), self.reissue(a["name"], "c")
		# Results of placements that do not count (only an instructor launches a Pending one).
		answer = connector.record_result(b["name"], self.member, sent(90))
		self.assertEqual((answer["passed"], answer["completion"]), (True, None))
		self.assertFalse(lesson_gate_open(self.lesson, self.member))
		connector.confirm_replacement(c["name"], a["name"])
		self.assertFalse(lesson_gate_open(self.lesson, self.member))
		certificate = frappe.get_doc({"doctype": "LMS Certificate", "member": self.member, "course": self.course})
		with self.assertRaises(SophoCertificateBlocked):
			guard_certificate(certificate)
		cols = gradebook.columns(self.course)
		self.assertEqual([(col.name, col.historic) for col in cols], [(c["name"], False), (b["name"], True)])

	def test_the_lesson_completes_by_its_current_issue(self):
		"""A retake of a switched-off replaced issue completes the lesson once the current issue is
		active; a pass while the current issue is off completes nothing."""
		a = self.placement()
		b = self.reissue(a["name"])
		frappe.db.set_value(PLACEMENT, a["name"], "active", 0)
		connector.confirm_replacement(b["name"], a["name"])
		self.assertEqual(self.row(b["name"])["active"], False)
		answer = connector.record_result(a["name"], self.member, sent(90, "2026-12-04T09:00:00Z"))
		self.assertEqual((answer["passed"], answer["completion"]), (True, None))
		frappe.db.set_value(PLACEMENT, b["name"], "active", 1)
		answer = connector.record_result(a["name"], self.member, sent(95, "2026-12-04T10:00:00Z"))
		self.assertEqual(answer["completion"], "completed")


class TestCourseKey(ReissueFixtures):
	def test_a_courses_key_is_reserved_once_and_pinned(self):
		self.assertIsNone(connector.lesson_context(self.lesson, self.author)["course"]["context_key"])
		first = connector.reserve_context_key(self.lesson)
		self.assertEqual((first["status"], first["course"]), ("ok", self.course))
		self.assertEqual(len(first["context_key"]), 36)
		self.assertEqual(connector.reserve_context_key(self.lesson), first)
		self.assertEqual(connector.reserve_context_key("no-such"), {"status": "unknown_lesson"})
		self.assertEqual(connector.lesson_context(self.lesson, self.author)["course"]["context_key"], first["context_key"])
		place = as_json(connector.create_placement(self.lesson, "exam", self.author, context_key=first["context_key"]))
		self.assertEqual(place["status"], "created")
		self.assertEqual(connector.launch_context(place["placement"]["name"], self.member)["course"]["context_key"], first["context_key"])
		self.assertEqual(
			connector.create_placement(self.lesson, "exam", self.author, context_key="another"), {"status": "context_changed"}
		)
		self.assertEqual(frappe.db.count("Sopho Course Key", {"course": self.course}), 1)

	def test_a_pinned_key_survives_a_rename_and_the_old_names_reuse(self):
		key = connector.reserve_context_key(self.lesson)["context_key"]
		renamed = frappe.rename_doc("LMS Course", self.course, f"{self.course}-moved", force=True, show_alert=False, rebuild_search=False)
		again = self._create_course(title=f"x {frappe.generate_hash(length=6)}", instructor=self.author)
		frappe.rename_doc("LMS Course", again.name, self.course, force=True, show_alert=False, rebuild_search=False)
		chapter = self._create_chapter(f"Reuse chapter {frappe.generate_hash(length=4)}", self.course).name
		lesson = self._create_lesson(f"Reuse lesson {frappe.generate_hash(length=4)}", chapter, self.course).name
		self.assertNotEqual(connector.reserve_context_key(lesson)["context_key"], key)
		answer = connector.create_placement(self.lesson, "exam", self.author, context_key=key)
		self.assertEqual((answer["status"], answer["placement"]["course"]), ("created", renamed))

	def test_any_insert_makes_the_key_and_a_rename_keeps_it(self):
		doc = frappe.get_doc({"doctype": PLACEMENT, "title": "desk", "lesson": self.lesson}).insert(ignore_permissions=True)
		key = frappe.db.get_value("Sopho Course Key", {"course": self.course}, "key")
		self.assertTrue(key)
		renamed = frappe.rename_doc("LMS Course", self.course, f"{self.course}-renamed", force=True, show_alert=False, rebuild_search=False)
		self.assertEqual(frappe.db.get_value("Sopho Course Key", {"course": renamed}, "key"), key)
		self.assertEqual(frappe.db.get_value(PLACEMENT, doc.name, "course"), renamed)

	def test_a_deleted_courses_key_stays_and_a_new_course_of_its_name_gets_another(self):
		key = frappe.generate_hash(length=6)
		course = self._create_course(title=f"Sopho key gone {key}", instructor=self.author).name
		chapter = self._create_chapter(f"Gone chapter {key}", course).name
		lesson = self._create_lesson(f"Gone lesson {key}", chapter, course).name
		old = connector.reserve_context_key(lesson)["context_key"]
		frappe.delete_doc("LMS Course", course, ignore_permissions=True, force=True)
		self.assertEqual(frappe.db.get_value("Sopho Course Key", {"key": old}, "course"), None)
		again = self._create_course(title=f"Sopho key gone {key}", instructor=self.author).name
		self.assertEqual(again, course)
		chapter = self._create_chapter(f"Again chapter {key}", again).name
		lesson = self._create_lesson(f"Again lesson {key}", chapter, again).name
		new = connector.reserve_context_key(lesson)["context_key"]
		self.assertNotEqual(new, old)

	def test_the_patch_gives_courses_with_placements_their_name(self):
		from sopho_lms.patches.v1 import course_keys

		self.placement()
		frappe.db.delete("Sopho Course Key", {"course": self.course})
		course_keys.execute()
		self.assertEqual(frappe.db.get_value("Sopho Course Key", {"course": self.course}, "key"), self.course)
		course_keys.execute()
		self.assertEqual(frappe.db.count("Sopho Course Key", {"course": self.course}), 1)


class TestRestoreOperations(ReissueFixtures):
	def test_a_lost_current_issue_is_placed_anew_as_its_next_issue(self):
		a = self.placement()
		connector.record_result(a["name"], self.member, sent(90))
		self.assertEqual(restore_ops.mark_lost(a["name"], restore="R-1"), {"status": "marked"})
		self.assertEqual(restore_ops.mark_lost(a["name"]), {"status": "already"})
		self.assertEqual(restore_ops.mark_lost("no-such"), {"status": "unknown_placement"})
		lost = self.row(a["name"])
		self.assertEqual((lost["lost_reason"], lost["lost_note"], lost["holder"], lost["required"]), ("lost_at_tool", "R-1", True, True))
		self.assertEqual(connector.launch_context(a["name"], self.member)["reason"], "lost")
		self.assertEqual(connector.launch_context(a["name"], self.author)["reason"], "lost")
		# The requirement does not go, nor its passes.
		self.assertEqual(missing_placements(self.lesson, self.stranger), [a["name"]])
		self.assertTrue(lesson_gate_open(self.lesson, self.member))
		self.assertTrue(as_json(connector.reissue_context(a["name"], self.author))["next_issue"])
		# The intent made before the mark (an ordinary reissue the tool was asked to confirm) is refused.
		self.assertEqual(
			connector.create_placement(self.lesson, "x", self.author, replaces=a["name"], next_issue=False),
			{"status": "reissue_changed"},
		)
		self.assertEqual(connector.create_placement(self.lesson, "x", self.author, replaces=a["name"])["status"], "invalid")
		b = self.reissue(a["name"], "next issue", next_issue=True)
		self.assertEqual((b["holder"], b["required"], b["active"], b["reissue_state"]), (True, True, True, None))
		self.assertEqual(self.row(a["name"])["replaced_by"], b["name"])
		self.assertTrue(lesson_gate_open(self.lesson, self.member))
		self.assertEqual(restore_ops.mark_successor_lost(a["name"]), {"status": "not_holder"})
		self.assertEqual(restore_ops.mark_successor_lost(b["name"], restore="R-2"), {"status": "marked"})
		self.assertEqual(self.row(b["name"])["lost_reason"], "successor_lost")

	def test_a_manual_result_never_takes_a_stored_instant(self):
		"""The tool's suggested time is checked against this site's history: strictly below the current
		result, equal to no stored one -- the first free instant from there down; a repeat finds the
		command's own Manual result, not another source's with the same values."""
		a = self.placement()
		connector.record_result(a["name"], self.member, sent(40, "2026-12-04T10:00:00Z"))
		connector.record_result(a["name"], self.member, sent(90, "2026-12-04T09:59:59.999999Z"), source="Test")
		connector.record_result(a["name"], self.member, sent(30, "2026-12-05T10:00:00Z"))
		answer = restore_ops.record_manual_result(a["name"], self.member, "2026-12-04T10:00:00Z", 90, 100, "R-1")
		# 10:00:00 holds 40 (another value), 09:59:59.999999 holds a Test result with these very values --
		# not the command's own: the next one down.
		self.assertEqual((answer["status"], answer["passed"], answer["timestamp"]), ("stale", True, "2026-12-04T09:59:59.999998Z"))
		self.assertEqual(frappe.db.get_value(RESULT, answer["result"], "source"), "Manual")
		again = restore_ops.record_manual_result(a["name"], self.member, "2026-12-04T10:00:00Z", 90, 100, "R-1")
		self.assertEqual((again["status"], again["timestamp"], again["result"]), ("duplicate", answer["timestamp"], answer["result"]))
		self.assertTrue(lesson_gate_open(self.lesson, self.member))
		# A suggestion at or after the current result: the microsecond below the current one.
		late = restore_ops.record_manual_result(a["name"], self.member, "2026-12-06T00:00:00Z", 95, 100, "R-2")
		self.assertEqual((late["status"], late["timestamp"]), ("stale", "2026-12-05T09:59:59.999999Z"))
		self.assertEqual(connector.current_results(a["name"], [self.member])[0]["score_given"], 30)
		# No result yet: the suggestion as it is.
		b = self.placement()
		first = restore_ops.record_manual_result(b["name"], self.member, "2026-12-04T10:00:00Z", 90, 100, "R-1")
		self.assertEqual((first["status"], first["timestamp"]), ("accepted", "2026-12-04T10:00:00.000000Z"))
		# Its repeat finds it, though it is the current result now.
		repeat = restore_ops.record_manual_result(b["name"], self.member, "2026-12-04T10:00:00Z", 90, 100, "R-1")
		self.assertEqual((repeat["status"], repeat["result"]), ("duplicate", first["result"]))
		self.assertEqual(frappe.db.count(RESULT, {"placement": b["name"]}), 1)
		# A repeat goes through the writer's checks of the member.
		frappe.db.set_value("User", self.member, "enabled", 0)
		self.assertEqual(restore_ops.record_manual_result(b["name"], self.member, "2026-12-04T10:00:00Z", 90, 100, "R-1"), {"status": "disabled"})
		frappe.db.set_value("User", self.member, "enabled", 1)
		self.assertEqual(restore_ops.record_manual_result(a["name"], self.member, "yesterday", 90, 100, "R-1")["status"], "invalid")
		# The comment names the operation: required.
		for comment in (None, "", "  ", "x" * 1001):
			self.assertEqual(restore_ops.record_manual_result(a["name"], self.member, "2026-12-04T10:00:00Z", 90, 100, comment)["status"], "invalid")
		self.assertEqual(restore_ops.record_manual_result(a["name"], "nobody@example.com", "2026-12-04T10:00:00Z", 90, 100, "R-1")["status"], "unknown_member")

	def test_a_manual_result_whose_transaction_is_lost_fails_the_command(self):
		"""The interface answers a lost transaction as data; the operator's command still fails with it
		(the command's contract), and is run again."""
		from sopho_lms.results import TransactionLost

		b = self.placement()
		with patch.object(connector, "record_result", return_value=dict(connector.TRANSACTION_LOST)):
			with self.assertRaises(TransactionLost):
				restore_ops.record_manual_result(b["name"], self.member, "2026-12-04T10:00:00Z", 90, 100, "R-1")

	def test_a_manual_result_searches_past_a_full_batch(self):
		"""More stored results right below the suggestion than one read takes: the search reads on."""
		from datetime import datetime, timedelta

		a = self.placement()
		base = datetime(2026, 12, 4, 10, 0, 0)
		for step in range(restore_ops.INSTANT_BATCH + 1):
			stamp = (base - timedelta(microseconds=step)).isoformat(timespec="microseconds") + "Z"
			connector.record_result(a["name"], self.member, sent(10, stamp), source="Test")
		connector.record_result(a["name"], self.member, sent(20, "2026-12-05T10:00:00Z"), source="Test")
		answer = restore_ops.record_manual_result(a["name"], self.member, "2026-12-04T10:00:00Z", 90, 100, "R-1")
		expected = (base - timedelta(microseconds=restore_ops.INSTANT_BATCH + 1)).isoformat(timespec="microseconds") + "Z"
		self.assertEqual((answer["status"], answer["timestamp"]), ("stale", expected))

	def test_a_successor_lost_mark_becomes_lost_at_the_tool(self):
		a = self.placement()
		self.assertEqual(restore_ops.mark_successor_lost(a["name"], restore="R-1"), {"status": "marked"})
		self.assertEqual(restore_ops.mark_successor_lost(a["name"], restore="R-1"), {"status": "already"})
		self.assertEqual(connector.launch_context(a["name"], self.member)["role"], "learner")
		self.assertEqual(restore_ops.mark_lost(a["name"], restore="R-2"), {"status": "marked"})
		row = connector.get_placement(a["name"])
		self.assertEqual((row["lost_reason"], row["lost_note"]), ("lost_at_tool", "R-2"))
		self.assertEqual(connector.launch_context(a["name"], self.member)["reason"], "lost")
		self.assertEqual(restore_ops.mark_successor_lost(a["name"], restore="R-3"), {"status": "already"})
		self.assertEqual(connector.get_placement(a["name"])["lost_reason"], "lost_at_tool")

	def test_dangling_links_name_placements_the_site_does_not_have(self):
		a = self.placement()
		frappe.db.set_value(
			"Course Lesson", self.lesson, "body", f"[exam](/sopho/p/{a['name']}) and [lost](/sopho/p/gone123) /sopho/p/also%2Dgone"
		)
		answer = restore_ops.dangling_placement_links(self.course)
		self.assertEqual(answer, {"status": "ok", "links": [{"lesson": self.lesson, "placement": "also-gone"}, {"lesson": self.lesson, "placement": "gone123"}]})
		self.assertEqual(restore_ops.dangling_placement_links("no-such"), {"status": "unknown_course"})

	def test_the_command_runs_them_and_the_card_shows_the_connector(self):
		from sopho_lms import commands, factory

		a = self.placement()
		answer, code = commands.call("mark_lost", {"placement": a["name"], "restore": "R-9"}, commit=lambda: None, rollback=lambda: None)
		self.assertEqual((answer, code), ({"status": "marked"}, 0))
		card = factory.info()["connector"]
		self.assertEqual((card["interface"], card["problems"]), (connector.INTERFACE_VERSION, 0))


class TestPages(ReissueFixtures):
	def course_page(self, user):
		from sopho_lms.www.sopho import course as page

		frappe.set_user(user)
		frappe.local.form_dict = frappe._dict(course=self.course)
		try:
			return {row.name: row for row in page.get_context(frappe._dict()).chapters[0].lessons[0].placements}
		finally:
			frappe.set_user("Administrator")
			frappe.local.form_dict = frappe._dict()

	def placement_page(self, user, name):
		from sopho_lms.www.sopho import placement as page

		frappe.set_user(user)
		frappe.local.form_dict = frappe._dict(placement=name)
		try:
			return page.get_context(frappe._dict())
		finally:
			frappe.set_user("Administrator")
			frappe.local.form_dict = frappe._dict()

	def test_the_course_page_offers_the_reissue_to_the_current_issue(self):
		a = self.placement()
		config = {connector.REISSUE_URL_CONFIG: "/lti/reissue?placement={placement}", connector.LAUNCH_URL_CONFIG: "/lti/start?placement={placement}"}
		with patch.dict(frappe.local.conf, config):
			rows = self.course_page(self.author)
			self.assertEqual(rows[a["name"]].reissue_url, f"/lti/reissue?placement={a['name']}")
			b = self.reissue(a["name"])
			rows = self.course_page(self.author)
			self.assertEqual((rows[b["name"]].state, rows[b["name"]].reissue_url), ("Pending", None))
			self.assertEqual(rows[b["name"]].open_url, f"/lti/start?placement={b['name']}")
			connector.confirm_replacement(b["name"], a["name"])
			rows = self.course_page(self.author)
			self.assertEqual((rows[a["name"]].replaced, rows[a["name"]].reissue_url, rows[a["name"]].successor), (True, None, "exam, reissued"))
			self.assertTrue(rows[b["name"]].reissue_url)
			self.flag(False)
			self.assertIsNone(self.course_page(self.author)[b["name"]].reissue_url)

	def test_a_replaced_issues_page_names_the_current_one_and_keeps_the_attempt(self):
		a = self.placement()
		b = self.reissue(a["name"])
		with patch.dict(frappe.local.conf, {connector.LAUNCH_URL_CONFIG: "/lti/start?placement={placement}"}):
			pending = self.placement_page(self.member, b["name"])
			self.assertEqual((pending.issue, pending.launch_url, pending.holder.name), ("pending", None, a["name"]))
			connector.confirm_replacement(b["name"], a["name"])
			page = self.placement_page(self.member, a["name"])
			self.assertEqual((page.issue, page.holder.name), ("replaced", b["name"]))
			self.assertEqual(page.launch_url, f"/lti/start?placement={a['name']}")
			current = self.placement_page(self.member, b["name"])
			self.assertEqual((current.issue, current.holder), (None, None))

	def test_with_reissue_off_the_course_page_says_what_a_lost_exam_needs(self):
		"""The marks work with the flag off; the next issue does not -- the page says so instead of
		pointing at a button it does not show."""
		a = self.placement()
		self.flag(False)
		self.assertEqual(restore_ops.mark_lost(a["name"], restore="R-1"), {"status": "marked"})
		row = self.course_page(self.author)[a["name"]]
		self.assertEqual((row.lost, row.reissue_off, row.reissue_url), (True, True, None))
		self.assertIn("sopho_reissue", row.lost_text)
		self.assertIn("keeps requiring", row.lost_text)
		with open(frappe.get_app_path("sopho_lms", "www", "sopho", "course.html")) as template:
			self.assertIn("place.lost_text", template.read())
		# Switched off: no requirement to keep.
		frappe.db.set_value(PLACEMENT, a["name"], "active", 0)
		row = self.course_page(self.author)[a["name"]]
		self.assertIn("sopho_reissue", row.lost_text)
		self.assertNotIn("keeps requiring", row.lost_text)
		self.flag(True)
		frappe.db.set_value(PLACEMENT, a["name"], "active", 1)
		row = self.course_page(self.author)[a["name"]]
		self.assertFalse(row.reissue_off)
		self.assertNotIn("sopho_reissue", row.lost_text)


class TestReissueEdges(ReissueFixtures):
	"""Edges of reissuing: what is refused, left alone or judged again."""

	def test_a_refused_pinned_key_leaves_no_key_behind(self):
		key = connector.reserve_context_key(self.lesson)["context_key"]
		other = self._create_course(title=f"Sopho no key {frappe.generate_hash(length=6)}", instructor=self.author).name
		frappe.db.set_value("Course Chapter", self.chapter, "course", other)
		frappe.db.set_value("Course Lesson", self.lesson, "course", other)
		self.assertEqual(
			connector.create_placement(self.lesson, "exam", self.author, context_key=key), {"status": "context_changed"}
		)
		self.assertFalse(frappe.db.exists("Sopho Course Key", {"course": other}))

	def test_an_active_placement_left_in_its_course_does_not_become_required_there(self):
		"""Interface 1 let a lesson move from under an active placement that was not required; made
		required now, it would hold the lesson in the new course without a way to pass it."""
		a = self.placement()
		frappe.db.set_value(PLACEMENT, a["name"], "required", 0)
		other = self._create_course(title=f"Sopho left {frappe.generate_hash(length=6)}", instructor=self.author).name
		frappe.db.set_value("Course Chapter", self.chapter, "course", other)
		frappe.db.set_value("Course Lesson", self.lesson, "course", other)
		doc = frappe.get_doc(PLACEMENT, a["name"])
		doc.required = 1
		with self.assertRaises(frappe.ValidationError):
			doc.save(ignore_permissions=True)
		from sopho_lms.patches.v1 import course_keys

		self.assertEqual([row.placement for row in course_keys.left_behind() if row.placement == a["name"]], [a["name"]])

	def test_a_mark_completes_nothing_while_the_current_issue_is_off(self):
		from sopho_lms.completion import add_mark, run_marks

		a = self.placement()
		b = self.reissue(a["name"])
		connector.confirm_replacement(b["name"], a["name"])
		connector.record_result(a["name"], self.member, sent(90))
		frappe.db.delete("LMS Course Progress", {"member": self.member})
		frappe.db.set_value(PLACEMENT, b["name"], "active", 0)
		add_mark(self.member, self.lesson)
		frappe.db.after_commit.reset()
		self.assertEqual(run_marks([(self.member, self.lesson)], commit=False), {(self.member, self.lesson): "inactive"})
		self.assertFalse(frappe.db.exists("LMS Course Progress", {"member": self.member, "lesson": self.lesson}))

	def test_a_confirmation_that_loosens_the_rule_rejudges(self):
		a = self.placement()
		frappe.db.set_value(PLACEMENT, a["name"], "pass_percent", 80)
		b = self.reissue(a["name"])
		frappe.db.set_value(PLACEMENT, a["name"], "pass_percent", 60)
		connector.confirm_replacement(b["name"], a["name"])
		self.assertEqual(frappe.db.get_value(PLACEMENT, b["name"], "rejudge_status"), "Queued")
		frappe.db.after_commit.reset()

	def test_a_disabled_member_is_answered_disabled(self):
		a = self.placement()
		frappe.db.set_value("User", self.member, "enabled", 0)
		self.assertEqual(connector.record_result(a["name"], self.member, sent(90)), {"status": "disabled"})
		self.assertEqual(connector.record_result(a["name"], "nobody@example.com", sent(90)), {"status": "unknown_member"})

	def test_a_placement_whose_successor_was_lost_still_launches(self):
		"""The tool still has A (it replaced A with a B this site lost): the tool decides who launches A,
		also after A's next issue replaced it -- a retake in an open window, an attempt started before."""
		a = self.placement()
		restore_ops.mark_successor_lost(a["name"], restore="R-3")
		self.assertEqual(connector.launch_context(a["name"], self.member)["role"], "learner")
		b = self.reissue(a["name"], "next", next_issue=True)
		self.assertEqual(connector.launch_context(a["name"], self.member)["role"], "learner")
		# One the tool no longer has launches no one, replaced or not.
		restore_ops.mark_lost(b["name"])
		self.assertEqual(connector.launch_context(b["name"], self.member)["reason"], "lost")
		c = self.reissue(b["name"], "after", next_issue=True)
		self.assertEqual(connector.launch_context(b["name"], self.member)["reason"], "lost")
		self.assertTrue(connector.get_placement(c["name"])["holder"])

	def test_placements_are_never_renamed_and_their_lessons_never_merged(self):
		a = self.placement()
		with self.assertRaises(frappe.ValidationError):
			frappe.rename_doc(PLACEMENT, a["name"], f"{a['name']}x", force=True, show_alert=False, rebuild_search=False)
		key = frappe.generate_hash(length=4)
		lesson = self._create_lesson(f"Merge target {key}", self.chapter, self.course).name
		with self.assertRaises(frappe.ValidationError):
			frappe.rename_doc("Course Lesson", self.lesson, lesson, merge=True, force=True, show_alert=False, rebuild_search=False)
		# Nor a lesson without placements into one with them (its progress rows would land there).
		with self.assertRaises(frappe.ValidationError):
			frappe.rename_doc("Course Lesson", lesson, self.lesson, merge=True, force=True, show_alert=False, rebuild_search=False)
		chapter = self._create_chapter(f"Merge chapter {key}", self.course).name
		with self.assertRaises(frappe.ValidationError):
			frappe.rename_doc("Course Chapter", self.chapter, chapter, merge=True, force=True, show_alert=False, rebuild_search=False)
		with self.assertRaises(frappe.ValidationError):
			frappe.rename_doc("Course Chapter", chapter, self.chapter, merge=True, force=True, show_alert=False, rebuild_search=False)
		self.assertEqual(frappe.db.get_value(PLACEMENT, a["name"], "lesson"), self.lesson)

	def test_the_patch_keys_a_course_by_its_own_spelling(self):
		from sopho_lms.patches.v1 import course_keys

		a = self.placement()
		frappe.db.delete("Sopho Course Key", {"course": self.course})
		frappe.db.set_value(PLACEMENT, a["name"], "course", self.course.upper())
		course_keys.execute()
		self.assertEqual(frappe.db.get_value("Sopho Course Key", {"course": self.course}, "key"), self.course)
		# The placement's own spelling is not the course's: it launches "moved", and the report names it.
		self.assertEqual(connector.launch_context(a["name"], self.member)["reason"], "moved")
		self.assertIn(a["name"], [row.placement for row in course_keys.left_behind()])
		# A lesson whose course field and chapter's course disagree: reported too.
		frappe.db.set_value(PLACEMENT, a["name"], "course", self.course)
		self.assertNotIn(a["name"], [row.placement for row in course_keys.left_behind()])
		other = self._create_course(title=f"Sopho split {frappe.generate_hash(length=6)}", instructor=self.author).name
		frappe.db.set_value("Course Chapter", self.chapter, "course", other)
		found = {row.placement: row for row in course_keys.left_behind()}
		self.assertIsNone(found[a["name"]].lesson_course)


class TestReissueAnswers(ReissueFixtures):
	"""A comment stored otherwise than sent, an issue that does not count, an exam switched off."""

	def test_a_comment_the_xss_filter_changes_is_still_a_repeat(self):
		"""Frappe's XSS filter rewrites a comment with tags on insert ("<R1>" dropped, "&" as "&amp;"):
		a repeat is compared with the comment as sent (the payload) -- a re-send is a duplicate, not a
		conflict, the manual command finds its own earlier run (looked up by the stored comment), and two
		comments stored alike stay two."""
		from sopho_lms.results import stored_comment

		a = self.placement()
		comment = "restore <R1> & reason"
		score = {**sent(40, "2026-12-04T10:00:00Z"), "comment": comment}
		first = connector.record_result(a["name"], self.member, score)
		stored = frappe.db.get_value(RESULT, first["result"], "comment")
		self.assertNotEqual(stored, comment)
		self.assertEqual(stored, stored_comment(comment))
		self.assertEqual(connector.record_result(a["name"], self.member, score)["status"], "duplicate")
		self.assertEqual(connector.record_result(a["name"], self.member, {**score, "comment": "another"})["status"], "conflict")
		manual = restore_ops.record_manual_result(a["name"], self.member, "2026-12-04T09:00:00Z", 90, 100, comment)
		self.assertEqual(manual["status"], "stale")
		again = restore_ops.record_manual_result(a["name"], self.member, "2026-12-04T09:00:00Z", 90, 100, comment)
		self.assertEqual((again["status"], again["result"]), ("duplicate", manual["result"]))
		self.assertEqual(frappe.db.count(RESULT, {"placement": a["name"], "source": "Manual"}), 1)
		# Two comments the filter stores alike are still two operations (compared as sent: the payload).
		self.assertEqual(stored_comment("restore <R2> & reason"), stored)
		self.assertEqual(connector.record_result(a["name"], self.member, {**score, "comment": "restore <R2> & reason"})["status"], "conflict")
		# The same with the external tool's payload of a row from before the connector interface; with none,
		# the stored comment decides.
		import json

		frappe.db.set_value(RESULT, first["result"], "payload", json.dumps({"activityProgress": "Completed", "comment": comment}))
		self.assertEqual(connector.record_result(a["name"], self.member, {**score, "comment": "restore <R2> & reason"})["status"], "conflict")
		self.assertEqual(connector.record_result(a["name"], self.member, score)["status"], "duplicate")
		frappe.db.set_value(RESULT, first["result"], "payload", None)
		self.assertEqual(connector.record_result(a["name"], self.member, {**score, "comment": "restore <R2> & reason"})["status"], "duplicate")
		other = restore_ops.record_manual_result(a["name"], self.member, "2026-12-04T09:00:00Z", 90, 100, "restore <R2> & reason")
		self.assertEqual(other["status"], "stale")
		self.assertNotEqual(other["result"], manual["result"])
		self.assertEqual(frappe.db.count(RESULT, {"placement": a["name"], "source": "Manual"}), 2)
		# A comment the filter leaves blank names no operation.
		self.assertEqual(
			restore_ops.record_manual_result(a["name"], self.member, "2026-12-04T09:00:00Z", 90, 100, "<script>R-1</script>")["status"],
			"invalid",
		)

	def test_a_manual_result_on_an_issue_that_is_not_countable_is_refused(self):
		"""A Pending or Cancelled issue: its pass completes nothing -- refused before anything is written."""
		a = self.placement()
		b = self.reissue(a["name"])
		answer = restore_ops.record_manual_result(b["name"], self.member, "2026-12-04T10:00:00Z", 90, 100, "R-1")
		self.assertEqual(answer, {"status": "not_countable"})
		self.assertEqual(reissue.cancel(b["name"]), "cancelled")
		answer = restore_ops.record_manual_result(b["name"], self.member, "2026-12-04T10:00:00Z", 90, 100, "R-1")
		self.assertEqual(answer, {"status": "not_countable"})
		self.assertEqual(frappe.db.count(RESULT, {"placement": b["name"]}), 0)
		# Unconfirmed: another reissue of the exam was confirmed.
		c, d = self.reissue(a["name"], "c"), self.reissue(a["name"], "d")
		self.assertEqual(connector.confirm_replacement(c["name"], a["name"])["status"], "confirmed")
		self.assertEqual(self.row(d["name"])["reissue_state"], "Unconfirmed")
		answer = restore_ops.record_manual_result(d["name"], self.member, "2026-12-04T10:00:00Z", 90, 100, "R-1")
		self.assertEqual(answer, {"status": "not_countable"})
		self.assertEqual(frappe.db.count(RESULT, {"placement": d["name"]}), 0)
		# A countable issue takes it.
		self.assertEqual(restore_ops.record_manual_result(c["name"], self.member, "2026-12-04T10:00:00Z", 90, 100, "R-1")["status"], "accepted")

	def test_the_next_issue_of_a_switched_off_exam_does_not_require_it_again(self):
		"""The next issue is active (its author places it to launch it), but required only when the
		lost one held the requirement: one its author switched off stays off."""
		a = self.placement()
		frappe.db.set_value(PLACEMENT, a["name"], "active", 0)
		self.assertEqual(missing_placements(self.lesson, self.stranger), [])
		self.assertEqual(restore_ops.mark_lost(a["name"], restore="R-1"), {"status": "marked"})
		b = self.reissue(a["name"], "next issue", next_issue=True)
		self.assertEqual((b["holder"], b["active"], b["required"]), (True, True, False))
		self.assertEqual(missing_placements(self.lesson, self.stranger), [])


class TestGroupIndex(NoNetwork, IntegrationTestCase):
	"""The index the group's locking reads force (reissue._by_group) is on the site under that name. Frappe
	names a search_index field's index after the field when it creates the table (a fresh site) and
	`<field>_index` when it adds the field to a table (a migrated one): install.after_migrate renames it
	(reissue.ensure_group_index)."""

	def setUp(self):
		super().setUp()
		if frappe.db.db_type != "mariadb":
			self.skipTest("MariaDB's index hint only")

	def test_the_site_has_the_index_the_group_reads_force(self):
		self.assertEqual(reissue.group_index_problems(), [])
		self.assertIn(f"(`{reissue.GROUP_INDEX}`)", reissue._by_group())
		# The hinted read itself (an unknown index is an error, not a plan without it).
		frappe.db.sql(f"select `name` from `tab{PLACEMENT}`{reissue._by_group()} where `reissue_group` = %s", ("none",))
		# Nothing to do on a site already right: no DDL, which would commit the transaction.
		with patch.object(frappe.db, "sql_ddl") as ddl:
			reissue.ensure_group_index()
		ddl.assert_not_called()

	def test_a_table_as_frappe_creates_it_gets_the_index_renamed(self):
		from frappe.database.mariadb.schema import MariaDBTable

		definitions = MariaDBTable(PLACEMENT).get_index_definitions()
		self.assertIn("index `reissue_group`(`reissue_group`)", definitions)
		table = "sopho_probe_fresh_placement"
		columns = ", ".join(f"`{definition.split('`')[1]}` varchar(140)" for definition in definitions)
		frappe.db.sql(f"drop temporary table if exists `{table}`")
		frappe.db.sql(f"create temporary table `{table}` (`name` varchar(140) primary key, {columns}, {', '.join(definitions)})")
		self.addCleanup(frappe.db.sql, f"drop temporary table if exists `{table}`")
		# The failure of a fresh site before the fix: the forced index is not there.
		with self.assertRaises(Exception) as refused:
			frappe.db.sql(f"select `name` from `{table}`{reissue._by_group()} where `reissue_group` = %s", ("none",))
		self.assertIn(reissue.GROUP_INDEX, str(refused.exception))
		self.assertTrue(reissue.group_index_problems(table))
		reissue.ensure_group_index(table)
		self.assertEqual(reissue.group_index_problems(table), [])
		frappe.db.sql(f"select `name` from `{table}`{reissue._by_group()} where `reissue_group` = %s", ("none",))
		on_column = frappe.db.sql(f"show index from `{table}` where Column_name = 'reissue_group'", as_dict=True)
		self.assertEqual([row.Key_name for row in on_column], [reissue.GROUP_INDEX], "renamed, not a second index")
		# Again: nothing to do.
		with patch.object(frappe.db, "sql_ddl") as ddl:
			reissue.ensure_group_index(table)
		ddl.assert_not_called()

	def test_a_table_without_an_index_on_the_column_gets_one(self):
		table = "sopho_probe_unindexed_placement"
		frappe.db.sql(f"drop temporary table if exists `{table}`")
		frappe.db.sql(f"create temporary table `{table}` (`name` varchar(140) primary key, `reissue_group` varchar(140))")
		self.addCleanup(frappe.db.sql, f"drop temporary table if exists `{table}`")
		reissue.ensure_group_index(table)
		self.assertEqual(reissue.group_index_problems(table), [])
		frappe.db.sql(f"select `name` from `{table}`{reissue._by_group()} where `reissue_group` = %s", ("none",))

	def probe(self, table: str, indexes: str = "") -> str:
		frappe.db.sql(f"drop temporary table if exists `{table}`")
		frappe.db.sql(
			f"create temporary table `{table}` (`name` varchar(140) primary key, `reissue_group` varchar(140), "
			f"`title` varchar(140){indexes})"
		)
		self.addCleanup(frappe.db.sql, f"drop temporary table if exists `{table}`")
		return table

	def ignore(self, table: str, index: str) -> None:
		frappe.db.sql_ddl(f"alter table `{table}` alter index `{index}` ignored")
		self.assertEqual(reissue._unfit(reissue._index_rows(table, index)), "is ignored")

	def test_an_index_of_the_name_unfit_for_the_reads_is_refused_not_used(self):
		name = reissue.GROUP_INDEX
		for kind, index in (
			("wider", f"index `{name}`(`reissue_group`, `title`)"),
			("prefix", f"index `{name}`(`reissue_group`(4))"),
			("unique", f"unique index `{name}`(`reissue_group`)"),
			("ignored", f"index `{name}`(`reissue_group`)"),
		):
			with self.subTest(kind):
				table = self.probe(f"sopho_probe_{kind}_placement", f", {index}")
				if kind == "ignored":
					self.ignore(table, name)
				self.assertTrue(reissue.group_index_problems(table))
				with patch.object(frappe.db, "sql_ddl") as ddl, self.assertRaises(RuntimeError):
					reissue.ensure_group_index(table)
				ddl.assert_not_called()

	def test_a_prefix_index_of_the_column_is_not_renamed_a_whole_one_is_added(self):
		table = self.probe("sopho_probe_prefix_only_placement", ", index `reissue_group`(`reissue_group`(4))")
		reissue.ensure_group_index(table)
		self.assertEqual(reissue.group_index_problems(table), [])
		self.assertTrue(frappe.db.sql(f"show index from `{table}` where Key_name = 'reissue_group'"))

	def test_an_ignored_index_of_the_column_is_not_renamed_a_new_one_is_added(self):
		table = self.probe("sopho_probe_ignored_only_placement", ", index `reissue_group`(`reissue_group`)")
		self.ignore(table, "reissue_group")
		reissue.ensure_group_index(table)
		self.assertEqual(reissue.group_index_problems(table), [])
		self.assertTrue(frappe.db.sql(f"show index from `{table}` where Key_name = 'reissue_group'"))

	def test_the_first_fit_index_of_the_column_is_renamed_past_an_unfit_one(self):
		for kind in ("prefix", "ignored"):
			with self.subTest(kind):
				first = "`reissue_group`(4)" if kind == "prefix" else "`reissue_group`"
				table = self.probe(
					f"sopho_probe_{kind}_then_fit_placement",
					f", index `group_a`({first}), index `group_b`(`reissue_group`)",
				)
				if kind == "ignored":
					self.ignore(table, "group_a")
				self.assertEqual(reissue._column_indexes(table), ["group_a", "group_b"])
				with patch.object(frappe.db, "sql_ddl", wraps=frappe.db.sql_ddl) as ddl:
					reissue.ensure_group_index(table)
				ddl.assert_called_once_with(f"alter table `{table}` rename index `group_b` to `{reissue.GROUP_INDEX}`")
				self.assertEqual(reissue.group_index_problems(table), [])
				names = {row.Key_name for row in frappe.db.sql(f"show index from `{table}`", as_dict=True)}
				self.assertEqual(names, {"PRIMARY", "group_a", reissue.GROUP_INDEX})

	def test_a_failed_ddl_is_raised_unless_the_index_is_there_after_it(self):
		table = self.probe("sopho_probe_failed_placement")
		with patch.object(frappe.db, "sql_ddl", side_effect=RuntimeError("lock wait")), self.assertRaisesRegex(
			RuntimeError, "lock wait"
		):
			reissue.ensure_group_index(table)

		def made_meanwhile(query, *args, **kwargs):
			# Another migrate's index, then this one's DDL fails on the name.
			frappe.db.sql(f"alter table `{table}` add index `{reissue.GROUP_INDEX}` (`reissue_group`)")
			raise RuntimeError("duplicate key name")

		with patch.object(frappe.db, "sql_ddl", side_effect=made_meanwhile):
			reissue.ensure_group_index(table)
		self.assertEqual(reissue.group_index_problems(table), [])

	def test_after_migrate_fails_when_the_index_cannot_be_made(self):
		from sopho_lms import install

		with patch.object(reissue, "ensure_group_index", side_effect=RuntimeError("no index")), self.assertRaisesRegex(
			RuntimeError, "no index"
		):
			install.after_migrate()


class TestGroupIndexElsewhere(NoNetwork, IntegrationTestCase):
	"""On a database other than MariaDB no index hint is used: nothing is read or changed for it."""

	def test_no_hint_and_no_index_query_on_another_database(self):
		for db_type in ("postgres", "sqlite"):
			with self.subTest(db_type), patch.object(frappe.db, "db_type", db_type), patch.object(
				frappe.db, "sql"
			) as sql, patch.object(frappe.db, "sql_ddl") as ddl:
				self.assertEqual(reissue._by_group(), "")
				self.assertEqual(reissue.group_index_problems(), [])
				reissue.ensure_group_index()
			sql.assert_not_called()
			ddl.assert_not_called()
