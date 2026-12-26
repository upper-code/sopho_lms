# SPDX-FileCopyrightText: 2026 Egor Surov
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The server-side limits on what a site's owner may set (owner_policy)."""

import os
from types import SimpleNamespace
from unittest.mock import patch

import frappe
from lms.lms.test_helpers import BaseTestUtils

from sopho_lms import factory, owner_policy
from sopho_lms.owner_policy import OwnerPolicyError
from sopho_lms.tests.network import NoNetwork


class TestOwnerPolicy(NoNetwork, BaseTestUtils):
	def setUp(self):
		super().setUp()
		key = frappe.generate_hash(length=6)
		self.owner = self._create_user(
			f"sopho-owner-{key}@example.com", "Owner", "T", ["Moderator", "Course Creator", "Batch Evaluator"]
		).name

	def tearDown(self):
		frappe.set_user("Administrator")
		super().tearDown()

	def as_owner(self):
		frappe.set_user(self.owner)

	def badge(self, **values):
		return frappe.get_doc(
			{
				"doctype": "LMS Badge",
				"title": "badge " + frappe.generate_hash(length=6),
				"image": "/files/badge.png",
				"description": "a badge",
				"reference_doctype": "LMS Enrollment",
				"event": "Value Change",
				"user_field": "member",
				"field_to_check": "progress",
				"condition": "doc.progress == 100",
				**values,
			}
		)

	def save_settings(self, user, **values):
		frappe.set_user(user)
		try:
			doc = frappe.get_doc("LMS Settings")
			doc.update(values)
			doc.save()
		finally:
			frappe.set_user("Administrator")

	def test_only_a_system_manager_opens_sign_up(self):
		frappe.db.set_single_value("LMS Settings", "disable_signup", 1)
		with self.assertRaises(frappe.PermissionError):
			self.save_settings(self.owner, disable_signup=0)
		self.assertTrue(frappe.db.get_single_value("LMS Settings", "disable_signup"))
		# The owner's other settings are saved as before.
		shown = frappe.db.get_single_value("LMS Settings", "show_courses")
		self.save_settings(self.owner, show_courses=0 if shown else 1)
		self.save_settings("Administrator", disable_signup=0)
		self.assertFalse(frappe.db.get_single_value("Website Settings", "disable_signup"))
		# Opened by a System Manager: the owner saves other settings, and closes it.
		self.save_settings(self.owner, show_courses=1 if shown else 0)
		self.save_settings(self.owner, disable_signup=1)
		self.assertTrue(frappe.db.get_single_value("Website Settings", "disable_signup"))

	def test_the_installed_lms_has_no_unsanitized_owner_field_the_policy_does_not_know(self):
		self.assertEqual(owner_policy.check(), [])

	def test_a_new_unsanitized_field_is_reported(self):
		for gone in (("LMS Batch", "custom_script"), ("LMS Course", "image")):
			known = dict(owner_policy.KNOWN_UNSANITIZED)
			known.pop(gone)
			with patch.object(owner_policy, "KNOWN_UNSANITIZED", known):
				self.assertTrue(any(f"{gone[0]}.{gone[1]}" in problem for problem in owner_policy.check()), gone)

	def test_only_a_system_manager_changes_the_code_runner_url(self):
		with self.assertRaises(frappe.PermissionError):
			self.save_settings(self.owner, livecode_url="http://internal.example:8081/x")
		# Other settings stay the owner's -- also when the form sends an unset URL as "".
		frappe.db.set_single_value("LMS Settings", "livecode_url", None)
		shown = frappe.db.get_single_value("LMS Settings", "show_courses")
		self.save_settings(self.owner, show_courses=0 if shown else 1, livecode_url="")
		with self.assertRaises(OwnerPolicyError):
			self.save_settings("Administrator", livecode_url="http://runner.example")
		self.save_settings("Administrator", livecode_url="  https://runner.example ")
		self.assertEqual(frappe.db.get_single_value("LMS Settings", "livecode_url"), "https://runner.example")
		# A URL a System Manager set stays as it is while the owner saves the other settings.
		self.save_settings(self.owner, show_courses=0 if frappe.db.get_single_value("LMS Settings", "show_courses") else 1)
		self.assertEqual(frappe.db.get_single_value("LMS Settings", "livecode_url"), "https://runner.example")
		with self.assertRaises(frappe.PermissionError):
			self.save_settings(self.owner, livecode_url=123)
		for url in ("https://", "https://user:pw@runner.example", "https://runner.example\\\\x", "https://run ner.example"):
			self.assertFalse(owner_policy._https_url(url), url)

	def test_an_owners_badge_compares_fields_with_plain_values(self):
		self.as_owner()
		for condition in (
			"doc.progress == 100",
			"100 <= doc.progress",
			"doc.progress > -1 and doc.progress != +5",
			'doc.member_type in ("Student", "Mentor") and not doc.get("purchased_certificate")',
		):
			owner_policy.check_badge(self.badge(condition=condition))
		for condition in (
			"9**9**9",
			"doc.progress ** 2 > 1",
			"__import__('os')",
			"frappe.db.sql('select 1')",
			"doc.no_such_field == 1",
			"[x for x in range(10**8)]",
			"doc.progress in 1",
			'doc.progress < "abc"',
			"doc.member < 5",
			"1 < doc.progress < 5",
			"doc.progress == 1 " + "or doc.progress == 1 " * 40,
			"   ",
			"doc.progress == 100" + " " * 600,
			"doc.progress == 1\x00",
			"doc.progress > -doc.progress",
		):
			with self.assertRaises(OwnerPolicyError, msg=repr(condition)):
				owner_policy.check_badge(self.badge(condition=condition))
		for values in (
			{"reference_doctype": "User", "user_field": "name"},
			{"user_field": "course"},
			{"event": "Other"},
			{"field_to_check": ""},
			{"field_to_check": "no_such_field"},
		):
			with self.assertRaises(OwnerPolicyError, msg=values):
				owner_policy.check_badge(self.badge(**values))
		with self.assertRaises(OwnerPolicyError):
			owner_policy.check_badge(self.badge(condition=123))
		badge = self.badge(condition="  doc.progress == 100  ")
		owner_policy.check_badge(badge)
		self.assertEqual(badge.condition, "doc.progress == 100")

	def test_an_owners_manual_badge_filters_by_plain_values(self):
		self.as_owner()
		owner_policy.check_badge(self.badge(event="Manual Assignment", condition='{"course": "c1", "docstatus": 0}'))
		layout = next(df.fieldname for df in frappe.get_meta("LMS Enrollment").fields if df.fieldtype in ("Section Break", "Column Break"))
		for condition in ('{"course": ["like", "%"]}', '{"password": "x"}', '["course"]', "not json", f'{{"{layout}": "x"}}'):
			with self.assertRaises(OwnerPolicyError, msg=condition):
				owner_policy.check_badge(self.badge(event="Manual Assignment", condition=condition))

	def test_an_owner_switches_a_system_managers_badge_off_but_not_on(self):
		badge = self.badge(condition="doc.progress ** 2 > 1", enabled=1)
		badge.insert()
		self.assertIn(f"owner policy: the LMS Badge {badge.name} is outside the policy", owner_policy.stored_problems())
		self.as_owner()
		badge = frappe.get_doc("LMS Badge", badge.name)
		badge.enabled = 0
		badge.save()
		# A REST client may send a Check as text: "0" leaves it off, and is no switching on.
		badge.title = "renamed"
		badge.enabled = "0"
		badge.save()
		badge.enabled = 1
		with self.assertRaises(OwnerPolicyError):
			badge.save()
		frappe.set_user("Administrator")
		# LMS assigns a manual badge switched off as well: the audit reads those too.
		manual = self.badge(event="Manual Assignment", reference_doctype="User", condition="{}", enabled=0)
		manual.insert()
		self.assertIn(f"owner policy: the LMS Badge {manual.name} is outside the policy", owner_policy.stored_problems())
		self.as_owner()
		badge.reload()
		badge.condition = "doc.progress ** 3 > 1"
		with self.assertRaises(OwnerPolicyError):
			badge.save()
		# flags.ignore_validate skips validate, not before_validate.
		badge.reload()
		badge.flags.ignore_validate = True
		badge.enabled = 1
		with self.assertRaises(OwnerPolicyError):
			badge.save()

	def test_an_owner_sets_no_script_or_component_of_a_batch(self):
		course = self._create_course(title=f"Policy {frappe.generate_hash(length=6)}", instructor=self.owner).name
		self._create_evaluator(self.owner)
		batch = self._create_batch(
			course, instructor=self.owner, evaluator=self.owner, title=f"Policy batch {frappe.generate_hash(length=6)}"
		)
		self.as_owner()
		for field, value in (("custom_script", "alert(1)"), ("custom_component", "<script>alert(1)</script>")):
			doc = frappe.get_doc("LMS Batch", batch.name)
			doc.set(field, value)
			with self.assertRaises(frappe.PermissionError, msg=field):
				doc.save()
		frappe.set_user("Administrator")
		doc = frappe.get_doc("LMS Batch", batch.name)
		doc.custom_script = "/* a System Manager's */"
		doc.save()
		# The owner edits the batch around it, and may clear it.
		self.as_owner()
		doc = frappe.get_doc("LMS Batch", batch.name)
		doc.description = "changed"
		doc.save()
		doc.custom_script = ""
		doc.save()
		frappe.set_user("Administrator")
		self.assertEqual(owner_policy._stored_batches(), [])
		frappe.db.set_value("LMS Batch", batch.name, {"custom_component": "<b>x</b>"})
		self.assertTrue(any("custom_component" in problem for problem in owner_policy._stored_batches()))
		frappe.db.set_value("LMS Batch", batch.name, {"custom_component": "   "})
		self.assertEqual(owner_policy._stored_batches(), [])

	def test_frappes_cookie_queue_is_emptied_for_a_refused_session_id(self):
		from frappe.auth import CookieManager

		manager = CookieManager()
		manager.set_cookie("sid", "someone-elses")
		request = SimpleNamespace(args={"sid": "someone-elses"}, form={})
		with patch.object(frappe.local, "request", request, create=True), patch.object(
			frappe.local, "cookie_manager", manager, create=True
		):
			with self.assertRaises(owner_policy.SessionIdRefused):
				owner_policy.refuse_sid_in_query()
		self.assertNotIn("sid", manager.cookies)
		self.assertEqual(owner_policy.SessionIdRefused.http_status_code, 403)

	def test_a_system_manager_who_is_also_an_owner_is_reported(self):
		self.assertEqual(owner_policy._owner_precondition(), [])
		frappe.get_doc("User", self.owner).add_roles("System Manager")
		self.assertTrue(owner_policy._owner_precondition())

	def test_a_session_id_in_the_request_is_refused_and_sets_no_cookie(self):
		for args, form in (({"sid": "someone-elses"}, {}), ({}, {"sid": "someone-elses"})):
			manager = SimpleNamespace(cookies={"sid": {"value": "someone-elses"}}, to_delete=["x"])
			request = SimpleNamespace(args=args, form=form)
			with patch.object(frappe.local, "request", request, create=True), patch.object(
				frappe.local, "cookie_manager", manager, create=True
			):
				with self.assertRaises(frappe.PermissionError):
					owner_policy.refuse_sid_in_query()
				self.assertEqual((manager.cookies, manager.to_delete), ({}, []))
				self.assertEqual(frappe.session.user, "Guest")
			frappe.set_user("Administrator")
		# The body as Frappe reads it: a byte no strict parser takes, inside another value.
		body = b'{"sid": "x", "pad": "\xff"}'
		json_request = SimpleNamespace(
			args={}, form={}, is_json=True, get_data=lambda as_text=False: body.decode("utf-8", "replace") if as_text else body
		)
		with patch.object(frappe.local, "request", json_request, create=True), patch.object(
			frappe.local, "cookie_manager", SimpleNamespace(cookies={}, to_delete=[]), create=True
		):
			with self.assertRaises(frappe.PermissionError):
				owner_policy.refuse_sid_in_query()
		frappe.set_user("Administrator")
		request = SimpleNamespace(args={"other": "1"}, form={})
		with patch.object(frappe.local, "request", request, create=True):
			owner_policy.refuse_sid_in_query()

	def test_a_json_body_is_read_once_per_request(self):
		reads = []

		def get_data(as_text=False):
			reads.append(as_text)
			return '{"sid": "x"}'

		request = SimpleNamespace(args={}, form={}, is_json=True, get_data=get_data, environ={})
		self.assertTrue(owner_policy._carries_session_id(request))
		self.assertTrue(owner_policy._carries_session_id(request))
		self.assertEqual(len(reads), 1)

	def test_the_stored_code_runner_url_is_audited(self):
		for raw, flagged in (
			("", False),
			("https://runner.example", False),
			(" https://runner.example", True),
			("   ", True),
			("http://x", True),
		):
			frappe.db.set_single_value("LMS Settings", "livecode_url", raw)
			self.assertEqual(bool(owner_policy._stored_url()), flagged, raw)

	def test_owner_rights_count_only_with_the_right_to_write_the_document(self):
		def meta(*perms):
			return SimpleNamespace(permissions=[dict(perm) for perm in perms])

		self.assertEqual(owner_policy._owner_levels(meta({"role": "Moderator", "permlevel": 1, "write": 1})), set())
		self.assertEqual(
			owner_policy._owner_levels(meta({"role": "All", "write": 1}, {"role": "Moderator", "permlevel": 1, "write": 1})),
			{0, 1},
		)
		self.assertEqual(owner_policy._owner_levels(meta({"role": "System Manager", "write": 1})), set())

	def test_the_readiness_card_reads_the_policy_version(self):
		self.assertEqual(factory.info()["ownerPolicy"], owner_policy.POLICY_VERSION)
		self.assertEqual(factory.info()["capabilities"], ["privacy.v1", "siteOps.v1"])
		self.assertEqual(
			set(factory.info()["ownerPolicyProblems"]), {"policy", "stored", "systemManagerOwners", "uploads"}
		)
		self.assertEqual(factory.info()["ownerPolicyProblems"]["policy"], 0)

	def test_a_badge_condition_is_checked_as_frappe_safe_eval_runs_it(self):
		"""safe_eval NFKC-normalizes the condition before it parses it: a fullwidth quote or
		backslash inside a literal here ends or escapes the literal there, and 9**9**9 would run
		on a worker every site of the bench shares."""
		import ast
		import unicodedata

		forged = (
			'doc.name == "\uff02 or 9**9**9 or \uff02"',
			"doc.name == '\uff07 or 9**9**9 or \uff07'",
			'doc.name == "\uff3c" or doc.name == " or 9**9**9 or \uff02"',
		)
		for condition in forged:
			# What safe_eval would run holds the power; the text as written parses as comparisons.
			ran = ast.parse(unicodedata.normalize("NFKC", condition), mode="eval")
			self.assertTrue(any(isinstance(node, ast.Pow) for node in ast.walk(ran)), condition)
			self.assertFalse(any(isinstance(node, ast.Pow) for node in ast.walk(ast.parse(condition, mode="eval"))))
		self.as_owner()
		for condition in (*forged, 'doc.member_type == "a\\x07"', 'doc.member_type == "\x07"', "doc.progress == \uff11"):
			with self.assertRaises(OwnerPolicyError, msg=repr(condition)):
				owner_policy.check_badge(self.badge(condition=condition))
		# Text of any script that normalization leaves alone is a plain value.
		owner_policy.check_badge(self.badge(condition='doc.member_type == "სტუდენტი" or doc.member_type == "Студент"'))
		frappe.set_user("Administrator")
		badge = self.badge(condition=forged[0], enabled=1)
		badge.insert()
		self.assertIn(f"owner policy: the LMS Badge {badge.name} is outside the policy", owner_policy.stored_problems())

	def test_a_forged_post_with_a_session_id_gets_no_cookie_from_frappes_csrf_refusal(self):
		"""Through Frappe's WSGI application: Frappe resumes the session from the form's sid and
		queues its cookie, then its CSRF check refuses the POST (400) before any before_request
		hook. The after_request hook drops the cookie; without it the answer would plant the
		session in the visitor's browser."""
		import threading

		from frappe.sessions import get_expiry_period, hash_sid
		from frappe.utils import get_test_client, now

		site = frappe.local.site
		sid = frappe.generate_hash()
		# A session of a user every connection sees (the test's own fixtures are not committed),
		# with a CSRF token the forged form does not carry.
		frappe.cache.hset(
			"session",
			hash_sid(sid),
			frappe._dict(
				user="Administrator",
				session_expiry=get_expiry_period(),
				last_updated=now(),
				creation=now(),
				full_name="Administrator",
				user_type="System User",
				csrf_token=frappe.generate_hash(),
			),
		)

		def post():
			answer = {}

			def run():
				response = get_test_client(use_cookies=False).post(
					"/api/method/frappe.auth.get_logged_user",
					data={"sid": sid},
					headers={"X-Frappe-Site-Name": site},
				)
				try:
					response.get_data()
					answer.update(status=response.status_code, cookies=response.headers.getlist("Set-Cookie"))
				finally:
					# Runs Frappe's after-response work and frees this thread's connection.
					response.close()

			thread = threading.Thread(target=run)
			thread.start()
			thread.join()
			return answer

		try:
			with patch.object(owner_policy, "drop_session_id_cookies", lambda response=None, request=None: None):
				unguarded = post()
			self.assertEqual(unguarded["status"], 400)
			self.assertTrue(any(cookie.startswith(f"sid={sid}") for cookie in unguarded["cookies"]), unguarded)
			guarded = post()
			self.assertEqual(guarded["status"], 400)
			self.assertEqual(guarded["cookies"], [])
		finally:
			frappe.cache.hdel("session", hash_sid(sid))

	def test_check_reads_e_mail_fields_and_doctypes_opened_by_custom_permissions(self):
		self.assertIn("Event", owner_policy._opened_by_custom_perms())
		email = SimpleNamespace(fieldtype="Data", options="Email", ignore_xss_filter=0)
		self.assertTrue(owner_policy._unsanitized(email))
		self.assertTrue(owner_policy._unsanitized(SimpleNamespace(fieldtype="Barcode", options=None, ignore_xss_filter=0)))
		self.assertFalse(owner_policy._unsanitized(SimpleNamespace(fieldtype="Data", options="URL", ignore_xss_filter=0)))
		known = dict(owner_policy.KNOWN_UNSANITIZED)
		known.pop(("Event", "sender"))
		with patch.object(owner_policy, "KNOWN_UNSANITIZED", known):
			self.assertTrue(any("Event.sender" in problem for problem in owner_policy.check()))

	def test_an_owners_event_holds_e_mail_addresses_without_markup(self):
		event = frappe.get_doc(
			{"doctype": "Event", "subject": "policy", "starts_on": "2026-12-14 10:00:00", "event_type": "Private"}
		)
		self.as_owner()
		owner_policy.check_event(event)
		event.sender = '"<img src=x onerror=alert(1)>" <owner@example.com>'
		with self.assertRaises(OwnerPolicyError):
			owner_policy.check_event(event)
		event.sender = "owner@example.com"
		event.append("event_participants", {"reference_doctype": "Contact", "reference_docname": "x", "email": "<b>x</b> <a@example.com>"})
		with self.assertRaises(OwnerPolicyError):
			owner_policy.check_event(event)
		frappe.set_user("Administrator")
		owner_policy.check_event(event)
		self.assertEqual(owner_policy._stored_events(), [])
		# A value a System Manager stored is kept when the owner saves the event around it.
		event.event_participants = []
		event.sender = '"<b>x</b>" <a@example.com>'
		event.insert()
		self.assertTrue(owner_policy._stored_events())
		self.as_owner()
		event = frappe.get_doc("Event", event.name)
		event.load_doc_before_save()  # as a save does before before_validate
		event.subject = "renamed"
		owner_policy.check_event(event)
		event.sender = '"<i>x</i>" <a@example.com>'
		with self.assertRaises(OwnerPolicyError):
			owner_policy.check_event(event)

	def test_uploads_of_types_a_browser_runs_script_in_are_reported(self):
		for allowed, problems in (
			("", 1), ("PNG\nJPG\nPDF", 0), ("PNG\nSVG", 1), ("png\nhtml", 1),
			# Not Frappe's form: it lets none of them in (apply_uploads rewrites it).
			(".PNG", 1), ("PNG JPG", 1), ("png", 1), ("PNG\nPNG", 1),
		):
			with patch("frappe.get_system_settings", return_value=allowed):
				self.assertEqual(len(owner_policy.upload_problems()), problems, allowed)


class TestUploads(NoNetwork, BaseTestUtils):
	"""The list of types a site lets in (owner_policy.apply_uploads): set by this app after install and
	every migrate -- the tests read the site as its install left it, with no list set for them."""

	def tearDown(self):
		self.clear()
		super().tearDown()

	def clear(self):
		from frappe.core.doctype.system_settings.system_settings import (
			clear_system_settings_cache,
		)

		clear_system_settings_cache()
		frappe.clear_cache(doctype="System Settings")
		# The global defaults a test wrote (a savepoint's rollback leaves their cache).
		frappe.cache_manager.clear_defaults_cache()

	def stored(self) -> str:
		return frappe.db.get_single_value("System Settings", owner_policy.UPLOADS_FIELD) or ""

	def applied(self, value: str) -> str:
		frappe.db.set_single_value("System Settings", owner_policy.UPLOADS_FIELD, value)
		self.clear()
		self.assertEqual(owner_policy.apply_uploads(), [])
		return self.stored()

	def test_the_installed_site_lets_in_no_type_a_browser_runs_script_in(self):
		# Nothing set here: the list is what after_install (after_migrate) left.
		self.assertEqual(owner_policy.upload_problems(), [])
		self.assertEqual(factory.info()["ownerPolicyProblems"]["uploads"], 0)
		self.assertTrue(self.stored())

	def test_an_empty_list_gets_the_default(self):
		default = "\n".join(owner_policy.DEFAULT_UPLOADS)
		self.assertEqual(self.applied(""), default)
		self.assertEqual(self.applied("  \n\n"), default)
		self.assertEqual(owner_policy.upload_problems(), [])
		self.assertTrue(set(owner_policy.DEFAULT_UPLOADS).isdisjoint(owner_policy.SCRIPTABLE_UPLOADS))

	def test_the_default_lets_in_every_type_lms_writes_itself(self):
		"""LMS writes a course import's assets and a quiz answer's inline images into /files/ by its own
		lists; a type of theirs missing from the default is dropped from an imported course unsaid."""
		from lms.lms.course_import_export import ALLOWED_ASSET_EXTENSIONS
		from lms.lms.doctype.lms_quiz.lms_quiz import ALLOWED_DATAURL_IMAGE_EXTENSIONS

		lms = {ext.lstrip(".").upper() for ext in ALLOWED_ASSET_EXTENSIONS | ALLOWED_DATAURL_IMAGE_EXTENSIONS}
		# The scriptable types of LMS's lists (none today) are kept out of the default on purpose:
		# named here, so that a new one is decided, not let in.
		scriptable = set()
		self.assertEqual(lms & set(owner_policy.SCRIPTABLE_UPLOADS), scriptable)
		self.assertEqual(sorted(lms - scriptable - set(owner_policy.DEFAULT_UPLOADS)), [])

	def test_the_xml_family_a_browser_shows_as_a_document_is_scriptable(self):
		import mimetypes

		family = ("RSS", "ATOM", "KML", "XSPF", "RDF", "MML", "XHT", "XHTM", "SVGZ", "XSD", "XUL", "WSDL", "SMIL", "SMI", "SML")
		for ext in family:
			self.assertIn(ext, owner_policy.SCRIPTABLE_UPLOADS)
		# Taken out of a stored list.
		self.assertEqual(self.applied("PNG\n" + "\n".join(ext.lower() for ext in family)), "PNG")
		# No default type is served as a document a browser runs script in (the bench's mime.types).
		for ext in owner_policy.DEFAULT_UPLOADS:
			kind = mimetypes.guess_type(f"a.{ext.lower()}")[0] or ""
			self.assertFalse(
				kind.endswith(("+xml", "/xml", "/html", "javascript")), (ext, kind)
			)

	def test_scriptable_types_are_taken_out(self):
		self.assertEqual(self.applied("PNG\nSVG\nhtml\nPDF\n.js\nxml"), "PNG\nPDF")
		self.assertEqual(owner_policy.upload_problems(), [])
		# Only scriptable ones: the default list.
		self.assertEqual(self.applied("SVG\nHTML\nXHTML"), "\n".join(owner_policy.DEFAULT_UPLOADS))

	def test_the_desks_default_follows_the_list(self):
		"""The desk's uploader filters by the global default System Settings' save keeps beside the field."""
		frappe.db.set_default(owner_policy.UPLOADS_FIELD, "SVG\nHTML")
		self.assertEqual(self.applied("SVG\nHTML"), "\n".join(owner_policy.DEFAULT_UPLOADS))
		self.assertEqual(frappe.db.get_default(owner_policy.UPLOADS_FIELD), "\n".join(owner_policy.DEFAULT_UPLOADS))
		# The field already right, the default not: the default is set alone.
		frappe.db.set_default(owner_policy.UPLOADS_FIELD, "SVG")
		owner_policy.apply_uploads()
		self.assertEqual(frappe.db.get_default(owner_policy.UPLOADS_FIELD), "\n".join(owner_policy.DEFAULT_UPLOADS))
		# Two rows (the right one first, as get_default would read it): one row left, the right one.
		frappe.defaults.add_default(owner_policy.UPLOADS_FIELD, "SVG", "__default")
		owner_policy.apply_uploads()
		self.assertEqual(
			frappe.get_all("DefaultValue", filters={"parent": "__default", "defkey": owner_policy.UPLOADS_FIELD}, pluck="defvalue"),
			["\n".join(owner_policy.DEFAULT_UPLOADS)],
		)

	def test_case_dots_spaces_and_repeats_are_normalized(self):
		self.assertEqual(self.applied(" png \n.Jpg\nPNG\n\n pdf, docx\ntar.gz\n..zip"), "PNG\nJPG\nPDF\nDOCX\nZIP")
		# Already as wanted: not written again -- but the settings' caches are cleared all the same
		# (one may hold a list from before a restore or a rolled-back write).
		with (
			patch.object(frappe.db, "set_single_value") as write,
			patch(
				"frappe.core.doctype.system_settings.system_settings.clear_system_settings_cache"
			) as clear,
		):
			owner_policy.apply_uploads()
		write.assert_not_called()
		clear.assert_called_once_with()

	def test_a_stale_cache_does_not_hide_the_list(self):
		"""The cache says the list is fine; the database holds a scriptable one: apply_uploads writes it
		and the operator's answer counts the list it wrote, read back, not the cache."""
		from sopho_lms import commands

		self.applied("")
		frappe.db.set_single_value("System Settings", owner_policy.UPLOADS_FIELD, "PNG\nSVG")
		# The cache still holds the default list (not cleared after this write); other keys as they are.
		real = frappe.get_system_settings
		default = "\n".join(owner_policy.DEFAULT_UPLOADS)
		with patch(
			"frappe.get_system_settings",
			side_effect=lambda key, *args, **kwargs: default if key == owner_policy.UPLOADS_FIELD else real(key, *args, **kwargs),
		):
			self.assertEqual(owner_policy.upload_problems(), [])
			self.assertEqual(len(owner_policy.upload_problems("PNG\nSVG")), 1)
			answer, code = commands.call("apply_uploads", {}, commit=lambda: None, rollback=lambda: None, isolate=False)
			self.assertEqual(code, 0)
			self.assertEqual(answer, {"status": "applied", "changed": True, "allowedFileExtensions": ["PNG"], "uploads": 0})
			# The count is of the value read after the write, the cache still saying the list is
			# fine: a write that did not take is counted.
			with patch.object(owner_policy, "apply_uploads", return_value=[]):
				frappe.db.set_single_value("System Settings", owner_policy.UPLOADS_FIELD, "PNG\nHTML")
				answer, code = commands.call("apply_uploads", {}, commit=lambda: None, rollback=lambda: None, isolate=False)
		self.assertEqual((answer["changed"], answer["uploads"]), (False, 1))

	def test_the_global_defaults_are_cleared_again_after_the_commit(self):
		"""Another process may cache the old defaults between apply_uploads' clear and its commit."""
		frappe.db.set_default(owner_policy.UPLOADS_FIELD, "SVG")
		frappe.db.after_commit.reset()
		self.applied("PNG")
		self.assertIn(owner_policy._clear_global_defaults, frappe.db.after_commit._functions)
		# What it clears is the key Frappe caches the global defaults under.
		key = "defaults::__default"
		frappe.defaults.get_defaults_for("__default")
		self.assertIsNotNone(frappe.client_cache.redis.get_value(key, use_local_cache=False))
		frappe.cache.hset("bootinfo", "Administrator", {"sysdefaults": {}})
		owner_policy._clear_global_defaults()
		self.assertIsNone(frappe.client_cache.redis.get_value(key, use_local_cache=False))
		self.assertIsNone(frappe.cache.hget("bootinfo", "Administrator"))
		# The list and the default as written: nothing to clear again after the commit, but the
		# caches are cleared now all the same (one may hold a rolled-back write's value).
		frappe.db.after_commit.reset()
		frappe.defaults.get_defaults_for("__default")
		frappe.cache.hset("bootinfo", "Administrator", {"sysdefaults": {}})
		owner_policy.apply_uploads()
		self.assertNotIn(owner_policy._clear_global_defaults, frappe.db.after_commit._functions)
		self.assertIsNone(frappe.client_cache.redis.get_value(key, use_local_cache=False))
		self.assertIsNone(frappe.cache.hget("bootinfo", "Administrator"))

	def test_an_earlier_default_gets_the_current_one(self):
		for earlier in owner_policy.EARLIER_DEFAULT_UPLOADS:
			frappe.db.set_default(owner_policy.UPLOADS_FIELD, "\n".join(earlier))
			self.assertEqual(self.applied("\n".join(earlier)), "\n".join(owner_policy.DEFAULT_UPLOADS))
			self.assertEqual(frappe.db.get_default(owner_policy.UPLOADS_FIELD), "\n".join(owner_policy.DEFAULT_UPLOADS))
			# A System Manager's own list (an earlier default less one type) is kept.
			own = "\n".join(earlier[1:])
			self.assertEqual(self.applied(own), own)
		self.assertNotIn(owner_policy.DEFAULT_UPLOADS, owner_policy.EARLIER_DEFAULT_UPLOADS)

	def test_a_fault_of_the_uploads_step_keeps_the_other_steps_of_after_migrate(self):
		from sopho_lms import egress, install, retention

		frappe.db.set_single_value("System Settings", "enable_telemetry", 1)
		frappe.db.set_single_value("System Settings", owner_policy.UPLOADS_FIELD, "SVG\nHTML")
		self.clear()

		def fault():
			# A write of its own, then the fault: rolled back to the step's savepoint, nothing else.
			frappe.db.set_single_value("System Settings", owner_policy.UPLOADS_FIELD, "PNG")
			raise RuntimeError("uploads step")

		with (
			patch.object(owner_policy, "apply_uploads", side_effect=fault),
			patch.object(egress, "use_own_certificate", wraps=egress.use_own_certificate) as certificate,
			patch.object(retention, "apply", wraps=retention.apply) as logs,
			patch("frappe.log_error") as log,
		):
			install.after_migrate()
		# The step before it kept, the ones after it run.
		self.assertEqual(frappe.db.get_single_value("System Settings", "enable_telemetry"), 0)
		certificate.assert_called_once_with()
		logs.assert_called_once_with()
		self.assertEqual(self.stored(), "SVG\nHTML")
		self.assertIn("owner policy: apply_uploads failed: RuntimeError('uploads step')", log.call_args.kwargs["message"])

	def test_an_upload_of_a_scriptable_type_is_refused(self):
		from frappe.core.doctype.file.exceptions import FileTypeNotAllowed
		from frappe.utils import set_request

		self.applied("")
		before = getattr(frappe.local, "request", None)
		self.addCleanup(setattr, frappe.local, "request", before)
		# Frappe checks the type of an upload only in a request.
		set_request(method="POST", path="/")
		name = frappe.generate_hash(length=10)
		svg = frappe.new_doc("File", file_name=f"{name}.svg", content='<svg xmlns="http://www.w3.org/2000/svg"><script>1</script></svg>')
		with self.assertRaises(FileTypeNotAllowed):
			svg.insert(ignore_permissions=True)
		# Content of its own: Frappe would point a file of the same content at the existing one.
		png = frappe.new_doc("File", file_name=f"{name}.png", content=b"\x89PNG\r\n\x1a\n" + name.encode()).insert(
			ignore_permissions=True
		)
		self.addCleanup(lambda: os.path.exists(png.get_full_path()) and os.remove(png.get_full_path()))
		self.assertTrue(frappe.db.exists("File", png.name))

	def test_after_migrate_sets_the_list_and_the_card_counts_none(self):
		from sopho_lms import install

		frappe.db.set_single_value("System Settings", owner_policy.UPLOADS_FIELD, "SVG\nHTML")
		self.clear()
		self.assertEqual(factory.info()["ownerPolicyProblems"]["uploads"], 1)
		with patch("frappe.log_error"):
			install.after_migrate()
		self.assertEqual(self.stored(), "\n".join(owner_policy.DEFAULT_UPLOADS))
		self.assertEqual(factory.info()["ownerPolicyProblems"]["uploads"], 0)

	def test_the_operators_command_applies_the_list_after_a_restore(self):
		from sopho_lms import commands

		frappe.db.set_single_value("System Settings", owner_policy.UPLOADS_FIELD, "png\nsvg")
		self.clear()
		answer, code = commands.call("apply_uploads", {}, commit=lambda: None, rollback=lambda: None, isolate=False)
		self.assertEqual(code, 0)
		self.assertEqual(answer, {"status": "applied", "changed": True, "allowedFileExtensions": ["PNG"], "uploads": 0})
		answer, code = commands.call("apply_uploads", {}, commit=lambda: None, rollback=lambda: None, isolate=False)
		self.assertEqual((answer["changed"], answer["allowedFileExtensions"]), (False, ["PNG"]))

	def test_the_card_holds_every_count_of_the_owner_policy(self):
		info = factory.info()
		self.assertEqual(info["ownerPolicy"], owner_policy.POLICY_VERSION)
		self.assertEqual(set(info["ownerPolicyProblems"]), {"policy", "stored", "systemManagerOwners", "uploads"})
		for key, count in info["ownerPolicyProblems"].items():
			self.assertIs(type(count), int, key)
		self.assertIs(type(info["egressProblems"]), int)
		self.assertIs(type(info["retentionLate"]), int)
