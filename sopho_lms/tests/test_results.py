# SPDX-FileCopyrightText: 2026 Egor Surov
# SPDX-License-Identifier: AGPL-3.0-or-later

import json
import sys
import types
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from sopho_lms import connector, lms_compat
from sopho_lms.gate import passed_placements
from sopho_lms.patches.v1 import score_state as score_state_patch
from sopho_lms.results import (
	NOT_SCORED,
	SCORED,
	UNKNOWN,
	InvalidScore,
	_differs,
	apply_score,
	is_passing,
	parse_score,
	stored_score,
	summary_for,
)
from sopho_lms.tests.network import NoNetwork


def sent(**values):
	score = {
		"score_given": 80,
		"score_maximum": 100,
		"activity_progress": "Completed",
		"grading_progress": "FullyGraded",
		"timestamp": "2026-12-04T10:00:00.123456Z",
	}
	score.update(values)
	return score


def passed_rule(percent):
	return frappe._dict(completion_rule="Passed", pass_percent=percent)


class RolledBack(NoNetwork, IntegrationTestCase):
	"""Each test runs inside a savepoint that undoes what it wrote."""

	def setUp(self):
		super().setUp()
		frappe.db.savepoint("sopho_test")

	def tearDown(self):
		# What the test queued for after a commit goes with its writes (a savepoint rollback
		# leaves the queue alone, and a later commit would run it).
		frappe.db.after_commit.reset()
		frappe.db.rollback(save_point="sopho_test")
		frappe.set_user("Administrator")
		super().tearDown()

	def make_member(self, key):
		email = f"sopho-test-{key}-{frappe.generate_hash(length=6)}@example.com"
		frappe.get_doc(
			{"doctype": "User", "email": email, "first_name": key, "send_welcome_email": 0, "user_type": "Website User"}
		).insert(ignore_permissions=True)
		return email

	def make_placement(self, pass_percent=60, **values):
		"""An inactive placement without a lesson: scores are recorded, no lesson is involved."""
		doc = frappe.get_doc(
			{
				"doctype": "Sopho Placement",
				"title": "test " + frappe.generate_hash(length=6),
				"active": 0,
				"required": 1,
				"completion_rule": "Passed",
				"pass_percent": pass_percent,
				**values,
			}
		)
		doc.insert(ignore_permissions=True)
		return doc


class TestCompat(NoNetwork, IntegrationTestCase):
	def test_a_commit_inside_an_after_commit_callback_runs_each_callback_once(self):
		"""completion.run_marks commits from inside an after-commit callback: Frappe's queue must
		then run every remaining callback exactly once."""
		from frappe.utils import CallbackManager

		queue, ran = CallbackManager(), []
		queue.add(lambda: (ran.append("first"), queue.run()))
		queue.add(lambda: ran.append("second"))
		queue.add(lambda: ran.append("third"))
		queue.run()
		self.assertEqual(ran, ["first", "second", "third"])

	def test_lms_still_offers_what_sopho_lms_relies_on(self):
		self.assertEqual(lms_compat.check(), [])

	def test_every_url_of_save_progress_is_overridden(self):
		aliases = lms_compat.endpoint_aliases()
		self.assertIn("lms.lms.api.save_progress", aliases["save_progress"])
		self.assertIn("lms.lms.doctype.lms_quiz.lms_quiz.save_progress", aliases["save_progress"])
		hooks = frappe.get_hooks("override_whitelisted_methods")
		for key, names in aliases.items():
			for name in names:
				self.assertEqual(hooks[name][-1], lms_compat.OVERRIDDEN[key], name)

	def test_a_new_alias_fails_the_check(self):
		module = types.ModuleType("lms.sopho_probe_alias")
		module.save_progress = lms_compat.get("save_progress")
		sys.modules[module.__name__] = module
		try:
			problems = lms_compat.check()
		finally:
			del sys.modules[module.__name__]
		self.assertTrue(any("lms.sopho_probe_alias.save_progress" in problem for problem in problems), problems)

	def test_a_write_outside_the_except_fails_the_check(self):
		guarded = lms_compat.ast.parse(
			"def f():\n\ttry:\n\t\tfrappe.get_doc({}).insert()\n\texcept frappe.UniqueValidationError:\n\t\tpass\n"
		)
		bare = lms_compat.ast.parse(
			"def f():\n\ttry:\n\t\tx = 1\n\texcept frappe.UniqueValidationError:\n\t\tpass\n\tfrappe.get_doc({}).insert()\n"
		)
		self.assertEqual(lms_compat._guarded_writes(guarded), (1, 0))
		self.assertEqual(lms_compat._guarded_writes(bare), (1, 1))


class TestParsing(NoNetwork, IntegrationTestCase):
	def test_timestamp_is_utc_with_microseconds(self):
		a = parse_score(sent(timestamp="2026-12-04T13:00:00.123456+03:00"))
		b = parse_score(sent())
		self.assertEqual(a.timestamp, b.timestamp)
		self.assertEqual(a.timestamp.microsecond, 123456)

	def test_refuses_what_a_result_does_not_allow(self):
		for bad in (
			sent(timestamp="2026-12-04T10:00:00"),
			sent(timestamp=None),
			sent(score_maximum=0),
			sent(score_given=-1),
			sent(score_given="80"),
			sent(score_given=float("nan")),
			sent(activity_progress="Done"),
			sent(grading_progress="Graded"),
		):
			with self.assertRaises(InvalidScore):
				parse_score(bad)

	def test_a_result_in_another_shape_is_refused(self):
		"""A connector that passes its wire format through (AGS camelCase, a user id) fails loudly."""
		for bad in (
			sent(userId="sub-secret"),
			{"scoreGiven": 80, "scoreMaximum": 100, "activityProgress": "Completed",
			 "gradingProgress": "FullyGraded", "timestamp": "2026-12-04T10:00:00Z"},
			sent(other_fields="extension"),
			sent(other_fields=[{"extension": "value"}]),
			sent(other_fields=False),
			sent(other_fields=""),
			sent(other_fields={}),
			sent(other_fields=0),
		):
			with self.assertRaises(InvalidScore):
				parse_score(bad)

	def test_payload_keeps_only_the_result_and_the_names_of_other_fields(self):
		payload = json.loads(parse_score(sent(other_fields=["extension", "extension"], comment="ok")).payload)
		self.assertEqual(
			payload,
			{
				"activity_progress": "Completed",
				"comment": "ok",
				"grading_progress": "FullyGraded",
				"other_fields": ["extension"],
				"score_given": 80,
				"score_maximum": 100,
				"timestamp": "2026-12-04T10:00:00.123456Z",
			},
		)

	def test_passing(self):
		attempted = frappe._dict(completion_rule="Attempted", pass_percent=60)
		self.assertTrue(is_passing(passed_rule(60), parse_score(sent(score_given=60))))
		self.assertFalse(is_passing(passed_rule(60), parse_score(sent(score_given=59.9))))
		self.assertTrue(is_passing(attempted, parse_score(sent(score_given=0))))
		self.assertFalse(is_passing(passed_rule(60), parse_score(sent(grading_progress="PendingManual"))))
		self.assertFalse(is_passing(attempted, parse_score(sent(activity_progress="InProgress"))))
		self.assertFalse(is_passing(attempted, parse_score(sent(score_given=None))))

	def test_threshold_is_not_missed_by_float_rounding(self):
		# 57 / 100 * 100 == 56.99999999999999 and 29 / 50 * 100 == 57.99999999999999 in floats.
		self.assertTrue(is_passing(passed_rule(57), parse_score(sent(score_given=57, score_maximum=100))))
		self.assertTrue(is_passing(passed_rule(58), parse_score(sent(score_given=29, score_maximum=50))))
		self.assertTrue(is_passing(passed_rule(57), parse_score(sent(score_given=0.57, score_maximum=1))))
		self.assertFalse(is_passing(passed_rule(57.01), parse_score(sent(score_given=57, score_maximum=100))))

	def test_a_repeat_is_compared_within_the_column_precision(self):
		self.assertFalse(_differs(80.123456789, 80.1234567891))
		self.assertTrue(_differs(80.0, 80.5))
		self.assertFalse(_differs("note", "note"))
		self.assertFalse(_differs("", None))


class TestScores(RolledBack):
	def test_order_of_arrival_does_not_change_the_outcome(self):
		"""pass(T1) and fail(T2) arrive in either order: the member has passed either way."""
		placement = self.make_placement().name
		late_pass, in_order = self.make_member("a"), self.make_member("b")
		t1, t2 = "2026-12-04T10:00:00Z", "2026-12-04T10:05:00Z"

		first = apply_score(placement, late_pass, sent(score_given=30, timestamp=t2), source="Test")
		second = apply_score(placement, late_pass, sent(score_given=90, timestamp=t1), source="Test")
		self.assertEqual((first["status"], second["status"]), ("accepted", "stale"))
		self.assertTrue(second["passed"])

		apply_score(placement, in_order, sent(score_given=90, timestamp=t1), source="Test")
		apply_score(placement, in_order, sent(score_given=30, timestamp=t2), source="Test")

		for member in (late_pass, in_order):
			self.assertEqual(passed_placements(member, [placement], None), {placement})
			result = summary_for(member, placement, None)
			self.assertEqual((result.current.percent, result.best, result.attempts), (30, 90, 2))
			self.assertTrue(result.passed)

	def test_a_repeat_with_other_values_is_a_conflict(self):
		placement = self.make_placement().name
		member = self.make_member("c")
		apply_score(placement, member, sent(timestamp="2026-12-04T12:00:00.25+02:00"), source="Test")
		same = apply_score(placement, member, sent(timestamp="2026-12-04T10:00:00.250Z"), source="Test")
		other = apply_score(placement, member, sent(score_given=95, timestamp="2026-12-04T10:00:00.25Z"), source="Test")
		self.assertEqual((same["status"], same["payload_differs"]), ("duplicate", False))
		self.assertEqual((other["status"], other["payload_differs"]), ("conflict", True))
		self.assertEqual(frappe.db.count("Sopho External Result", {"placement": placement, "member": member}), 1)
		self.assertEqual(summary_for(member, placement, None).current.percent, 80)

	def test_zero_no_score_and_a_repeat_are_three_things(self):
		"""Rule Attempted: a graded 0 passes; the same instant re-sent without a score is a
		conflict, not a duplicate; a later result without a score clears the current score and
		keeps the pass."""
		placement = self.make_placement(completion_rule="Attempted").name
		member = self.make_member("z")
		t1, t2 = "2026-12-04T10:00:00Z", "2026-12-04T10:05:00Z"
		zero = apply_score(placement, member, sent(score_given=0, timestamp=t1), source="Test")
		self.assertEqual((zero["status"], zero["passed"]), ("accepted", True))
		self.assertEqual(frappe.db.get_value("Sopho External Result", zero["result"], "score_state"), SCORED)

		again = apply_score(placement, member, sent(score_given=None, timestamp=t1), source="Test")
		self.assertEqual((again["status"], again["payload_differs"]), ("conflict", True))
		self.assertEqual(apply_score(placement, member, sent(score_given=0, timestamp=t1), source="Test")["status"], "duplicate")

		cleared = apply_score(placement, member, sent(score_given=None, grading_progress="NotReady", timestamp=t2), source="Test")
		self.assertEqual((cleared["status"], cleared["passed"]), ("accepted", False))
		self.assertEqual(frappe.db.get_value("Sopho External Result", cleared["result"], "score_state"), NOT_SCORED)
		self.assertEqual(
			apply_score(placement, member, sent(score_given=None, grading_progress="NotReady", timestamp=t2), source="Test")["status"],
			"duplicate",
		)

		result = summary_for(member, placement, None)
		self.assertEqual((result.current.percent, result.current.state), (None, NOT_SCORED))
		self.assertEqual((result.best, result.passed), (0, True))
		self.assertEqual(
			[(row["score_given"], row["score_given_present"], row["passed"]) for row in connector.current_results(placement, [member])],
			[(0, False, True)],
		)

	def test_rows_from_before_the_score_state_get_it_from_their_message(self):
		placement = self.make_placement(completion_rule="Attempted").name
		member = self.make_member("p")
		names = [
			apply_score(placement, member, sent(score_given=given, timestamp=f"2026-12-04T10:00:0{i}Z"), source="Test")["result"]
			for i, given in enumerate((None, 0, None, 40))
		]
		# The third row's message was redacted (a Personal Data Deletion Request); the first
		# carries the external tool's names (rows from before the connector interface).
		frappe.db.set_value("Sopho External Result", names[2], "payload", "")
		frappe.db.set_value(
			"Sopho External Result", names[0], "payload", json.dumps({"activityProgress": "Completed", "gradingProgress": "FullyGraded"})
		)
		for name in names:
			frappe.db.set_value("Sopho External Result", name, "score_state", None)
		with patch.object(frappe.db, "commit"):  # the patch commits each batch; the test rolls back
			score_state_patch.execute()
		states = [frappe.db.get_value("Sopho External Result", name, "score_state") for name in names]
		self.assertEqual(states, [NOT_SCORED, SCORED, UNKNOWN, SCORED])

		# Unknown with a 0: no score for re-judging -- never a new pass on a score that may not
		# have been sent; left out of the best, "0 % or no score" as the current one.
		row = frappe.get_doc("Sopho External Result", names[2])
		self.assertIsNone(stored_score(row).score_given)
		row = frappe.get_doc("Sopho External Result", names[0])
		self.assertIsNone(stored_score(row).score_given)

	def test_a_repeat_of_a_row_of_unknown_state_compares_its_number(self):
		placement = self.make_placement().name
		member = self.make_member("u")
		name = apply_score(placement, member, sent(score_given=0), source="Test")["result"]
		frappe.db.set_value("Sopho External Result", name, {"score_state": UNKNOWN, "payload": ""})
		self.assertEqual(apply_score(placement, member, sent(score_given=0), source="Test")["status"], "duplicate")
		self.assertEqual(apply_score(placement, member, sent(score_given=5), source="Test")["status"], "conflict")

	def test_a_redacted_zero_gives_no_new_pass_and_no_best(self):
		from sopho_lms.rejudge import run as rejudge_run
		from sopho_lms.results import divergent_courses

		placement = self.make_placement(pass_percent=50)
		member = self.make_member("r")
		name = apply_score(placement.name, member, sent(score_given=0), source="Test")["result"]
		frappe.db.set_value("Sopho External Result", name, {"score_state": UNKNOWN, "payload": ""})
		placement.reload()
		placement.completion_rule = "Attempted"
		placement.save(ignore_permissions=True)
		self.assertEqual(rejudge_run(placement.name, commit=False), "Done")
		self.assertEqual(frappe.db.get_value("Sopho External Result", name, "passed"), 0)
		result = summary_for(member, placement.name, None)
		self.assertEqual((result.best, result.current.percent, result.current.state), (None, None, UNKNOWN))
		self.assertEqual(connector.current_results(placement.name, [member])[0]["score_given_present"], None)

		# A result stored with another course than its placement's is reported, not rewritten.
		self.assertNotIn(placement.name, [row.placement for row in divergent_courses()])
		frappe.db.set_value("Sopho External Result", name, "course", "another course")
		found = [row for row in divergent_courses() if row.placement == placement.name]
		self.assertEqual([(row.result_course, row.results) for row in found], [("another course", 1)])

	def test_a_redacted_row_with_a_number_reads_as_scored(self):
		from sopho_lms.www.sopho import results as page

		placement = self.make_placement()
		member = self.make_member("n")
		name = apply_score(placement.name, member, sent(score_given=70), source="Test")["result"]
		frappe.db.set_value("Sopho External Result", name, {"score_state": UNKNOWN, "payload": ""})
		result = summary_for(member, placement.name, None)
		self.assertEqual((result.best, result.current.percent), (70, 70))
		self.assertEqual(page.rows([result])[0].current_state, "")

	def test_a_row_without_a_score_state_reads_as_unknown(self):
		"""A row the score_state patch has not reached yet: its 0 is no best, as for Unknown."""
		placement = self.make_placement().name
		member = self.make_member("ns")
		name = apply_score(placement, member, sent(score_given=0), source="Test")["result"]
		frappe.db.sql("update `tabSopho External Result` set score_state = null where name = %s", name)
		result = summary_for(member, placement, None)
		self.assertEqual((result.best, result.current.percent, result.current.state), (None, None, UNKNOWN))
		frappe.db.sql("update `tabSopho External Result` set score_state = null, score_given = 40, score_percent = 40 where name = %s", name)
		result = summary_for(member, placement, None)
		self.assertEqual((result.best, result.current.percent, result.current.state), (40, 40, UNKNOWN))
		# An empty state reads the same in the SQL and in Python.
		frappe.db.sql("update `tabSopho External Result` set score_state = '', score_given = 0, score_percent = 0 where name = %s", name)
		result = summary_for(member, placement, None)
		self.assertEqual((result.best, result.current.percent, result.current.state), (None, None, UNKNOWN))
