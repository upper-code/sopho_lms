# SPDX-FileCopyrightText: 2026 Egor Surov
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Outgoing calls a company site would make by itself (egress.py).

Every test of the app runs under tests/network.py's NetworkGuard (NoNetwork): a connection to
anything but the bench's own services is refused and recorded, and the test fails on it -- the code
under test may not try to call out, even where it would swallow the failure (LMS's IP lookup does)."""

import os
import socket
from unittest.mock import patch
from urllib.parse import urlsplit

import frappe
from lms.lms.test_helpers import BaseTestUtils

from sopho_lms import egress, lms_compat
from sopho_lms.tests.network import NoNetwork


class TestEgress(NoNetwork, BaseTestUtils):
	def setUp(self):
		super().setUp()
		egress.replace_country_lookup()
		# Print Settings' PDF generator is the one this app's install left (apply_switches): no profile
		# set here.

	def _certificate(self, first_name="E"):
		key = frappe.generate_hash(length=6)
		member = self._create_user(f"sopho-egress-{key}@example.com", first_name, "T", ["LMS Student"])
		author = self._create_user(f"sopho-egress-author-{key}@example.com", "A", "T", ["Course Creator"])
		course = self._create_course(f"Sopho egress {key}", instructor=author.name)
		self._create_enrollment(member.name, course.name)
		return self._create_certificate(course.name, member.name)

	def tearDown(self):
		frappe.clear_cache(doctype="System Settings")
		frappe.clear_cache(doctype="LMS Settings")
		frappe.clear_cache(doctype="Push Notification Settings")
		frappe.clear_cache(doctype="Print Settings")
		frappe.clear_cache(doctype="LMS Certificate")
		super().tearDown()

	def test_the_site_calls_out_by_itself_through_nothing(self):
		self.assertEqual(egress.check(), [])
		from sopho_lms import factory

		self.assertEqual(factory.info()["egressProblems"], 0)

	def test_the_guard_sees_lms_own_ip_lookup_call_out(self):
		"""LMS's lookup swallows its failure: only the guard sees it try -- the reason for the guard."""
		self.assertIsNotNone(egress._original_country_lookup)
		frappe.local.request_ip = "203.0.113.5"
		self.assertIsNone(egress._original_country_lookup())
		self.assertEqual(self.network.attempts, ["ip-api.com"])
		self.network.attempts.clear()
		self.network.traces.clear()

	def test_the_guard_refuses_other_hosts_of_a_private_network(self):
		"""Only the bench's own services pass: not another host of its network, not link-local."""
		for address in ("10.99.0.42", "169.254.169.254", "192.168.1.50"):
			with socket.socket() as sock, self.assertRaises(ConnectionRefusedError):
				sock.connect((address, 80))
		with socket.socket() as sock:
			self.assertNotEqual(sock.connect_ex(("10.99.0.43", 80)), 0)
		with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock, self.assertRaises(ConnectionRefusedError):
			sock.sendto(b"x", ("203.0.113.9", 53))
		self.assertEqual(
			self.network.attempts, ["10.99.0.42", "169.254.169.254", "192.168.1.50", "10.99.0.43", "203.0.113.9"]
		)
		self.network.attempts.clear()
		self.network.traces.clear()

	def test_lms_ip_lookup_is_replaced_in_every_module_that_bound_it(self):
		import lms.lms.user
		import lms.lms.utils

		self.assertIs(lms.lms.utils.get_country_code, egress.no_country_code)
		self.assertIs(lms.lms.user.get_country_code, egress.no_country_code)
		frappe.local.request_ip = "203.0.113.5"
		user = self._create_user(f"sopho-egress-{frappe.generate_hash(length=6)}@example.com", "E", "T", ["LMS Student"])
		frappe.db.set_value("User", user.name, "country", None)
		# A sign-up, and a price shown to someone without a country (a guest's catalogue).
		lms.lms.user.set_country_from_ip(None, user.name)
		self.assertFalse(frappe.db.get_value("User", user.name, "country"))
		frappe.set_user("Guest")
		self.assertIsNone(lms.lms.utils.get_billing_country())
		self.assertEqual(lms.lms.utils.check_multicurrency(100, "GEL"), (100, "GEL"))

	def test_the_hooks_replace_the_lookup_before_requests_and_jobs(self):
		import lms.lms.user
		import lms.lms.utils

		original = egress._original_country_lookup
		for hook, path in (("before_request", egress._HOOK), ("before_job", egress._JOB_HOOK)):
			self.assertIn(path, frappe.get_hooks(hook))
			with (
				patch.object(lms.lms.utils, "get_country_code", original),
				patch.object(lms.lms.user, "get_country_code", original),
			):
				self.assertIs(lms.lms.user.get_country_code, original)
				# As Frappe runs them: frappe.call with the job's method and kwargs for before_job.
				frappe.call(path, method="sopho_lms.completion.sweep", kwargs={}, transaction_type="job")
				self.assertIs(lms.lms.utils.get_country_code, egress.no_country_code, hook)
				self.assertIs(lms.lms.user.get_country_code, egress.no_country_code, hook)

	def test_a_gone_ip_lookup_is_reported(self):
		with patch.object(egress, "COUNTRY_LOOKUP", ("lms.lms.utils", "no_such_lookup")):
			self.assertTrue(any("IP lookup" in p for p in egress._country_lookup_problems()))
		with patch.object(egress, "_HOOK", "sopho_lms.egress.no_such_hook"):
			self.assertTrue(any("before_request" in p for p in egress.check()))
		with patch.object(egress, "_PAGE_HOOK", "sopho_lms.egress.no_such_hook"):
			self.assertTrue(any("update_website_context" in p for p in egress.check()))
		with patch.object(egress, "_AUTH_HOOK", "sopho_lms.egress.no_such_hook"):
			self.assertTrue(any("auth_hooks" in p for p in egress.check()))
		real = frappe.get_hooks

		def get_hooks(hook=None, *args, **kwargs):
			hooks = real(hook, *args, **kwargs)
			return list(reversed(hooks)) if hook == "before_request" else hooks

		with patch("frappe.get_hooks", get_hooks):
			self.assertTrue(any("first before_request" in p for p in egress.check()))

	def test_a_programming_exercise_is_refused_without_a_code_runner(self):
		frappe.db.set_single_value("LMS Settings", "livecode_url", "")
		with patch.object(lms_compat, "get") as lms_get:
			with self.assertRaises(egress.NoCodeRunner):
				egress.create_programming_exercise_submission("exercise", "new", "print(1)")
			lms_get.assert_not_called()
		frappe.db.set_single_value("LMS Settings", "livecode_url", "http://10.0.0.5:8081")
		with patch.object(lms_compat, "get") as lms_get:
			with self.assertRaises(egress.NoCodeRunner):
				egress.create_programming_exercise_submission("exercise", "new", "print(1)")
			lms_get.assert_not_called()
		frappe.db.set_single_value("LMS Settings", "livecode_url", "https://runner.example.com")
		with patch.object(lms_compat, "get") as lms_get:
			lms_get.return_value.return_value = "SUB-1"
			self.assertEqual(egress.create_programming_exercise_submission("exercise", "new", "print(1)"), "SUB-1")
			lms_get.assert_called_once_with("create_programming_exercise_submission")
			lms_get.return_value.assert_called_once_with("exercise", "new", "print(1)")

	def test_the_endpoints_reach_the_overrides(self):
		hooks = frappe.get_hooks("override_whitelisted_methods")
		for key in ("create_programming_exercise_submission", "capture_user_persona"):
			self.assertEqual(hooks[".".join(lms_compat.USED[key])][-1], lms_compat.OVERRIDDEN[key])
		self.assertEqual([p for p in lms_compat._check_overrides() if "persona" in p or "exercise" in p], [])

	def test_the_onboarding_answers_stay_on_the_site(self):
		frappe.db.set_single_value("LMS Settings", "persona_captured", 0)
		egress.capture_user_persona('{"site": "x", "role": "teacher"}')
		self.assertTrue(frappe.db.get_single_value("LMS Settings", "persona_captured"))
		user = self._create_user(f"sopho-egress-{frappe.generate_hash(length=6)}@example.com", "E", "T", ["Moderator"])
		frappe.set_user(user.name)
		with self.assertRaises(frappe.PermissionError):
			egress.capture_user_persona("{}")

	def test_the_switches_are_set_after_migrate(self):
		frappe.db.set_single_value("System Settings", "enable_telemetry", 1)
		frappe.db.set_single_value("System Settings", "disable_system_update_notification", 0)
		frappe.db.set_value("Language", egress.CROWDIN_LANGUAGE, "enabled", 1)
		frappe.clear_cache(doctype="System Settings")
		problems = egress.check()
		for expected in ("enable_telemetry", "disable_system_update_notification", "Language eo"):
			self.assertTrue(any(expected in p for p in problems), (expected, problems))
		egress.apply_switches()
		self.assertEqual(egress.check(), [])
		# With the switches set, the update check and telemetry send nothing.
		from frappe.utils import change_log
		from frappe.utils.telemetry import capture
		from frappe.utils.telemetry.pulse.client import send_queued_events

		with patch("frappe.is_setup_complete", return_value=True):
			change_log.check_for_update()
		capture("sopho_lms_test", "lms")
		send_queued_events()

	def test_keys_that_make_the_site_call_out_are_reported(self):
		with patch.dict(frappe.conf, {"pulse_api_key": "key", "fc_communication_secret": "secret"}):
			problems = egress.check()
		self.assertTrue(any("pulse_api_key" in p for p in problems))
		self.assertTrue(any("fc_communication_secret" in p for p in problems))
		with patch.dict(os.environ, {"FRAPPE_SENTRY_DSN": "https://key@sentry.example.com/1"}):
			self.assertTrue(any("FRAPPE_SENTRY_DSN" in p for p in egress.check()))
		with patch.dict(frappe.conf, {"error_report_email": "x@example.com", "push_relay_server_url": "https://relay"}):
			problems = egress.check()
		self.assertTrue(any("error_report_email" in p for p in problems))
		self.assertTrue(any("push_relay_server_url" in p for p in problems))
		frappe.db.set_single_value("Push Notification Settings", "enable_push_notification_relay", 1)
		try:
			self.assertTrue(any("enable_push_notification_relay is on" in p for p in egress.check()))
		finally:
			frappe.db.set_single_value("Push Notification Settings", "enable_push_notification_relay", 0)
		with patch.dict(egress.SETTINGS_OFF, {("Push Notification Settings", "no_such_switch"): "x"}):
			self.assertTrue(any("no_such_switch is gone" in p for p in egress.check()))

	def test_an_endpoint_left_to_lms_is_counted_on_the_readiness_card(self):
		from sopho_lms import factory

		hooks = dict(frappe.get_hooks("override_whitelisted_methods"))
		hooks.pop("lms.lms.api.create_programming_exercise_submission")
		real = frappe.get_hooks

		def get_hooks(hook=None, *args, **kwargs):
			return hooks if hook == "override_whitelisted_methods" else real(hook, *args, **kwargs)

		with patch("frappe.get_hooks", get_hooks):
			self.assertTrue(any("create_programming_exercise_submission" in p for p in egress.check()))
			self.assertGreater(factory.info()["egressProblems"], 0)

	def test_only_a_system_manager_turns_on_the_usd_equivalent(self):
		owner = self._create_user(
			f"sopho-egress-{frappe.generate_hash(length=6)}@example.com", "O", "T", ["Moderator", "Course Creator"]
		)
		frappe.db.set_single_value("LMS Settings", "show_usd_equivalent", 0)
		frappe.set_user(owner.name)
		settings = frappe.get_doc("LMS Settings")
		settings.show_usd_equivalent = 1
		with self.assertRaises(frappe.PermissionError):
			settings.save()
		frappe.set_user("Administrator")
		settings = frappe.get_doc("LMS Settings")
		settings.show_usd_equivalent = 1
		settings.save()
		self.assertTrue(any("show_usd_equivalent" in p for p in egress.check()))
		# Switched on by a System Manager: the owner saves other settings, and switches it off.
		frappe.set_user(owner.name)
		settings = frappe.get_doc("LMS Settings")
		settings.show_usd_equivalent = 0
		settings.save()
		self.assertFalse(frappe.db.get_single_value("LMS Settings", "show_usd_equivalent"))

	def test_a_new_way_to_the_code_runner_and_an_unreviewed_app_are_reported(self):
		self.assertEqual(egress._caller_problems(), [])
		callers = dict(egress.CALLERS)
		callers["run_test_cases"] = {"lms.lms.api:run_submitted_code", "lms.lms.api:gone"}
		with patch.object(egress, "CALLERS", callers):
			self.assertTrue(any("lms.lms.api:gone no longer calls" in p for p in egress._caller_problems()))
		# A new caller of LMS's code runner inside its own module (run_once) or of the exchange rate.
		for callee in ("run_once", "run_submitted_code", "get_current_exchange_rate"):
			with patch.dict(egress.CALLERS, {callee: set()}):
				self.assertTrue(any(f"calls LMS's {callee}" in p for p in egress._caller_problems()), callee)
		self.assertEqual(egress._app_problems(), [])
		# One of CALLERS' functions made an endpoint: a request reaches it past its callers.
		import ast

		found = {}
		tree = ast.parse(
			"import frappe\nfrom frappe import whitelist as w\n"
			"@frappe.whitelist()\ndef run_once(): pass\n"
			"@w\ndef run_test_cases(): pass\n"
			"def run_submitted_code(): pass\n"
			"class K:\n\t@frappe.whitelist()\n\tdef get_current_exchange_rate(self): pass\n"
		)
		scanner = egress._Scanner("pkg.m", egress._imports(tree, "pkg"), found)
		scanner.wanted = set(egress.CALLERS)
		scanner.visit(tree)
		self.assertEqual(
			{site for site, names in found.items() if egress._WHITELISTED in names},
			{"pkg.m:run_once", "pkg.m:run_test_cases", "pkg.m:K.get_current_exchange_rate"},
		)
		with patch.object(egress, "_references", return_value={"lms.lms.code_runner:run_once": {egress._WHITELISTED: 1}}):
			self.assertTrue(any("run_once is an endpoint" in p for p in egress._caller_problems()))
		with patch("frappe.get_installed_apps", return_value=["frappe", "lms", "hrms"]):
			self.assertTrue(any("hrms is not reviewed" in p for p in egress._app_problems()))

	def test_a_module_that_still_holds_the_original_is_reported(self):
		"""The hooks replace the lookup only where LMS binds it (COUNTRY_LOOKUP_BOUND_IN, checked
		against LMS's sources); check() looks through every loaded module."""
		import sys
		import types

		self.assertEqual([p for p in egress._country_lookup_problems() if "COUNTRY_LOOKUP_BOUND_IN" in p], [])
		original = egress._original_country_lookup
		late = types.ModuleType("sopho_lms_test_late_module")
		late.get_country_code = original
		sys.modules[late.__name__] = late
		try:
			egress.before_request()
			self.assertTrue(
				any("sopho_lms_test_late_module.get_country_code still runs" in p for p in egress._country_lookup_problems())
			)
		finally:
			del sys.modules[late.__name__]
		with patch.object(egress, "COUNTRY_LOOKUP_BOUND_IN", ()):
			self.assertTrue(any("lms.lms.user binds" in p for p in egress._country_lookup_problems()))

	def test_a_module_another_thread_is_importing_is_waited_for(self):
		"""Seen half-run in sys.modules: the hook waits for the import (Python's module lock), then
		replaces."""
		import importlib
		import importlib.machinery
		import sys
		import types

		name = f"sopho_lms_test_lookup_{frappe.generate_hash(length=6)}"
		half = types.ModuleType(name)
		half.__spec__ = importlib.machinery.ModuleSpec(name, None)
		half.__spec__._initializing = True
		done = types.ModuleType(name)
		done.get_country_code = lambda: "GE"
		original = egress._original_country_lookup
		sys.modules[name] = half
		try:
			with (
				patch.object(egress, "COUNTRY_LOOKUP", (name, "get_country_code")),
				patch.object(egress.importlib, "import_module", return_value=done) as imported,
			):
				egress.replace_country_lookup()
			imported.assert_called_once_with(name)
			self.assertIs(done.get_country_code, egress.no_country_code)
		finally:
			egress._original_country_lookup = original
			sys.modules.pop(name, None)

	def test_lms_module_loaded_after_the_hook_gets_the_replacement_on_import(self):
		"""A job's process (a fresh fork) that has not loaded LMS: the hook imports nothing, and the
		module is replaced as soon as something imports it."""
		import importlib
		import sys
		import tempfile

		name = f"sopho_lms_test_lookup_{frappe.generate_hash(length=6)}"
		with tempfile.TemporaryDirectory() as folder:
			with open(os.path.join(folder, f"{name}.py"), "w") as module_file:
				module_file.write("def get_country_code():\n\treturn 'GE'\n")
			sys.path.insert(0, folder)
			original = egress._original_country_lookup
			try:
				with patch.object(egress, "COUNTRY_LOOKUP", (name, "get_country_code")):
					egress.before_job(method="frappe.email.queue.flush", kwargs={})
					self.assertNotIn(name, sys.modules)
					module = importlib.import_module(name)
					self.assertIs(module.get_country_code, egress.no_country_code)
					self.assertEqual(egress._original_country_lookup(), "GE")
			finally:
				egress._original_country_lookup = original
				sys.path.remove(folder)
				sys.modules.pop(name, None)

	def test_a_name_bound_to_two_watched_functions_counts_for_both(self):
		import ast

		source = (
			"def a():\n\tfrom lms.lms.code_runner import run_test_cases as run\n"
			"def b():\n\tfrom lms.lms.utils import get_current_exchange_rate as run\n\trun()\n"
		)
		tree = ast.parse(source)
		found = {}
		scanner = egress._Scanner("lms.lms.new", egress._imports(tree, "lms.lms"), found)
		scanner.wanted = {"run_test_cases", "get_current_exchange_rate"}
		scanner.visit(tree)
		self.assertEqual(
			found,
			{"lms.lms.new:b": {"lms.lms.code_runner.run_test_cases": 1, "lms.lms.utils.get_current_exchange_rate": 1}},
		)

	def test_the_first_replacement_takes_every_name_of_the_original(self):
		import sys
		import types

		original = egress._original_country_lookup
		early = types.ModuleType("sopho_lms_test_early_module")
		early.lookup_country = original
		sys.modules[early.__name__] = early
		try:
			import lms.lms.utils

			with patch.object(lms.lms.utils, "get_country_code", original):
				egress.before_request()
			self.assertIs(early.lookup_country, egress.no_country_code)
		finally:
			del sys.modules[early.__name__]

	def test_the_runner_check_reads_renamed_imports(self):
		import ast

		source = "from lms.lms.code_runner import run_test_cases as run_cases\ndef endpoint():\n\trun_cases()\n"
		tree = ast.parse(source)
		found = {}
		scanner = egress._Scanner("lms.lms.new", egress._imports(tree, "lms.lms"), found)
		scanner.wanted = {"run_test_cases", "run_once"}
		scanner.visit(tree)
		self.assertEqual(found, {"lms.lms.new:endpoint": {"lms.lms.code_runner.run_test_cases": 1}})

	def test_a_gone_system_settings_switch_is_reported_and_not_written(self):
		with patch.dict(egress.SYSTEM_SETTINGS, {"no_such_switch": 1}):
			egress.apply_switches()
			self.assertFalse(
				frappe.db.sql("select 1 from tabSingles where doctype='System Settings' and field='no_such_switch'")
			)
			self.assertTrue(any("no_such_switch is gone" in p for p in egress.check()))

	def test_an_error_page_answered_before_the_hooks_is_not_in_crowdins_language(self):
		"""Frappe's rate limit answers before any app's before_request hook: the page's context is
		taken out of the pseudo-language all the same."""
		from frappe.website.page_renderers.error_page import ErrorPage

		from frappe.utils import set_request

		request = getattr(frappe.local, "request", None)
		frappe.local.lang = egress.CROWDIN_LANGUAGE
		try:
			set_request(method="GET", path="/login")
			html = ErrorPage(exception=frappe.PermissionError("refused"), http_status_code=403).render().get_data(as_text=True)
			self.assertNotIn("crowdin", html)
			self.assertIn("frappe.boot", html)
		finally:
			frappe.local.lang = "en"
			if request is None:
				try:
					del frappe.local.request
				except AttributeError:
					pass
			else:
				frappe.local.request = request
		context = frappe._dict(boot={"lang": egress.CROWDIN_LANGUAGE}, lang=egress.CROWDIN_LANGUAGE)
		frappe.local.lang = egress.CROWDIN_LANGUAGE
		try:
			egress.keep_crowdin_out_of_pages(context)
		finally:
			frappe.local.lang = "en"
		self.assertNotEqual(context.boot["lang"], egress.CROWDIN_LANGUAGE)
		self.assertNotEqual(context.lang, egress.CROWDIN_LANGUAGE)

	def test_a_refusal_before_the_page_in_crowdins_language_loads_no_script(self):
		"""/login?_lang=eo&sid=x: the session id in the query is refused with a page -- in the site's
		language: the egress hook runs first."""
		from sopho_lms.tests.test_cross_site import call

		hooks = [hook for hook in frappe.get_hooks("before_request") if hook.startswith("sopho_lms.")]
		self.assertEqual(hooks[0], egress._HOOK)
		answer = call("GET", "/login", None, query={"_lang": egress.CROWDIN_LANGUAGE, "sid": "x"}, headers={"Accept": "text/html"})
		self.assertEqual(answer["status"], 403)
		self.assertNotIn("crowdin", answer["body"])

	def test_a_certificate_prints_with_the_own_template_that_names_no_other_host(self):
		"""LMS's template loads Google Fonts into wkhtmltopdf on every PDF: certificates print with
		sopho_lms's own, LMS's is disabled. wkhtmltopdf is a process of its own, which the network
		guard does not see: it is given a proxy of the test's that records every host it asks for
		(and answers an empty 200, or refuses a tunnel)."""
		from lms.lms.doctype.lms_certificate.lms_certificate import get_default_certificate_template

		self.assertEqual(get_default_certificate_template(), egress.CERTIFICATE_FORMAT)
		self.assertEqual(frappe.db.get_value("Print Format", egress.LMS_CERTIFICATE_FORMAT, "disabled"), 1)
		self.assertEqual(egress._certificate_problems(), [])
		certificate = self._certificate("ქეთევან")
		self.assertEqual(certificate.template, egress.CERTIFICATE_FORMAT)
		# A title with markup is printed as text: it loads nothing.
		frappe.db.set_value("LMS Course", certificate.course, "title", 'Course <img src="https://images.example.org/x.png">')
		# The logo only from the site's /files/ (`/\\host` is another host to a browser and to Qt).
		frappe.db.set_single_value("Website Settings", "banner_image", "/\\logo.example/x.png")
		frappe.clear_cache(doctype="Website Settings")
		html = frappe.get_print("LMS Certificate", certificate.name, certificate.template, no_letterhead=1)
		self.assertNotIn("logo.example", html)
		frappe.db.set_single_value("Website Settings", "banner_image", "/files/sopho-logo.png")
		frappe.clear_cache(doctype="Website Settings")
		html = frappe.get_print("LMS Certificate", certificate.name, certificate.template, no_letterhead=1)
		self.assertIn('src="/files/sopho-logo.png"', html)
		frappe.db.set_single_value("Website Settings", "banner_image", None)
		frappe.clear_cache(doctype="Website Settings")
		self.assertIn("ქეთევან", html)
		self.assertIn("&lt;img", html)
		self.assertNotIn("<img src=\"https://images.example.org", html)
		own = urlsplit(frappe.utils.get_url()).hostname
		pdf, asked = self._print_through_recording_proxy(certificate.name, egress.CERTIFICATE_FORMAT)
		self.assertTrue(pdf.startswith(b"%PDF"))
		self.assertEqual(set(asked) - {own}, set(), asked)
		# LMS's own template, enabled again, is reported (it is not printed here: wkhtmltopdf would
		# look Google's host up itself -- an https address is resolved before the proxy's tunnel --
		# which is also how an outside host shows in `asked` above: as an address).
		frappe.db.set_value("Print Format", egress.LMS_CERTIFICATE_FORMAT, "disabled", 0)
		frappe.clear_cache(doctype="Print Format")
		self.assertTrue(any("fonts.googleapis.com" in p for p in egress._certificate_problems()))
		egress.use_own_certificate()
		self.assertEqual(frappe.db.get_value("Print Format", egress.LMS_CERTIFICATE_FORMAT, "disabled"), 1)
		# Disabled, it is refused by name (a guest's `format=Certificate`): Frappe prints nothing with it.
		frappe.clear_cache(doctype="Print Format")
		with self.assertRaises(frappe.DoesNotExistError):
			frappe.get_print("LMS Certificate", certificate.name, egress.LMS_CERTIFICATE_FORMAT, no_letterhead=1)
		frappe.clear_last_message()

	def test_a_fault_of_the_certificate_step_keeps_the_switches(self):
		from sopho_lms import install

		frappe.db.set_single_value("System Settings", "enable_telemetry", 1)
		frappe.clear_cache(doctype="System Settings")
		with (
			patch.object(egress, "use_own_certificate", side_effect=RuntimeError("certificate step")),
			patch("frappe.log_error"),
		):
			install.after_migrate()
		self.assertEqual(frappe.db.get_single_value("System Settings", "enable_telemetry"), 0)

	def test_a_fault_of_the_pdf_generator_step_keeps_the_switches(self):
		from sopho_lms import install

		frappe.db.set_single_value("System Settings", "enable_telemetry", 1)
		frappe.clear_cache(doctype="System Settings")
		with (
			patch.object(egress, "use_local_pdf_generator", side_effect=RuntimeError("pdf step")),
			patch("frappe.log_error"),
		):
			install.after_migrate()
		self.assertEqual(frappe.db.get_single_value("System Settings", "enable_telemetry"), 0)

	def test_outside_hosts_of_a_template(self):
		own = urlsplit(frappe.utils.get_url()).hostname
		text = (
			'<link href="HTTPS://Fonts.Example.com/a.css"> <img src="https://192.0.2.10/i.png">'
			' <img src="//[2001:db8::1]/i.png"> url(//cdn/x.woff) <img src="https://%s/files/logo.png">'
			' <img src="/files/local.png"> {{ "//" ~ host }}' % own
		)
		self.assertEqual(egress._outside_hosts(text), sorted({"fonts.example.com", "192.0.2.10", "2001:db8::1", "cdn"}))
		self.assertEqual(egress._outside_hosts("{{ doc.idx//10 }} {{ (a + b)//2 }} {{ n //10 }} {% set x = (a) //2 %}"), [])
		self.assertEqual(egress._outside_hosts('<img src="http://16843009/a.png"> <img src="//16843010/b.png">'), ["16843009", "16843010"])
		# `\` read as `/`, HTML's character references, a scheme without `//`.
		self.assertEqual(
			egress._outside_hosts(
				'<img src="/\\a.example/x"> <img src="\\\\b.example/x"> <img src="&#47;&#47;c.example/x">'
				' <img src="https:d.example/x"> <img src="HTTP:/e.example/x">'
			),
			["a.example", "b.example", "c.example", "d.example", "e.example"],
		)

	def test_letter_heads_and_print_styles_naming_another_host_are_reported(self):
		"""A request names a letter head (even a disabled one) or a print style for a print."""
		self.assertEqual(egress._letter_head_problems(), [])
		key = frappe.generate_hash(length=6)
		head = frappe.get_doc(
			doctype="Letter Head",
			letter_head_name=f"Sopho egress {key}",
			source="HTML",
			content='<img src="https://head.example/logo.png">',
			disabled=1,
		).insert()
		style = frappe.get_doc(
			doctype="Print Style", print_style_name=f"Sopho egress {key}", css="@import url(//style.example/a.css);"
		).insert()
		problems = egress._letter_head_problems()
		self.assertTrue(any(head.name in p and "head.example" in p for p in problems), problems)
		self.assertTrue(any(style.name in p and "style.example" in p for p in problems), problems)
		self.assertTrue(any("head.example" in p for p in egress.check()))
		style.db_set("disabled", 1)
		self.assertFalse(any("style.example" in p for p in egress._letter_head_problems()))

	def _print_through_recording_proxy(self, name: str, print_format: str):
		import socketserver
		import threading

		asked = []

		class Proxy(socketserver.StreamRequestHandler):
			def handle(self):
				parts = self.rfile.readline().decode("latin-1").split()
				if len(parts) < 2:
					return
				tunnel = parts[0] == "CONNECT"
				asked.append(parts[1].rsplit(":", 1)[0] if tunnel else urlsplit(parts[1]).hostname)
				status = b"403 Forbidden" if tunnel else b"200 OK"
				self.wfile.write(b"HTTP/1.1 " + status + b"\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")

		server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Proxy)
		server.daemon_threads = True
		threading.Thread(target=server.serve_forever, daemon=True).start()
		pdf = None
		try:
			pdf = frappe.get_print(
				"LMS Certificate",
				name,
				print_format,
				no_letterhead=1,
				as_pdf=True,
				pdf_options={
					"proxy": f"http://127.0.0.1:{server.server_address[1]}",
					"load-error-handling": "ignore",
					"load-media-error-handling": "ignore",
				},
			)
		finally:
			server.shutdown()
			server.server_close()
		return pdf, asked

	def test_lms_template_set_as_the_default_is_taken_back_and_certificates_move(self):
		from lms.lms.doctype.lms_certificate.lms_certificate import get_default_certificate_template

		setter = egress._default_certificate_setter()
		frappe.db.set_value("Property Setter", setter, "value", egress.LMS_CERTIFICATE_FORMAT)
		frappe.clear_cache(doctype=egress.CERTIFICATE_DOCTYPE)
		self.assertTrue(any("default print format" in p for p in egress._certificate_problems()))
		certificate = self._certificate()
		self.assertEqual(certificate.template, egress.LMS_CERTIFICATE_FORMAT)
		egress.use_own_certificate()
		self.assertEqual(get_default_certificate_template(), egress.CERTIFICATE_FORMAT)
		self.assertEqual(frappe.db.get_value("LMS Certificate", certificate.name, "template"), egress.CERTIFICATE_FORMAT)
		# Another template a System Manager chose stays, and is judged by what it names.
		frappe.db.set_value("Property Setter", setter, "value", "Standard")
		egress.use_own_certificate()
		self.assertEqual(frappe.db.get_value("Property Setter", setter, "value"), "Standard")
		self.assertEqual(egress._certificate_problems(), [])
		frappe.db.set_value("Property Setter", setter, "value", "No Such Format")
		self.assertTrue(any("default print format" in p for p in egress._certificate_problems()))
		# A format of another doctype is no certificate template.
		other = frappe.db.get_value("Print Format", {"doc_type": ["!=", egress.CERTIFICATE_DOCTYPE], "disabled": 0}, "name")
		if other:
			frappe.db.set_value("Property Setter", setter, "value", other)
			self.assertTrue(any("default print format" in p for p in egress._certificate_problems()))
		# A certificate template that prints with chrome on a bench without Chromium.
		frappe.db.set_value("Property Setter", setter, "value", egress.CERTIFICATE_FORMAT)
		frappe.db.set_value("Print Format", egress.CERTIFICATE_FORMAT, "pdf_generator", "chrome")
		frappe.clear_cache(doctype="Print Format")
		with patch.object(egress, "_chromium_on_bench", return_value=False):
			self.assertTrue(any("Sopho Certificate prints with chrome" in p for p in egress._certificate_problems()))

	def test_a_request_chooses_no_pdf_generator_and_no_print_font(self):
		frappe.set_user("Guest")
		for settings in ('{"print_font": "Roboto", "compact_item_print": 1}', {"print_font": "Roboto", "compact_item_print": 1}):
			frappe.local.form_dict = frappe._dict(doctype="LMS Certificate", pdf_generator="chrome", settings=settings)
			egress.keep_pdf_requests_local()
			self.assertNotIn("pdf_generator", frappe.local.form_dict)
			self.assertEqual(frappe.parse_json(frappe.local.form_dict.settings), {"compact_item_print": 1})
		frappe.local.form_dict = frappe._dict(settings="not json", other=1)
		egress.keep_pdf_requests_local()
		self.assertEqual(frappe.local.form_dict, {"settings": "not json", "other": 1})
		frappe.set_user("Administrator")
		frappe.local.form_dict = frappe._dict(pdf_generator="chrome", settings='{"print_font": "Roboto"}')
		egress.keep_pdf_requests_local()
		self.assertEqual(frappe.local.form_dict.pdf_generator, "chrome")
		self.assertIn("print_font", frappe.local.form_dict.settings)
		frappe.local.form_dict = frappe._dict()

	def test_a_link_naming_lms_certificate_template_prints_with_the_certificates(self):
		"""LMS's mail of a certificate issued before the move links `format=Certificate`, which is
		disabled: the link prints with the certificate's template (or sopho_lms's) instead."""
		certificate = self._certificate()
		frappe.db.set_value("LMS Certificate", certificate.name, "template", "Standard")
		for user, name, expected in (
			("Guest", certificate.name, "Standard"),
			("Administrator", certificate.name, "Standard"),
			("Guest", "no-such-certificate", egress.CERTIFICATE_FORMAT),
		):
			frappe.set_user(user)
			frappe.local.form_dict = frappe._dict(doctype="LMS Certificate", name=name, format=egress.LMS_CERTIFICATE_FORMAT)
			egress.keep_pdf_requests_local()
			self.assertEqual(frappe.local.form_dict.format, expected)
		# Another doctype's format of that name, and another format, are left alone.
		frappe.local.form_dict = frappe._dict(doctype="User", name="Guest", format=egress.LMS_CERTIFICATE_FORMAT)
		egress.keep_pdf_requests_local()
		self.assertEqual(frappe.local.form_dict.format, egress.LMS_CERTIFICATE_FORMAT)
		frappe.local.form_dict = frappe._dict(doctype="LMS Certificate", name=certificate.name, format="Standard")
		egress.keep_pdf_requests_local()
		self.assertEqual(frappe.local.form_dict.format, "Standard")
		frappe.set_user("Administrator")
		frappe.local.form_dict = frappe._dict()

	def test_after_migrate_the_site_calls_out_through_nothing_without_a_profile(self):
		"""What a fresh site gets from Frappe (Print Settings on chrome with no Chromium on the bench,
		or on PlutoPrint) is taken back by after_migrate: the card counts nothing."""
		from sopho_lms import factory, install

		for generator in ("PlutoPrint", "chrome"):
			frappe.db.set_single_value("Print Settings", "pdf_generator", generator)
			frappe.clear_cache(doctype="Print Settings")
			with patch.object(egress, "_chromium_on_bench", return_value=False):
				self.assertGreaterEqual(factory.info()["egressProblems"], 1, generator)
				with patch("frappe.log_error"):
					install.after_migrate()
				self.assertEqual(frappe.db.get_single_value("Print Settings", "pdf_generator"), "wkhtmltopdf")
				self.assertEqual(factory.info()["egressProblems"], 0, generator)

	def test_print_settings_get_a_generator_that_needs_nothing_from_outside(self):
		def applied(generator, chromium):
			frappe.db.set_single_value("Print Settings", "pdf_generator", generator)
			frappe.clear_cache(doctype="Print Settings")
			with patch.object(egress, "_chromium_on_bench", **chromium):
				egress.use_local_pdf_generator()
				self.assertEqual(egress._print_problems(), [], (generator, chromium))
			return frappe.db.get_single_value("Print Settings", "pdf_generator")

		self.assertEqual(applied("PlutoPrint", {"return_value": True}), "wkhtmltopdf")
		self.assertEqual(applied("chrome", {"return_value": False}), "wkhtmltopdf")
		# A bench whose Chromium cannot be told counts as one without.
		self.assertEqual(applied("chrome", {"side_effect": RuntimeError("no paths")}), "wkhtmltopdf")
		self.assertEqual(applied("chrome", {"return_value": True}), "chrome")
		self.assertEqual(applied("wkhtmltopdf", {"return_value": False}), "wkhtmltopdf")

	def test_print_settings_that_would_fetch_from_outside_are_reported(self):
		frappe.db.set_single_value("Print Settings", "pdf_generator", "PlutoPrint")
		frappe.clear_cache(doctype="Print Settings")
		self.assertTrue(any("PlutoPrint" in p for p in egress._print_problems()))
		frappe.db.set_single_value("Print Settings", "pdf_generator", "chrome")
		frappe.clear_cache(doctype="Print Settings")
		with patch.object(egress, "_chromium_on_bench", return_value=False):
			self.assertTrue(any("no Chromium" in p for p in egress._print_problems()))
		with patch.object(egress, "_chromium_on_bench", return_value=True):
			self.assertEqual(egress._print_problems(), [])
		frappe.db.set_single_value("Print Settings", "pdf_generator", "wkhtmltopdf")
		frappe.clear_cache(doctype="Print Settings")
		self.assertEqual(egress._print_problems(), [])

	def test_lms_sample_course_is_reported(self):
		frappe.db.set_single_value("LMS Settings", "demo_data_present", 1)
		self.assertTrue(any("demo_data_present is on" in p for p in egress.check()))

	def test_every_test_class_of_the_app_runs_under_the_network_guard(self):
		import importlib
		import inspect
		import pkgutil
		import unittest

		import sopho_lms.tests

		classes = []
		for module_info in pkgutil.iter_modules(sopho_lms.tests.__path__):
			if not module_info.name.startswith("test_"):
				continue
			module = importlib.import_module(f"sopho_lms.tests.{module_info.name}")
			classes += [
				cls
				for _name, cls in inspect.getmembers(module, inspect.isclass)
				if cls.__module__ == module.__name__ and issubclass(cls, unittest.TestCase)
			]
		self.assertGreater(len(classes), 5)
		for cls in classes:
			# First among the bases: the class's own, or that of the app's class it extends first.
			first = cls
			while first is not NoNetwork and first.__module__.startswith("sopho_lms.tests"):
				first = first.__bases__[0]
			self.assertIs(first, NoNetwork, cls)

	def test_a_request_is_never_in_crowdins_language(self):
		frappe.local.lang = egress.CROWDIN_LANGUAGE
		try:
			egress.keep_crowdin_out()
			self.assertNotEqual(frappe.local.lang, egress.CROWDIN_LANGUAGE)
			self.assertTrue(frappe.local.lang)
		finally:
			frappe.local.lang = "en"

	def test_a_new_place_that_calls_out_is_reported(self):
		known = {app: dict(sites) for app, sites in egress.KNOWN_CALL_SITES.items()}
		known["lms"].pop("lms.lms.utils:get_country_code")
		known["lms"]["lms.lms.utils:no_such_function"] = (1, "gone")
		count, why = known["lms"]["lms.unsplash:make_unsplash_request"]
		known["lms"]["lms.unsplash:make_unsplash_request"] = (count - 1, why)
		with patch.object(egress, "KNOWN_CALL_SITES", known):
			problems = egress._call_site_problems()
		self.assertTrue(any(p.startswith("egress: lms.lms.utils:get_country_code opens connections") for p in problems))
		self.assertTrue(any("lms.lms.utils:no_such_function no longer" in p for p in problems))
		self.assertTrue(any("lms.unsplash:make_unsplash_request holds" in p for p in problems))
		self.assertEqual(egress.call_sites("lms")["lms.lms.utils:get_country_code"], {"requests.get": 1})

	def test_the_scanner_reads_imports_references_and_libraries(self):
		source = (
			"import requests as r\n"
			"import smtplib\n"
			"from requests import get\n"
			"from httpx import Client as C\n"
			"import stripe\n"
			"from frappe.integrations.utils import make_post_request\n"
			"def a():\n\tget('x'); r.post('x')\n"
			"class B:\n\tdef m(self):\n\t\tSMTP = smtplib.SMTP_SSL if self else smtplib.SMTP\n\t\treturn C()\n"
			"def c():\n\tstripe.Charge.create(); make_post_request('x')\n"
			"def d():\n\trequests.exceptions\n"
			"def e():\n\tfrom frappe import get_doc as get\n\treturn get('User')\n"
			"from .integrations import make_post_request as mp\n"
			"def f():\n\tmp('x')\n"
		)
		import ast

		found = {}
		tree = ast.parse(source)
		egress._Scanner("pkg.m", egress._imports(tree, "pkg"), found).visit(tree)
		found = {site.replace("pkg.m:", "m:"): counts for site, counts in found.items()}
		self.assertEqual(
			found,
			{
				"m:a": {"requests.get": 1, "requests.post": 1},
				"m:B.m": {"smtplib.SMTP_SSL": 1, "smtplib.SMTP": 1, "httpx.Client": 1},
				"m:c": {"stripe (library)": 1, "make_post_request": 1},
				# A name another scope binds to something else still counts where it may be a client.
				"m:e": {"requests.get": 1},
				"m:f": {"make_post_request": 1},
			},
		)
