# SPDX-FileCopyrightText: 2026 Egor Surov
# SPDX-License-Identifier: AGPL-3.0-or-later

"""A SCORM play token sent in a header (play_token.py): through the framework's WSGI application and LMS's own
renderer, both forms of the address. The requests run on connections of their own, so the fixtures are committed and
removed -- run it on a disposable test site."""

import logging
import shutil
import unittest
from io import StringIO
from pathlib import Path
from unittest.mock import patch
from urllib.parse import quote

import frappe
import frappe.app
import frappe.monitor
from frappe.tests import IntegrationTestCase
from werkzeug.test import EnvironBuilder

from sopho_lms import lms_compat, play_token
from sopho_lms.tests.network import NoNetwork
from sopho_lms.tests.test_cross_site import call

HEADER = "X-Sopho-Play-Token"
# What LMS sends with every file of a package, written out.
SANDBOX = (
	"sandbox allow-scripts allow-forms allow-popups allow-popups-to-escape-sandbox "
	"allow-modals allow-downloads allow-pointer-lock allow-presentation"
)
# The package: file -> what is in it. Names a proxy and the application have to read alike.
FILES = {
	"index.html": "<html><head></head><body>index</body></html>",
	"res/app.js": "var app = 1;",
	"with space.js": "var space = 1;",
	"урок ü ქართული.js": "var letters = 1;",
	"100% sure.js": "var percent = 1;",
	"a%20b.js": "var escaped = 1;",
	"one+two.js": "var plus = 1;",
	"dots..js": "var dots = 1;",
}
# Asked for -> the file that answers.
ASKED = {
	**{name: name for name in FILES},
	"res/../index.html": "index.html",
	"res/./app.js": "res/app.js",
	"": "index.html",
}


def seen(answer: dict) -> tuple:
	"""What the browser gets: the status, the headers, the names of the cookies and the body."""
	headers = sorted((name, value) for name, value in answer["headers"].items() if name not in ("Date", "Set-Cookie"))
	cookies = sorted(cookie.split("=", 1)[0] for cookie in answer["cookies"])
	return answer["status"], headers, cookies, answer["body"]


class TestPlayTokenHeader(NoNetwork, IntegrationTestCase):
	def setUp(self):
		from lms.lms.test_helpers import BaseTestUtils as lms

		super().setUp()
		frappe.set_user("Administrator")
		key = frappe.generate_hash(length=6)
		self.author = lms._create_user(f"sopho-play-author-{key}@example.com", "Author", "P", ["Course Creator"]).name
		self.member = lms._create_user(f"sopho-play-member-{key}@example.com", "Member", "P", ["LMS Student"]).name
		self.course = lms._create_course(title=f"Sopho play {key}", instructor=self.author).name
		self.chapter = lms._create_chapter(f"Play chapter {key}", self.course).name
		lms._create_chapter_reference(self.course, self.chapter)
		self.lesson = lms._create_lesson(f"Play lesson {key}", self.chapter, self.course).name
		lms._create_lesson_reference(self.chapter, self.lesson)
		lms._create_enrollment(self.member, self.course)
		package = f"/scorm/{self.course}/{self.chapter}"
		frappe.db.set_value("Course Chapter", self.chapter, {"is_scorm_package": 1, "scorm_package_path": package})
		frappe.db.commit()  # nosemgrep: the requests below run on other connections
		self.addCleanup(self.remove_fixtures)

		root = Path(frappe.get_site_path("private", "scorm", self.course))
		self.addCleanup(shutil.rmtree, root, ignore_errors=True)
		for name, content in FILES.items():
			path = root / self.chapter / name
			path.parent.mkdir(parents=True, exist_ok=True)
			path.write_text(content)

		frappe.set_user(self.member)
		url = lms_compat.get("scorm_play_url")(f"{package}/index.html", self.lesson)
		frappe.set_user("Administrator")
		self.token = url.split("/")[2]
		self.ordinary = f"/scorm-play/{self.token}/{self.course}/{self.chapter}"
		self.aside = f"/scorm-play/-/{self.course}/{self.chapter}"

	def remove_fixtures(self):
		frappe.db.rollback()
		frappe.db.delete("LMS Enrollment", {"member": self.member})
		frappe.db.delete("Lesson Reference", {"parent": self.chapter})
		frappe.db.delete("Chapter Reference", {"parent": self.course})
		frappe.db.delete("Course Lesson", {"name": self.lesson})
		frappe.db.delete("Course Chapter", {"name": self.chapter})
		frappe.db.delete("Sopho Course Key", {"course": self.course})
		frappe.db.delete("Course Instructor", {"parent": self.course})
		frappe.db.delete("LMS Course", {"name": self.course})
		frappe.db.delete("Sopho Subject", {"user": ("in", (self.member, self.author))})
		for user in (self.member, self.author):
			frappe.db.delete("Has Role", {"parent": user})
			frappe.db.delete("User", {"name": user})
		frappe.db.commit()  # nosemgrep

	def get(self, path: str, token: str | None = None) -> dict:
		"""As a sandboxed package asks for a file: from an opaque origin, with no session."""
		headers = {"Accept": "*/*"}
		if token is not None:
			headers[HEADER] = token
		return call("GET", quote(path), "cross-site", headers=headers)

	def both(self, name: str, status: int) -> dict:
		"""The answer to the file by the ordinary address, the same by the address with the token beside it."""
		ordinary = self.get(f"{self.ordinary}/{name}")
		aside = self.get(f"{self.aside}/{name}", self.token)
		self.assertEqual(ordinary["status"], status, ordinary["body"][:300])
		self.assertEqual(seen(aside), seen(ordinary))
		return aside

	def test_both_forms_answer_the_same(self):
		for asked, name in ASKED.items():
			with self.subTest(asked=asked):
				answer = self.both(asked, 200)
				if name.endswith(".html"):
					self.assertIn("window.API =", answer["body"])
					self.assertIn("<body>index</body>", answer["body"])
				else:
					self.assertEqual(answer["body"], FILES[name])
				# The sandbox of the package, not the policy of the site's pages or files.
				headers = answer["headers"]
				self.assertEqual(headers.getlist("Content-Security-Policy"), [SANDBOX])
				self.assertEqual(headers["Referrer-Policy"], "no-referrer")
				self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
				self.assertEqual(headers["Access-Control-Allow-Origin"], "*")
		self.both("missing.js", 404)
		# Out of the package.
		self.both("../../index.html", 403)

	def test_both_forms_are_refused_after_the_enrolment_is_gone(self):
		self.both("res/app.js", 200)
		frappe.db.delete("LMS Enrollment", {"member": self.member})
		frappe.db.commit()  # nosemgrep

		logger = frappe.logger("lms.security")
		output = StringIO()
		handler = logging.StreamHandler(output)
		level = logger.level
		logger.addHandler(handler)
		logger.setLevel(logging.WARNING)
		self.addCleanup(logger.removeHandler, handler)
		self.addCleanup(logger.setLevel, level)

		self.both("res/app.js", 403)
		entries = [line for line in output.getvalue().splitlines() if "access denied" in line]
		self.assertEqual(len(entries), 2)
		path = f"path=scorm-play/[redacted]/{self.course}/{self.chapter}/res/app.js"
		for entry in entries:
			self.assertIn(path, entry)
		self.assertNotIn(self.token, output.getvalue())

	def test_a_header_that_is_no_token_changes_nothing(self):
		without = seen(self.get(f"{self.aside}/res/app.js"))
		self.assertEqual(without[0], 403)
		for token in ("", self.token[:-1], self.token + "0", self.token.upper(), f"{self.token}, {self.token}"):
			with self.subTest(token=token):
				self.assertEqual(seen(self.get(f"{self.aside}/res/app.js", token)), without)
		# A token LMS did not issue opens nothing: refused as in the address.
		other = "0" * 32
		refused = seen(self.get(f"/scorm-play/{other}/{self.course}/{self.chapter}/res/app.js"))
		self.assertEqual(refused[0], 403)
		self.assertEqual(seen(self.get(f"{self.aside}/res/app.js", other)), refused)
		# The ordinary address answers by its own token, whatever the header says.
		ordinary = seen(self.get(f"{self.ordinary}/res/app.js"))
		self.assertEqual(ordinary[0], 200)
		for token in ("", other, self.token):
			with self.subTest(ordinary=token):
				self.assertEqual(seen(self.get(f"{self.ordinary}/res/app.js", token)), ordinary)
		# No other address takes a token from the header.
		for path in (f"/scorm/{self.course}/{self.chapter}/res/app.js", f"/scorm-play/{other}/x", "/api/method/ping"):
			with self.subTest(path=path):
				self.assertEqual(seen(self.get(path, self.token)), seen(self.get(path)))

	def test_the_monitor_and_the_web_log_have_no_token(self):
		start = frappe.monitor.start
		monitored = []

		def start_monitor(*args, **kwargs):
			# A before_request hook: the monitor and the framework's web log on for the request.
			frappe.local.conf.monitor = 1
			frappe.local.conf.enable_frappe_logger = 1
			start(*args, **kwargs)

		# The framework's own web log, as log_request writes it.
		logger = frappe.logger("frappe.web", allow_site=frappe.local.site)
		output = StringIO()
		handler = logging.StreamHandler(output)
		level = logger.level
		logger.setLevel(logging.INFO)
		self.addCleanup(logger.setLevel, level)

		with (
			# The record stays here: the log's files would get the token of the ordinary address.
			patch.object(logger, "handlers", [handler]),
			patch("frappe.monitor.start", start_monitor),
			patch.object(frappe.monitor.Monitor, "store", lambda monitor: monitored.append(monitor.data.request.path)),
		):
			self.assertEqual(self.get(f"{self.aside}/res/app.js", self.token)["status"], 200)
			self.assertEqual(self.get(f"{self.ordinary}/res/app.js")["status"], 200)

		file = f"{self.course}/{self.chapter}/res/app.js"
		self.assertEqual(monitored, [f"/scorm-play/-/{file}", f"/scorm-play/{self.token}/{file}"])
		aside, ordinary = [line for line in output.getvalue().splitlines() if "res/app.js" in line]
		self.assertIn(f"/scorm-play/-/{file}?", aside)
		self.assertIn(f"http://localhost{quote(f'/scorm-play/-/{file}')}", aside)
		self.assertNotIn(self.token, aside)
		self.assertIn(f"/scorm-play/{self.token}/{file}?", ordinary)
		self.assertIn(f"http://localhost{quote(f'/scorm-play/{self.token}/{file}')}", ordinary)


class TestRestoreAddress(NoNetwork, unittest.TestCase):
	TOKEN = "0123456789abcdef" * 2

	def path_after(self, path: str, token: str | None) -> str:
		environ = EnvironBuilder(path=quote(path)).get_environ()
		if token is not None:
			environ["HTTP_X_SOPHO_PLAY_TOKEN"] = token
		request = frappe.app.Request(environ)
		with patch.object(frappe.local, "request", request, create=True):
			play_token.restore_address()
		return request.path

	def test_the_address_is_put_back(self):
		for rest in ("c/p/index.html", "c/p/a b%20+.js", "c/p/../x", ""):
			with self.subTest(rest=rest):
				self.assertEqual(
					self.path_after(f"/scorm-play/-/{rest}", self.TOKEN), f"/scorm-play/{self.TOKEN}/{rest}"
				)

	def test_anything_else_is_left_as_it_is(self):
		path = "/scorm-play/-/c/p/index.html"
		for token in (
			None,
			"",
			self.TOKEN[:-1],
			self.TOKEN + "0",
			self.TOKEN.upper(),
			"g" * 32,
			f" {self.TOKEN}",
			f"{self.TOKEN}\n",
			f"{self.TOKEN}/x",
			f"{self.TOKEN},{self.TOKEN}",
			"\u0660" * 32,
		):
			with self.subTest(token=token):
				self.assertEqual(self.path_after(path, token), path)
		for path in (
			"/scorm-play/-",
			"/scorm-play/-x/c/p/index.html",
			"/scorm-play/c/p/index.html",
			f"/scorm-play/{'f' * 32}/c/p/index.html",
			"/SCORM-PLAY/-/c/p/index.html",
			"/lms/scorm-play/-/c/p/index.html",
			"/scorm/c/p/index.html",
			"/api/method/ping",
			"/",
		):
			with self.subTest(path=path):
				self.assertEqual(self.path_after(path, self.TOKEN), path)

	def test_a_query_that_is_no_utf8_still_has_the_address_put_back(self):
		environ = EnvironBuilder(path="/scorm-play/-/c/p/i.html").get_environ()
		environ.update({"HTTP_X_SOPHO_PLAY_TOKEN": self.TOKEN, "QUERY_STRING": "\xff"})
		request = frappe.app.Request(environ)
		with patch.object(frappe.local, "request", request, create=True):
			play_token.restore_address()
		self.assertEqual(request.path, f"/scorm-play/{self.TOKEN}/c/p/i.html")
		self.assertEqual(request.base_url, "http://localhost/scorm-play/-/c/p/i.html")

	def test_the_prefix_is_lmss(self):
		self.assertEqual(play_token.ASIDE_PREFIX, lms_compat.get("scorm_play_prefix") + "-/")

	def test_without_a_request_nothing_happens(self):
		with patch.object(frappe.local, "request", None, create=True):
			play_token.restore_address()
