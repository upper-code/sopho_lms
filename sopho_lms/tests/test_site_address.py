# SPDX-FileCopyrightText: 2026 Egor Surov
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The site's own name over https in letters (site_address.py). The letters are made by the jobs of
Frappe and LMS themselves, through Frappe's execute_job and its before_job hooks; every address of the
site in the queued message is looked at. Only what leaves the machine is replaced."""

import email
import email.policy
import json
import re
import tempfile
import threading
from contextlib import nullcontext
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import frappe
from frappe.utils import add_days, add_to_date, get_url, now_datetime, nowdate, set_request
from frappe.utils.background_jobs import execute_job
from frappe.utils.password import update_password
from lms.lms.test_helpers import BaseTestUtils

from sopho_lms import commands, lms_compat, sign_in, site_address
from sopho_lms.tests.network import NoNetwork
from sopho_lms.tests.test_ip_limits import some_ip

# What Pilot writes: TLS ends before the bench's own nginx.
HTTPS = {"public_scheme": "https", "origin_scheme": "http"}
OTHER = "other.example.com"
STUDENT = "address-student@example.com"
TEACHER = "address-teacher@example.com"
MANAGER = "address-manager@example.com"
LOGIN_LINK = "frappe.www.login.send_login_link"
_ADDRESS = re.compile(r"""https?://[^\s"'<>()\\]+""")


def addresses(message: str | bytes) -> list[str]:
	"""Every absolute address in a message: its headers, its texts and what is attached to it as text."""
	parse = email.message_from_bytes if isinstance(message, bytes) else email.message_from_string
	parsed = parse(message, policy=email.policy.default)
	texts = [str(value) for value in parsed.values()]
	texts += [part.get_content() for part in parsed.walk() if part.get_content_maintype() == "text"]
	# Without the full stop of a sentence that ends with one.
	found = [address.rstrip(".,") for text in texts for address in _ADDRESS.findall(text)]
	# The names of the HTML's document type are not links.
	return [address for address in found if urlsplit(address).hostname != "www.w3.org"]


def note_the_address(into: list):
	into.append(get_url())


class AddressCase(NoNetwork, BaseTestUtils):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls._create_user(STUDENT, "Stu", "Dent", ["LMS Student"])
		cls._create_user(TEACHER, "Tea", "Cher", ["Moderator", "Course Creator", "Batch Evaluator"])
		cls._create_user(MANAGER, "Ma", "Nager", ["System Manager", "Moderator"], user_type="System User")

	def setUp(self):
		super().setUp()
		frappe.set_user("Administrator")
		self.site = frappe.local.site
		self.configure(route=HTTPS)
		for name in ("request", "request_ip"):
			self.addCleanup(setattr, frappe.local, name, getattr(frappe.local, name, None))
		frappe.local.request = None
		self.forget_the_outgoing_account()
		self.addCleanup(self.forget_the_outgoing_account)
		frappe.db.set_value("Email Account", {"default_outgoing": 1}, "default_outgoing", 0)
		self.account = frappe.get_doc(
			doctype="Email Account",
			email_account_name="Address Outgoing",
			email_id="address-outgoing@example.com",
			enable_outgoing=1,
			default_outgoing=1,
			smtp_server="smtp.example.com",
			password="password",
		).insert()

	@staticmethod
	def forget_the_outgoing_account():
		"""Frappe's EmailAccount.find_outgoing keeps what it found here: a later test would meet an account
		that is gone from the database."""
		if hasattr(frappe.local, "outgoing_email_account"):
			del frappe.local.outgoing_email_account

	def configure(self, **keys):
		"""A configuration of this test's own, as every request and job has one: the site's, without an
		address, a certificate or a port, and with these keys."""
		if not hasattr(self, "_conf"):
			self._conf = frappe.local.conf
			self.addCleanup(setattr, frappe.local, "conf", self._conf)
		left_out = (
			"host_name",
			"hostname",
			"ssl_certificate",
			"wildcard",
			"http_port",
			"webserver_port",
			"restart_supervisor_on_update",
			"restart_systemd_on_update",
			"route",
		)
		self.site_config = {key: value for key, value in self._conf.items() if key not in left_out} | keys
		self.read_configuration()

	def read_configuration(self):
		"""As frappe.init for each request and job: nothing an earlier one set is left."""
		frappe.local.conf = frappe._dict(self.site_config)

	def request(self, host: str, **headers):
		"""A request, up to where its method would run."""
		self.read_configuration()
		set_request(method="POST", path="/", base_url=f"http://{host}", headers=headers)
		frappe.local.request_ip = some_ip()
		for hook in frappe.get_hooks("before_request"):
			frappe.call(hook)

	def job(self, method, **arguments) -> list[str]:
		"""Run it as Frappe's worker does, on this connection; the messages it queued."""
		frappe.local.request = None
		self.read_configuration()
		former = getattr(frappe.local, "job", None)
		try:
			return self.queued(
				lambda: execute_job(self.site, method, None, "sopho_lms test", arguments, is_async=False)
			)
		finally:
			# The framework 16.62 leaves its mark of a job.
			if former is not None:
				frappe.local.job = former
			elif hasattr(frappe.local, "job"):
				del frappe.local.job

	def queued(self, run) -> list[str]:
		before = set(frappe.get_all("Email Queue", pluck="name"))
		# The test's own transaction stays: a failed job rolls back, and another test would miss its people.
		with patch.object(frappe.db, "commit"), patch.object(frappe.db, "rollback"):
			run()
		names = set(frappe.get_all("Email Queue", pluck="name")) - before
		return [frappe.db.get_value("Email Queue", name, "message") for name in names]

	def rule(self, event: str, **values):
		# The framework caches a doctype's rules: this one is rolled back.
		self.addCleanup(frappe.client_cache.delete_value, "notifications::ToDo")
		return frappe.get_doc(
			doctype="Notification",
			name=f"Address {event}",
			subject="A rule",
			event=event,
			document_type="ToDo",
			channel="Email",
			enabled=1,
			message_type="HTML",
			message='<a href="{{ frappe.utils.get_url_to_form(doc.doctype, doc.name) }}">it</a>',
			recipients=[{"receiver_by_document_field": "allocated_to"}],
			**values,
		).insert()

	def todo(self, **values):
		return frappe.get_doc(doctype="ToDo", description="To do", allocated_to=MANAGER, **values).insert()

	def of_the_site(self, letter: str | bytes) -> list[str]:
		return [address for address in addresses(letter) if urlsplit(address).hostname == self.site]

	def assert_https(self, letters: list, *paths: str):
		"""Every address of the site in every letter is an https one; each path is in one of them."""
		self.assertTrue(letters, "no letter")
		found = [self.of_the_site(letter) for letter in letters]
		for own in found:
			self.assert_all_https(own)
		self.assert_all_https(sum(found, []), *paths)

	def assert_all_https(self, found: list[str], *paths: str):
		self.assertTrue(found, "no address of the site")
		self.assertEqual([address for address in found if not address.startswith("https://")], [])
		for path in paths:
			self.assertTrue([address for address in found if path in address], f"{path} is not in {found}")


class TestLettersOfJobs(AddressCase):
	"""One test for a kind of letter."""

	def course(self, **values):
		course = self._create_course(title=f"Address Course {frappe.generate_hash(length=6)}", instructor=TEACHER)
		frappe.db.set_value("LMS Course", course.name, values or {"published": 1})
		return course

	def batch(self, **values):
		course = self.course()
		title = f"Address Batch {frappe.generate_hash(length=6)}"
		with patch.object(frappe, "enqueue"):
			batch = self._create_batch(course.name, instructor=TEACHER, title=title, evaluator=None)
		if values:
			frappe.db.set_value("LMS Batch", batch.name, values)
		return frappe.get_doc("LMS Batch", batch.name)

	def instructors_of(self, module: str):
		"""For a publication's letters. LMS 16.6.0 gives the mail's queue the instructors as rows, which it
		refuses: there they go to the learners alone."""
		if lms_compat.older_than("lms", "16.8.0"):
			return patch(f"{module}.get_instructors", return_value=[])
		return nullcontext()

	def student_of(self, batch):
		with patch("frappe.sendmail"):
			self._create_batch_enrollment(STUDENT, batch.name)

	def lms_settings(self, **values):
		for field, value in values.items():
			frappe.db.set_single_value("LMS Settings", field, value)

	# --- The sign-in -----------------------------------------------------------------------------

	def test_the_sign_in_by_an_e_mailed_link(self):
		self.addCleanup(sign_in._clear_settings)
		sign_in.set_email_link(True)
		self.request(OTHER)
		method = frappe.get_attr(frappe.override_whitelisted_method(LOGIN_LINK))
		with self.set_user("Guest"), patch.object(frappe, "enqueue") as enqueue:
			method(email=STUDENT, redirect_to=f"http://{OTHER}/lms/courses")
		arguments = {name: enqueue.call_args.kwargs[name] for name in ("email", "lang", "redirect_to")}
		self.assertEqual(arguments["redirect_to"], f"https://{self.site}/lms/courses")
		letters = self.job(enqueue.call_args.args[0], **arguments)
		self.assert_https(letters, "/api/method/frappe.www.login.login_via_key?key=")
		self.assertNotIn(OTHER, "".join(address for letter in letters for address in addresses(letter)))
		(key,) = {address.partition("key=")[2] for address in self.of_the_site(letters[0]) if "key=" in address}
		self.assertEqual(frappe.cache.get_value(f"one_time_login_redirect:{key}"), arguments["redirect_to"])

	def test_the_password_reset(self):
		"""sign_in's job; also for a request that came over http."""
		for https in (False, True):
			self.request(OTHER)
			with patch.object(frappe, "enqueue") as enqueue:
				sign_in.accept_reset(STUDENT)
			arguments = {name: enqueue.call_args.kwargs[name] for name in ("ticket", "lang")}
			letters = self.job(sign_in.send_reset, **arguments, https=https)
			self.assert_https(letters, "/update-password?key=")
			self.assertNotIn("host_name", frappe.local.conf)

	# --- The Notification Log --------------------------------------------------------------------

	def test_a_mention_and_an_assignment_in_the_desk(self):
		from frappe.desk.doctype.notification_log.notification_log import enqueue_create_notification

		for kind in ("Mention", "Assignment"):
			doc = {
				"type": kind,
				"document_type": "User",
				"document_name": TEACHER,
				"subject": kind,
				"from_user": TEACHER,
			}
			with patch.object(frappe, "enqueue") as enqueue:
				enqueue_create_notification([MANAGER], doc)
			arguments = {name: enqueue.call_args.kwargs[name] for name in ("doc", "users")}
			self.assert_https(self.job(enqueue.call_args.args[0], **arguments), "/desk/user/address-teacher")

	def test_a_mention_in_a_batchs_discussion(self):
		batch = self.batch()
		self.student_of(batch)
		topic = frappe.get_doc(
			doctype="Discussion Topic", title="Topic", reference_doctype="LMS Batch", reference_docname=batch.name
		).insert()
		mention = f'<span class="mention" data-id="{STUDENT}" data-label="Stu">@Stu</span>'
		reply = frappe.get_doc(doctype="Discussion Reply", topic=topic.name, reply=f"<p>{mention} hello</p>")
		self.assert_https(self.job(reply.insert), f"/batches/{batch.name}#discussions")

	# --- LMS's scheduled jobs --------------------------------------------------------------------

	def test_the_first_days_letter(self):
		from lms.lms import day1_email

		admin = frappe._dict(name=MANAGER, creation=add_to_date(now_datetime(), hours=-24), first_name="Ma")
		self.addCleanup(frappe.clear_cache)
		frappe.db.set_default(day1_email.SENT_KEY, "")
		self.configure(route=HTTPS, fc_communication_secret="a site of the vendor's cloud")
		with (
			patch.object(day1_email, "on_trial", return_value=True),
			patch.object(day1_email, "first_admin", return_value=admin),
			patch.object(day1_email.Day1Email, "has_learners", return_value=False),
			patch.object(day1_email, "send"),
		):
			self.assert_https(self.job("lms.lms.day1_email.send_day1_email"), "/courses/")

	def test_a_reminder_of_a_payment(self):
		course = self.course()
		self.payment(course)
		self.lms_settings(send_payment_reminders_for_course=1, payment_reminder_template="")
		letters = self.job("lms.lms.doctype.lms_payment.lms_payment.send_payment_reminder")
		self.assert_https(letters, f"/billing/course/{course.name}")

	def payment(self, course):
		return frappe.get_doc(
			doctype="LMS Payment",
			member=STUDENT,
			billing_name="Stu Dent",
			amount=100,
			currency="INR",
			payment_for_document_type=course.doctype,
			payment_for_document=course.name,
		).insert(ignore_permissions=True, ignore_mandatory=True)

	def test_a_reminder_of_a_batch(self):
		for show_live_class in (0, 1):
			batch = self.batch(start_date=add_days(nowdate(), 1), show_live_class=show_live_class)
			self.student_of(batch)
			letters = self.job("lms.lms.doctype.lms_batch.lms_batch.send_batch_start_reminder")
			self.assert_https(letters, f"/batches/{batch.name}")

	def test_a_reminder_of_a_live_class(self):
		batch = self.batch()
		self.student_of(batch)
		live_class = frappe.get_doc(
			doctype="LMS Live Class",
			title="Address Class",
			batch_name=batch.name,
			host=TEACHER,
			date=nowdate(),
			time="09:00:00",
			duration=30,
			timezone="Asia/Kolkata",
		)
		live_class.set_new_name()
		live_class.db_insert()
		letters = self.job("lms.lms.doctype.lms_live_class.lms_live_class.send_live_class_reminder")
		self.assert_https(letters, f"/batches/{batch.name}")

	def test_new_courses(self):
		course = self.course(published=1, published_on=nowdate(), notification_sent=0)
		self.lms_settings(send_notification_for_published_courses="Email")
		module = "lms.lms.doctype.lms_course.lms_course"
		with self.instructors_of(module):
			letters = self.job(f"{module}.send_notification_for_published_courses")
		self.assert_https(letters, f"/courses/{course.name}")

	# --- LMS's queued jobs -----------------------------------------------------------------------

	def test_a_new_batch(self):
		batch = self.batch(notification_sent=0)
		self.lms_settings(send_notification_for_published_batches="Email")
		module = "lms.lms.doctype.lms_batch.lms_batch"
		with self.instructors_of(module):
			letters = self.job(f"{module}.send_notification_for_published_batch", batch=batch)
		self.assert_https(letters, f"/batches/{batch.name}")

	def test_an_announcement_to_a_batch(self):
		batch = self.batch()
		self.student_of(batch)
		letters = self.job(
			"lms.lms.api._send_batch_announcement",
			batch=batch.name,
			subject="News",
			content='<p>See <a href="/lms/courses">the courses</a></p>',
			reply_to=TEACHER,
		)
		self.assert_https(letters, "/lms/courses")

	def test_a_payment_checked_again(self):
		"""The confirmation of a batch bought while the gateway did not answer."""
		batch = self.batch()
		payment = self.payment(batch)
		data = {"payment": payment.name, "payment_gateway": "Razorpay", "razorpay_payment_id": "pay_address"}
		with (
			patch("lms.lms.utils.time.sleep"),
			patch("lms.lms.utils.is_payment_for_this_checkout", return_value=True),
		):
			letters = self.job(
				"lms.lms.utils.recheck_payment", data=data, doctype="LMS Batch", docname=batch.name, recheck=1
			)
		self.assert_https(letters, f"/batches/{batch.name}")

	# --- Frappe's scheduled jobs -----------------------------------------------------------------

	def test_notification_rules(self):
		module = "frappe.email.doctype.notification.notification"
		with patch.object(frappe, "enqueue"):
			todo = self.todo(date=nowdate())
		self.rule("Days After", date_changed="date", days_in_advance=0)
		self.assert_https(self.job(f"{module}.trigger_daily_alerts"), f"/todo/{todo.name}")
		self.rule("Minutes After", datetime_changed="creation", minutes_offset=10)
		frappe.db.set_value(
			"ToDo", todo.name, "creation", add_to_date(now_datetime(), minutes=-12), update_modified=False
		)
		self.assert_https(self.job(f"{module}.trigger_offset_alerts"), f"/todo/{todo.name}")

	def test_the_event_digest(self):
		frappe.get_doc(
			doctype="Event",
			subject="An event",
			event_type="Public",
			starts_on=now_datetime(),
			description='<a href="/desk/event">The calendar</a>',
		).insert()
		with patch("frappe.desk.doctype.event.event.is_email_enabled_for_feature", return_value=True):
			self.assert_https(self.job("frappe.desk.doctype.event.event.send_event_digest"), "/desk/event")

	def test_followed_documents(self):
		module = "frappe.desk.form.document_follow"
		with patch.object(frappe, "enqueue"):
			todo = self.todo()
			todo.add_comment("Comment", "A comment")
		frappe.get_doc(
			doctype="Document Follow", ref_doctype="ToDo", ref_docname=todo.name, user=MANAGER
		).insert(ignore_permissions=True)
		yesterday = f"{add_days(nowdate(), -1)} 12:00:00"
		for frequency, when in (
			("Hourly", add_to_date(now_datetime(), minutes=-5)),
			("Daily", yesterday),
			("Weekly", yesterday),
		):
			frappe.db.set_value("Comment", {"reference_name": todo.name}, "modified", when, update_modified=False)
			frappe.db.set_value(
				"User", MANAGER, {"document_follow_notify": 1, "document_follow_frequency": frequency}
			)
			letters = self.job(f"{module}.send_{frequency.lower()}_updates")
			self.assert_https(letters, f"/todo/{todo.name}")

	def test_an_auto_email_report(self):
		module = "frappe.email.doctype.auto_email_report.auto_email_report"
		report = frappe.get_doc(
			doctype="Report",
			report_name="Address Report",
			ref_doctype="User",
			report_type="Report Builder",
			is_standard="No",
			json=json.dumps({"fields": [["name", "User"]], "filters": [["User", "name", "=", STUDENT]]}),
		).insert()
		auto = frappe.get_doc(
			doctype="Auto Email Report",
			report=report.name,
			user="Administrator",
			email_to=MANAGER,
			frequency="Daily",
			format="HTML",
			enabled=1,
		).insert()
		with patch.object(frappe, "enqueue") as enqueue:
			self.job(f"{module}.send_daily")
		calls = [call for call in enqueue.call_args_list if call.kwargs["report"].name == auto.name]
		letters = self.job(calls[0].args[0], report=calls[0].kwargs["report"])
		self.assert_https(letters, "/user/view/report/", "/auto-email-report/")

	def test_an_unanswered_letter(self):
		with patch.object(frappe, "enqueue"):
			todo = self.todo(status="Open")
		incoming = frappe.get_doc(
			doctype="Email Account",
			email_account_name="Address Incoming",
			email_id="address-incoming@example.com",
			enable_incoming=1,
			email_server="imap.example.com",
			password="password",
			use_imap=0,
			append_to="ToDo",
			notify_if_unreplied=1,
			unreplied_for_mins=30,
			send_notification_to=MANAGER,
		)
		incoming.flags.ignore_validate = True
		incoming.insert()
		frappe.db.set_value("Email Account", incoming.name, "append_to", "ToDo")
		comm = frappe.get_doc(
			doctype="Communication",
			communication_medium="Email",
			sent_or_received="Received",
			subject="A question",
			content='<a href="/desk/todo">A question</a>',
			reference_doctype="ToDo",
			reference_name=todo.name,
			email_account=incoming.name,
		).insert()
		# The job compares with the server's clock, not the site's time zone.
		old = datetime.now() - timedelta(minutes=45)
		frappe.db.set_value("Communication", comm.name, "creation", old, update_modified=False)
		letters = self.job("frappe.email.doctype.email_account.email_account.notify_unreplied")
		self.assert_https(letters, "/desk/todo")

	# --- Frappe's other jobs ---------------------------------------------------------------------

	def test_a_failed_auto_repeat(self):
		with patch.object(frappe, "enqueue"):
			todo = self.todo()
		auto_repeat = frappe.new_doc("Auto Repeat")
		auto_repeat.update({"name": "address", "reference_doctype": "ToDo", "reference_document": todo.name})
		auto_repeat.owner = MANAGER
		log = frappe.get_doc(doctype="Error Log", method="address", error="address").insert()
		self.assert_https(self.job(auto_repeat.notify_error_to_user, error_log=log), f"/todo/{todo.name}")

	def test_a_workflows_action(self):
		"""The letter of a step, for a step given here: a workflow on a doctype would change its table."""
		from frappe.workflow.doctype.workflow_action import workflow_action

		with patch.object(frappe, "enqueue"):
			todo = self.todo()
		transitions = [frappe._dict(action="Approve", allowed="System Manager", next_state="Approved")]
		with (
			patch.object(workflow_action, "get_doc_workflow_state", return_value="Open"),
			patch.object(workflow_action, "get_workflow_name", return_value=None),
			patch.object(workflow_action, "get_users_next_action_data") as data,
			patch.object(workflow_action, "get_common_email_args", return_value={"subject": "A step", "template": "workflow_action"}),
		):
			url = lambda: workflow_action.get_workflow_action_url("Approve", todo, MANAGER)
			data.side_effect = lambda *args: {
				MANAGER: frappe._dict(
					email=MANAGER,
					possible_actions=[frappe._dict(action_name="Approve", action_link=url(), is_primary=True)],
				)
			}
			letters = self.job(workflow_action.send_workflow_action_email, doc=todo, transitions=transitions)
		self.assert_https(letters, "/api/method/frappe.workflow.doctype.workflow_action")

	def test_a_backup_to_download(self):
		files = {f"backup_path_{name}": f"./site/private/backups/{name}.tar" for name in ("db", "files", "private_files")}
		with patch("frappe.utils.backups.backup", return_value=frappe._dict(files, backup_path_conf="")):
			letters = self.job("frappe.desk.page.backups.backups.backup_files_and_notify_user", user_email=MANAGER)
		self.assert_https(letters, "/backups/files.tar")

	# --- Sending ---------------------------------------------------------------------------------

	def test_what_is_added_while_a_letter_is_sent(self):
		"""The unsubscribe link and the read tracker, both kinds of it."""
		communication = frappe.get_doc(
			doctype="Communication", communication_medium="Email", sent_or_received="Sent", subject="S", content="C"
		).insert()
		self.account.db_set("track_email_status", 1)
		common = {"recipients": STUDENT, "subject": "A letter", "message": "<p>Text</p>"}
		for more, tracker in (
			({"communication": communication.name}, "mark_email_as_seen"),
			({"email_read_tracker_url": "/api/method/address.seen"}, "/api/method/address.seen"),
		):
			# Queued over http, as before the change: only what sending adds is looked at.
			self.configure()
			queued = frappe.sendmail(
				**common, **more, reference_doctype="User", reference_name=STUDENT, unsubscribe_message="Unsubscribe"
			)
			self.configure(route=HTTPS)
			frappe.flags.sent_mail = None
			self.addCleanup(frappe.flags.pop, "sent_mail", None)
			with (
				patch("frappe.email.queue.get_queue", return_value=[frappe._dict(name=queued.name, sender="")]),
				patch("frappe.are_emails_muted", return_value=False),
			):
				self.job("frappe.email.queue.flush")
			added = [address for address in self.of_the_site(frappe.flags.sent_mail) if "/api/method/" in address]
			self.assert_all_https(added, "email.queue.unsubscribe", tracker)


class TestWhereItApplies(AddressCase):
	def letter(self) -> list[str]:
		"""The schemes and hosts of an upstream job's letter."""
		(letter,) = self.job("frappe.www.login._send_login_link", email=STUDENT, lang="en")
		return sorted({f"{urlsplit(address).scheme}://{urlsplit(address).hostname}" for address in addresses(letter)})

	def test_without_an_https_route_nothing_changes(self):
		routes = (
			{},
			{"route": None},
			{"route": {}},
			{"route": {"public_scheme": "http", "origin_scheme": "https"}},
			{"route": {"public_scheme": "HTTPS"}},
			{"route": {"public_scheme": True}},
			{"route": {"public_scheme": ["https"]}},
			{"route": {"origin_scheme": "https"}},
			{"route": "https"},
			{"route": ["public_scheme", "https"]},
			{"route": 1},
		)
		for keys in routes:
			self.configure(**keys)
			before = sorted(frappe.local.conf)
			self.assertEqual(self.letter(), [f"http://{self.site}"], keys)
			self.assertEqual(sorted(frappe.local.conf), before)
			self.request(OTHER)
			self.assertEqual(get_url(allow_header_override=False), f"http://{self.site}")
			self.assertEqual(sorted(frappe.local.conf), before)

	def test_a_configured_address_wins(self):
		for name in ("host_name", "hostname"):
			for configured in ("http://configured.example.com", "https://configured.example.com"):
				self.configure(route=HTTPS, **{name: configured})
				self.assertEqual(self.letter(), [configured])
				self.request(OTHER)
				self.assertEqual(get_url(), configured)

	def test_a_configured_certificate_stays(self):
		self.configure(route={"public_scheme": "http"}, ssl_certificate="/etc/ssl/site.crt")
		self.assertEqual(self.letter(), [f"https://{self.site}"])
		self.configure(route=HTTPS, ssl_certificate="/etc/ssl/site.crt")
		self.assertEqual(self.letter(), [f"https://{self.site}"])
		self.assertEqual(frappe.local.conf.ssl_certificate, "/etc/ssl/site.crt")

	def test_the_port_of_the_sites_configuration(self):
		"""The framework adds http_port to an address that names no port, an https and a configured one too."""
		own = f"https://{self.site}"
		for keys, expected in (
			({"route": HTTPS}, f"{own}:80"),
			({"host_name": own}, f"{own}:80"),
			({"host_name": f"{own}:443"}, f"{own}:443"),
		):
			self.configure(http_port=80, **keys)
			seen = []
			self.job(note_the_address, into=seen)
			self.assertEqual(seen, [expected], keys)

	def test_a_requests_own_host_stays(self):
		for headers, scheme in (({}, "http"), ({"X-Forwarded-Proto": "https"}, "https")):
			for host in (OTHER, self.site):
				self.request(host, **headers)
				self.assertEqual(get_url("/lms"), f"{scheme}://{host}/lms")
				self.assertEqual(get_url("/lms", allow_header_override=False), f"https://{self.site}/lms")

	def test_a_letter_of_a_request(self):
		"""A new user's letter: the link that sets the password names the site, the rest the request's host."""
		self.request(OTHER, **{"X-Forwarded-Proto": "https"})
		(letter,) = self.queued(frappe.get_doc("User", STUDENT).send_welcome_mail_to_user)
		hosts = {True: set(), False: set()}
		for address in map(urlsplit, addresses(letter)):
			sets_password = address.path == "/update-password"
			hosts[sets_password].add(f"{address.scheme}://{address.netloc}")
			self.assertEqual(sets_password, bool(parse_qs(address.query).get("key")), address.geturl())
		self.assertEqual(hosts, {True: {f"https://{self.site}"}, False: {f"https://{OTHER}"}})

	def test_the_letter_of_a_password_that_has_expired(self):
		"""Frappe signs in, and sends this letter, before the before_request hooks run."""
		from frappe.auth import CookieManager, LoginManager

		update_password(STUDENT, "address-Pa55word")
		frappe.db.set_value("User", STUDENT, "last_password_reset_date", add_days(nowdate(), -60))
		saved = {name: getattr(frappe.local, name, None) for name in ("form_dict", "response", "cookie_manager")}
		for name, value in saved.items():
			self.addCleanup(setattr, frappe.local, name, value)
		set_request(method="POST", path="/api/method/login", base_url=f"http://{OTHER}")
		frappe.local.request_ip = some_ip()
		frappe.local.form_dict = frappe._dict(usr=STUDENT, pwd="address-Pa55word")
		frappe.local.response = frappe._dict()
		frappe.local.cookie_manager = CookieManager()
		settings = frappe.get_system_settings
		expiring = lambda name: 30 if name == "force_user_to_reset_password" else settings(name)
		with patch.object(frappe, "get_system_settings", side_effect=expiring):
			(letter,) = self.queued(LoginManager)
		self.assertEqual(frappe.local.response["message"], "Password Reset")
		self.assert_all_https(self.of_the_site(letter), "/update-password?key=")

	def test_a_letter_of_the_operators_command(self):
		"""A rule's letter, sent by a save inside the function."""
		self.rule("New")
		made = []

		def function(name, arguments):
			made.append(self.todo().name)
			return {"status": "ok"}, 0

		def run():
			self.assertEqual(commands._run(self.site, "info", {}), ({"status": "ok"}, 0))

		with (
			patch.object(frappe, "init"),
			patch.object(frappe, "connect"),
			patch.object(frappe, "destroy"),
			patch.object(commands, "call", function),
		):
			letters = self.queued(run)
		self.assert_https(letters)
		paths = [urlsplit(address).path for letter in letters for address in self.of_the_site(letter)]
		self.assertIn(f"/desk/todo/{made[0]}", paths)

	def test_one_sites_setting_does_not_reach_another(self):
		"""frappe.init, as for each job and request of a process that serves several sites."""
		seen, failures = [], []

		def serve(folder: str):
			try:
				for kind in ("is_job", "is_request"):
					for site in ("first.example.com", "second.example.com", "first.example.com"):
						frappe.init(site, sites_path=folder, force=True, **{kind: True})
						seen.append((site, frappe.local.conf.ssl_certificate, get_url()))
						site_address.use_https()
						seen.append((site, frappe.local.conf.ssl_certificate, get_url()))
			except Exception as error:
				failures.append(error)

		with tempfile.TemporaryDirectory() as folder:
			for site, keys in (("first.example.com", {"route": HTTPS}), ("second.example.com", {})):
				(Path(folder) / site).mkdir()
				(Path(folder) / site / "site_config.json").write_text(json.dumps({"db_name": "x", "db_password": "x", **keys}))
			(Path(folder) / "common_site_config.json").write_text("{}")
			# A thread has a frappe.local of its own.
			thread = threading.Thread(target=serve, args=(folder,))
			# The modules of the apps are cached for the whole bench.
			with patch.object(frappe, "setup_module_map"):
				thread.start()
				thread.join(60)
		self.assertEqual(failures, [])
		first = [
			("first.example.com", None, "http://first.example.com"),
			("first.example.com", True, "https://first.example.com"),
		]
		second = [("second.example.com", None, "http://second.example.com")] * 2
		self.assertEqual(seen, (first + second + first) * 2)

	def test_a_gone_hook_is_reported(self):
		self.assertEqual(site_address.check(), [])
		real = frappe.get_hooks
		for gone in site_address._HOOKS:

			def get_hooks(hook=None, *args, gone=gone, **kwargs):
				hooks = real(hook, *args, **kwargs)
				return [path for path in hooks if path != site_address._HOOK] if hook == gone else hooks

			with patch("frappe.get_hooks", get_hooks):
				(problem,) = site_address.check()
			self.assertIn(f"the {gone} hook", problem)
