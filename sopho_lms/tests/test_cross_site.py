# SPDX-FileCopyrightText: 2026 Egor Surov
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Requests another site makes the visitor's browser send (cross_site.py), through Frappe's WSGI
application: every entrance of a method call, the sign-in, writes to pages, the connector's
paths and the answer's cookies."""

import re
import threading
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from sopho_lms import cross_site, ip_limits
from sopho_lms.tests.network import NoNetwork

PROBE = f"{__name__}.probe"
# What /lms allows beyond /sopho. Whole hosts over https, written out: a wildcard or a scheme alone here is a wider
# policy. eval is for LMS's tab of a person's roles.
LMS_SCRIPTS = ("'unsafe-eval'", "https://www.youtube.com", "https://player.vimeo.com")
# The policy of an uploaded file, and of audio and video. Written out: any other directive or sandbox flag is a
# wider policy, allow-scripts beside allow-same-origin above all.
FILE_POLICY = "sandbox; default-src 'none'; base-uri 'none'"
MEDIA_POLICY = "sandbox allow-same-origin; default-src 'none'; media-src 'self'; base-uri 'none'"
# The test client's address, as Frappe reads it (the first X-Forwarded-For element).
CLIENT_IP = "192.0.2.10"


@frappe.whitelist(allow_guest=True)
def probe():
	return "ran"


# A link the visitor follows in the browser's own window (a mail's link, a redirect).
NAVIGATION = {"Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document"}


def call(
	method: str, path: str, fetch_site: str | None, data=None, query=None, sid: str | None = None, headers=None
) -> dict:
	"""One request through frappe.app.application in its own thread (its own frappe.local and
	database connection)."""
	from frappe.utils import get_test_client

	site = frappe.local.site
	answer = {}

	def run():
		sent = {"X-Frappe-Site-Name": site, "X-Forwarded-For": CLIENT_IP, "Accept": "application/json", **(headers or {})}
		if fetch_site is not None:
			sent["Sec-Fetch-Site"] = fetch_site
		if sid:
			sent["Cookie"] = f"sid={sid}"
		response = get_test_client(use_cookies=False).open(
			path, method=method, data=data, query_string=query, headers=sent
		)
		try:
			body = response.get_data(as_text=True)
			answer.update(
				status=response.status_code,
				cookies=response.headers.getlist("Set-Cookie"),
				body=body,
				headers=response.headers,
			)
		finally:
			response.close()

	# A daemon: a request stuck past the timeout does not hold the test process at its exit.
	thread = threading.Thread(target=run, daemon=True)
	thread.start()
	thread.join(timeout=120)
	assert not thread.is_alive(), f"{method} {path} did not answer"
	return answer


def make_session(user: str = "Administrator") -> str:
	"""A signed-in session of the user in Frappe's session cache: its sid."""
	from frappe.sessions import get_expiry_period, hash_sid
	from frappe.utils import now

	sid = frappe.generate_hash()
	frappe.cache.hset(
		"session",
		hash_sid(sid),
		frappe._dict(
			user=user,
			session_expiry=get_expiry_period(),
			last_updated=now(),
			creation=now(),
			full_name=user,
			user_type="System User",
			csrf_token=frappe.generate_hash(),
		),
	)
	return sid


def drop_session(sid: str):
	from frappe.sessions import hash_sid

	frappe.cache.hdel("session", hash_sid(sid))


class TestCrossSite(NoNetwork, IntegrationTestCase):
	def tearDown(self):
		frappe.cache.hdel("login_failed_count", CLIENT_IP)
		frappe.cache.hdel("login_failed_time", CLIENT_IP)
		super().tearDown()

	def test_response_policy_preserves_existing_limits(self):
		from werkzeug.test import Client
		from werkzeug.wrappers import Request, Response

		from sopho_lms.response_policy import protect

		@Request.application
		def application(request):
			response = Response("sample", mimetype=request.args["type"])
			response.headers["Content-Security-Policy"] = "default-src 'none'"
			protect(response, request)
			return response

		client = Client(application)
		runner = "https://runner.example"
		lms = [*LMS_SCRIPTS, runner]
		with patch("sopho_lms.response_policy.runner_scripts", return_value=[runner]):
			for path, scripts in (("/lms", lms), ("/lms/courses/a/learn/1-1", lms), ("/sopho/course", ())):
				headers = client.get(path + "?type=text/html").headers
				policies = headers.getlist("Content-Security-Policy")
				self.assertEqual(policies[0], "default-src 'none'")
				self.assert_page_policy(policies[1], scripts)
			for path, mimetype in (("/", "text/html"), ("/lmsx", "text/html"), ("/lms", "application/json")):
				headers = client.get(path, query_string={"type": mimetype}).headers
				self.assertEqual(headers.getlist("Content-Security-Policy"), ["default-src 'none'"], path)
		for prefix in ("/files/", "/private/files/"):
			response = client.get(prefix + "sample", query_string={"type": "image/svg+xml"})
			self.assertEqual(response.mimetype, "image/svg+xml")
			headers = response.headers
			self.assertTrue(headers["Content-Disposition"].startswith("attachment"))
			self.assertEqual(headers.getlist("Content-Security-Policy")[1], FILE_POLICY)
			self.assertNotIn("Content-Disposition", client.get(prefix + "sample", query_string={"type": "image/png"}).headers)

	def file_answer(self, path, status=200, mimetype=None, disposition=None):
		"""The headers protect puts on an answer of this status and type; no type: an answer without Content-Type.
		disposition: the Content-Disposition the answer already has."""
		from werkzeug.test import EnvironBuilder
		from werkzeug.wrappers import Response

		from sopho_lms.response_policy import protect

		response = Response(b"sample", status=status, mimetype=mimetype)
		if mimetype is None:
			del response.headers["Content-Type"]
		if disposition:
			response.headers["Content-Disposition"] = disposition
		protect(response, EnvironBuilder(path=path).get_request())
		self.assertEqual(response.headers["X-Content-Type-Options"], "nosniff")
		return response.headers

	def test_only_a_file_that_was_delivered_is_made_a_download(self):
		for prefix in ("/files/", "/private/files/"):
			for mimetype in ("text/html", "application/xhtml+xml", "image/svg+xml", "application/xml", "text/xml"):
				for status in (200, 206, 299, 302, 304, 403, 404, 416, 500):
					# The framework's answer for a file says inline, its 304 included.
					for upstream in (None, "inline; filename=sample"):
						with self.subTest(prefix=prefix, mimetype=mimetype, status=status, upstream=upstream):
							headers = self.file_answer(prefix + "sample", status, mimetype, upstream)
							if 200 <= status < 300 or status == 304:
								self.assertTrue(headers["Content-Disposition"].startswith("attachment"))
							else:
								self.assertEqual(headers.get("Content-Disposition"), upstream)
							self.assertEqual(headers.getlist("Content-Security-Policy"), [FILE_POLICY])

	def test_audio_and_video_keep_their_origin_and_nothing_runs_a_script(self):
		media = ("audio/wav", "audio/x-wav", "audio/mpeg", "audio/webm", "video/webm", "video/mp4", "video/ogg")
		other = ("text/html", "image/svg+xml", "image/png", "application/pdf", "application/ogg", "text/plain", None)
		for prefix in ("/files/", "/private/files/"):
			for status in (200, 206, 304, 403, 404, 416):
				for mimetype in (*media, *other):
					with self.subTest(prefix=prefix, mimetype=mimetype, status=status):
						headers = self.file_answer(prefix + "sample", status, mimetype)
						policies = headers.getlist("Content-Security-Policy")
						self.assertEqual(policies, [MEDIA_POLICY if mimetype in media else FILE_POLICY])
						# A page of the site's own origin that ran a script could call the site as the visitor.
						self.assertNotIn("allow-scripts", " ".join(policies))

	def test_a_refused_and_a_missing_file_answer_with_a_page_that_is_shown(self):
		name = frappe.generate_hash()
		for path, status, text in (
			(f"/private/files/{name}.html", 403, "permission to access this file"),
			(f"/files/{name}.html", 404, "Page not found"),
		):
			with self.subTest(path=path):
				answer = call("GET", path, "same-origin", headers={**NAVIGATION, "Accept": "text/html"})
				self.assertEqual(answer["status"], status)
				self.assertTrue(answer["headers"]["Content-Type"].startswith("text/html"))
				self.assertNotIn("Content-Disposition", answer["headers"])
				self.assertIn(FILE_POLICY, answer["headers"].getlist("Content-Security-Policy"))
				# The words are in what the page shows: neither policy lets a script write them.
				# The text alone: no comment, no head or script, no tag with its attributes.
				hidden = r"(?is)<!--.*?-->|<(head|title|script|style|template)\b.*?</\1>|<[^>]*>"
				self.assertIn(text, " ".join(re.sub(hidden, " ", answer["body"]).split()))

	def test_only_a_well_formed_code_runner_is_a_script_source(self):
		from sopho_lms.response_policy import runner_scripts

		for url, scripts in (
			("https://runner.example", ["https://runner.example"]),
			("https://Runner.example:8443/path?x=1", ["https://runner.example:8443"]),
			(" https://runner.example/ ", ["https://runner.example"]),
			("https://runner.example./", ["https://runner.example."]),
			("https://runner.example.:8443/path", ["https://runner.example.:8443"]),
			(None, []),
			("", []),
			("http://runner.example", []),
			("//runner.example", []),
			("https:", []),
			("https://", []),
			("https://*.example", []),
			("https://*", []),
			("https://user@runner.example", []),
			("https://runner.example;object-src", []),
			("https://runner.example, x", []),
			("https://runner.example 'unsafe-eval'", []),
			("https://[::1", []),
		):
			with self.subTest(url=url), patch("frappe.get_cached_value", return_value=url):
				self.assertEqual(runner_scripts(), scripts)
		with patch("frappe.get_cached_value", side_effect=frappe.db.OperationalError):
			self.assertEqual(runner_scripts(), [])
			with patch("frappe.logger", side_effect=OSError) as logger:
				self.assertEqual(runner_scripts(), [])
			logger.assert_called_once_with("sopho_lms")

	def test_the_sites_code_runner_is_a_script_source_of_lms(self):
		from sopho_lms.response_policy import runner_scripts

		before = frappe.db.get_single_value("LMS Settings", "livecode_url")
		self.addCleanup(frappe.db.set_single_value, "LMS Settings", "livecode_url", before)
		# Read as LMS reads it: a new address holds from the next page on.
		for url, scripts in (("https://runner.example/x", ["https://runner.example"]), ("", [])):
			frappe.db.set_single_value("LMS Settings", "livecode_url", url)
			self.assertEqual(runner_scripts(), scripts)

	def assert_page_policy(self, policy, scripts=()):
		self.assertEqual(
			set(policy.split("; ")),
			{
				" ".join(["script-src 'self' 'unsafe-inline'", *scripts]),
				"script-src-attr 'none'",
				"base-uri 'self'",
				"object-src 'none'",
				"frame-ancestors 'self'",
			},
		)

	def test_page_headers(self):
		answer = call("GET", "/sopho/source", "same-origin", headers={**NAVIGATION, "Accept": "text/html"})
		self.assertEqual(answer["status"], 200)
		headers = answer["headers"]
		self.assertTrue(headers["Content-Type"].startswith("text/html"))
		self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
		self.assert_page_policy(headers.getlist("Content-Security-Policy")[-1])
		with patch("sopho_lms.response_policy.runner_scripts", return_value=["https://runner.example"]):
			answer = call("GET", "/lms", "same-origin", headers={**NAVIGATION, "Accept": "text/html"})
		self.assertEqual(answer["status"], 200)
		self.assert_page_policy(
			answer["headers"].getlist("Content-Security-Policy")[-1], [*LMS_SCRIPTS, "https://runner.example"]
		)

	def test_a_method_is_called_only_from_the_sites_own_pages_or_without_the_header(self):
		for site in ("cross-site", "same-site", "Cross-Site"):
			answer = call("GET", f"/api/method/{PROBE}", site)
			self.assertEqual(answer["status"], 403, (site, answer))
			self.assertNotIn("ran", answer["body"])
			self.assertEqual(answer["cookies"], [], site)
		for site in ("same-origin", "none", None):
			answer = call("GET", f"/api/method/{PROBE}", site)
			self.assertEqual(answer["status"], 200, (site, answer))
			self.assertIn("ran", answer["body"])

	def test_every_entrance_of_a_method_call_is_checked(self):
		for method, path, data, query in (
			("GET", f"/api/v1/method/{PROBE}", None, None),
			("GET", f"/api/v2/method/{PROBE}", None, None),
			# A trailing slash, which Frappe's API map lets past (strict_slashes off).
			("GET", f"/api/method/{PROBE}/", None, None),
			("GET", f"/api/v2/method/{PROBE}/", None, None),
			("POST", f"/api/method/{PROBE}", {"x": "1"}, None),
			("GET", "/sopho/results", None, {"cmd": PROBE}),
			("GET", "/", None, {"cmd": PROBE}),
			("POST", "/lti/dl-return", {"cmd": PROBE}, None),
			("GET", "/api/resource/User", None, None),
			("GET", "/api/v2/document/User", None, None),
		):
			with patch.object(cross_site, "exempt_paths", lambda: frozenset({"/lti/dl-return"})):
				answer = call(method, path, "cross-site", data=data, query=query)
			self.assertEqual(answer["status"], 403, (method, path, answer))
			self.assertNotIn("ran", answer["body"])
		# By the same entrances from the site's own page, the method runs.
		answer = call("GET", "/", "same-origin", query={"cmd": PROBE})
		self.assertIn("ran", answer["body"])

	def test_a_refusal_sets_no_cookie_over_the_visitors_session(self):
		"""A top-level navigation from another site carries the Lax sid: Frappe resumes the session
		and queues its cookie before the refusal; the answer sets and deletes none."""
		sid = make_session()
		try:
			for method, path in (("GET", f"/api/method/{PROBE}"), ("GET", "/api/method/frappe.auth.get_logged_user")):
				answer = call(method, path, "same-site", sid=sid)
				self.assertEqual(answer["status"], 403, answer)
				self.assertEqual(answer["cookies"], [], path)
			# From the site's own page the same session answers.
			answer = call("GET", "/api/method/frappe.auth.get_logged_user", "same-origin", sid=sid)
			self.assertIn("Administrator", answer["body"])
		finally:
			drop_session(sid)

	def test_the_ping_and_the_mails_links_are_reached_from_another_site(self):
		for path in ("/api/method/frappe.ping", "/api/method/ping", "/api/v2/method/ping"):
			# Also with a trailing slash, which Frappe's API map lets past: the same name.
			for form in (path, f"{path}/", path.replace("/api/method/", "/api/v1/method/")):
				self.assertEqual(call("GET", form, "cross-site")["status"], 200, form)
		self.assertEqual(call("GET", "/api/v2/method/frappe.ping/", "cross-site")["status"], 200)
		with patch.dict(frappe.local.conf, {cross_site.METHODS_CONFIG: [PROBE]}):
			self.assertIn(PROBE, cross_site.cross_site_methods())
			self.assertTrue(cross_site.reachable_cross_site(PROBE))
		self.assertNotIn(PROBE, cross_site.cross_site_methods())
		# A listed name that an app's override puts another method behind is not reachable.
		with patch.object(frappe, "override_whitelisted_method", lambda name: PROBE):
			self.assertFalse(cross_site.reachable_cross_site("frappe.ping"))
		self.assertTrue(cross_site.reachable_cross_site("frappe.ping"))
		self.assertFalse(cross_site.reachable_cross_site(None))

	def test_site_config_values_the_rules_leave_out_are_reported(self):
		self.assertEqual(cross_site.check(), [])
		with patch.dict(frappe.local.conf, {cross_site.METHODS_CONFIG: "frappe.ping", cross_site.PATHS_CONFIG: ["/ok", "/api/x"]}):
			self.assertEqual(len(cross_site.check()), 1)
			# The connector's paths: counted with the connector's problems (the readiness card).
			self.assertEqual(len(cross_site.paths_problems()), 1)
		for value, count in (("/lti/auth", 1), (["/lti/auth", 3, "/api/x"], 2), (["/lti/auth"], 0), (None, 0)):
			with patch.dict(frappe.local.conf, {cross_site.PATHS_CONFIG: value}):
				self.assertEqual(len(cross_site.paths_problems()), count, value)

	def test_a_page_is_written_from_another_site_only_on_the_connectors_paths(self):
		# QUERY: the framework 16.68 takes it as safe (no CSRF check) and it carries a body -- a write here.
		for method in ("POST", "PUT", "PATCH", "DELETE", "QUERY"):
			answer = call(method, "/sopho/results", "cross-site", data={"x": "1"})
			self.assertEqual(answer["status"], 403, (method, answer))
			self.assertEqual(answer["cookies"], [])
		with patch.object(cross_site, "exempt_paths", lambda: frozenset({"/sopho/results"})):
			self.assertNotEqual(call("POST", "/sopho/results", "cross-site", data={"x": "1"})["status"], 403)
		# A page read from another site: a link, as ever.
		self.assertNotEqual(call("GET", "/sopho/results", "cross-site")["status"], 403)

	def test_no_sign_in_from_another_site(self):
		credentials = {"usr": f"nobody-{frappe.generate_hash(length=8)}@example.com", "pwd": "wrong"}
		for method, path, data, query in (
			("POST", "/api/method/login", credentials, None),
			("GET", "/api/method/login", None, credentials),
			("POST", "/", {**credentials, "cmd": "login"}, None),
		):
			answer = call(method, path, "same-site", data=data, query=query)
			self.assertEqual(answer["status"], 403, (method, path, answer))
			self.assertEqual(answer["cookies"], [])
		# Refused before the credentials are read: no failed attempt counted for the client's IP.
		self.assertFalse(frappe.cache.hget("login_failed_count", CLIENT_IP))
		# From the site's own page the credentials are checked.
		self.assertEqual(call("POST", "/api/method/login", "same-origin", data=credentials)["status"], 401)

	def test_the_connectors_paths_are_pages_paths(self):
		paths = ["/lti/dl-return", "/api/method/x", "lti/auth", "/", 3, "/lti/auth", "/x?y=1", "//evil.example/x"]
		with patch.dict(frappe.local.conf, {cross_site.PATHS_CONFIG: paths}):
			self.assertEqual(cross_site.exempt_paths(), frozenset({"/lti/dl-return", "/lti/auth"}))
		for value in (None, "/lti/auth", {"/lti/auth": 1}):
			with patch.dict(frappe.local.conf, {cross_site.PATHS_CONFIG: value}):
				self.assertEqual(cross_site.exempt_paths(), frozenset(), value)

	def test_a_paths_hook_of_interface_2_is_not_read(self):
		"""Only the site config key counts: the hook an older connector declares lets nothing through."""
		with patch.dict(frappe.local.conf, {cross_site.PATHS_CONFIG: None}), self.patch_hooks({"sopho_lms_cross_site_paths": ["/lti/auth"]}):
			self.assertEqual(cross_site.exempt_paths(), frozenset())

	def assert_confirmation_page(self, answer, url: str):
		import html

		# Still a refusal: 403, with the page as its body.
		self.assertEqual(answer["status"], 403, answer)
		self.assertEqual(answer["cookies"], [])
		self.assertNotIn("ran", answer["body"])
		self.assertIn(f"data-href='{html.escape(url, quote=True)}'", answer["body"])
		headers = answer["headers"]
		self.assertTrue(headers["Content-Type"].startswith("text/html"))
		self.assertEqual(headers["X-Frame-Options"], "DENY")
		self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])
		self.assertIn("default-src 'none'", headers["Content-Security-Policy"])
		self.assertEqual(headers["Cache-Control"], "no-store")
		self.assertEqual(headers["Referrer-Policy"], "no-referrer")
		self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
		policy = headers["Content-Security-Policy"]
		for directive in ("base-uri 'none'", "form-action 'none'", f"script-src 'sha256-{cross_site._SCRIPT_HASH}'"):
			self.assertIn(directive, policy)
		# The hash is the page's script's: a browser runs it.
		import base64
		import hashlib
		import re

		scripts = re.findall(r"<script>(.*?)</script>", answer["body"], re.S)
		self.assertEqual(len(scripts), 1)
		self.assertEqual(base64.b64encode(hashlib.sha256(scripts[0].encode()).digest()).decode(), cross_site._SCRIPT_HASH)

	def test_a_link_from_another_site_gets_a_page_that_continues_on_a_click(self):
		"""A mail's link opened from a web mail: not run, not refused -- a page of the site whose link
		(the same URL) runs it from the site's own page. (PROBE stands for a mail's method here.)"""
		with patch.dict(cross_site.CONFIRMABLE_METHODS, {PROBE: "run the probe"}):
			self.check_the_page_and_the_click()

	def check_the_page_and_the_click(self):
		sid = make_session()
		try:
			for site in ("cross-site", "same-site"):
				for method in ("GET", "HEAD"):
					answer = call(method, f"/api/method/{PROBE}", site, query={"value": "a&b'<"}, sid=sid, headers=NAVIGATION)
					if method == "GET":
						self.assert_confirmation_page(answer, f"/api/method/{PROBE}?value=a%26b'%3C")
						self.assertIn("run the probe", answer["body"])
					else:
						self.assertEqual((answer["status"], answer["cookies"], answer["body"]), (403, [], ""), answer)
			# By every entrance that names a method: ?cmd= on a page's path, the other API versions.
			for path, query in (("/sopho/results", {"cmd": PROBE}), (f"/api/v2/method/{PROBE}", None)):
				answer = call("GET", path, "cross-site", query=query, sid=sid, headers=NAVIGATION)
				self.assert_confirmation_page(answer, path + (f"?cmd={PROBE}" if query else ""))
			# An API route that names no method: the plain refusal (no mail links one).
			answer = call("GET", "/api/resource/User", "cross-site", sid=sid, headers=NAVIGATION)
			self.assertEqual((answer["status"], answer["cookies"]), (403, []), answer)
			self.assertNotIn("data-href", answer["body"])
		finally:
			drop_session(sid)
		# What is not a top-level navigation is refused as before: a frame, a fetch, an image, a form's POST.
		for method, headers in (
			("GET", {"Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "iframe"}),
			("GET", {"Sec-Fetch-Mode": "cors", "Sec-Fetch-Dest": "empty"}),
			("GET", {"Sec-Fetch-Mode": "no-cors", "Sec-Fetch-Dest": "image"}),
			("GET", {"Sec-Fetch-Mode": "navigate"}),
			("POST", NAVIGATION),
		):
			answer = call(method, f"/api/method/{PROBE}", "cross-site", data={"x": "1"} if method == "POST" else None, headers=headers)
			self.assertEqual(answer["status"], 403, (method, headers, answer))
			self.assertEqual(answer["cookies"], [])
			self.assertNotIn("ran", answer["body"])
		# The click: the page's link from the site's own page runs the method.
		self.assertIn("ran", call("GET", f"/api/method/{PROBE}", "same-origin", headers={**NAVIGATION, "Sec-Fetch-User": "?1"})["body"])
		# The sign-in is refused before the page, in before_login: no page, no link with the credentials.
		credentials = {"usr": f"nobody-{frappe.generate_hash(length=8)}@example.com", "pwd": "wrong"}
		for site, path, query in (
			("cross-site", "/api/method/login", credentials),
			("same-site", "/sopho/results", {**credentials, "cmd": "login"}),
		):
			answer = call("GET", path, site, query=query, headers=NAVIGATION)
			self.assertEqual((answer["status"], answer["cookies"]), (403, []), answer)
			self.assertNotIn("data-href", answer["body"])
			self.assertNotIn("wrong", answer["body"])
		self.assertTrue(cross_site.signs_in("login"))

	def test_a_link_to_a_method_no_mail_links_gets_no_page(self):
		"""Only a mail's link gets the page: any other method -- a GET-answering method that commits by
		itself or acts outside the database -- is refused from another site, page or not, by every
		entrance that names a method."""
		sid = make_session()
		try:
			for path, query in (
				(f"/api/method/{PROBE}", None),
				("/sopho/results", {"cmd": PROBE}),
				(f"/api/v2/method/{PROBE}", None),
				("/api/method/frappe.workflow.doctype.workflow_action.workflow_action.confirm_action", None),
				("/api/method/frappe.integrations.doctype.ldap_settings.ldap_settings.login", {"usr": "x", "pwd": "x"}),
			):
				for site in ("cross-site", "same-site"):
					answer = call("GET", path, site, query=query, sid=sid, headers=NAVIGATION)
					self.assertEqual((answer["status"], answer["cookies"]), (403, []), (path, answer))
					self.assertNotIn("data-href", answer["body"])
					self.assertNotIn("ran", answer["body"])
		finally:
			drop_session(sid)

	def test_a_mails_link_whose_path_the_browser_would_turn_into_another_gets_no_page(self):
		"""A dot segment or a tail after the method's name (sent encoded, handed over decoded): the
		page's link, normalized by the browser, would call another method -- the plain 403."""
		method = "frappe.utils.print_format.download_pdf"
		for path in (
			f"/api/method/{method}/%2e%2e%2flogin",
			f"/api/method/{method}/x",
			f"/api/v1/method/{method}/%2e%2e/%2e%2e/method/login",
			# The method's own name with a trailing slash (v1, v2): read as the name, but the link is not
			# the method's own path.
			f"/api/method/{method}/",
			f"/api/v2/method/{method}/",
		):
			answer = call("GET", path, "cross-site", query={"usr": "x", "pwd": "x"}, headers=NAVIGATION)
			self.assertEqual((answer["status"], answer["cookies"]), (403, []), (path, answer))
			self.assertNotIn("data-href", answer["body"])
		for path in ("/sopho/%2e%2e/results", "/sopho/./results"):
			answer = call("GET", path, "cross-site", query={"cmd": method}, headers=NAVIGATION)
			self.assertEqual((answer["status"], answer["cookies"]), (403, []), (path, answer))
			self.assertNotIn("data-href", answer["body"])

	def test_only_a_mails_own_method_is_confirmable(self):
		for method in cross_site.CONFIRMABLE_METHODS:
			self.assertTrue(cross_site.confirmable(method), method)
		for method in (PROBE, None, "", "frappe.www.login.login_via_key", "frappe.integrations.doctype.ldap_settings.ldap_settings.login"):
			self.assertIsNone(cross_site.confirmable(method), method)
		self.assertTrue(cross_site.signs_in("frappe.integrations.doctype.ldap_settings.ldap_settings.login"))
		# Another method behind a mail's name: not that mail's link any more.
		with patch.object(frappe, "override_whitelisted_method", return_value="some.app.other"):
			self.assertIsNone(cross_site.confirmable("frappe.utils.print_format.download_pdf"))

	def test_a_sign_in_return_from_another_site_gets_no_page(self):
		"""A social sign-in's return and the e-mailed sign-in link sign in as whoever the link is for:
		from another site, the plain 403, page or no page."""
		for method in (
			"frappe.www.login.login_via_key",
			"frappe.integrations.oauth2_logins.login_via_google",
			"frappe.www.login.login_via_token",
		):
			self.assertTrue(cross_site.signs_in(method), method)
			answer = call("GET", f"/api/method/{method}", "cross-site", query={"key": "x", "code": "x", "state": "x"}, headers=NAVIGATION)
			self.assertEqual((answer["status"], answer["cookies"]), (403, []), answer)
			self.assertNotIn("data-href", answer["body"])
		# ip_limits' stand-in for the e-mailed link is the same sign-in.
		self.assertTrue(cross_site.signs_in(ip_limits.overrides()["frappe.www.login.login_via_key"]))
		for method in (PROBE, "frappe.core.api.user_invitation.accept_invitation", None, ""):
			self.assertFalse(cross_site.signs_in(method), method)
		# Every name an ip_limits override serves counts, an alias of a sign-in too.
		with patch.object(ip_limits, "overrides", return_value={"some.alias": "x.stand_in", PROBE: "x.stand_in"}):
			self.assertFalse(cross_site.signs_in("x.stand_in"))
		for served in (
			{PROBE: "x.stand_in", "frappe.www.login.login_via_x": "x.stand_in"},
			{"frappe.www.login.login_via_x": "x.stand_in", PROBE: "x.stand_in"},
		):
			with patch.object(ip_limits, "overrides", return_value=served):
				self.assertTrue(cross_site.signs_in("x.stand_in"), served)

	def test_a_listed_method_that_cannot_be_reached_or_signs_in_is_reported(self):
		with patch.dict(frappe.local.conf, {cross_site.METHODS_CONFIG: ["frappe.www.login.login_via_key", PROBE]}):
			problems = cross_site.check()
		# login_via_key: ip_limits runs another method for it (unlisted) and it signs in; PROBE: fine.
		self.assertEqual(len(problems), 2, problems)
		self.assertTrue(any("signs in" in problem for problem in problems))
		self.assertTrue(any("unreachable" in problem for problem in problems))

	def test_the_pages_script_enables_the_link_only_after_a_second_visible_and_focused(self):
		"""The page's own script, run by node against a stand-in document: hidden, unfocused or
		interrupted, the link has no href."""
		import json
		import shutil
		import subprocess

		node = shutil.which("node")
		if not node:
			self.skipTest("no node on this bench")
		harness = """
const script = process.argv[1];
let now = 0, timers = [], nextId = 1;
const attrs = {'data-href': '/x', 'aria-disabled': 'true'};
const a = {getAttribute: n => (n in attrs ? attrs[n] : null), setAttribute: (n, v) => { attrs[n] = String(v); },
  removeAttribute: n => { delete attrs[n]; }};
let noteRemoved = false;
const note = {parentNode: {removeChild: x => { noteRemoved = (x === note); }}};
const listeners = {};
const on = (n, f) => { (listeners[n] = listeners[n] || []).push(f); };
const fire = n => (listeners[n] || []).slice().forEach(f => f());
const state = {visible: true, focus: true};
global.document = {getElementById: id => (id === 'go' ? a : id === 'blocked' ? note : null), hasFocus: () => state.focus,
  get visibilityState() { return state.visible ? 'visible' : 'hidden'; },
  addEventListener: (n, f) => on('doc:' + n, f), removeEventListener: () => {}};
global.window = {addEventListener: (n, f) => on('win:' + n, f)};
global.setTimeout = (f, ms) => { const id = nextId++; timers.push({id, at: now + ms, f}); return id; };
global.clearTimeout = id => { timers = timers.filter(t => t.id !== id); };
const advance = ms => { const end = now + ms; for (;;) { timers.sort((x, y) => x.at - y.at);
  const t = timers[0]; if (!t || t.at > end) break; timers.shift(); now = t.at; t.f(); } now = end; };
const href = () => ('href' in attrs ? attrs.href : null);
const out = {};
// Shown unfocused (a window in front): no link however long.
state.focus = false; eval(script); out.noteRemoved = noteRemoved; advance(5000); out.unfocused = href();
// Focus comes: a whole second later, the link.
state.focus = true; fire('win:focus'); advance(999); out.before = href(); advance(1); out.after = href();
// Blur drops it at once; focus again: a new whole second.
state.focus = false; fire('win:blur'); out.blurred = href();
state.focus = true; fire('win:focus'); advance(500);
state.visible = false; fire('doc:visibilitychange'); advance(400);
state.visible = true; fire('doc:visibilitychange'); advance(900); out.interrupted = href();
advance(100); out.again = href();
console.log(JSON.stringify(out));
"""
		result = subprocess.run([node, "-e", harness, cross_site._ENABLE_SCRIPT], capture_output=True, text=True, timeout=60)
		self.assertEqual(result.returncode, 0, result.stderr)
		self.assertEqual(
			json.loads(result.stdout),
			{"noteRemoved": True, "unfocused": None, "before": None, "after": "/x", "blurred": None, "interrupted": None, "again": "/x"},
		)

	def test_the_pages_link_stays_on_this_site(self):
		from types import SimpleNamespace

		for path, query, url in (
			("//evil.example/x", "cmd=a", "/evil.example/x?cmd=a"),
			("/api/method/a b", "", "/api/method/a%20b"),
			("/api/method/x", "k=%27%3C", "/api/method/x?k=%27%3C"),
			("", "cmd=a", "/?cmd=a"),
			("/x", "k=\u00c3\u00a9 <", "/x?k=%C3%A9%20%3C"),
		):
			request = SimpleNamespace(path=path, environ={"QUERY_STRING": query})
			self.assertEqual(cross_site.same_url(request), url)

	def test_an_invitation_opened_from_a_web_mail_signs_in_only_after_the_click(self):
		"""Frappe's invitation link (LMS invites learners and teachers through it): for a user who
		has a password it signs the visitor in as the invited user (login_as) -- from another site
		that would be login CSRF. From another site: the page, the invitation untouched, no cookie;
		the page's link from the site's own page accepts it and signs in."""
		from frappe.core.doctype.user_invitation.user_invitation import UserInvitation
		from frappe.utils import sha256_hash, today

		email = f"sopho-invited-{frappe.generate_hash(length=8)}@example.com"
		key = frappe.generate_hash()
		user = frappe.get_doc({"doctype": "User", "email": email, "first_name": "Invited", "send_welcome_email": 0}).insert(
			ignore_permissions=True
		)
		frappe.db.set_value("User", email, "last_password_reset_date", today())
		with patch.object(UserInvitation, "send_invitation_mail"):
			invitation = frappe.get_doc(
				{
					"doctype": "User Invitation",
					"email": email,
					"app_name": "lms",
					"redirect_to_path": "/lms",
					"roles": [{"role": "LMS Student"}],
				}
			).insert(ignore_permissions=True)
		frappe.db.set_value("User Invitation", invitation.name, "key", sha256_hash(key))
		frappe.db.commit()  # the request runs on its own connection
		path = "/api/method/frappe.core.api.user_invitation.accept_invitation"
		try:
			for site in ("cross-site", "same-site"):
				answer = call("GET", path, site, query={"key": key}, headers=NAVIGATION)
				self.assert_confirmation_page(answer, f"{path}?key={key}")
				self.assertEqual(frappe.db.get_value("User Invitation", invitation.name, "status"), "Pending")
			answer = call("GET", path, "same-origin", query={"key": key}, headers=NAVIGATION)
			self.assertIn(answer["status"], (301, 302, 303), answer)
			self.assertTrue(any(cookie.startswith("sid=") and "Guest" not in cookie for cookie in answer["cookies"]), answer)
			frappe.db.rollback()
			self.assertEqual(frappe.db.get_value("User Invitation", invitation.name, "status"), "Accepted")
		finally:
			sessions = frappe.qb.DocType("Sessions")
			for (sid_hash,) in frappe.qb.from_(sessions).where(sessions.user == email).select(sessions.sid).run():
				frappe.cache.hdel("session", sid_hash)
			frappe.db.delete("Sessions", {"user": email})
			frappe.db.delete("User Invitation", {"name": invitation.name})
			frappe.delete_doc("User", user.name, ignore_permissions=True, force=True)
			frappe.db.commit()

	def test_a_certificate_link_opened_from_a_web_mail_gets_the_page(self):
		"""LMS's certificate mail links Frappe's download_pdf: from another site, the page, no PDF. (That
		the click then gets a PDF is Frappe's: here only that the method itself answers.)"""
		path = "/api/method/frappe.utils.print_format.download_pdf"
		query = {"doctype": "LMS Certificate", "name": "no-such-certificate", "no_letterhead": "1"}
		answer = call("GET", path, "cross-site", query=query, headers=NAVIGATION)
		self.assert_confirmation_page(answer, f"{path}?doctype=LMS+Certificate&name=no-such-certificate&no_letterhead=1")
		self.assertNotIn("%PDF", answer["body"])
		# From the site's own page the method itself answers (here: no such certificate).
		self.assertNotEqual(call("GET", path, "same-origin", query=query, headers=NAVIGATION)["status"], 200)
