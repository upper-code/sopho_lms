# SPDX-FileCopyrightText: 2026 Egor Surov
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The letters of the sign-in (sign_in.py): the password reset's job, and the switch of the sign-in by an
e-mailed link."""

import json
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import set_request
from frappe.utils.password import set_encrypted_password
from redis.exceptions import ConnectionError as RedisConnectionError

from sopho_lms import commands, factory, install, ip_limits, lms_compat, sign_in
from sopho_lms.tests.network import NoNetwork
from sopho_lms.tests.test_ip_limits import some_ip

PERSON = "sign-in-person@example.com"
DISABLED = "sign-in-disabled@example.com"
NOBODY = "sign-in-nobody@example.com"
ADDRESSES = (PERSON, DISABLED, NOBODY, "Administrator", "Guest", "not an address", "", "x" * 5000)


class TestPasswordReset(NoNetwork, IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		for email, enabled in ((PERSON, 1), (DISABLED, 0)):
			if not frappe.db.exists("User", email):
				frappe.get_doc(
					doctype="User", email=email, first_name="Sign", send_welcome_email=0, enabled=enabled
				).insert(ignore_permissions=True)

	def setUp(self):
		super().setUp()
		self.method = frappe.get_attr(frappe.override_whitelisted_method(sign_in.RESET_PASSWORD))
		frappe.clear_messages()
		self.addCleanup(frappe.clear_messages)
		self.addCleanup(frappe.cache.delete_keys, sign_in._ADDRESS_KEY)

	def ask(self, address: str) -> tuple[str, dict]:
		"""The request: its messages, and the one job it queued."""
		frappe.clear_messages()
		with patch.object(frappe, "enqueue") as enqueue:
			self.assertIsNone(self.method(address))
		enqueue.assert_called_once()
		messages = json.dumps(frappe.local.message_log)
		frappe.clear_messages()
		return messages, {"method": enqueue.call_args.args, **enqueue.call_args.kwargs}

	def run_job(self, address: str) -> list:
		"""The letters Frappe sends in the job of a request for the address."""
		_messages, job = self.ask(address)
		with patch.object(frappe, "sendmail") as sendmail:
			sign_in.send_reset(job["ticket"], job["lang"])
		return [call.kwargs for call in sendmail.call_args_list]

	def counter(self) -> str:
		return ip_limits.limit_of(frappe.get_attr(sign_in.RESET_PASSWORD))["counter"]

	def web_request(self):
		"""A POST from an address of its own, for this test."""
		saved = getattr(frappe.local, "request", None), getattr(frappe.local, "request_ip", None)
		self.addCleanup(lambda: (setattr(frappe.local, "request", saved[0]), setattr(frappe.local, "request_ip", saved[1])))
		ip = some_ip()
		set_request(method="POST", path=f"/api/method/{sign_in.RESET_PASSWORD}")
		frappe.local.request_ip = ip
		self.addCleanup(frappe.cache.delete, frappe.cache.make_key(f"rl:{self.counter()}:{ip}") + b":3600")

	def test_the_message_and_the_job(self):
		with patch.object(frappe, "sendmail"):
			frappe.get_attr(sign_in.RESET_PASSWORD)(NOBODY)
		frappes = json.dumps(frappe.local.message_log)
		jobs = []
		for address in ADDRESSES:
			messages, job = self.ask(address)
			self.assertEqual(messages, frappes)
			self.assertEqual(len(job.pop("ticket")), len(frappe.generate_hash()))
			jobs.append(job)
		self.assertEqual(jobs, [{"method": (sign_in.send_reset,), "queue": "short", "lang": frappe.local.lang}] * len(ADDRESSES))

	def test_accept_reset_needs_no_database(self):
		with (
			patch.object(frappe, "enqueue"),
			patch.object(frappe.db, "sql", side_effect=AssertionError("a query")),
			patch.object(frappe, "get_doc", side_effect=AssertionError("a document")),
		):
			for address in ADDRESSES:
				sign_in.accept_reset(address)

	def test_the_job_sends_frappes_letter(self):
		key = frappe.db.get_value("User", PERSON, "reset_password_key")
		(letter,) = self.run_job(PERSON)
		self.assertEqual(letter["recipients"], PERSON)
		self.assertEqual(letter["template"], "password_reset")
		self.assertIn("/update-password?key=", letter["args"]["link"])
		self.assertNotEqual(frappe.db.get_value("User", PERSON, "reset_password_key"), key)
		self.assertFalse(frappe.local.message_log)
		# (Guest: the framework 16.62 writes to its made-up address.)
		for address in set(ADDRESSES) - {PERSON, "Guest"}:
			self.assertEqual(self.run_job(address), [], address[:40])

	def test_a_job_runs_once_for_an_address(self):
		_messages, job = self.ask(PERSON)
		key = frappe.cache.make_key(sign_in._ADDRESS_KEY + job["ticket"])
		self.assertTrue(0 < frappe.cache.ttl(key) <= sign_in.ADDRESS_TTL)
		with patch.object(frappe, "sendmail") as sendmail:
			sign_in.send_reset(job["ticket"], job["lang"])
			self.assertIsNone(frappe.cache.get(key))
			sign_in.send_reset(job["ticket"], job["lang"])
		sendmail.assert_called_once()

	def test_no_letter_leaves_a_site_in_maintenance(self):
		closed = {"maintenance_mode": 1}
		for asked, sent in ((closed, {}), ({}, closed)):
			with patch.dict(frappe.local.conf, asked):
				_messages, job = self.ask(PERSON)
			with patch.dict(frappe.local.conf, sent), patch.object(frappe, "sendmail") as sendmail:
				sign_in.send_reset(job["ticket"], job["lang"])
			sendmail.assert_not_called()

	def test_a_cache_that_does_not_answer(self):
		fault = RedisConnectionError("no cache")
		with (
			patch.object(frappe.cache, "set", side_effect=fault),
			patch.object(frappe, "enqueue") as enqueue,
			patch("frappe.model.document.Document.deferred_insert"),
			self.assertRaises(sign_in.LetterNotQueued),
		):
			self.method(PERSON)
		enqueue.assert_not_called()
		_messages, job = self.ask(PERSON)
		with patch.object(frappe.cache, "pipeline", side_effect=fault), self.assertRaises(RedisConnectionError):
			sign_in.send_reset(job["ticket"], job["lang"])

	def test_the_letter_is_in_the_language_of_the_request(self):
		saved = frappe.local.lang
		self.addCleanup(setattr, frappe.local, "lang", saved)
		frappe.local.lang = "ru"
		_messages, job = self.ask(PERSON)
		frappe.local.lang = "en"
		with patch.object(frappe, "sendmail", side_effect=lambda **letter: self.assertEqual(frappe.local.lang, "ru")) as sendmail:
			sign_in.send_reset(job["ticket"], job["lang"])
		sendmail.assert_called_once()

	def test_the_jobs_arguments(self):
		"""The real queue: the record RQ keeps, its description (printed in the worker's log) included."""
		from sopho_lms import privacy

		queued = []
		enqueue = frappe.enqueue
		with patch.object(frappe, "enqueue", side_effect=lambda *a, **k: queued.append(enqueue(*a, **k))):
			self.method(PERSON)
		(job,) = queued
		self.addCleanup(job.delete)
		job.refresh()
		for text in (job.description, *privacy._stored_strings(job.data)):
			self.assertNotIn(PERSON, text)
			self.assertNotIn(PERSON.split("@")[0], text)

	def test_a_letter_that_fails(self):
		_messages, job = self.ask(PERSON)
		with (
			patch.object(frappe, "sendmail", side_effect=RuntimeError("no server")) as sendmail,
			patch.object(frappe, "log_error") as logged,
		):
			sign_in.send_reset(job["ticket"], job["lang"])
		link = sendmail.call_args.kwargs["args"]["link"]
		logged.assert_called_once()
		self.assertNotIn(link.partition("key=")[2], str(logged.call_args))
		self.assertNotIn(PERSON, str(logged.call_args))
		self.assertFalse(frappe.local.message_log)

	def test_a_queue_that_takes_no_job(self):
		answers = []
		for fault in (RedisConnectionError(f"no redis for {PERSON}"), frappe.QueueOverloaded("full")):
			for address in ADDRESSES:
				frappe.clear_messages()
				with (
					patch.object(frappe, "enqueue", side_effect=fault) as enqueue,
					patch("frappe.model.document.Document.deferred_insert", autospec=True) as logged,
					self.assertRaises(sign_in.LetterNotQueued) as refused,
				):
					self.method(address)
				key = sign_in._ADDRESS_KEY + enqueue.call_args.kwargs["ticket"]
				self.assertIsNone(frappe.cache.get(frappe.cache.make_key(key)))
				(message,) = frappe.local.message_log
				answers.append((str(refused.exception), message["message"], sorted(message)))
				self.assertIsNone(refused.exception.__cause__)
				self.assertTrue(refused.exception.__suppress_context__)
				(log,) = [call.args[0] for call in logged.call_args_list]
				self.assertEqual((log.doctype, log.error, log.metadata), ("Error Log", type(fault).__name__, None))
		self.assertEqual(answers, answers[:1] * len(answers))
		# Frappe keeps no Error Log of its own, with the request's form, and the sign-in page shows the message.
		self.assertTrue(sign_in.LetterNotQueued.skip_error_log)
		self.assertEqual(sign_in.LetterNotQueued.http_status_code, 500)

	def test_frappes_limit_counts_the_request_and_not_the_job(self):
		counter = self.counter()
		self.assertEqual(ip_limits.limit_of(self.method)["counter"], counter)
		self.assertIs(ip_limits.limit_of(self.method)["function"], sign_in.accept_reset)
		self.web_request()
		with self.set_user("Guest"), patch.object(frappe, "enqueue") as enqueue:
			limit = ip_limits.limit_of(self.method)["limit"]()
			for number in range(limit):
				self.method((PERSON, NOBODY)[number % 2])
			for address in (PERSON, NOBODY):
				with self.assertRaises(frappe.RateLimitExceededError):
					self.method(address)
		self.assertEqual(enqueue.call_count, limit)

	def test_every_entrance_runs_the_override(self):
		from frappe.api import v2
		from frappe.handler import execute_cmd

		self.web_request()
		saved = frappe.local.form_dict
		self.addCleanup(setattr, frappe.local, "form_dict", saved)
		for run in (
			lambda: execute_cmd(sign_in.RESET_PASSWORD),
			lambda: v2.handle_rpc_call(sign_in.RESET_PASSWORD),
			lambda: v2.handle_rpc_call("reset_password", doctype="User"),
		):
			frappe.local.form_dict = frappe._dict(user=PERSON)
			with patch.object(frappe, "enqueue") as enqueue:
				run()
			enqueue.assert_called_once()
		# No method of the document: there is no other name for it.
		user = frappe.get_doc("User", PERSON)
		for name in ("reset_password", "_reset_password", "password_reset_mail", "validate_reset_password"):
			method = getattr(user, name, None)
			self.assertNotIn(getattr(method, "__func__", method), frappe.whitelisted)

	def test_a_changed_method_of_frappe_is_reported(self):
		self.assertEqual([p for p in lms_compat._check_rate_limits() if "reset" in p], [])

		def other(user: str, more: str):
			"""Another shape."""

		with patch.object(sign_in, "accept_reset", other):
			(problem,) = [p for p in lms_compat._check_rate_limits() if "reset" in p]
		self.assertIn("no longer matches", problem)


class TestEmailLinkSignIn(NoNetwork, IntegrationTestCase):
	def setUp(self):
		super().setUp()
		self.write(0)
		frappe.db.set_single_value("System Settings", "disable_user_pass_login", 0)
		frappe.db.set_single_value("LDAP Settings", "enabled", 0)
		self.addCleanup(sign_in._clear_settings)

	def write(self, value: int):
		sign_in._write_email_link(value)

	def call(self, arguments: dict) -> dict:
		answer, code = commands.call("email_link_sign_in", arguments, commit=lambda: None, rollback=lambda: None, isolate=False)
		self.assertEqual(code, 0)
		return answer

	def test_the_patch_and_the_operator(self):
		from sopho_lms.patches.v1 import email_link_sign_in

		self.write(1)
		email_link_sign_in.execute()
		self.assertFalse(frappe.get_system_settings(sign_in.EMAIL_LINK))
		self.assertEqual(frappe.db.get_default(sign_in.EMAIL_LINK), "0")
		self.assertEqual(self.call({"on": True}), {"status": "applied", "on": True, "changed": True})
		self.assertTrue(frappe.get_system_settings(sign_in.EMAIL_LINK))
		self.assertEqual(frappe.db.get_default(sign_in.EMAIL_LINK), "1")
		install.after_migrate()
		self.assertTrue(sign_in.email_link_is_on())
		with open(frappe.get_app_path("sopho_lms", "patches.txt"), encoding="utf-8") as patches:
			self.assertIn("sopho_lms.patches.v1.email_link_sign_in", patches.read().split())

	def test_the_installation(self):
		self.write(1)
		with patch.object(install, "after_migrate"), patch.object(install, "add_sidebar_link"):
			install.after_install()
		self.assertFalse(sign_in.email_link_is_on())

	def test_the_command_reads_switches_and_refuses(self):
		self.assertEqual(self.call({}), {"status": "ok", "on": False})
		self.assertEqual(self.call({"on": False}), {"status": "applied", "on": False, "changed": False})
		self.assertEqual(self.call({"on": "yes"}), {"status": "refused", "reason": "invalidOn"})
		self.assertEqual(self.call({"on": 1}), {"status": "refused", "reason": "invalidOn"})
		self.assertIs(factory.info()["emailLinkSignIn"], False)
		self.call({"on": True})
		self.assertIs(factory.info()["emailLinkSignIn"], True)

	def test_the_only_way_in_stays(self):
		self.write(1)
		frappe.db.set_single_value("System Settings", "disable_user_pass_login", 1)
		with patch("builtins.print") as said:
			sign_in.switch_off_email_link()
		self.assertIn("stays on", said.call_args.args[0])
		self.assertTrue(sign_in.email_link_is_on())
		self.assertEqual(self.call({"on": False}), {"status": "refused", "reason": "onlyWayIn", "on": True})
		frappe.db.set_single_value("System Settings", "disable_user_pass_login", 0)
		self.assertEqual(self.call({"on": False}), {"status": "applied", "on": False, "changed": True})

	def test_another_way_in(self):
		frappe.db.set_single_value("System Settings", "disable_user_pass_login", 1)
		login = frappe.get_doc(
			doctype="Social Login Key", provider_name="Sign In Test", social_login_provider="Custom", enable_social_login=1
		)
		login.name = frappe.scrub(login.provider_name)
		login.db_insert()
		login.db_set({"client_id": "id", "client_secret": "*" * 6, "base_url": "https://login.example.com"})
		self.assertTrue(sign_in._is_the_only_way_in(), "no secret is stored: the sign-in page does not show it")
		set_encrypted_password("Social Login Key", login.name, "a secret", "client_secret")
		self.assertFalse(sign_in._is_the_only_way_in())
		self.write(1)
		self.assertEqual(self.call({"on": False}), {"status": "applied", "on": False, "changed": True})
		login.db_set("enable_social_login", 0)
		frappe.db.set_single_value("LDAP Settings", "enabled", 1)
		self.write(1)
		sign_in.switch_off_email_link()
		self.assertFalse(sign_in.email_link_is_on())

	def test_an_owner_cannot_switch_it(self):
		from sopho_lms.owner_policy import OWNER_ROLES

		for ptype in ("write", "create"):
			roles = {p.role for p in frappe.get_meta("System Settings").permissions if p.get(ptype)}
			self.assertFalse(roles & set(OWNER_ROLES))
