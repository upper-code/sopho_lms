# SPDX-FileCopyrightText: 2026 Egor Surov
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The letters of the sign-in (sign_in.py): the password reset's job, and the switch of the sign-in by an
e-mailed link."""

import json
from datetime import timedelta
from unittest.mock import patch
from urllib.parse import urlsplit

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import get_url, set_request
from frappe.utils.background_jobs import execute_job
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

	def letter_after(self, **request) -> tuple[bool, list]:
		"""A request with these values, then its job without one: what the job was told about https, and
		the addresses a letter is built with there."""
		self.web_request(**request)
		_messages, job = self.ask(PERSON)
		frappe.local.request = None
		addresses = []

		def send(**letter):
			addresses.extend((letter["args"]["link"], letter["args"]["login_url"], get_url("/files/logo.png")))

		with patch.object(frappe, "sendmail", side_effect=send):
			sign_in.send_reset(job["ticket"], job["lang"], job["https"])
		self.assertEqual(len(addresses), 3)
		return job["https"], [(urlsplit(address).scheme, urlsplit(address).hostname) for address in addresses]

	def unconfigured_address(self):
		"""The site's configuration without an address of its own, until the block ends."""
		conf = patch.dict(frappe.local.conf)
		conf.start()
		self.addCleanup(conf.stop)
		# The certificate settings too: with one, get_url gives https by itself.
		for name in ("host_name", "hostname", "ssl_certificate", "wildcard"):
			frappe.local.conf.pop(name, None)

	def counter(self) -> str:
		return ip_limits.limit_of(frappe.get_attr(sign_in.RESET_PASSWORD))["counter"]

	def web_request(self, **request):
		"""A POST from an address of its own, for this test."""
		saved = getattr(frappe.local, "request", None), getattr(frappe.local, "request_ip", None)
		self.addCleanup(lambda: (setattr(frappe.local, "request", saved[0]), setattr(frappe.local, "request_ip", saved[1])))
		ip = some_ip()
		set_request(method="POST", path=f"/api/method/{sign_in.RESET_PASSWORD}", **request)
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
		expected = {"method": (sign_in.send_reset,), "queue": "short", "lang": frappe.local.lang, "https": False}
		self.assertEqual(jobs, [expected] * len(ADDRESSES))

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
		languages = []
		with patch.object(frappe, "sendmail", side_effect=lambda **letter: languages.append(frappe.local.lang)):
			sign_in.send_reset(job["ticket"], job["lang"])
		# Compared here: Frappe's method catches what its sendmail raises, an assertion included.
		self.assertEqual(languages, ["ru"])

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
		# The job of an accepted request: a worker has no request, and the counter stays.
		key = frappe.cache.make_key(f"rl:{counter}:{frappe.local.request_ip}") + b":3600"
		self.assertEqual(int(frappe.cache.get(key)), limit + 2)
		job = enqueue.call_args_list[0].kwargs
		frappe.local.request = frappe.local.request_ip = None
		with self.set_user("Guest"), patch.object(frappe, "sendmail") as sendmail:
			sign_in.send_reset(job["ticket"], job["lang"], job["https"])
		sendmail.assert_called_once()
		self.assertEqual(int(frappe.cache.get(key)), limit + 2)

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
		with patch.object(ip_limits, "limit_of", return_value=None):
			(problem,) = [p for p in lms_compat._check_rate_limits() if p.startswith(sign_in.RESET_PASSWORD)]
		self.assertIn(lms_compat.ANSWERED_HERE[sign_in.RESET_PASSWORD], problem)
		self.assertNotIn("serves the original", problem)
		theirs = ip_limits.limit_of(frappe.get_attr(sign_in.RESET_PASSWORD))
		with patch.object(ip_limits, "limit_of", return_value={**theirs, "seconds": 3600.0}):
			problems = lms_compat._check_rate_limits()
		(problem,) = [p for p in problems if p.startswith(sign_in.RESET_PASSWORD) and "expected" in p]
		self.assertIn("3600.0", problem)

	def test_a_limit_that_cannot_be_read_keeps_the_apps_method(self):
		original = frappe.get_attr(sign_in.RESET_PASSWORD)
		theirs, settings = ip_limits.limit_of(original), frappe.get_system_settings
		own = lambda name: 2 if name == "password_reset_limit" else settings(name)
		for found in (None, {**theirs, "seconds": timedelta(hours=1)}, {**theirs, "seconds": 3600.0}):
			with patch.object(ip_limits, "limit_of", return_value=found):
				method = ip_limits.build(sign_in.RESET_PASSWORD)
			built = ip_limits.limit_of(method)
			# A float would name another counter: the window is part of its key.
			self.assertIsInstance(built["seconds"], int)
			self.assertEqual(
				(built["function"], built["counter"], built["seconds"]),
				(sign_in.accept_reset, f"{original.__module__}.{original.__qualname__}", 3600),
			)
			self.assertIn(method, frappe.guest_methods)
			allowed = frappe.allowed_http_methods_for_whitelisted_func
			self.assertEqual(allowed[method], allowed[original])
			self.web_request()
			with patch.object(frappe, "get_system_settings", side_effect=own), patch.object(frappe, "enqueue") as enqueue:
				method(PERSON)
				method(NOBODY)
				with self.assertRaises(frappe.RateLimitExceededError):
					method(PERSON)
				with patch.object(ip_limits, "multiplier", return_value=3):
					self.assertEqual(built["limit"](), 6)
			self.assertEqual(enqueue.call_count, 2)
			with patch.object(frappe, "get_system_settings", return_value=None):
				self.assertEqual(built["limit"](), 3)
		# A method that is no longer public does not become public here.
		with patch.object(ip_limits, "limit_of", return_value=None), patch.object(frappe, "whitelisted", set()):
			self.assertIs(ip_limits.build(sign_in.RESET_PASSWORD), original)

	def test_a_cache_that_does_not_answer_the_limit(self):
		"""With a request Frappe's limit asks the cache first: one general error for every address."""
		self.web_request()
		outcomes = []
		with (
			patch.object(frappe.cache, "set", side_effect=RedisConnectionError("no cache")),
			patch.object(frappe, "enqueue") as enqueue,
		):
			for address in ADDRESSES:
				frappe.clear_messages()
				with self.assertRaises(RedisConnectionError) as refused:
					self.method(address)
				outcomes.append((str(refused.exception), list(frappe.local.message_log)))
		enqueue.assert_not_called()
		self.assertEqual(outcomes, [("no cache", [])] * len(ADDRESSES))

	def test_a_request_over_https_gets_https_addresses_of_the_site(self):
		self.unconfigured_address()
		other = "other.example.com"
		for https, request in (
			(True, {"headers": {"X-Forwarded-Proto": "https", "Host": other}}),
			(True, {"base_url": f"https://{other}"}),
			(False, {"headers": {"Host": other}}),
			(False, {"base_url": f"https://{other}", "headers": {"X-Forwarded-Proto": "http"}}),
		):
			told, addresses = self.letter_after(**request)
			self.assertEqual(told, https, request)
			self.assertEqual(addresses, [("https" if https else "http", frappe.local.site)] * 3, request)
			self.assertNotIn("host_name", frappe.local.conf)

	def test_a_configured_address_of_the_site_stays(self):
		self.unconfigured_address()
		for name in ("host_name", "hostname"):
			with patch.dict(frappe.local.conf, {name: "http://configured.example.com"}):
				told, addresses = self.letter_after(headers={"X-Forwarded-Proto": "https"})
				self.assertTrue(told)
				self.assertEqual(addresses, [("http", "configured.example.com")] * 3, name)
				self.assertEqual(frappe.local.conf[name], "http://configured.example.com")

	def test_the_jobs_configuration_is_put_back(self):
		self.unconfigured_address()
		for former in ({}, {"host_name": ""}):
			_messages, job = self.ask(PERSON)
			frappe.local.conf.update(former)
			seen = []

			def fail(address, seen=seen):
				seen.append(frappe.local.conf.host_name)
				raise RuntimeError("no letter")

			with patch.object(frappe, "get_attr", return_value=fail), self.assertRaises(RuntimeError):
				sign_in.send_reset(job["ticket"], job["lang"], True)
			self.assertEqual(seen, [f"https://{frappe.local.site}"])
			names = ("host_name", "hostname")
			self.assertEqual({name: frappe.local.conf[name] for name in names if name in frappe.local.conf}, former)

	def test_a_letter_that_was_lost_leaves_a_line(self):
		lines = []
		for address in (PERSON, NOBODY, ""):
			_messages, job = self.ask(address)
			if address:
				frappe.cache.delete(frappe.cache.make_key(sign_in._ADDRESS_KEY + job["ticket"]))
			with patch.object(frappe, "logger") as logger, patch.object(frappe, "sendmail") as sendmail:
				sign_in.send_reset(job["ticket"], job["lang"])
			sendmail.assert_not_called()
			lines.append([(*call.args, *logger.call_args.args) for call in logger.return_value.error.call_args_list])
		# One fixed line for each of the two, and none for an empty address.
		self.assertEqual(lines, [[(sign_in._ADDRESS_GONE, "sopho_lms")]] * 2 + [[]])
		self.assertNotIn("@", sign_in._ADDRESS_GONE)

	def test_the_job_in_frappes_runner(self):
		_messages, job = self.ask(PERSON)
		self.addCleanup(lambda: hasattr(frappe.local, "job") and delattr(frappe.local, "job"))
		arguments = {name: job[name] for name in ("ticket", "lang", "https")}
		with patch.object(frappe, "sendmail") as sendmail, patch.object(frappe.db, "commit") as commit:
			execute_job(frappe.local.site, job["method"][0], None, "sopho_lms test", arguments, is_async=False)
		self.assertEqual(sendmail.call_args.kwargs["recipients"], PERSON)
		sendmail.assert_called_once()
		commit.assert_called()

	def test_a_signed_in_user_asks_for_their_own_address(self):
		with self.set_user("Guest"):
			as_guest, _job = self.ask(PERSON)
		with self.set_user(PERSON):
			messages, job = self.ask(PERSON)
			with patch.object(frappe, "sendmail") as sendmail:
				sign_in.send_reset(job["ticket"], job["lang"], job["https"])
		self.assertEqual(messages, as_guest)
		sendmail.assert_called_once()
		self.assertEqual(sendmail.call_args.kwargs["recipients"], PERSON)

	def test_arguments_are_checked_as_frappes_method_checks_them(self):
		def outcome(method, arguments):
			# By name, as a request's arguments arrive.
			try:
				method(**arguments)
			except Exception as error:
				return type(error)

		frappes = frappe.get_attr(sign_in.RESET_PASSWORD)
		with patch.object(frappe, "enqueue") as enqueue, patch.object(frappe, "sendmail") as sendmail:
			for arguments in ({}, *({"user": value} for value in (None, 5, True, [PERSON], {"user": PERSON}))):
				theirs = outcome(frappes, arguments)
				self.assertIsNotNone(theirs, arguments)
				self.assertIs(outcome(self.method, arguments), theirs, arguments)
		enqueue.assert_not_called()
		sendmail.assert_not_called()

	def test_unusual_unicode_ends_as_in_frappes_method(self):
		local, domain = PERSON.split("@")
		for address in (
			PERSON.upper(),
			PERSON.replace("e", "\u00e9"),
			f"{local}\u202e@{domain}",
			f"{PERSON}\x00",
			f"\uff33{PERSON[1:]}",
			f"\U0001f600@{domain}",
			f"\ud800@{domain}",
		):
			with patch.object(frappe, "sendmail") as sendmail, patch.object(frappe, "log_error"):
				frappe.get_attr(sign_in.RESET_PASSWORD)(address)
				theirs = [call.kwargs["recipients"] for call in sendmail.call_args_list]
				ours = [letter["recipients"] for letter in self.run_job(address)]
			self.assertEqual(ours, theirs, ascii(address))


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
