# SPDX-FileCopyrightText: 2026 Egor Surov
# SPDX-License-Identifier: AGPL-3.0-or-later

"""A person's request about their data goes to the company (privacy_requests.py): Frappe's
self-service requests refused and their pages sent to /sopho/privacy, the page, the mail to the
company's Moderators."""

import inspect
import json
from unittest.mock import patch

import frappe
from lms.lms.test_helpers import BaseTestUtils

from sopho_lms import privacy, privacy_requests
from sopho_lms.tests.network import NoNetwork
from sopho_lms.tests.test_cross_site import call, drop_session, make_session
from sopho_lms.tests.test_public import without_exc_id


class TestPrivacyRequests(NoNetwork, BaseTestUtils):
	def setUp(self):
		super().setUp()
		self.key = frappe.generate_hash(length=8)
		self.learner = self._create_user(f"sopho-req-{self.key}@example.com", f"Zeb{self.key}", "Q", ["LMS Student"]).name
		self.owner = self._create_user(f"sopho-own-{self.key}@example.com", "Owner", "O", ["Moderator"]).name

	def test_frappe_s_self_service_requests_are_never_made(self):
		for doc in (
			{"doctype": "Personal Data Deletion Request", "email": self.learner},
			{"doctype": "Personal Data Download Request", "user": self.learner},
		):
			with self.assertRaises(privacy_requests.RequestRefused):
				frappe.get_doc(doc).insert(ignore_permissions=True)
		self.assertEqual(privacy_requests.check(), [])

	def test_frappe_s_pages_and_forms_lead_to_the_company_s_page(self):
		for path in ("/request-for-account-deletion", "/request-for-account-deletion/new", "/request-data", "/request-data/new"):
			answer = call("GET", path, None, query={"new": "1"}, headers={"Accept": "text/html"})
			self.assertEqual((answer["status"], answer["headers"].get("Location")), (302, privacy_requests.PAGE), path)
		# The web form's own method: nothing made, whoever sends it.
		before = frappe.db.count("Personal Data Deletion Request")
		answer = call(
			"POST",
			"/api/method/frappe.website.doctype.web_form.web_form.accept",
			None,
			data={"web_form": "request-to-delete-data", "data": json.dumps({"doctype": "Personal Data Deletion Request", "email": "x@example.com"})},
		)
		self.assertNotEqual(answer["status"], 200, answer["body"][:300])
		self.assertEqual(frappe.db.count("Personal Data Deletion Request"), before)

	def test_a_guest_learns_no_account_from_frappe_s_forms(self):
		self.assertEqual(privacy_requests.published_forms(), [])
		# Administrator: an account the requests' own connections see without a commit.
		admin_email = frappe.db.get_value("User", "Administrator", "email")
		for form, field, existing in (("request-data", "user", "Administrator"), ("request-to-delete-data", "email", admin_email)):
			answers = [
				call(
					"POST",
					"/api/method/frappe.website.doctype.web_form.web_form.accept",
					None,
					data={"web_form": form, "data": json.dumps({field: address})},
				)
				for address in (existing, f"nobody-{self.key}@example.com")
			]
			self.assertEqual(answers[0]["status"], answers[1]["status"], form)
			self.assertEqual(*[without_exc_id(a["body"]) for a in answers], form)
			self.assertNotEqual(answers[0]["status"], 200, form)
		# Published again (a Frappe update's sync): check() says so, apply() takes it back.
		frappe.db.set_value("Web Form", "request-data", "published", 1)
		self.assertTrue(any("request-data" in p for p in privacy_requests.check()))
		privacy_requests.apply()
		self.assertEqual(privacy_requests.published_forms(), [])

	def test_the_company_s_contact_is_an_address_and_a_web_page_only(self):
		with patch("frappe.db.get_value", return_value={"contact_us_email": "hr@example.com", "contact_us_url": "https://example.com/contact"}):
			self.assertEqual(privacy_requests.company_contact(), {"email": "hr@example.com", "url": "https://example.com/contact"})
		for url in ("javascript:alert(1)", "https://", "//example.com", "https://exa mple.com"):
			with patch("frappe.db.get_value", return_value={"contact_us_email": "not an address", "contact_us_url": url}):
				self.assertEqual(privacy_requests.company_contact(), {"email": "", "url": ""}, url)

	def test_the_page_asks_a_guest_to_sign_in_and_a_user_for_the_request(self):
		answer = call("GET", privacy_requests.PAGE, None, headers={"Accept": "text/html"})
		self.assertEqual(answer["status"], 200)
		self.assertIn('data-sopho="sign-in"', answer["body"])
		self.assertNotIn('data-sopho="privacy-request"', answer["body"])
		sid = make_session("Administrator")
		try:
			answer = call("GET", privacy_requests.PAGE, None, sid=sid, headers={"Accept": "text/html"})
			self.assertEqual(answer["status"], 200)
			self.assertTrue('data-sopho="privacy-request"' in answer["body"] or 'data-sopho="no-recipient"' in answer["body"])
		finally:
			drop_session(sid)

	def test_a_request_is_mailed_to_the_company_s_moderators_and_nothing_is_done(self):
		sub = privacy.ensure_subject(self.learner)
		frappe.set_user(self.learner)
		try:
			with patch.object(frappe, "sendmail") as sendmail:
				self.assertEqual(privacy_requests.send("deletion", "<b>please</b> delete me"), {"status": "sent"})
		finally:
			frappe.set_user("Administrator")
		sendmail.assert_called_once()
		sent = sendmail.call_args.kwargs
		self.assertIn(self.owner, sent["recipients"])
		self.assertNotIn(self.learner, sent["recipients"])
		for part in (self.learner, sub, "the deletion of my account and data", "&lt;b&gt;please&lt;/b&gt;"):
			self.assertIn(part, sent["message"])
		self.assertNotIn("<b>please</b>", sent["message"])
		self.assertEqual(sent["reply_to"], self.learner)
		# Nothing done: the user is there, enabled, unrestricted.
		self.assertEqual(frappe.db.get_value("User", self.learner, "enabled"), 1)
		self.assertFalse(frappe.db.get_value(privacy.SUBJECT, sub, "restricted"))
		# A Moderator who asks is not sent their own request.
		self.assertNotIn(self.owner, privacy_requests.recipients(self.owner))

	def test_a_request_needs_a_user_a_kind_and_someone_to_send_it_to(self):
		frappe.set_user("Guest")
		try:
			with self.assertRaises(frappe.PermissionError):
				privacy_requests.send("copy")
		finally:
			frappe.set_user("Administrator")
		frappe.set_user(self.learner)
		try:
			with self.assertRaises(frappe.ValidationError):
				privacy_requests.send("anything")
			with self.assertRaises(frappe.ValidationError):
				privacy_requests.send("copy", "x" * (privacy_requests.MESSAGE_LIMIT + 1))
			with patch.object(privacy_requests, "recipients", return_value=[]), patch.object(frappe, "sendmail") as sendmail:
				self.assertEqual(privacy_requests.send("copy"), {"status": "noRecipient"})
			sendmail.assert_not_called()
		finally:
			frappe.set_user("Administrator")
		# Five a day per user (the rate limit counts by user, not by IP: a school's NAT).
		layer, values = privacy_requests.send, {}
		while layer is not None and "user_based" not in values:
			try:
				values = inspect.getclosurevars(layer).nonlocals
			except TypeError:
				values = {}
			layer = getattr(layer, "__wrapped__", None)
		self.assertEqual((values.get("limit"), values.get("ip_based"), values.get("user_based")), (5, False, True))

	def test_an_older_mail_s_confirmation_link_confirms_nothing(self):
		self.assertEqual(frappe.override_whitelisted_method(privacy_requests.FRAPPE_CONFIRM), "sopho_lms.privacy_requests.confirm_deletion")
		answer = call(
			"GET",
			f"/api/method/{privacy_requests.FRAPPE_CONFIRM}",
			None,
			query={"email": "x@example.com", "name": "x", "host_name": "x"},
			headers={"Accept": "text/html"},
		)
		self.assertEqual(answer["status"], 410, answer["body"][:300])
		self.assertRegex(answer["body"], rf"""href=["']{privacy_requests.PAGE}["']""")

	def test_check_reports_the_switches_and_a_waiting_request(self):
		self.assertEqual(privacy_requests.apply(), [])
		self.assertEqual(privacy_requests.check(), [])
		with patch.dict(privacy_requests.WEBSITE_SETTINGS, {"no_such_switch": 0}):
			self.assertIn("privacy requests: Website Settings.no_such_switch is gone -- look for the switch anew", privacy_requests.check())
		frappe.db.set_single_value("Website Settings", "show_account_deletion_link", 1)
		frappe.db.sql(
			"insert into `tabPersonal Data Deletion Request` (name, email, status, creation, modified) values (%s, %s, 'Pending Approval', now(), now())",
			(f"x-{self.key}", self.learner),
		)
		problems = privacy_requests.check()
		self.assertIn("privacy requests: Website Settings.show_account_deletion_link is not 0", problems)
		self.assertTrue(any("1 Personal Data Deletion Request(s)" in p for p in problems), problems)
		privacy_requests.apply()
		self.assertEqual(frappe.db.get_single_value("Website Settings", "show_account_deletion_link"), 0)
