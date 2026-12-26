# SPDX-FileCopyrightText: 2026 Egor Surov
# SPDX-License-Identifier: AGPL-3.0-or-later

"""How long the site keeps Frappe's logs (retention.py): Log Settings' rows after apply, what
check() reports, and Frappe's daily clean-up clearing a deleted document past its term."""

from unittest.mock import patch

import frappe
from frappe.utils import add_days, add_to_date, now_datetime
from lms.lms.test_helpers import BaseTestUtils

from sopho_lms import public_access, retention
from sopho_lms.tests.network import NoNetwork


class TestRetention(NoNetwork, BaseTestUtils):
	def setUp(self):
		super().setUp()
		# A test site's scheduler is off: scheduler_problems has its own test.
		self.scheduler = patch.object(retention, "scheduler_problems", return_value=[])
		self.scheduler.start()

	def tearDown(self):
		self.scheduler.stop()
		super().tearDown()

	def rows(self) -> dict:
		return {
			row.ref_doctype: row.days
			for row in frappe.get_all("Logs To Clear", filters={"parent": retention.SETTINGS}, fields=["ref_doctype", "days"])
		}

	def set_row(self, doctype, days):
		frappe.db.set_value("Logs To Clear", {"parent": retention.SETTINGS, "ref_doctype": doctype}, "days", days)

	def test_the_site_keeps_no_log_longer_than_its_term(self):
		self.assertEqual(retention.apply(), [])
		self.assertEqual(retention.check(), [])
		rows = self.rows()
		for doctype, days in retention.RETENTION.items():
			self.assertLessEqual(rows[doctype], days, doctype)
		# The terms the documents name (docs/site-policy.md).
		for doctype, days in (("Activity Log", 30), ("Access Log", 30), ("Route History", 30), ("Email Queue", 14),
				("Error Log", 14), ("Deleted Document", 30)):
			self.assertEqual(retention.RETENTION[doctype], days)
		# Frappe's daily job adds a missing row with these terms.
		self.assertEqual(frappe.get_hooks("default_log_clearing_doctypes")["Activity Log"][-1], 30)

	def test_a_longer_or_missing_row_is_reported_and_shortened_and_a_shorter_one_kept(self):
		retention.apply()
		self.set_row("Activity Log", 90)
		self.set_row("Route History", 7)
		frappe.db.delete("Logs To Clear", {"parent": retention.SETTINGS, "ref_doctype": "Deleted Document"})
		problems = retention.check()
		self.assertIn("retention: Log Settings keeps Activity Log 90 days (at most 30)", problems)
		self.assertIn("retention: Log Settings does not clear Deleted Document (at most 30 days)", problems)
		self.assertFalse(any("Route History" in p for p in problems), problems)
		retention.apply()
		rows = self.rows()
		self.assertEqual((rows["Activity Log"], rows["Route History"], rows["Deleted Document"]), (30, 7, 30))
		self.assertEqual(retention.check(), [])

	def test_a_new_log_doctype_and_one_no_longer_cleared_are_reported(self):
		retention.apply()
		with patch.dict(retention.RETENTION, clear=False):
			retention.RETENTION.pop("View Log")
			self.assertIn(
				"retention: View Log is a log Frappe can clear that retention.RETENTION does not name", retention.check()
			)
		# A doctype of RETENTION Frappe can no longer clear, its row still there.
		real = retention.supports_clearing
		with patch.object(retention, "supports_clearing", side_effect=lambda doctype: doctype != "Error Log" and real(doctype)):
			self.assertIn(
				"retention: Error Log cannot be cleared by Log Settings -- look for its term anew", retention.check()
			)
		# The terms of this app's hook (Frappe's daily job gives a missing row these).
		with patch.dict(retention.RETENTION, {"Error Log": 10}):
			self.assertIn(
				"retention: the hook default_log_clearing_doctypes does not give Error Log 10 days", retention.check()
			)

	def test_a_deleted_document_is_cleared_after_its_term(self):
		retention.apply()
		old = frappe.get_doc({"doctype": "Deleted Document", "deleted_doctype": "ToDo", "deleted_name": "x-old", "data": "{}"}).insert(ignore_permissions=True)
		new = frappe.get_doc({"doctype": "Deleted Document", "deleted_doctype": "ToDo", "deleted_name": "x-new", "data": "{}"}).insert(ignore_permissions=True)
		frappe.db.set_value("Deleted Document", old.name, "creation", add_days(now_datetime(), -31), update_modified=False)
		frappe.db.set_value("Deleted Document", new.name, "creation", add_days(now_datetime(), -29), update_modified=False)
		# Frappe's own daily clean-up, without its commits (the test's transaction is rolled back).
		with patch.object(frappe.db, "commit"):
			frappe.get_doc("Log Settings").clear_logs()
		self.assertFalse(frappe.db.exists("Deleted Document", old.name))
		self.assertTrue(frappe.db.exists("Deleted Document", new.name))


class TestScheduler(NoNetwork, BaseTestUtils):
	def test_the_logs_are_cleared_only_by_a_running_scheduler(self):
		retention.apply()
		job = frappe.db.get_value("Scheduled Job Type", {"method": retention._CLEAN_UP}, ["name", "create_log"], as_dict=True)
		self.assertTrue(job and job.create_log)
		with patch("frappe.utils.scheduler.is_scheduler_inactive", return_value=True):
			self.assertTrue(any("the scheduler does not run" in p for p in retention.scheduler_problems()))
			self.assertTrue(any("the scheduler does not run" in p for p in retention.check()))
		frappe.db.delete("Scheduled Job Log", {"scheduled_job_type": job.name})
		# The archive's daily clean-up (checked alike, below): a new job with no runs yet.
		archive = frappe.db.get_value("Scheduled Job Type", {"method": retention._ARCHIVE_CLEAN_UP}, "name")
		self.assertTrue(archive)
		frappe.db.delete("Scheduled Job Log", {"scheduled_job_type": archive})
		frappe.db.set_value("Scheduled Job Type", archive, {"creation": now_datetime(), "stopped": 0, "create_log": 1},
			update_modified=False)

		def run(status, days_ago=0, hours_ago=0):
			# Frappe writes "Start" with db_set, past the field's options.
			log = frappe.get_doc({"doctype": "Scheduled Job Log", "scheduled_job_type": job.name, "status": "Scheduled"}).insert(
				ignore_permissions=True
			)
			when = add_to_date(now_datetime(), days=-days_ago, hours=-hours_ago)
			frappe.db.set_value("Scheduled Job Log", log.name, {"status": status, "creation": when}, update_modified=False)
			return log.name

		with patch("frappe.utils.scheduler.is_scheduler_inactive", return_value=False):
			# Never completed: late once the job's row is older than the term (a new site has a day).
			frappe.db.set_value("Scheduled Job Type", job.name, {"creation": now_datetime(), "stopped": 0}, update_modified=False)
			self.assertEqual(retention.scheduler_problems(), [])
			frappe.db.set_value("Scheduled Job Type", job.name, "creation", add_days(now_datetime(), -3), update_modified=False)
			# Late while the scheduler runs and the jobs are in order: counted apart (retentionLate).
			self.assertTrue(any("never completed" in p for p in retention.late_jobs()))
			self.assertEqual(retention.scheduler_problems(), [])
			frappe.db.set_value("Scheduled Job Type", job.name, "last_execution", now_datetime(), update_modified=False)
			# A Failed run older than the term (a copy restored from long ago) and a run started now:
			# late only.
			run("Failed", days_ago=3)
			run("Start")
			self.assertTrue(any("never completed" in p for p in retention.late_jobs()))
			self.assertEqual(retention.scheduler_problems(), [])
			# A run that fails within the term with none completed after it: the job runs and fails --
			# a problem (privacyProblems), not retentionLate; the late one goes with it.
			run("Failed", days_ago=1)
			problems = retention.scheduler_problems()
			self.assertTrue(any("failed at" in p and "has not completed since" in p for p in problems), problems)
			self.assertTrue(any("never completed" in p for p in problems), problems)
			self.assertEqual(retention.late_jobs(), [])
			self.assertTrue(any("failed at" in p for p in retention.check()))
			# A completed run before the failure does not end it.
			run("Complete", days_ago=3)
			self.assertTrue(any("failed at" in p for p in retention.scheduler_problems()))
			self.assertTrue(any("last completed" in p for p in retention.scheduler_problems()))
			# One completed after it does.
			run("Complete")
			self.assertEqual((retention.scheduler_problems(), retention.late_jobs()), ([], []))
			# A job not late (completed yesterday) that failed hours ago: a problem at once, not late.
			frappe.db.delete("Scheduled Job Log", {"scheduled_job_type": job.name})
			run("Complete", days_ago=1)
			run("Failed", hours_ago=3)
			problems = retention.scheduler_problems()
			self.assertTrue(any("failed at" in p for p in problems), problems)
			self.assertFalse(any("last completed" in p or "never completed" in p for p in problems), problems)
			self.assertEqual(retention.late_jobs(), [])
			frappe.db.delete("Scheduled Job Log", {"scheduled_job_type": job.name})
			run("Complete")
			frappe.db.set_value("Scheduled Job Type", job.name, "stopped", 1, update_modified=False)
			self.assertTrue(any("is stopped" in p for p in retention.scheduler_problems()))
			frappe.db.set_value("Scheduled Job Type", job.name, {"stopped": 0, "create_log": 0}, update_modified=False)
			self.assertTrue(any("logs no runs" in p for p in retention.scheduler_problems()))
			# The daily clean-up of archived payments (erase profile 1) is checked alike.
			frappe.db.set_value("Scheduled Job Type", job.name, "create_log", 1, update_modified=False)
			frappe.db.set_value("Scheduled Job Type", archive, "creation", add_days(now_datetime(), -3), update_modified=False)
			self.assertIn(
				"retention: the daily clean-up of archived payments never completed -- not done at its terms",
				retention.late_jobs(),
			)


	def test_after_migrate_reports_the_late_jobs(self):
		from sopho_lms import install

		late = "retention: Frappe's daily log clean-up never completed -- not done at its terms"
		with (
			patch.object(retention, "_read_scheduler_state", return_value=([], [late])) as read,
			patch("frappe.log_error") as log,
		):
			install.after_migrate()
		self.assertIn(late, log.call_args.kwargs["message"].splitlines())
		# One reading for privacy.check and late_jobs.
		self.assertEqual(read.call_count, 1)


class TestSchedulerPause(NoNetwork, BaseTestUtils):
	"""The operator closes a site (a suspension, a restore) with exactly its keys: the scheduler paused
	that way is no privacy problem, and the daily clean-ups late after it are retentionLate, not
	privacyProblems -- while nothing else of the scheduler is wrong."""

	CLOSED = retention.CLOSED_SITE_KEYS

	def setUp(self):
		super().setUp()
		retention.apply()
		self.set_scheduler(1)
		self.jobs = {method: frappe.db.get_value("Scheduled Job Type", {"method": method}, "name") for method in retention.DAILY_JOBS}
		for name in self.jobs.values():
			self.assertTrue(name)
			frappe.db.delete("Scheduled Job Log", {"scheduled_job_type": name})
			frappe.db.set_value("Scheduled Job Type", name, {"creation": now_datetime(), "stopped": 0, "create_log": 1},
				update_modified=False)

	def tearDown(self):
		frappe.clear_cache(doctype="System Settings")
		super().tearDown()

	def set_scheduler(self, enabled: int):
		frappe.db.set_single_value("System Settings", "enable_scheduler", enabled)
		frappe.clear_cache(doctype="System Settings")

	def config(self, **values):
		"""The site's effective config with these keys (and none of the closing keys or
		disable_scheduler but those given)."""
		conf = frappe._dict(frappe.local.conf)
		for key in (*self.CLOSED, "disable_scheduler"):
			conf.pop(key, None)
		conf.update(values)
		return patch.object(frappe.local, "conf", conf)

	def late(self, method, days=3):
		frappe.db.set_value("Scheduled Job Type", self.jobs[method], "creation", add_days(now_datetime(), -days),
			update_modified=False)

	def card(self) -> tuple[int, int]:
		from sopho_lms import factory

		info = factory.info()
		return info["privacyProblems"], info["retentionLate"]

	def test_the_operators_pause_is_no_problem(self):
		with self.config():
			self.assertEqual((retention.scheduler_problems(), retention.late_jobs()), ([], []))
		with self.config(**self.CLOSED):
			self.assertTrue(retention.closed_by_operator())
			self.assertEqual((retention.scheduler_problems(), retention.late_jobs()), ([], []))
		# JSON's true and false, as a config file may hold them.
		with self.config(maintenance_mode=True, pause_scheduler=True, allow_reads_during_maintenance=False):
			self.assertEqual(retention.scheduler_problems(), [])

	def test_any_other_pause_is_a_problem(self):
		def problems(**values):
			with self.config(**values):
				return [p for p in retention.scheduler_problems() if "the scheduler does not run" in p]

		self.assertTrue(problems(pause_scheduler=1))
		self.assertTrue(problems(maintenance_mode=1))
		self.assertTrue(problems(maintenance_mode=1, pause_scheduler=1))
		self.assertTrue(problems(maintenance_mode=1, pause_scheduler=1, allow_reads_during_maintenance=1))
		self.assertTrue(problems(maintenance_mode="1", pause_scheduler=1, allow_reads_during_maintenance=0))
		self.assertTrue(problems(**self.CLOSED, disable_scheduler=1))
		self.assertTrue(problems(disable_scheduler=1))
		with self.config(**self.CLOSED, disable_scheduler=1):
			self.assertFalse(retention.closed_by_operator())
		with self.config(maintenance_mode=1, pause_scheduler=1):
			self.assertFalse(retention.closed_by_operator())

	def test_the_scheduler_switched_off_is_a_problem_under_the_pause_too(self):
		self.set_scheduler(0)
		for values in ({}, self.CLOSED):
			with self.config(**values):
				self.assertTrue(any("the scheduler does not run" in p for p in retention.scheduler_problems()), values)

	def test_a_stopped_or_missing_job_is_a_problem_under_the_pause_too(self):
		frappe.db.set_value("Scheduled Job Type", self.jobs[retention._ARCHIVE_CLEAN_UP], "stopped", 1, update_modified=False)
		with self.config(**self.CLOSED):
			self.assertTrue(any("is stopped" in p for p in retention.scheduler_problems()))
		frappe.db.set_value("Scheduled Job Type", self.jobs[retention._ARCHIVE_CLEAN_UP], "stopped", 0, update_modified=False)
		frappe.db.set_value("Scheduled Job Type", self.jobs[retention._CLEAN_UP], "create_log", 0, update_modified=False)
		with self.config(**self.CLOSED):
			self.assertTrue(any("logs no runs" in p for p in retention.scheduler_problems()))
		frappe.db.set_value("Scheduled Job Type", self.jobs[retention._CLEAN_UP], "method", "sopho_lms.tests.gone", update_modified=False)
		with self.config(**self.CLOSED):
			self.assertTrue(any("is not on this site" in p for p in retention.scheduler_problems()))

	def test_the_card_splits_one_reading_of_the_scheduler(self):
		"""privacyProblems and retentionLate: a job stopped between the two counts cannot take a late
		job out of both."""
		self.late(retention._CLEAN_UP)
		with self.config(), retention.one_scheduler_state():
			self.assertEqual((retention.scheduler_problems(), len(retention.late_jobs())), ([], 1))
			frappe.db.set_value("Scheduled Job Type", self.jobs[retention._CLEAN_UP], "stopped", 1, update_modified=False)
			self.assertEqual((retention.scheduler_problems(), len(retention.late_jobs())), ([], 1))
		with self.config():
			self.assertEqual((len(retention.scheduler_problems()), retention.late_jobs()), (2, []))
		# The card reads it once: a job stopped after privacyProblems' reading does not reach retentionLate.
		frappe.db.set_value("Scheduled Job Type", self.jobs[retention._CLEAN_UP], "stopped", 0, update_modified=False)
		real = retention._read_scheduler_state
		readings = []

		def reading():
			readings.append(1)
			state = real()
			frappe.db.set_value("Scheduled Job Type", self.jobs[retention._CLEAN_UP], "stopped", 1, update_modified=False)
			return state

		with self.config(), patch.object(public_access, "site_problems", return_value=[]), \
				patch.object(retention, "_read_scheduler_state", side_effect=reading):
			self.assertEqual(self.card(), (0, 1))
		self.assertEqual(len(readings), 1)

	def test_late_jobs_of_a_running_scheduler_are_retention_late_not_privacy_problems(self):
		with self.config(), patch.object(public_access, "site_problems", return_value=[]):
			self.assertEqual(self.card(), (0, 0))
			self.late(retention._CLEAN_UP)
			self.assertEqual(retention.scheduler_problems(), [])
			self.assertEqual(self.card(), (0, 1))
			self.late(retention._ARCHIVE_CLEAN_UP)
			self.assertEqual(self.card(), (0, 2))
		# Under the operator's pause (a resume reads the card before it lifts the keys) alike.
		with self.config(**self.CLOSED), patch.object(public_access, "site_problems", return_value=[]):
			self.assertEqual(self.card(), (0, 2))
			# With anything else of the scheduler wrong, the late ones are privacy problems again.
			frappe.db.set_value("Scheduled Job Type", self.jobs[retention._ARCHIVE_CLEAN_UP], "stopped", 1, update_modified=False)
			self.assertEqual(self.card(), (3, 0))
		self.set_scheduler(0)
		frappe.db.set_value("Scheduled Job Type", self.jobs[retention._ARCHIVE_CLEAN_UP], "stopped", 0, update_modified=False)
		with self.config(), patch.object(public_access, "site_problems", return_value=[]):
			self.assertEqual(self.card(), (3, 0))


class TestInstallOrder(NoNetwork, BaseTestUtils):
	def test_the_daily_jobs_log_their_runs_from_install_on(self):
		# Frappe's installer makes the scheduled jobs after after_install: its after_sync hook turns
		# their run logs on (privacyProblems would count "logs no runs" until the first migrate).
		from sopho_lms import install

		self.assertIn("sopho_lms.install.after_sync", frappe.get_hooks("after_sync", app_name="sopho_lms"))
		for method in retention.DAILY_JOBS:
			frappe.db.set_value("Scheduled Job Type", {"method": method}, "create_log", 0, update_modified=False)
		install.after_sync()
		for method in retention.DAILY_JOBS:
			self.assertEqual(frappe.db.get_value("Scheduled Job Type", {"method": method}, "create_log"), 1, method)
