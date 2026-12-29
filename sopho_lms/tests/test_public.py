# SPDX-FileCopyrightText: 2026 Egor Surov
# SPDX-License-Identifier: AGPL-3.0-or-later

"""What a guest sees (public_access.py), through Frappe's WSGI application: a certificate by its name, a
profile, the storefront's instructors and reviews, a test module's method, and what check()
reports. The fixtures are committed (the requests run on their own connections) and deleted after
the class -- also when the class's set-up fails: run on a disposable test site."""

import ast
import json
import os
import re
import time
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils.password import set_encrypted_password
from frappe.website.doctype.discussion_reply.discussion_reply import DiscussionReply as FrappeDiscussionReply
from lms.lms.test_helpers import BaseTestUtils

from sopho_lms import discussions, factory, ip_limits, privacy, public_access
from sopho_lms.tests.network import NoNetwork
from sopho_lms.tests.test_cross_site import call, drop_session, make_session

HTML = {"Accept": "text/html"}


class TestGuestSurfaces(NoNetwork, IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		try:
			cls.make_fixtures()
		except Exception:
			cls.remove_fixtures()
			raise

	@classmethod
	def make_fixtures(cls):
		key = frappe.generate_hash(length=8)
		cls.key = key
		cls.guest_access = frappe.db.get_single_value("LMS Settings", "allow_guest_access")
		frappe.db.set_single_value("LMS Settings", "allow_guest_access", 1)
		make = BaseTestUtils
		cls.instructor_name = (f"Ina{key}", f"Structor{key}")
		instructor = make._create_user(f"sopho-pub-ina-{key}@example.com", *cls.instructor_name, ["Course Creator"])
		instructor.db_set({"username": f"ina{key}", "bio": f"Bio{key}"})
		cls.instructor = instructor.name
		cls.learner_name = (f"Zeb{key}", f"Quark{key}")
		learner = make._create_user(f"sopho-pub-zeb-{key}@example.com", *cls.learner_name, ["LMS Student"])
		learner.db_set("username", f"zeb{key}")
		cls.learner = learner.name
		cls.moderator = make._create_user(f"sopho-pub-mod-{key}@example.com", f"Mod{key}", f"Erator{key}", ["Moderator"]).name
		cls.api_key, cls.api_secret = frappe.generate_hash(length=15), frappe.generate_hash(length=15)
		learner.db_set("api_key", cls.api_key)
		set_encrypted_password("User", learner.name, cls.api_secret, "api_secret")
		cls.course = make._create_course(title=f"Public {key}", instructor=cls.instructor).name
		chapter = make._create_chapter(f"Chapter {key}", cls.course).name
		make._create_chapter_reference(cls.course, chapter)
		content = '{"blocks":[{"id":"a","type":"markdown","data":{"text":"Preview%s"}}],"version":"2.29.0"}' % key
		lesson = make._create_lesson(f"Lesson {key}", chapter, cls.course, content=content).name
		make._create_lesson_reference(chapter, lesson)
		frappe.db.set_value("Course Lesson", lesson, "include_in_preview", 1)
		cls.chapter, cls.lesson = chapter, lesson
		make._create_enrollment(cls.learner, cls.course)
		cls.certificate = make._create_certificate(cls.course, cls.learner).name
		frappe.db.set_value("LMS Certificate", cls.certificate, "published", 1)
		make._create_evaluator(cls.instructor)
		cls.batch = make._create_batch(cls.course, instructor=cls.instructor, title=f"Batch {key}", evaluator=cls.instructor).name
		# A batch's video call accounts are named by their account's name (often a person's).
		frappe.db.set_value("LMS Batch", cls.batch, {"zoom_account": f"Zoomer{key}", "google_meet_account": f"Meeter{key}", "seat_count": 5})
		make._create_batch_enrollment(cls.learner, cls.batch)
		# A job post of the company's board (inserted past its controller: no logo to attach).
		cls.job = f"sopho-pub-job-{key}"
		frappe.get_doc(
			{
				"doctype": "Job Opportunity", "name": cls.job, "job_title": f"Job{key}", "location": "Tbilisi",
				"country": frappe.db.get_value("Country", {}, "name"), "type": "Full Time", "status": "Open",
				"company_name": f"Company{key}", "company_website": "https://example.com", "description": "A post",
				"company_email_address": f"sopho-pub-job-{key}@example.com", "creation": frappe.utils.now(),
				"modified": frappe.utils.now(), "owner": "Administrator",
			}
		).db_insert()
		frappe.set_user(cls.learner)
		cls.review = frappe.get_doc(
			{"doctype": "LMS Course Review", "course": cls.course, "rating": 0.8, "review": f"Review{key}"}
		).insert(ignore_permissions=True).name
		frappe.set_user("Administrator")
		# On a company site the course's author is its instructor: their address in `owner` and
		# `modified_by` too -- set last, as the chapter's and the lesson's saves write the course's row.
		frappe.db.set_value("LMS Course", cls.course, {"owner": cls.instructor, "modified_by": cls.instructor}, update_modified=False)
		frappe.db.commit()

	@classmethod
	def tearDownClass(cls):
		cls.remove_fixtures()
		super().tearDownClass()

	@classmethod
	def remove_fixtures(cls):
		frappe.set_user("Administrator")
		frappe.db.rollback()
		names = lambda *attributes: [getattr(cls, a) for a in attributes if getattr(cls, a, None)]  # noqa: E731
		course = getattr(cls, "course", None)
		topics = frappe.get_all("Discussion Topic", {"reference_docname": ("in", names("batch"))}, pluck="name")
		if topics:
			frappe.db.delete("Discussion Reply", {"topic": ("in", topics)})
			frappe.db.delete("Discussion Topic", {"name": ("in", topics)})
		for doctype, rows in (
			("LMS Course Review", names("review")),
			("LMS Certificate", names("certificate")),
			("LMS Enrollment", frappe.get_all("LMS Enrollment", {"course": course}, pluck="name") if course else []),
			("LMS Batch Enrollment", frappe.get_all("LMS Batch Enrollment", {"batch": ("in", names("batch"))}, pluck="name") if names("batch") else []),
			("LMS Batch", names("batch")),
			("Course Lesson", names("lesson")),
			("Course Chapter", names("chapter")),
			("LMS Course", names("course")),
			("Course Evaluator", names("instructor")),
			("Job Opportunity", names("job")),
		):
			for name in rows:
				frappe.db.delete(doctype, {"name": name})
		parents = names("course", "batch", "chapter")
		for child in ("Course Instructor", "Batch Course", "Chapter Reference", "Lesson Reference"):
			if parents:
				frappe.db.delete(child, {"parent": ("in", parents)})
		users = names("learner", "instructor", "moderator")
		# The subjects first: deleting a user retires its subject, which then names no user.
		subjects = frappe.get_all(privacy.SUBJECT, {"user": ("in", users)}, pluck="name") if users else []
		for user in users:
			frappe.delete_doc("User", user, ignore_permissions=True, force=True, delete_permanently=True)
		for subject in subjects:
			frappe.db.delete(privacy.SUBJECT, {"name": subject})
		if hasattr(cls, "guest_access"):
			frappe.db.set_single_value("LMS Settings", "allow_guest_access", cls.guest_access)
		frappe.db.commit()

	def people(self) -> tuple:
		return (
			*self.instructor_name, f"Bio{self.key}", f"ina{self.key}", self.instructor, *self.learner_name,
			f"Review{self.key}", self.learner, f"sopho-pub-ina-{self.key}", f"sopho-pub-zeb-{self.key}",
			f"Zoomer{self.key}", f"Meeter{self.key}", f"Reply{self.key}",
		)

	def assert_no_people(self, answer, what):
		for word in self.people():
			self.assertNotIn(word, answer["body"], (what, word))

	def assert_to_sign_in(self, answer, what):
		self.assertEqual(answer["status"], 302, (what, answer.get("body", "")[:300]))
		self.assertTrue(answer["headers"]["Location"].startswith("/login?redirect-to=%2F"), what)
		self.assert_no_people(answer, what)

	# --- Certificates and profiles -----------------------------------------------------------------

	def certificate_paths(self):
		query = {"doctype": public_access.CERTIFICATE, "name": self.certificate}
		return (
			(f"/courses/{self.course}/{self.certificate}", None),
			("/api/method/frappe.utils.print_format.download_pdf", query),
			# A trailing slash, which Frappe's API map lets past (strict_slashes off), v1 and v2.
			("/api/method/frappe.utils.print_format.download_pdf/", query),
			("/api/v2/method/frappe.utils.print_format.download_pdf/", query),
			("/printview", query),
			("/printpreview", query),
			("/", {"cmd": "frappe.utils.print_format.download_pdf", **query}),
		)

	def test_a_certificate_by_its_name_sends_a_guest_to_the_sign_in(self):
		for path, query in self.certificate_paths():
			self.assert_to_sign_in(call("GET", path, None, query=query, headers=HTML), path)
		# Any other method: refused (and by Frappe's own check, through the permission hook).
		for path, query in self.certificate_paths():
			answer = call("POST", path, None, data=query)
			self.assertEqual(answer["status"], 403, (path, answer["body"][:300]))
			self.assert_no_people(answer, f"POST {path}")
		frappe.set_user("Guest")
		try:
			doc = frappe.get_doc(public_access.CERTIFICATE, self.certificate)
			self.assertFalse(frappe.has_website_permission(doc))
		finally:
			frappe.set_user("Administrator")

	def test_a_certificate_opened_to_guests_and_a_share_key_print(self):
		with patch.object(public_access, "opened", return_value=["certificates"]):
			answer = call("GET", "/printview", None, query={"doctype": public_access.CERTIFICATE, "name": self.certificate}, headers=HTML)
			self.assertEqual(answer["status"], 200, answer["body"][:300])
			self.assertIn(self.learner_name[0], answer["body"])
			self.assertNotEqual(call("GET", f"/courses/{self.course}/{self.certificate}", None)["status"], 403)
		key = frappe.get_doc(public_access.CERTIFICATE, self.certificate).get_document_share_key()
		frappe.db.commit()
		try:
			query = {"doctype": public_access.CERTIFICATE, "name": self.certificate, "key": key}
			answer = call("GET", "/printview", None, query=query, headers=HTML)
			self.assertEqual(answer["status"], 200, answer["body"][:300])
		finally:
			frappe.db.delete("Document Share Key", {"reference_doctype": public_access.CERTIFICATE, "reference_docname": self.certificate})
			frappe.db.commit()

	def test_the_learner_signed_in_sees_their_certificate(self):
		sid = make_session(self.learner)
		try:
			answer = call("GET", "/printview", None, query={"doctype": public_access.CERTIFICATE, "name": self.certificate}, sid=sid, headers=HTML)
			self.assertEqual(answer["status"], 200, answer["body"][:300])
			self.assertIn(self.learner_name[0], answer["body"])
		finally:
			drop_session(sid)
		# With the learner's API key: theirs too (Frappe signs a key in after the before_request hooks).
		token = {**HTML, "Authorization": f"token {self.api_key}:{self.api_secret}"}
		answer = call("GET", "/printview", None, query={"doctype": public_access.CERTIFICATE, "name": self.certificate}, headers=token)
		self.assertEqual(answer["status"], 200, answer["body"][:300])
		self.assertIn(self.learner_name[0], answer["body"])

	def test_a_profile_page_sends_a_guest_to_the_sign_in(self):
		path = f"/{public_access._lms_path()}/user/zeb{self.key}"
		for method in ("GET", "HEAD"):
			answer = call(method, path, None, headers=HTML)
			self.assertEqual(answer["status"], 302, method)
			self.assertEqual(answer["headers"]["Location"], f"/login?redirect-to=%2F{public_access._lms_path()}%2Fuser%2Fzeb{self.key}")
		# Frappe renders a page for a POST too: refused.
		for data in ({"x": "1"}, None):
			answer = call("POST", path, None, data=data, headers=HTML)
			self.assertEqual(answer["status"], 403, answer["body"][:300])
			self.assert_no_people(answer, "POST profile")
		sid = make_session(self.learner)
		try:
			answer = call("GET", path, None, sid=sid, headers=HTML)
			self.assertEqual(answer["status"], 200)
		finally:
			drop_session(sid)
		# The storefront's pages stay open.
		self.assertEqual(call("GET", f"/{public_access._lms_path()}/courses/{self.course}", None, headers=HTML)["status"], 200)

	def test_a_profile_by_the_spa_page_s_app_path_sends_a_guest_to_the_sign_in(self):
		lms = f"/{public_access._lms_path()}"
		for value in (f"user/zeb{self.key}", f"/user/zeb{self.key}", f" user/zeb{self.key}"):
			for method in ("GET", "HEAD"):
				answer = call(method, lms, None, query={"app_path": value}, headers=HTML)
				self.assert_to_sign_in(answer, (method, value))
			answer = call("POST", lms, None, data={"app_path": value}, headers=HTML)
			self.assertEqual(answer["status"], 403, (value, answer["body"][:300]))
			self.assert_no_people(answer, f"POST {value}")
		# Another app_path, and the page without one, stay open.
		self.assertEqual(call("GET", lms, None, query={"app_path": "courses"}, headers=HTML)["status"], 200)
		self.assertEqual(call("GET", lms, None, headers=HTML)["status"], 200)
		sid = make_session(self.learner)
		try:
			answer = call("GET", lms, None, query={"app_path": f"user/zeb{self.key}"}, sid=sid, headers=HTML)
			self.assertEqual(answer["status"], 200)
			# The page renders the profile of the app_path (what a guest got before the guard).
			self.assertIn(self.learner_name[0], answer["body"])
		finally:
			drop_session(sid)

	def test_lms_s_certificate_route_answers_alike_for_any_name(self):
		for name in (self.certificate, "no-such-certificate"):
			for path in ("/certificate", "/certificate.html"):
				answer = call("GET", path, None, query={"certificate_id": name}, headers=HTML)
				self.assert_to_sign_in(answer, (path, name))
			answer = call("POST", "/certificate", None, data={"certificate_id": name}, headers=HTML)
			self.assertEqual(answer["status"], 403, name)

	def test_a_path_is_read_as_frappe_s_resolver_reads_it(self):
		"""Frappe's resolver strips spaces and slashes around a path (and `.html`): `/%20lms/user/x`
		is the profile page -- the guard reads it so."""
		profile = f"{public_access._lms_path()}/user/zeb{self.key}"
		paths = [
			(f"/%20{profile}", None), (f"/%20/{profile}", None), (f"/{profile}%20", None), (f"/{profile}.html", None),
			(f"/%20courses/{self.course}/{self.certificate}", None),
			("/%20certificate", {"certificate_id": self.certificate}), ("/%20certificate", {"certificate_id": "no-such-certificate"}),
			# A renderer strips the path again, and a template's file may be named with its .html.
			("/certificate.html.html", {"certificate_id": self.certificate}), ("/certificate%20.html", {"certificate_id": "no-such-certificate"}),
			("/certificate//.html", {"certificate_id": self.certificate}), (f"/{profile}.html.html", None),
		]
		for path, query in paths:
			for method in ("GET", "HEAD"):
				self.assert_to_sign_in(call(method, path, None, query=query, headers=HTML), (method, path, query))
			answer = call("POST", path, None, data=query or {"x": "1"}, headers=HTML)
			self.assertEqual(answer["status"], 403, (path, answer["body"][:300]))
			self.assert_no_people(answer, f"POST {path}")
		# Frappe resolves the spelling to the profile page: a signed-in user gets it.
		sid = make_session(self.learner)
		try:
			answer = call("GET", f"/%20{profile}", None, sid=sid, headers=HTML)
			self.assertEqual(answer["status"], 200)
			self.assertIn(self.learner_name[0], answer["body"])
		finally:
			drop_session(sid)

	def test_a_username_the_path_s_reading_takes_off(self):
		"""A username `.html`: Frappe matches LMS's route after one `.html` is taken off
		(`/lms/user/.html.html` is the profile of `.html`) -- the guard reads every form."""
		self.assertTrue(public_access.is_profile_path(f"/{public_access._lms_path()}/user/.html.html"))
		self.assertTrue(public_access.is_profile_path(f"/ {public_access._lms_path()}/user/.html.html "))
		self.assertFalse(public_access.is_profile_path(f"/{public_access._lms_path()}/user/"))
		self.assertFalse(public_access.is_profile_path(f"/{public_access._lms_path()}/user.html"))

	def test_every_path_lms_s_page_answers_at(self):
		"""The site's lms_path and the one LMS's routes were made with (bench-wide) both name the
		profile page."""
		with patch("lms.lms.utils.get_lms_path", return_value="site-path"), patch("lms.lms.utils.get_routed_lms_path", return_value="routed"):
			self.assertEqual(public_access._lms_paths(), {"site-path", "routed"})
			for path in ("/site-path/user/x", "/routed/user/x", "/ routed/user/x.html", "//routed/user/x/"):
				self.assertTrue(public_access.is_profile_path(path), path)
			for path in ("/lms/user/x", "/routed/user/", "/routed/courses/x", "/api/routed/user/x"):
				self.assertFalse(public_access.is_profile_path(path), path)
		with patch("lms.lms.utils.get_routed_lms_path", return_value=None):
			self.assertEqual(public_access._lms_paths(), {public_access._lms_path()})

	def test_a_guest_learns_no_document_s_existence(self):
		"""A document's method by Frappe's REST document routes reads the document before it asks for
		a permission ("not whitelisted" for one, "no permission" for none): a guest gets the same
		answer for an address that has an account and one that has none -- on every document route
		(refused here) and on a print (Frappe's own answer: handle_does_not_exist_error)."""
		known, unknown = self.learner, f"sopho-pub-nobody-{self.key}@example.com"
		requests = []
		for base in ("/api/resource/User/{}", "/api/v1/resource/User/{}"):
			for method in ("GET", "PUT", "DELETE", "POST"):
				requests.append((method, base, None))
			requests.append(("GET", base, {"run_method": "get_fullname"}))
		for method in ("GET", "PATCH", "PUT", "DELETE"):
			requests.append((method, "/api/v2/document/User/{}", None))
		requests += [
			("POST", "/api/v2/document/User/{}/method/get_fullname", None),
			("GET", "/api/v2/document/User/{}/copy", None),
			("GET", "/api/method/frappe.utils.print_format.download_pdf", {"doctype": "User", "name": "{}"}),
			("GET", "/printview", {"doctype": "User", "name": "{}"}),
			("GET", "/%20printview", {"doctype": "User", "name": "{}"}),
			("GET", "/printview.html", {"doctype": "User", "name": "{}"}),
			("GET", "/printpreview", {"doctype": "User", "name": "{}"}),
			("GET", "/printview", {"doctype": "User", "name": "{}", "key": "not-a-key"}),
			("POST", "/printview", {"doctype": "User", "name": "{}"}),
			# Frappe's PrintPage: /<DocType>/<name> prints the document.
			("GET", "/User/{}", None),
			("GET", "/%20User/{}", None),
		]
		for method, path, query in requests:
			self.assert_alike(method, path, query, known, unknown)
		# A certificate's print with a wrong key, and Frappe's print of /<DocType>/<name>.
		for path, query in (
			("/printview", {"doctype": public_access.CERTIFICATE, "name": "{}", "key": "not-a-key"}),
			(f"/{public_access.CERTIFICATE}/{{}}", None),
		):
			self.assert_alike("GET", path, query, self.certificate, "no-such-certificate")
		# Signed in, Frappe answers as it does.
		sid = make_session("Administrator")
		try:
			self.assertEqual(call("GET", f"/api/resource/User/{known}", None, sid=sid)["status"], 200)
			self.assertEqual(call("GET", f"/api/v2/document/User/{unknown}", None, sid=sid)["status"], 404)
		finally:
			drop_session(sid)
		# The storefront's pages and a guest method stay open.
		self.assertEqual(call("GET", f"/{public_access._lms_path()}/courses/{self.course}", None, headers=HTML)["status"], 200)
		self.assertEqual(call("GET", "/api/method/frappe.ping", None)["status"], 200)

	def assert_alike(self, method, path, query, known, unknown):
		"""The guest's answers for the two names: 403, nobody in them, the same but for the name."""
		from urllib.parse import quote

		fill = lambda value, name: value.replace("{}", name) if isinstance(value, str) else value  # noqa: E731
		answers = []
		for name in (known, unknown):
			form = {key: fill(value, name) for key, value in (query or {}).items()} or None
			send = {"query": form} if method in ("GET", "HEAD") else {"data": form or {"x": "1"}}
			answer = call(method, fill(path, name), None, **send)
			self.assertEqual(answer["status"], 403, (method, path, name, answer["body"][:300]))
			body = without_exc_id(answer["body"])
			for spelling in (quote(name, safe=""), quote(name), name):
				body = body.replace(spelling, "<name>")
			self.assert_no_people({"body": body}, (method, path))
			answers.append(body)
		self.assertEqual(answers[0], answers[1], (method, path))

	# --- The realtime server -----------------------------------------------------------------------

	def discussion(self):
		"""A topic of the batch and its instructor's reply in it (the caller commits: the events go after
		the commit)."""
		# A savepoint rollback of an earlier test runs no rollback observers: a realtime log it left
		# would keep these events from being flushed at the commit (a request starts without one).
		frappe.realtime.clear_realtime_log()
		frappe.set_user(self.instructor)
		try:
			topic = frappe.get_doc(
				{"doctype": "Discussion Topic", "title": f"Topic{self.key}", "reference_doctype": "LMS Batch", "reference_docname": self.batch}
			).insert(ignore_permissions=True)
			reply = frappe.get_doc({"doctype": "Discussion Reply", "topic": topic.name, "reply": f"Reply{self.key}"}).insert(
				ignore_permissions=True
			)
		finally:
			frappe.set_user("Administrator")
		return topic, reply

	def test_a_discussion_s_events_carry_nothing_into_the_room_every_socket_joins(self):
		sent = []
		with patch("frappe.realtime.emit_via_redis", side_effect=lambda event, message, room: sent.append((event, message, room))):
			_topic, reply = self.discussion()
			frappe.db.commit()
			reply.reply = f"Reply{self.key} edited"
			reply.save(ignore_permissions=True)
			frappe.db.commit()
			# Permanently: no Deleted Document left of the fixture (its after_delete runs all the same).
			frappe.delete_doc("Discussion Reply", reply.name, ignore_permissions=True, delete_permanently=True)
			frappe.db.commit()
		website = [(event, message) for event, message, room in sent if room == "website"]
		# An insert runs on_update after after_insert, as Frappe's own class publishes.
		self.assertEqual(
			website, [("publish_message", {}), ("update_message", {}), ("update_message", {}), ("delete_message", {})]
		)
		self.assertIsInstance(reply, discussions.DiscussionReply)

	def test_a_guest_s_socket_gets_no_discussion(self):
		"""Through the bench's socket.io server (SOPHO_TEST_SOCKETIO, e.g. http://127.0.0.1:9000, the
		realtime server of this site's bench): a guest's socket gets the events, nothing in them --
		and Frappe's own publication reaches it with the reply's author (the probe sees what it should)."""
		url = os.environ.get("SOPHO_TEST_SOCKETIO")
		if not url:
			self.skipTest("SOPHO_TEST_SOCKETIO is not set: no socket.io server to connect a guest to")
		socket = GuestSocket(url, frappe.local.site)
		try:
			_topic, reply = self.discussion()
			frappe.db.commit()
			got = [(event, data) for event, data in socket.events(wait_for="publish_message") if event in discussions.EVENTS.values()]
			self.assertIn("publish_message", [event for event, _data in got])
			for event, data in got:
				self.assertEqual(data, {}, event)
			# Frappe's own class (the publication this app overrides): the guest got the author.
			FrappeDiscussionReply.after_insert(reply)
			frappe.db.commit()
			got = socket.events(wait_for="publish_message")
			self.assertIn(self.instructor_name[0], json.dumps(got))
		finally:
			socket.close()

	def test_the_realtime_server_asks_the_room_check_this_app_answers(self):
		"""A socket's doc_subscribe goes through the room check this app answers (SOPHO_TEST_SOCKETIO):
		with Guest given read on LMS Course for the test, Frappe's own check lets a guest in -- the
		override does not; a System Manager's socket joins."""
		from frappe.realtime import has_permission as frappe_s_check

		url = os.environ.get("SOPHO_TEST_SOCKETIO")
		if not url:
			self.skipTest("SOPHO_TEST_SOCKETIO is not set: no socket.io server to connect a guest to")
		sid = make_session("Administrator")
		self.addCleanup(drop_session, sid)
		permission = frappe.get_doc({"doctype": "Custom DocPerm", "parent": "LMS Course", "role": "Guest", "read": 1})
		permission.db_insert()

		def take_back():
			frappe.db.delete("Custom DocPerm", {"name": permission.name})
			frappe.db.commit()
			frappe.clear_cache(doctype="LMS Course")

		self.addCleanup(take_back)
		frappe.db.commit()
		frappe.clear_cache(doctype="LMS Course")
		frappe.set_user("Guest")
		try:
			self.assertTrue(frappe_s_check("LMS Course", self.course))
		finally:
			frappe.set_user("Administrator")
		guest = GuestSocket(url, frappe.local.site)
		self.addCleanup(guest.close)
		admin = GuestSocket(url, frappe.local.site, sid=sid)
		self.addCleanup(admin.close)
		for socket in (guest, admin):
			socket.emit("doc_subscribe", "LMS Course", self.course)
		# The subscription waits for the check's HTTP answer: probes until the System Manager's socket
		# gets one, then one more for the guest's.
		deadline, got = time.monotonic() + 20, []
		while time.monotonic() < deadline and "sopho_probe" not in [event for event, _data in got]:
			frappe.publish_realtime("sopho_probe", {"x": 1}, doctype="LMS Course", docname=self.course)
			got = admin.events(wait_for="sopho_probe", seconds=1)
		self.assertIn("sopho_probe", [event for event, _data in got])
		time.sleep(2)
		guest.events(wait_for="-", seconds=0)
		frappe.publish_realtime("sopho_probe", {"x": 1}, doctype="LMS Course", docname=self.course)
		self.assertIn("sopho_probe", [event for event, _data in admin.events(wait_for="sopho_probe")])
		self.assertNotIn("sopho_probe", [event for event, _data in guest.events(wait_for="sopho_probe", seconds=2)])

	def test_a_doctype_s_room_is_joined_by_a_system_user_alone(self):
		"""By a socket's doctype_subscribe (SOPHO_TEST_SOCKETIO): the events of a document saved reach a System
		User's socket and not a learner's, who reads the doctype."""
		url = os.environ.get("SOPHO_TEST_SOCKETIO")
		if not url:
			self.skipTest("SOPHO_TEST_SOCKETIO is not set: no socket.io server to connect to")
		doctype = "LMS Enrollment"
		self.assertTrue(frappe.has_permission(doctype, "read", user=self.learner))
		sockets = []
		for user in (self.learner, "Administrator"):
			sid = make_session(user)
			self.addCleanup(drop_session, sid)
			sockets.append(GuestSocket(url, frappe.local.site, sid=sid))
			self.addCleanup(sockets[-1].close)
			sockets[-1].emit("doctype_subscribe", doctype)
		learner, admin = sockets
		tell = lambda: frappe.publish_realtime("list_update", {"doctype": doctype, "name": "x", "user": "x"})  # noqa: E731
		deadline, got = time.monotonic() + 20, []
		while time.monotonic() < deadline and "list_update" not in [event for event, _data in got]:
			tell()
			got = admin.events(wait_for="list_update", seconds=1)
		self.assertIn("list_update", [event for event, _data in got])
		time.sleep(2)
		learner.events(wait_for="-", seconds=0)
		tell()
		self.assertIn("list_update", [event for event, _data in admin.events(wait_for="list_update")])
		self.assertNotIn("list_update", [event for event, _data in learner.events(wait_for="list_update", seconds=2)])

	def test_a_guest_learns_no_document_s_existence_from_the_realtime_check(self):
		method = "/api/method/frappe.realtime.has_permission"
		answers = [
			call("GET", method, None, query={"doctype": "User", "name": name})
			for name in (self.learner, f"nobody-{self.key}@example.com")
		]
		self.assertEqual([a["status"] for a in answers], [403, 403])
		self.assertEqual(*[without_exc_id(a["body"]) for a in answers])
		sid = make_session("Administrator")
		try:
			answer = call("GET", method, None, query={"doctype": "User", "name": self.learner}, sid=sid)
			self.assertEqual(answer["status"], 200, answer["body"][:300])
		finally:
			drop_session(sid)

	# --- The storefront ----------------------------------------------------------------------------

	def storefront_calls(self):
		course, batch = {"course": self.course}, {"batch": self.batch}
		return (
			("lms.lms.utils.get_reviews", course),
			("lms.lms.utils.get_courses", None),
			("lms.lms.utils.get_course_details", course),
			("lms.lms.api.get_course_details", course),
			("lms.lms.utils.get_lesson", {"course": self.course, "chapter": 1, "lesson": 1}),
			("lms.lms.utils.get_batch_details", batch),
			("lms.lms.api.get_batch_details", batch),
			("lms.lms.utils.get_batch_courses", batch),
			("lms.lms.utils.get_batches", None),
			("lms.lms.utils.get_related_courses", course),
			("lms.lms.utils.get_course_outline", course),
		)

	def test_the_storefront_shows_a_guest_no_one(self):
		people = {method for method, surface in public_access.GUEST_VIEWS.items() if surface in ("instructors", "reviews")}
		self.assertEqual(people - {m for m, _ in self.storefront_calls()}, set())
		for method, query in self.storefront_calls():
			answer = call("GET", f"/api/method/{method}", None, query=query)
			self.assertEqual(answer["status"], 200, (method, answer["body"][:300]))
			self.assert_no_people(answer, method)
		courses = json.loads(call("GET", "/api/method/lms.lms.utils.get_courses", None)["body"])["message"]
		self.assertIn(self.course, [row["name"] for row in courses])
		self.assertEqual(json.loads(call("GET", "/api/method/lms.lms.utils.get_reviews", None, query={"course": self.course})["body"])["message"], [])
		# A batch's video call accounts: none for a guest, whatever the company opens.
		with patch.object(public_access, "opened", return_value=sorted(public_access.SURFACES)):
			for method in ("lms.lms.utils.get_batch_details", "lms.lms.api.get_batch_details"):
				batch = json.loads(call("GET", f"/api/method/{method}", None, query={"batch": self.batch})["body"])["message"]
				self.assertEqual((batch["zoom_account"], batch["google_meet_account"]), (None, None), method)

	def test_what_the_company_opens_and_a_signed_in_user_see_people(self):
		with patch.object(public_access, "opened", return_value=["instructors", "reviews"]):
			body = call("GET", "/api/method/lms.lms.utils.get_course_details", None, query={"course": self.course})["body"]
			self.assertIn(self.instructor_name[0], body)
			body = call("GET", "/api/method/lms.lms.utils.get_reviews", None, query={"course": self.course})["body"]
			self.assertIn(f"Review{self.key}", body)
		sid = make_session(self.learner)
		try:
			body = call("GET", "/api/method/lms.lms.utils.get_batch_details", None, query={"batch": self.batch}, sid=sid)["body"]
			self.assertIn(self.instructor_name[0], body)
		finally:
			drop_session(sid)

	def test_a_guest_calls_no_method_of_a_test_module(self):
		for method in (
			"lms.tests.security.test_user_email_disclosure.get_reviews",
			"lms.tests.test_utils.get_courses",
			"frappe.tests.utils.something",
		):
			answer = call("GET", f"/api/method/{method}", None, query={"course": self.course})
			self.assertEqual(answer["status"], 403, method)
			self.assert_no_people(answer, method)
		self.assertFalse(public_access.in_test_module("sopho_lms.tests.test_cross_site.probe"))
		self.assertFalse(public_access.in_test_module("lms.lms.utils.get_courses"))
		self.assertTrue(public_access.in_test_module("payments.tests.x.y"))
		# This app's own tests' probes: only on a test site.
		with patch.object(frappe.local, "conf", frappe._dict({**frappe.local.conf, "allow_tests": False})):
			self.assertTrue(public_access.in_test_module("sopho_lms.tests.test_cross_site.probe"))

	def test_the_guest_view_holds_when_ip_limits_cannot_rebuild_the_method(self):
		with patch.object(ip_limits, "limit_of", return_value=None):
			built = ip_limits.build("lms.lms.utils.get_course_details")
		self.assertTrue(public_access._wraps_view(built, "lms.lms.utils.get_course_details"))
		frappe.set_user("Guest")
		try:
			self.assertEqual(built(course=self.course)["instructors"], [])
		finally:
			frappe.set_user("Administrator")
		self.assertTrue(built(course=self.course)["instructors"])
		# A method LMS no longer whitelists is not published again.
		original = frappe.get_attr("lms.lms.utils.get_course_details")
		with patch.object(frappe, "whitelisted", [f for f in frappe.whitelisted if f is not original]):
			self.assertIs(public_access.guarded("lms.lms.utils.get_course_details", original), original)
			with patch.object(frappe, "override_whitelisted_method", return_value="lms.lms.utils.get_course_details"):
				problems = public_access._guest_view_problems()
		self.assertIn(
			"public: /api/method/lms.lms.utils.get_course_details is no longer a whitelisted method -- review its guest view",
			problems,
		)

	def test_instructors_go_at_any_depth(self):
		answer = {"instructors": [1], "courses": [{"name": "c", "instructors": [2], "related": {"instructors": [3]}}]}
		self.assertEqual(
			public_access._without_instructors(answer),
			{"instructors": [], "courses": [{"name": "c", "instructors": [], "related": {"instructors": []}}]},
		)
		deep = inner = {}
		for _level in range(50):
			inner["next"] = {}
			inner = inner["next"]
		inner["instructors"] = [4]
		public_access._without_instructors(deep)
		self.assertEqual(inner["instructors"], [])

	# --- Statistics, jobs, the SPA's pages, the sidebar ------------------------------------------------

	def message(self, method, query=None, sid=None, http="GET"):
		if http == "GET":
			answer = call("GET", f"/api/method/{method}", None, query=query, sid=sid)
		else:
			answer = call("POST", f"/api/method/{method}", None, data=query or {}, sid=sid)
		self.assertEqual(answer["status"], 200, (method, answer["body"][:300]))
		body = json.loads(answer["body"])
		# Frappe leaves "message" out of a method's answer that is None: an answer without it is that,
		# never an error's (an exception's type and traceback; `_server_messages` may be a notice).
		self.assertFalse({"exc", "exc_type", "exception"} & set(body), (method, answer["body"][:300]))
		return body.get("message")

	def test_a_guest_gets_no_statistics(self):
		charts = [{"chart_name": name} for name in ("New Signups", "Course Enrollments", "Certification")]
		charts.append({"chart_name": "New Signups", "timegrain": "Yearly", "from_date": "2000-01-01"})
		# LMS's function does not run for a guest: a chart LMS would refuse answers alike.
		charts.append({"chart_name": "no-such-chart"})
		for http in ("GET", "POST"):
			self.assertEqual(self.message("lms.lms.api.get_chart_details", http=http), {}, http)
			for query in charts:
				self.assertEqual(self.message("lms.lms.utils.get_chart_data", query, http=http), [], (http, query))
			self.assertEqual(self.message("lms.lms.utils.get_course_completion_data", http=http), [], http)
		# Whatever the company opens: never a surface.
		with patch.object(public_access, "opened", return_value=sorted(public_access.SURFACES)):
			self.assertEqual(self.message("lms.lms.api.get_chart_details"), {})
		sid = make_session(self.moderator)
		try:
			details = self.message("lms.lms.api.get_chart_details", sid=sid)
			self.assertGreaterEqual(details["users"], 3)
			self.assertGreaterEqual(details["enrollments"], 1)
			self.assertTrue(self.message("lms.lms.utils.get_chart_data", {"chart_name": "Course Enrollments"}, sid=sid))
			completion = self.message("lms.lms.utils.get_course_completion_data", sid=sid)
			self.assertEqual([row["label"] for row in completion], ["Completed", "In Progress"])
		finally:
			drop_session(sid)

	def lms(self, rest=""):
		return f"/{public_access._lms_path()}" + (f"/{rest}" if rest else "")

	def test_the_statistics_page_sends_a_guest_to_the_sign_in(self):
		lms = public_access._lms_path()
		location = f"/login?redirect-to=%2F{lms}%2Fstatistics"
		for path in (f"/{lms}/statistics", f"/{lms}/statistics/", f"/{lms}/statistics.html", f"/%20{lms}/statistics", f"/{lms}/Statistics"):
			for method in ("GET", "HEAD"):
				self.assert_to_sign_in(call(method, path, None, headers=HTML), (method, path))
			# Any other method is refused: QUERY too (the framework 16.68; a body a redirect would drop).
			for method in ("POST", "QUERY"):
				answer = call(method, path, None, data={"x": "1"}, headers=HTML)
				self.assertEqual(answer["status"], 403, (method, path, answer["body"][:300]))
		self.assertEqual(call("GET", f"/{lms}/statistics", None, headers=HTML)["headers"]["Location"], location)
		# LMS's own /statistics goes there first.
		answer = call("GET", "/statistics", None, headers=HTML)
		self.assertIn(answer["status"], (301, 302))
		self.assertTrue(answer["headers"]["Location"].endswith(f"/{lms}/statistics"), answer["headers"]["Location"])
		for value in ("statistics", "/statistics", " statistics/"):
			self.assert_to_sign_in(call("GET", f"/{lms}", None, query={"app_path": value}, headers=HTML), value)
		for user in (self.learner, self.moderator):
			sid = make_session(user)
			try:
				self.assertEqual(call("GET", f"/{lms}/statistics", None, sid=sid, headers=HTML)["status"], 200, user)
			finally:
				drop_session(sid)
		self.assertEqual(call("GET", self.lms(f"courses/{self.course}"), None, headers=HTML)["status"], 200)

	def test_the_storefront_s_pages_stay_open_to_a_guest_and_the_others_go_to_the_sign_in(self):
		open_pages = [
			"", "courses", f"courses/{self.course}", f"courses/{self.course}/learn/1-1", "batches", f"batches/{self.batch}",
			f"batches/details/{self.batch}", "programs", "programs/any-program", "you",
		]
		for rest in open_pages:
			answer = call("GET", self.lms(rest), None, headers=HTML)
			self.assertEqual(answer["status"], 200, (rest, answer["body"][:300]))
		self.assertEqual(call("GET", self.lms(), None, query={"app_path": f"courses/{self.course}"}, headers=HTML)["status"], 200)
		# What the storefront's pages ask for: a published course, its outline and preview lesson, a batch.
		courses = self.message("lms.lms.utils.get_courses")
		self.assertIn(self.course, [row["name"] for row in courses])
		self.assertEqual(self.message("lms.lms.utils.get_course_details", {"course": self.course})["name"], self.course)
		self.assertGreaterEqual(next(row for row in courses if row["name"] == self.course)["enrollments"], 1)
		outline = self.message("lms.lms.utils.get_course_outline", {"course": self.course})
		self.assertIn(self.lesson, json.dumps(outline))
		lesson = self.message("lms.lms.utils.get_lesson", {"course": self.course, "chapter": 1, "lesson": 1})
		self.assertEqual(lesson["name"], self.lesson)
		self.assertFalse(lesson.get("no_preview") or lesson.get("locked"), lesson)
		self.assertIn(f"Preview{self.key}", lesson["content"])
		batch = self.message("lms.lms.utils.get_batch_details", {"batch": self.batch})
		self.assertEqual(batch["name"], self.batch)
		# The storefront's counts stay (docs/site-policy.md): one student of five seats.
		self.assertEqual((batch["student_count"], batch["seats_left"]), (1, 4))
		batches = {row["name"]: row for row in self.message("lms.lms.utils.get_batches")}
		self.assertEqual(batches[self.batch]["seats_left"], 4)
		closed_pages = [
			"quizzes", "quizzes/x", "quiz/x", "assignments", "assignments/edit/x", "data-import", "setup", "persona",
			"programming-exercises", "programming-exercises/submissions", "settings/users/x", "billing/course/x",
			f"courses/{self.course}/certification", "courses/new", "COURSES/NEW", "courses/import",
			f"courses/{self.course}/chapter/x", f"courses/{self.course}/enrollment/new", "batches/new",
			f"batches/{self.batch}/certificates", "programs/x/edit", "certified-participants", "badges/x/y",
			"no-such-page", "job-openings", f"job-openings/{self.job}", "job-opening/x/edit", "statistics",
		]
		for rest in closed_pages:
			self.assert_to_sign_in(call("GET", self.lms(rest), None, headers=HTML), rest)
		# The SPA page's meta of a quiz or an assignment by app_path (an existence oracle) -- and any
		# app_path that is no route of the storefront.
		for value in ("quizzes/x", "assignments/edit/x", "badges/x/y", " quizzes/x", "nope"):
			self.assert_to_sign_in(call("GET", self.lms(), None, query={"app_path": value}, headers=HTML), value)
			answer = call("POST", self.lms(), None, data={"app_path": value}, headers=HTML)
			self.assertEqual(answer["status"], 403, value)
		# A learner, an instructor and a moderator open them as before.
		for user in (self.learner, self.instructor, self.moderator):
			sid = make_session(user)
			try:
				for rest in ("quizzes", "statistics", "job-openings", "courses/new", "data-import", f"courses/{self.course}"):
					self.assertEqual(call("GET", self.lms(rest), None, sid=sid, headers=HTML)["status"], 200, (user, rest))
				self.assertEqual(call("GET", self.lms(), None, query={"app_path": "quizzes"}, sid=sid, headers=HTML)["status"], 200)
			finally:
				drop_session(sid)

	def test_a_spa_route_is_read_as_vue_router_reads_it(self):
		self.assertTrue(public_access.guest_route_open(""))
		self.assertTrue(public_access.guest_route_open("/courses/"))
		self.assertTrue(public_access.guest_route_open("Courses/X/Learn/1-2"))
		self.assertTrue(public_access.guest_route_open("courses/x/learn/scorm-chapter"))
		for route in ("courses/x/learn/1-2/3", "courses//x", "batches/b/live-class/new", "data-import/doctype", "user/x", None, 3):
			self.assertFalse(public_access.guest_route_open(route), route)
		with patch.object(public_access, "opened", return_value=["jobs"]):
			self.assertTrue(public_access.guest_route_open("job-openings"))
			self.assertTrue(public_access.guest_route_open("job-openings/x"))
			self.assertFalse(public_access.guest_route_open("job-openings/x/applications"))
			self.assertFalse(public_access.guest_route_open("job-opening/x/edit"))

	def test_jobs_are_closed_to_a_guest_unless_the_company_opens_them(self):
		for http in ("GET", "POST"):
			self.assertEqual(self.message("lms.lms.api.get_job_opportunities", http=http), [], http)
			self.assertEqual(self.message("lms.lms.api.get_job_opportunities_count", http=http), 0, http)
			self.assertIsNone(self.message("lms.lms.api.get_job_details", {"job": self.job}, http=http), http)
		self.assert_to_sign_in(call("GET", self.lms("job-openings"), None, headers=HTML), "board")
		self.assert_to_sign_in(call("GET", self.lms(f"job-openings/{self.job}"), None, headers=HTML), "post")
		# The company opens the board: the site config's key, read by every request.
		from frappe.installer import update_site_config

		stored = frappe.get_site_config().get(public_access.PUBLIC_CONFIG)
		update_site_config(public_access.PUBLIC_CONFIG, ["jobs"])
		try:
			self.assertIn(self.job, [job["name"] for job in self.message("lms.lms.api.get_job_opportunities")])
			self.assertEqual(call("GET", self.lms("job-openings"), None, headers=HTML)["status"], 200)
		finally:
			update_site_config(public_access.PUBLIC_CONFIG, stored if stored is not None else "None")
			if stored is None:
				frappe.local.conf.pop(public_access.PUBLIC_CONFIG, None)
			else:
				frappe.local.conf[public_access.PUBLIC_CONFIG] = stored
		self.assertEqual(self.message("lms.lms.api.get_job_opportunities"), [])
		with patch.object(public_access, "opened", return_value=["jobs"]):
			jobs = self.message("lms.lms.api.get_job_opportunities")
			self.assertIn(self.job, [job["name"] for job in jobs])
			self.assertGreaterEqual(self.message("lms.lms.api.get_job_opportunities_count"), 1)
			self.assertEqual(self.message("lms.lms.api.get_job_details", {"job": self.job})["name"], self.job)
			for rest in ("job-openings", f"job-openings/{self.job}"):
				self.assertEqual(call("GET", self.lms(rest), None, headers=HTML)["status"], 200, rest)
			self.assert_to_sign_in(call("GET", self.lms(f"job-openings/{self.job}/applications"), None, headers=HTML), "applications")
		sid = make_session(self.learner)
		try:
			self.assertIn(self.job, [job["name"] for job in self.message("lms.lms.api.get_job_opportunities", sid=sid)])
			self.assertEqual(self.message("lms.lms.api.get_job_details", {"job": self.job}, sid=sid)["name"], self.job)
		finally:
			drop_session(sid)

	def sidebar_rows(self, answer):
		return {row["name1"]: row for row in answer["sidebar_rows"]}

	def test_the_guest_sidebar_hides_what_a_guest_cannot_open(self):
		from sopho_lms import install

		stored = [row.as_dict(no_default_fields=True) for row in frappe.get_single("LMS Settings").sidebar_items]
		results = next(row for row in stored if row.get("route") == install.RESULTS_ROUTE)["name1"]
		guest = self.message("lms.lms.api.get_sidebar_settings")
		rows = self.sidebar_rows(guest)
		for name in ("statistics", "jobs", "quizzes", "assignments", "programming_exercises", "certifications", results):
			self.assertEqual(rows[name]["hidden"], 1, name)
			self.assertIsNone(rows[name]["to"], name)
			self.assertIsNone(rows[name]["icon"], name)
		for name in ("courses", "batches", "home"):
			self.assertEqual(rows[name]["hidden"], 0, name)
		self.assertEqual((guest["statistics"], guest["jobs"]), (0, 0))
		self.assertNotIn(install.RESULTS_ROUTE, json.dumps(guest))
		with patch.object(public_access, "opened", return_value=["jobs"]):
			self.assertEqual(self.sidebar_rows(self.message("lms.lms.api.get_sidebar_settings"))["jobs"]["hidden"], 0)
		for user in (self.learner, self.moderator):
			sid = make_session(user)
			try:
				answer = self.message("lms.lms.api.get_sidebar_settings", sid=sid)
				rows = self.sidebar_rows(answer)
				self.assertEqual((rows["statistics"]["hidden"], rows["jobs"]["hidden"], rows[results]["hidden"]), (0, 0, 0), user)
				self.assertEqual(rows[results]["to"], install.RESULTS_ROUTE)
				self.assertEqual(answer["statistics"], 1)
			finally:
				drop_session(sid)
		# LMS Settings are not written.
		self.assertEqual([row.as_dict(no_default_fields=True) for row in frappe.get_single("LMS Settings").sidebar_items], stored)

	def test_the_guest_view_of_a_sidebar_row_s_target(self):
		closed = public_access.row_closed_to_guests
		lms = public_access._lms_path()
		for target in ("/sopho/results", "sopho/results", "/sopho/results.html", "/%20sopho/gradebook/x", "/sopho", "/sopho/p/x",
			f"/{lms}/statistics", f"/{lms}/quizzes", f"/{lms}/user/x", "/sopho/results?x=1"):
			self.assertTrue(closed({"item_type": "Route", "to": target}), target)
		# LMS's own addresses that redirect into a closed route, and the SPA page by its app_path.
		for target in ("/statistics", "/job-openings", f"/{lms}?app_path=statistics", f"/{lms}?app_path=user/x", f"/{lms}?app_path=quizzes/x"):
			self.assertTrue(closed({"item_type": "Route", "to": target}), target)
		for target in ("/sopho/privacy", "/sopho/privacy.html", f"/{lms}/courses", "/courses", f"/{lms}?app_path=courses",
			"https://other.example/sopho/results", "/about", "", None):
			self.assertFalse(closed({"item_type": "Route", "to": target}), target)
		with patch.object(public_access, "opened", return_value=["jobs"]):
			self.assertFalse(closed({"item_type": "Route", "to": "/job-openings"}))
		# A redirect to another site, and one whose target carries a closed app_path.
		hooks = [{"source": "/away", "target": "https://other.example/lms/statistics"}, {"source": "/back", "target": f"/{lms}?app_path=statistics"}]
		with patch.object(frappe, "get_hooks", side_effect=lambda name=None, *a, **k: hooks if name == "website_redirects" else _hooks(name, *a, **k)):
			self.assertFalse(closed({"item_type": "Route", "to": "/away"}))
			self.assertTrue(closed({"item_type": "Route", "to": "/back"}))
		self.assertTrue(closed({"item_type": "Built-in", "name1": "a-new-one"}))
		self.assertFalse(closed({"item_type": "Built-in", "name1": "courses"}))
		answer = {
			"statistics": 1, "jobs": 1, "courses": 1,
			"sidebar_rows": [
				{"name": "a", "name1": "page", "item_type": "Web Page", "hidden": 0, "to": "/sopho/results", "icon": "x", "web_page": "p"},
				{"name": "b", "name1": "other", "item_type": "Web Page", "hidden": 0, "to": "/about", "icon": "y", "web_page": "q"},
			],
			"web_pages": [{"name": "a", "route": "/sopho/results"}, {"name": "b", "route": "/about"}],
		}
		viewed = public_access.guest_sidebar(answer)
		self.assertEqual([page["name"] for page in viewed["web_pages"]], ["b"])
		self.assertEqual(viewed["sidebar_rows"][0], {"name": "a", "name1": "page", "item_type": "Web Page", "hidden": 1, "to": None, "icon": None, "web_page": None})
		self.assertEqual((viewed["statistics"], viewed["jobs"], viewed["courses"]), (0, 0, 1))
		self.assertEqual(public_access.guest_sidebar([]), [])

	def test_redirects_are_read_as_frappe_reads_them(self):
		from urllib.parse import urlsplit

		closed = public_access.row_closed_to_guests
		lms = public_access._lms_path()

		def row(to):
			return {"item_type": "Route", "to": to}

		def with_rules(hooks, settings):
			rules = [frappe._dict(source=a, target=b, **extra) for a, b, extra in settings]
			return (
				patch.object(frappe, "get_hooks", side_effect=lambda name=None, *a, **k: hooks if name == "website_redirects" else _hooks(name, *a, **k)),
				patch.object(frappe, "get_website_settings", side_effect=lambda key: rules if key == "route_redirects" else None),
			)

		# Website Settings' route_redirects, which a desk user edits, after the apps' hooks.
		hooks, settings = with_rules([], [("old-stats", f"/{lms}/statistics", {}), ("old-home", "/courses", {})])
		with hooks, settings:
			self.assertTrue(closed(row("/old-stats")))
			self.assertTrue(closed(row("/old-stats/")))
			self.assertFalse(closed(row("/old-home")))
			self.assertEqual(public_access._redirected(urlsplit("/old-home")).path, "/courses")
		# The first rule that matches wins: a hook's before a route redirect of the same source.
		hooks, settings = with_rules([{"source": "/same", "target": "/courses"}], [("same", f"/{lms}/statistics", {})])
		with hooks, settings:
			self.assertFalse(closed(row("/same")))
		# A rule that is no mapping, has no source or target, or does not compile is passed over, and
		# the rules after it still apply (Frappe's own would log it).
		broken = ["not a rule", {"target": "/courses"}, {"source": "/x"}, {"source": "(", "target": "/courses"}, {"source": "/x", "target": "\\9"}]
		hooks, settings = with_rules([*broken, {"source": "/after", "target": f"/{lms}/statistics"}], [])
		with hooks, settings:
			self.assertTrue(closed(row("/after")))
			self.assertIsNone(public_access._redirected(urlsplit("/x")))
		# A rule that matches the link but has a target that is no string is skipped too, not read as
		# "None": the rule after it answers.
		hooks, settings = with_rules([{"source": "/nothing", "target": None}, {"source": "/nothing", "target": f"/{lms}/statistics"}], [])
		with hooks, settings:
			self.assertEqual(public_access._redirected(urlsplit("/nothing")).path, f"/{lms}/statistics")
			self.assertTrue(closed(row("/nothing")))
		hooks, settings = with_rules([{"source": 3, "target": "/courses"}, {"source": ["/nothing"], "target": "/courses"}], [])
		with hooks, settings:
			self.assertIsNone(public_access._redirected(urlsplit("/nothing")))
		hooks, settings = with_rules([{"source": "/only-source", "target": None}], [])
		with hooks, settings:
			self.assertIsNone(public_access._redirected(urlsplit("/only-source")))
		# Website Settings' rows are Documents in a site, mappings in a test or a later Frappe: read alike.
		with patch.object(frappe, "get_hooks", side_effect=lambda name=None, *a, **k: [] if name == "website_redirects" else _hooks(name, *a, **k)), patch.object(
			frappe, "get_website_settings", side_effect=lambda key: [{"source": "plain", "target": f"/{lms}/statistics"}] if key == "route_redirects" else None
		):
			self.assertTrue(closed(row("/plain")))
		# An absolute address of the site itself is followed as it is; another site's is not.
		hooks, settings = with_rules([{"source": "/home-abs", "target": f"https://mine.example/{lms}/statistics"}, {"source": "/away-abs", "target": f"https://other.example/{lms}/statistics"}], [])
		with hooks, settings, patch.object(public_access, "_host", return_value="mine.example"):
			self.assertTrue(closed(row("/home-abs")))
			self.assertEqual(public_access._redirected(urlsplit("/home-abs")).netloc, "mine.example")
			self.assertFalse(closed(row("/away-abs")))
		# A relative target is resolved against the link's path, as a browser resolves a Location.
		hooks, settings = with_rules(
			[],
			[("go", f"../{lms}/statistics", {}), ("a/b", "c", {}), ("up/down", f"/x/../{lms}/statistics", {}), ("only-query", "?app_path=statistics", {}), ("frag", "#top", {})],
		)
		with hooks, settings:
			self.assertEqual(public_access._redirected(urlsplit("/go")).path, f"/{lms}/statistics")
			self.assertTrue(closed(row("/go")))
			self.assertEqual(public_access._redirected(urlsplit("/a/b")).path, "/a/c")
			self.assertTrue(closed(row("/up/down")))
			self.assertEqual(public_access._redirected(urlsplit("/frag")).fragment, "top")
			# The link as the browser has it: an encoded slash is no directory, the query stays on a `#`.
			self.assertEqual(public_access._redirected(urlsplit("/a%2Fb")).path, "/c")
			kept = public_access._redirected(urlsplit("/frag?x=1"))
			self.assertEqual((kept.path, kept.query, kept.fragment), ("/frag", "x=1", "top"))
			self.assertEqual(public_access._redirected(urlsplit("/only-query")).path, "/only-query")
		# A route redirect that cannot be read, and Website Settings that raise: the hooks' rules stay.
		hooks, settings = with_rules([{"source": "/after", "target": f"/{lms}/statistics"}], [("only-source", None, {})])
		with hooks, settings:
			self.assertTrue(closed(row("/after")))
		with patch.object(frappe, "get_website_settings", side_effect=RuntimeError), patch.object(
			frappe, "get_hooks", side_effect=lambda name=None, *a, **k: [{"source": "/after", "target": f"/{lms}/statistics"}] if name == "website_redirects" else _hooks(name, *a, **k)
		):
			self.assertTrue(closed(row("/after")))
		# The query a rule forwards is appended as Frappe appends it: after a `#fragment` too, where it
		# is part of the fragment and the SPA page sees no app_path.
		hooks, settings = with_rules([], [("go", f"/{lms}", {"forward_query_parameters": 1}), ("frag", f"/{lms}#top", {"forward_query_parameters": 1})])
		with hooks, settings:
			self.assertTrue(closed(row("/go?app_path=statistics")))
			self.assertFalse(closed(row("/go?app_path=courses")))
			target = public_access._redirected(urlsplit("/frag?app_path=statistics"))
			self.assertEqual((target.path, target.query, target.fragment), (f"/{lms}", "", "top?app_path=statistics"))
			self.assertFalse(closed(row("/frag?app_path=statistics")))

	def test_what_the_sidebar_cover_leans_on_in_lms_is_checked(self):
		self.assertEqual(public_access._sidebar_text_problems(), [])
		real = public_access._lms_file
		store = public_access._SIDEBAR_STORE

		def reading(parts_wanted, replace):
			return lambda *parts: replace(real(*parts)) if parts == parts_wanted else real(*parts)

		def problems(**patches):
			with patch.object(public_access, "_lms_file", **patches):
				return public_access._sidebar_text_problems()

		# The key LMS stores the answer under changed, the resource renamed or rewritten, the file gone.
		source = real(*store)
		self.assertIn("'Sidebar Settings'", source)
		for changed in (
			source.replace("'Sidebar Settings'", "'Sidebar Rows'"),
			source.replace("lms.lms.api.get_sidebar_settings", "lms.lms.api.get_sidebar"),
			source.replace("cache: 'Sidebar Settings',", ""),
			# A longer array is another key (frappe-ui keys the answer by JSON.stringify of the array).
			source.replace("cache: 'Sidebar Settings'", "cache: ['Sidebar Settings', 'v2']"),
			source.replace("cache: 'Sidebar Settings'", "cache: 'Sidebar Settings' + version"),
			source.replace("cache: 'Sidebar Settings'", "cache: ['Sidebar Settings', { version: 2 }]"),
			# A text inside another option's string is no key.
			source.replace("cache: 'Sidebar Settings',", "description: \"cache: 'Sidebar Settings',\", cache: 'Sidebar Rows',"),
			# The old value only in a comment, or the key on another resource.
			source.replace("cache: 'Sidebar Settings',", "// cache: 'Sidebar Settings',\n\t\tcache: 'Sidebar Rows',"),
			source.replace("cache: 'Sidebar Settings',", "").replace("const settings = createResource({", "const settings = createResource({\n\t\tcache: 'Sidebar Settings',"),
		):
			found = problems(side_effect=reading(store, lambda text, changed=changed: changed))
			self.assertTrue(any("no longer stores get_sidebar_settings under 'Sidebar Settings'" in p for p in found), found)
		found = problems(side_effect=reading(store, lambda text: None))
		self.assertEqual([p for p in found if "cache key is not checked" in p], ["public: LMS's SPA store (frontend/src/stores/settings.js) cannot be read -- the sidebar's cache key is not checked"])
		# The same key in another form, and options of the resource that are objects of their own.
		for same in (
			lambda text: text.replace("cache: 'Sidebar Settings'", "cache: ['Sidebar Settings']"),
			lambda text: text.replace("cache: 'Sidebar Settings'", 'cache: [ "Sidebar Settings", ]'),
			lambda text: text.replace("cache: 'Sidebar Settings',", "cache: 'Sidebar Settings', transform: (data) => ({ ...data, cache: 'x' }), onSuccess() { return { url: 'y' } },"),
			lambda text: text.replace("cache: 'Sidebar Settings'", "/* cache: 'x' */ cache: 'Sidebar Settings'"),
			lambda text: text.replace("cache: 'Sidebar Settings',", "cache: 'Sidebar Settings', label: 'a } b { c', note: `x ${y} }`,"),
		):
			self.assertEqual(problems(side_effect=reading(store, same)), [])
		# The hook that puts the script on the sign-in pages.
		hook = "sopho_lms.public_access.add_sign_in_script"
		without = [name for name in _hooks("update_website_context") if name != hook]
		with patch.object(frappe, "get_hooks", side_effect=lambda name=None, *a, **k: without if name == "update_website_context" else _hooks(name, *a, **k)):
			found = public_access._sidebar_text_problems()
		self.assertEqual(len(found), 1, found)
		self.assertIn(f"the update_website_context hook {hook} is gone", found[0])
		# A text LMS no longer has, anywhere: not on the card, not in the .pot, not in the sources.
		text = "A text LMS does not have, 1f6c1a"
		with patch.object(public_access, "REPLACED_TEXTS", {**public_access.REPLACED_TEXTS, text: "x"}):
			found = public_access._sidebar_text_problems()
		self.assertEqual(found, [f"public: {text!r} (public_access.REPLACED_TEXTS) is no longer a text of LMS's SPA -- review the replacement"])
		# The text of the card moved: found in the .pot or the sources. Unreadable sources: said so once.
		replaced = next(iter(public_access.REPLACED_TEXTS))
		self.assertEqual(problems(side_effect=lambda *parts: "" if parts == public_access._SIDEBAR_CARD else real(*parts)), [])
		with patch.object(public_access, "_lms_file", side_effect=lambda *parts: real(*parts) if parts == store else None), patch.object(
			public_access, "_lms_sources_contain", return_value=None
		):
			found = public_access._sidebar_text_problems()
		self.assertEqual(found, ["public: LMS's frontend sources cannot be read -- REPLACED_TEXTS is not checked"])
		with patch.object(public_access, "_lms_file", side_effect=lambda *parts: real(*parts) if parts == store else None), patch.object(
			public_access, "_lms_sources_contain", return_value=True
		):
			self.assertEqual(public_access._sidebar_text_problems(), [])
		self.assertTrue(public_access._lms_sources_contain(replaced))
		# The .pot is LMS's catalogue, regenerated now and then: it stands in for sources that cannot be
		# read, and does not vouch for a text the sources no longer have.
		pot = f'msgid "{replaced}"\nmsgstr ""\n'
		stale = lambda *parts: pot if parts == public_access._MAIN_POT else ("" if parts == public_access._SIDEBAR_CARD else real(*parts))  # noqa: E731
		with patch.object(public_access, "_lms_file", side_effect=stale), patch.object(public_access, "_lms_sources_contain", return_value=False):
			found = public_access._sidebar_text_problems()
		self.assertEqual(found, [f"public: {replaced!r} (public_access.REPLACED_TEXTS) is no longer a text of LMS's SPA -- review the replacement"])
		with patch.object(public_access, "_lms_file", side_effect=stale), patch.object(public_access, "_lms_sources_contain", return_value=None):
			self.assertEqual(public_access._sidebar_text_problems(), [])
		# The text only in a comment, or inside a longer text, is not the card's.
		for kept in (
			f"<!-- {replaced} -->",
			f"<!--\n__('{replaced}')\n-->",
			f"<script>/* __('{replaced}') */</script>",
			f"<template><input accept=\"image/*\"></template><script>/* __('{replaced}') */</script>",
			f"<script>\n\t// __('{replaced}')\n</script>",
			f"__('x {replaced}')",
			f"__('{replaced} x')",
		):
			card = lambda *parts, kept=kept: kept if parts == public_access._SIDEBAR_CARD else real(*parts)  # noqa: E731
			with patch.object(public_access, "_lms_file", side_effect=card), patch.object(public_access, "_lms_sources_contain", return_value=False):
				self.assertEqual(len(public_access._sidebar_text_problems()), 1, kept)
		# A call after code on a line of a .js or .ts file is a comment; in a .vue file's template `//` may
		# be an address, so that is kept.
		call = f"foo() // __('{replaced}')"
		self.assertFalse(public_access._quoted_in(replaced, call, True))
		self.assertTrue(public_access._quoted_in(replaced, call, False))
		# A .vue file's template is no JavaScript: `accept="image/*"` before the text and a block comment in
		# the script after it must not take the text between them out (nor `//` of an address).
		card = (
			f"<template>\n\t<input accept=\"image/*\" />\n\t<a href=\"https://x.test\">{{{{ __('{replaced}') }}}}</a>\n</template>\n"
			"<script setup>\n/* a comment */\nconst x = 1\n</script>\n"
		)
		self.assertTrue(public_access._quoted_in(replaced, card, False))
		# The same in every kind of script block: the text in the script's code is found, in its comments (block, or
		# after code on a line) it is none, and a `<style>` block's comment is none.
		for tag in ("<script>", "<script setup>", '<script setup lang="ts">'):
			head = "<template><input accept=\"image/*\" /></template>\n" + tag + "\n"
			self.assertTrue(public_access._quoted_in(replaced, head + f"const t = __('{replaced}')\n</script>", False), tag)
			self.assertFalse(public_access._quoted_in(replaced, head + f"/* __('{replaced}') */\n</script>", False), tag)
			self.assertFalse(public_access._quoted_in(replaced, head + f"const x = 1 // __('{replaced}')\n</script>", False), tag)
		self.assertFalse(public_access._quoted_in(replaced, f"<template>x</template>\n<style>\n/* __('{replaced}') */\n</style>", False))
		# A `<style>` named in an HTML comment opens no block that swallows the text up to the real one.
		self.assertTrue(public_access._quoted_in(replaced, f"<!-- see <style> below -->\n<template>{{{{ __('{replaced}') }}}}</template>\n<style>\na {{ color: red }}\n</style>", False))
		# ... and the text only in a script's comment is none, with the same template before it.
		commented = card.replace(f"{{{{ __('{replaced}') }}}}", "x").replace("/* a comment */", f"/* __('{replaced}') */")
		self.assertFalse(public_access._quoted_in(replaced, commented, False))
		# One file of the sources that cannot be read is not the folder: the others are still read. A text
		# not found while a file could not be read is not known to be gone; a test file never counts.
		import tempfile
		from pathlib import Path

		with tempfile.TemporaryDirectory() as folder:
			source = Path(folder, "frontend", "src")
			(source / "tests").mkdir(parents=True)
			(source / "a.vue").write_text("x", encoding="utf-8")
			(source / "b.vue").write_text(f"__('{replaced}')", encoding="utf-8")
			(source / "tests" / "c.js").write_text("__('only in a test')", encoding="utf-8")
			(source / "d.test.js").write_text("__('only in another test')", encoding="utf-8")
			original = Path.read_text

			def unreadable(self, *args, **kwargs):
				if self.name == "a.vue":
					raise PermissionError(13, "denied")
				return original(self, *args, **kwargs)

			with patch.object(public_access, "_lms_root", return_value=Path(folder)), patch.object(Path, "read_text", unreadable):
				self.assertTrue(public_access._lms_sources_contain(replaced))
				self.assertIsNone(public_access._lms_sources_contain("A text nobody has, 77b0"))
			with patch.object(public_access, "_lms_root", return_value=Path(folder)):
				self.assertFalse(public_access._lms_sources_contain("A text nobody has, 77b0"))
				self.assertFalse(public_access._lms_sources_contain("only in a test"))
				self.assertFalse(public_access._lms_sources_contain("only in another test"))
			with patch.object(public_access, "_lms_root", return_value=Path(folder, "nowhere")):
				self.assertIsNone(public_access._lms_sources_contain(replaced))
		# The folder the bench is in may be called anything: only the names under frontend/src count.
		with tempfile.TemporaryDirectory() as folder:
			source = Path(folder, "tests", "node_modules", "lms", "frontend", "src")
			source.mkdir(parents=True)
			(source / "card.vue").write_text(f"__('{replaced}')", encoding="utf-8")
			with patch.object(public_access, "_lms_root", return_value=Path(folder, "tests", "node_modules", "lms")):
				self.assertTrue(public_access._lms_sources_contain(replaced))
		# check() carries them all.
		with patch.object(public_access, "_lms_file", side_effect=lambda *parts: None):
			self.assertTrue(any("cache key is not checked" in p for p in public_access.check()))

	def test_the_routes_lms_s_spa_has_and_one_it_adds(self):
		routes = public_access.spa_routes()
		for path in ("/courses/new", "/courses/:courseName/chapter/:chapterName", "/batches/:batchName/certificates", "/user/:username/edit"):
			self.assertIn(path, routes)
		self.assertEqual(
			public_access.route_tree(
				"export const routes = [ { path: '/a', children: [ { path: 'b', children: [{ path: ':c' }] }, { path: '' } ] },"
				" /* { path: '/hidden' } */ { name: 'x', path: '/d', redirect: { path: '/e', query: { path: 'f' } } },"
				" { children: [ { 'path': 'h', component: () => import('x') } ], \"path\": '/g' },"
				" { path: '/i', meta: { title: 'path: /j' } } ]"
			),
			frozenset({"/a", "/a/b", "/a/b/:c", "/d", "/g", "/g/h", "/i"}),
		)
		# A `path` is a route's only on an object of the table or of a `children` array: not in a
		# `meta`, `props`, a function's result, a block, a quoted or function-returned `redirect`.
		self.assertEqual(
			public_access.route_tree(
				"export const routes = [ { path: '/a', meta: { path: '/m' }, props: { path: '/p' },"
				" component: () => ({ path: '/c' }), props: (route) => ({ path: route.query.x }),"
				" beforeEnter: (to) => { return { path: '/b' } }, redirect: (to) => ({ path: '/r' }),"
				" 'redirect': { path: '/q' }, redirect: (to) => { return { path: '/s' } },"
				" children: [ { path: 'k', props: (route) => ({ path: 'z' }) }, { 'path': 'l' } ] },"
				" { name: 'n', path: '/t', 'children': [ { path: 'u' } ] } ]"
			),
			frozenset({"/a", "/a/k", "/a/l", "/t", "/t/u"}),
		)
		# An array inside a route object that is not `children` (an alias list, a list in `meta`)
		# holds no route.
		self.assertEqual(
			public_access.route_tree("export const routes = [ { path: '/a', alias: [ { path: '/b' } ], meta: { items: [ { path: '/c' } ] } } ]"),
			frozenset({"/a"}),
		)
		# An array spread into the table is the table's; a `children` of a `meta`, a `props` or a
		# function's result is no route's.
		self.assertEqual(
			public_access.route_tree(
				"export const routes = [ ...[ { path: '/s', children: [ ...[ { path: 't' } ] ] } ],"
				" { path: '/a', meta: { children: [ { path: '/m' } ] }, props: { 'children': [ { path: '/p' } ] },"
				" beforeEnter: () => ({ children: [ { path: '/f' } ] }), children: [ { path: 'b' } ] } ]"
			),
			frozenset({"/s", "/s/t", "/a", "/a/b"}),
		)
		# What is spread into the table or a route and is not an array written there may hold routes: the
		# source is not read. A spread in a function's body is none of that.
		# A spread of what is no array written there is unparsed: the flag is False, the routes found
		# before it are kept.
		for spread, found in (
			("export const routes = [ ...others, { path: '/a' } ]", {"/a"}),
			("export const routes = [ { path: '/a', children: [ ...more ] } ]", {"/a"}),
			("export const routes = [ { path: '/a', ...common } ]", {"/a"}),
			("export const routes = [ ...[ { path: '/a' } ].concat(more) ]", {"/a"}),
			("export const routes = [ { path: '/a', children: [ ...[ { path: 'b' } ].filter(Boolean) ] } ]", {"/a", "/a/b"}),
		):
			self.assertEqual(public_access.parse_routes(spread), (frozenset(found), False), spread)
			self.assertEqual(public_access.route_tree(spread), frozenset(found), spread)
		self.assertEqual(public_access.parse_routes("export const routes = [ { path: '/a' } ]"), (frozenset({"/a"}), True))
		self.assertEqual(
			public_access.route_tree("export const routes = [ { path: '/a', redirect: (to) => { const { x, ...rest } = to.query; return { ...rest } } } ]"),
			frozenset({"/a"}),
		)
		self.assertEqual(
			public_access.route_tree("export const routes = [ ...[ { path: '/a' } ], ...[ { path: '/b' } ] ]"),
			frozenset({"/a", "/b"}),
		)
		# A name that only ends like the table's or `children`.
		self.assertEqual(
			public_access.route_tree(
				"holder.routes = [ { path: '/h' } ]; holder . routes = [ { path: '/i' } ]; export const routes = [ { path: '/a',"
				" 'menu-children': [ { path: '/m' } ], 'menu children': [ { path: '/n' } ], children: [ { path: 'b' } ] } ]"
			),
			frozenset({"/a", "/a/b"}),
		)
		# Only the table is a table: another top-level array (aliases, a list for a menu) holds no route.
		self.assertEqual(
			public_access.route_tree("const aliases = [ { path: '/alias' } ]; export const routes = [ { path: '/a' } ]; const more = [ { path: '/more' } ]"),
			frozenset({"/a"}),
		)
		# A source whose brackets do not pair up (a regular expression taken for code) is not parsed: the
		# flag is False (check() says so), the routes found stay.
		for broken in (
			"export const routes = [ { path: '/a' ]",
			"export const routes = [ { path: '/a' } ] ]",
			"const re = /[}]/; export const routes = [ { path: '/a' } ]",
		):
			self.assertFalse(public_access.parse_routes(broken)[1], broken)
			self.assertIn("/a", public_access.route_tree(broken), broken)
		# LMS's real table still gives every reviewed route and no other one.
		self.assertEqual(set(public_access.spa_routes()), set(public_access.GUEST_SPA_ROUTES))
		# A route the reading misses keeps its reviewed decision.
		with patch.object(public_access, "spa_routes", return_value={"/courses/:courseName"}):
			self.assertFalse(public_access.guest_route_open("courses/new"))
		# A static child LMS adds under an open route is closed until it is reviewed (the parameter's
		# route would match it).
		with patch.object(public_access, "spa_routes", return_value=routes | {"/courses/clone"}):
			self.assertFalse(public_access.guest_route_open("courses/clone"))
			self.assertTrue(public_access.guest_route_open("courses/a-course"))
			self.assert_to_sign_in(call("GET", self.lms("courses/clone"), None, headers=HTML), "clone")
		# Without LMS's source: GUEST_SPA_ROUTES alone.
		with patch.object(public_access, "spa_routes", return_value=None):
			self.assertTrue(public_access.guest_route_open("courses/x"))
			self.assertFalse(public_access.guest_route_open("courses/new"))
		# A routes.js that does not parse (a spread of a non-literal after the routes it names): the
		# routes the reading found stay in force at runtime -- a static route under an open
		# parametric one is closed, as for a file that parses -- and check() says it cannot be parsed.
		import tempfile
		from pathlib import Path

		def routes_file(source):
			folder = tempfile.TemporaryDirectory()
			self.addCleanup(folder.cleanup)
			(Path(folder.name) / "frontend" / "src").mkdir(parents=True)
			(Path(folder.name) / "frontend" / "src" / "routes.js").write_text(source, encoding="utf-8")
			return patch.object(public_access, "_lms_root", return_value=Path(folder.name))

		table = "export const routes = [ { path: '/batches/:batchName' }, { path: '/batches/compare' }, { path: '/courses/:courseName' }, ...more ]"
		with routes_file(table):
			self.assertEqual(public_access.spa_routes(), {"/batches/:batchName", "/batches/compare", "/courses/:courseName"})
			self.assertFalse(public_access.spa_routes_parsed())
			self.assertFalse(public_access.guest_route_open("batches/compare"))
			self.assertTrue(public_access.guest_route_open("batches/a-batch"))
			self.assertTrue(public_access.guest_route_open("courses/x"))
			found = public_access._navigation_problems()
			self.assertTrue(any("(frontend/src/routes.js) cannot be read or parsed" in p for p in found), found)
		# The same table parsed whole: no such problem for it, and the same decisions.
		with routes_file(table.replace(", ...more", "")):
			self.assertTrue(public_access.spa_routes_parsed())
			self.assertFalse(public_access.guest_route_open("batches/compare"))
			self.assertFalse(any("cannot be read or parsed" in p for p in public_access._navigation_problems()))
		# A file with no route table at all (moved elsewhere, declared another way) is not parsed either: check()
		# says so, rather than that every reviewed route is gone.
		for nothing in ("import { routes } from './elsewhere'\nexport default routes\n", "export const routes = []\n"):
			with routes_file(nothing):
				self.assertEqual(public_access.spa_routes(), set())
				self.assertFalse(public_access.spa_routes_parsed())
				found = public_access._navigation_problems()
				self.assertTrue(any("(frontend/src/routes.js) cannot be read or parsed" in p for p in found), found)
				self.assertFalse(any("is no longer a route" in p for p in found), found)
		# A file that cannot be read at all: None, not parsed.
		with patch.object(public_access, "_lms_root", return_value=Path(tempfile.gettempdir(), "sopho-no-lms-here")):
			self.assertIsNone(public_access.spa_routes())
			self.assertFalse(public_access.spa_routes_parsed())

	def test_the_home_page_and_another_page_s_app_path(self):
		lms = public_access._lms_path()
		with patch("frappe.website.utils.get_home_page", return_value=f"{lms}/statistics"):
			self.assert_to_sign_in(call("GET", "/", None, headers=HTML), "home")
			# A method called through the root is Frappe's RPC, not the home page.
			answer = call("GET", "/", None, query={"cmd": "frappe.ping"})
			self.assertEqual(answer["status"], 200, answer["body"][:300])
			self.assertTrue(public_access.row_closed_to_guests({"item_type": "Route", "to": "/"}))
		with patch("frappe.website.utils.get_home_page", return_value=lms):
			self.assert_to_sign_in(call("GET", "/", None, query={"app_path": "statistics"}, headers=HTML), "home app_path")
		with patch("frappe.website.utils.get_home_page", return_value=f"{lms}/courses"):
			self.assertFalse(public_access.closed_home_page("/"))
			self.assertFalse(public_access.row_closed_to_guests({"item_type": "Route", "to": "/"}))
		# A page of this app or Frappe's reads its own app_path, if any: not the SPA's -- the
		# root too, when the home page is not the SPA's (the sign-in for a guest here).
		for path in ("/sopho/privacy", "/login", "/"):
			for value in ("statistics", f"user/zeb{self.key}"):
				self.assertEqual(call("GET", path, None, query={"app_path": value}, headers=HTML)["status"], 200, (path, value))

	def test_the_sign_in_pages_forget_the_stored_sidebar(self):
		# The root renders the sign-in for a guest by default.
		for path in ("/login", "/update-password", "/"):
			body = call("GET", path, None, headers=HTML)["body"]
			self.assertIn(public_access.FORGET_SIDEBAR_SCRIPT + "?v=", body, path)
		self.assertNotIn(public_access.FORGET_SIDEBAR_SCRIPT, call("GET", self.lms("courses"), None, headers=HTML)["body"])
		from sopho_lms import page_style

		with open(page_style.asset_file(public_access.FORGET_SIDEBAR_SCRIPT), encoding="utf-8") as script:
			source = script.read()
		self.assertIn("'Sidebar Settings'", source)
		self.assertIn("'keyval-store'", source)

	def test_the_sign_up_pages_send_to_the_sign_in(self):
		for path in ("/new-sign-up", "/complete_signup", "/new-sign-up.html", "/%20complete_signup", "/new-sign-up/"):
			answer = call("GET", path, None, headers=HTML)
			self.assertEqual(answer["status"], 302, (path, answer["body"][:200]))
			self.assertTrue(answer["headers"]["Location"].endswith("/login"), (path, answer["headers"]["Location"]))

	def test_lms_s_sidebar_card_offers_no_sign_up(self):
		from frappe.translate import MERGED_TRANSLATION_KEY, get_all_translations

		frappe.cache.delete_value(MERGED_TRANSLATION_KEY)
		for text, english in public_access.REPLACED_TEXTS.items():
			self.assertEqual(get_all_translations("en").get(text), english)
			russian = get_all_translations("ru").get(text)
			self.assertTrue(russian and "регистр" not in russian.lower(), russian)
			georgian = get_all_translations("ka").get(text)
			self.assertTrue(georgian and georgian != text and "რეგისტრ" not in georgian, georgian)

	# --- Checks ------------------------------------------------------------------------------------

	def test_check_is_clean_and_reports_what_would_open_a_surface(self):
		with patch.object(public_access, "site_problems", return_value=[]):
			self.assertEqual(public_access.check(), [])
		self.assertEqual(factory.info()["publicSurfaces"], [])
		with patch.object(frappe.local, "conf", frappe._dict({**frappe.local.conf, public_access.PUBLIC_CONFIG: ["reviews", "everything", [], {}, None, 3]})):
			self.assertEqual(public_access.opened(), ["reviews"])
			self.assertEqual(factory.info()["publicSurfaces"], ["reviews"])
			problems = public_access.check()
			self.assertTrue(any("'everything' is not a surface" in p for p in problems))
			self.assertTrue(any("[] is not a surface" in p for p in problems))
		trimmed = dict(public_access.GUEST_METHODS)
		trimmed.pop("lms.lms.utils.get_reviews")
		trimmed["lms.lms.api.gone"] = "x"
		with patch.object(public_access, "GUEST_METHODS", trimmed):
			problems = public_access.check()
		self.assertTrue(any("get_reviews is a guest method nobody reviewed" in p for p in problems), problems)
		self.assertTrue(any("lms.lms.api.gone (public_access.GUEST_METHODS) is no longer" in p for p in problems), problems)
		frappe.get_doc({"doctype": "Custom DocPerm", "parent": "LMS Course Review", "role": "Guest", "read": 1}).db_insert()
		try:
			self.assertTrue(any("gives Guest a permission on LMS Course Review" in p for p in public_access.check()))
		finally:
			frappe.db.delete("Custom DocPerm", {"parent": "LMS Course Review", "role": "Guest"})
		for hook, said in (("has_website_permission", "has_website_permission hook"), ("auth_hooks", "the auth hook")):
			with patch.object(frappe, "get_hooks", side_effect=lambda name=None, *a, _h=hook, **k: {} if name == _h else _hooks(name, *a, **k)):
				self.assertTrue(any(said in p for p in public_access.check()), hook)

	def test_an_app_that_is_not_on_the_bench_has_no_methods_to_miss(self):
		find = public_access.importlib.util.find_spec
		with patch.object(public_access.importlib.util, "find_spec", side_effect=lambda name, *a: None if name == "payments" else find(name, *a)):
			self.assertEqual(public_access._guest_method_problems(), [])
		# On the bench, a reviewed method that is gone is still said.
		with patch.dict(public_access.GUEST_METHODS, {"lms.gone": "x"}):
			self.assertEqual(len(public_access._guest_method_problems()), 1)

	def test_check_reports_a_new_sidebar_row_a_new_route_and_a_statistics_method_left_open(self):
		with patch.object(public_access, "site_problems", return_value=[]):
			self.assertEqual(public_access._closed_view_problems() + public_access._navigation_problems(), [])
		items = [*_hooks("standard_sidebar_items"), {"name1": "leaderboard", "is_standard": 1, "item_type": "Built-in"}]
		items = [item for item in items if item["name1"] != "contact_us"]
		with patch.object(frappe, "get_hooks", side_effect=lambda name=None, *a, **k: items if name == "standard_sidebar_items" else _hooks(name, *a, **k)):
			problems = public_access._navigation_problems()
		self.assertIn("public: LMS's sidebar row leaderboard is not reviewed for guests (public_access.GUEST_SIDEBAR) -- hidden for a guest until it is", problems)
		self.assertIn("public: contact_us (public_access.GUEST_SIDEBAR) is no longer a built-in sidebar row of LMS -- review the list", problems)
		routes = (public_access.spa_routes() - {"/you"}) | {"/leaderboard"}
		with patch.object(public_access, "spa_routes", return_value=routes):
			problems = public_access._navigation_problems()
		self.assertIn("public: LMS's SPA route /leaderboard is not reviewed for guests (public_access.GUEST_SPA_ROUTES) -- closed to a guest until it is", problems)
		self.assertIn("public: /you (public_access.GUEST_SPA_ROUTES) is no longer a route of LMS's SPA -- review the list", problems)
		self.assertFalse(public_access.guest_route_open("leaderboard"))
		with patch.object(public_access, "spa_routes", return_value=None):
			self.assertTrue(any("(frontend/src/routes.js) cannot be read or parsed" in p for p in public_access._navigation_problems()))
		with patch.object(public_access, "OPEN_SOPHO_PAGES", ("sopho/privacy", "sopho/results")):
			self.assertTrue(any("/sopho/results is shown to a guest" in p for p in public_access._navigation_problems()))
		# An override gone: LMS's answer to a guest.
		url = "lms.lms.api.get_chart_details"
		original = frappe.override_whitelisted_method
		with patch.object(frappe, "override_whitelisted_method", side_effect=lambda m: m if m == url else original(m)):
			problems = public_access.check()
		self.assertTrue(any(f"/api/method/{url} is not overridden" in p for p in problems), problems)
		self.assertTrue(any(f"/api/method/{url} serves a guest without its guest view" in p for p in problems), problems)
		# The statistics: never a surface, never left open, never "counts, fine".
		with patch.object(public_access, "SURFACES", {**public_access.SURFACES, "statistics": "x"}):
			self.assertTrue(any("statistics is a surface" in p for p in public_access._closed_view_problems()))
		views = {**public_access.GUEST_VIEWS, "lms.lms.utils.get_chart_data": "instructors"}
		with patch.object(public_access, "GUEST_VIEWS", views):
			self.assertIn(
				"public: the statistics method lms.lms.utils.get_chart_data is not closed for a guest (STATISTICS_METHODS, GUEST_VIEWS, GUEST_EMPTY, GUEST_METHODS)",
				public_access._closed_view_problems(),
			)
		reasons = {**public_access.GUEST_METHODS, "lms.lms.api.get_chart_details": "counts, no person"}
		with patch.object(public_access, "GUEST_METHODS", reasons):
			self.assertTrue(any("get_chart_details is not closed" in p for p in public_access._closed_view_problems()))
		# Both lists changed together: the fixed list still names it.
		views = {m: s for m, s in public_access.GUEST_VIEWS.items() if m != "lms.lms.api.get_chart_details"}
		with patch.object(public_access, "GUEST_VIEWS", views), patch.object(public_access, "GUEST_METHODS", reasons):
			self.assertTrue(any("get_chart_details is not closed" in p for p in public_access.check()))

	def test_what_opens_the_site_to_anyone(self):
		conf = {key: value for key, value in frappe.local.conf.items() if key not in ("allow_tests", "developer_mode")}
		signup = frappe.db.get_single_value("Website Settings", "disable_signup")
		try:
			with patch.object(frappe.local, "conf", frappe._dict(conf)):
				frappe.db.set_single_value("Website Settings", "disable_signup", 1)
				self.assertEqual(public_access.site_problems(), [])
				frappe.db.set_single_value("Website Settings", "disable_signup", 0)
				self.assertTrue(any("sign-up is open" in p for p in public_access.site_problems()))
			frappe.db.set_single_value("Website Settings", "disable_signup", 1)
			with patch.object(frappe.local, "conf", frappe._dict({**conf, "developer_mode": 1, "allow_tests": True})):
				problems = public_access.site_problems()
			self.assertIn("public: site config allow_tests is on -- never on a company site", problems)
			self.assertIn("public: site config developer_mode is on -- never on a company site", problems)
			with patch.object(frappe, "get_all", side_effect=lambda doctype, *a, **k: ["open_api"] if doctype == "Server Script" else _get_all(doctype, *a, **k)):
				self.assertTrue(any("API Server Script open_api" in p for p in public_access.check()))
		finally:
			frappe.db.set_single_value("Website Settings", "disable_signup", signup)
			frappe.db.commit()

	def test_the_realtime_server_s_reviews(self):
		with patch.object(public_access, "site_problems", return_value=[]):
			self.assertEqual(public_access._realtime_problems(), [])
		trimmed = dict(public_access.WEBSITE_PUBLICATIONS)
		trimmed.pop("frappe.realtime.publish_to_website")
		trimmed["lms.lms.gone"] = "x"
		events = dict(public_access.REALTIME_GUEST_EVENTS)
		events.pop("frappe/realtime/handlers.js:doc_open")
		with patch.object(public_access, "WEBSITE_PUBLICATIONS", trimmed), patch.object(public_access, "REALTIME_GUEST_EVENTS", events):
			problems = public_access._realtime_problems()
		self.assertIn(
			"public: frappe.realtime.publish_to_website publishes into the realtime room every socket joins -- review it (public_access.WEBSITE_PUBLICATIONS)",
			problems,
		)
		self.assertTrue(any("lms.lms.gone (public_access.WEBSITE_PUBLICATIONS) no longer" in p for p in problems), problems)
		self.assertTrue(any("frappe/realtime/handlers.js:doc_open is open to guests" in p for p in problems), problems)
		with patch.object(frappe, "override_whitelisted_method", side_effect=lambda method: method):
			self.assertTrue(any("frappe.realtime.has_permission is not overridden" in p for p in public_access._realtime_problems()))
		from frappe.model import base_document

		with patch.object(base_document, "get_controller", return_value=FrappeDiscussionReply):
			self.assertTrue(any("controller is not discussions.DiscussionReply" in p for p in public_access._realtime_problems()))
		tree = ast.parse(
			"import frappe\nfrom frappe.realtime import get_website_room\n"
			"def a(): frappe.publish_realtime('x', {}, get_website_room())\n"
			"def b(): frappe.publish_realtime('x', room='website')\n"
			"class C:\n\tdef d(self): publish_to_website('x')\n"
			"def e(): frappe.publish_realtime('x', user='Guest')\n"
			"async def f(socket): await socket.emit('x', room=WEBSITE_ROOM)\n"
			"@realtime.on('open', allow_guest=True)\nasync def g(socket): pass\n"
			"@realtime.on('closed')\nasync def h(socket): pass\n"
			"from frappe.realtime import publish_to_website as tell, get_website_room as everyone\n"
			"def i(): tell('x')\n"
			"def j(): frappe.publish_realtime('x', room=everyone())\n"
			"def k(): frappe.realtime.emit_via_redis('x', {}, None)\n"
			"async def l(sio): await sio.emit('x', {}, to='website')\n"
			"def m(): frappe.publish_realtime('x', room=f'website')\n"
			"async def n(sio): await sio.emit('x', to=['website'])\n"
			"def o(room): frappe.realtime.emit_via_redis('x', {}, room)\n"
			"def q(): frappe.realtime.emit_via_redis('x', {}, '')\n"
			"realtime.on('bare', allow_guest=True)(len)\n"
			"realtime.on('closed too')(len)\n"
		)
		read = public_access._read(tree)
		self.assertEqual(read["website"], {"a", "b", "C.d", "f", "i", "j", "k", "l", "m", "n", "q"})
		self.assertEqual(read["events"], {"open", "bare"})
		for line, website in (('io.to("website").emit("x", data);', True), ("socket.nsp.in(WEBSITE_ROOM).emit('x');", True),
				('io.to ("website")', True), ('io\n\t.to(\n\t\t"website"\n\t)', True), ('io./* x */to(/* y */"website")', True),
				('const route = "/*";\nio.to("website").emit("x");\n/* next */', True),
				('const route = "/*";\nio.to(/* room */"website").emit("x");', True),
				('io.to( // the room\n"website")', True), ('const s = "io.to(\\"website\\")";', False),
				('/* io.to("website") */ io.to(room)', True),
				('socket.join(WEBSITE_ROOM);', False), ('io.to(room).emit("x");', False),
				# To every socket, without a room; a list of rooms; a constant of the room.
				('io.emit("x", data);', True), ("realtime.emit(message.event, message.message);", True),
				('socket.nsp.emit("x");', True), ('socket.broadcast.emit("x");', True), ('io.of("/site").emit("x");', True),
				('this.io.emit("x");', True), ('io.to(["website"]).emit("x");', True), ("io.to(WEBSITE).emit('x');", True),
				('io.to(["course:1", "website"]).emit("x");', True), ("io.to([room, WEBSITE_ROOM, other]).emit('x');", True),
				('io.in([\n\t"a",\n\t"website",\n]).emit("x");', True), ('io.to(["course:1", "user:x"]).emit("x");', False),
				('io.to(["my-website"]).emit("x");', False),
				('io.to(["course]1", "website"]).emit("x");', True), ('io.to([rooms[0], "website"]).emit("x");', True),
				('socket.emit("pong");', False), ('io.of(ns).to(room).emit("x");', False), ('audio.emit("x");', False)):
			self.assertEqual(public_access._js_publishes_to_website(line), website, line)
		self.assertEqual(public_access._JS_EVENT_NAME.findall('socket.on(SUBSCRIBE, f); socket.on("ping", g); socket . on (ev.NAME , h)'), ["SUBSCRIBE", "ev.NAME"])

	def test_the_reading_of_guest_methods(self):
		tree = ast.parse(
			"import frappe\nfrom frappe import whitelist\n"
			"@frappe.whitelist(allow_guest=True)\ndef a(): pass\n"
			"@whitelist(allow_guest=True, methods=['POST'])\ndef b(): pass\n"
			"@frappe.whitelist(allow_guest=False)\ndef c(): pass\n"
			"@frappe.whitelist()\ndef d(): pass\n"
			"class E:\n\t@frappe.whitelist(allow_guest=True)\n\tdef f(self): pass\n"
			"@frappe.whitelist(True)\ndef g(): pass\n"
			"from frappe import whitelist as endpoint\n@endpoint(allow_guest=True)\ndef h(): pass\n"
			"@frappe.whitelist(allow_guest=GUESTS)\ndef i(): pass\n"
			"if True:\n\ttry:\n\t\t@frappe.whitelist(allow_guest=True)\n\t\tdef k(): pass\n\texcept Exception: pass\n"
			"l = frappe.whitelist(allow_guest=True)(len)\n"
			"def m():\n\treturn frappe.whitelist(allow_guest=True)(len)\n"
		)
		self.assertEqual(
			public_access._guest_defs(tree), {"a", "b", "E.f", "g", "h", "i", "k", "<whitelist call>", "m.<whitelist call>"}
		)
		# A file read through _scan with no `allow_guest` in it at all.
		import tempfile
		from pathlib import Path

		with tempfile.TemporaryDirectory() as folder:
			path = Path(folder) / "positional.py"
			path.write_text("from frappe import whitelist as endpoint\n@endpoint(True)\ndef j(): pass\n")
			self.assertEqual(public_access._scan(path)["guests"], {"j"})
			self.assertEqual(public_access._scan(Path(folder) / "missing.py")["guests"], {public_access._UNREADABLE})
		# The reading agrees with what Frappe registered for the methods it reviewed.
		for method in ("lms.lms.utils.get_reviews", "frappe.utils.print_format.download_pdf", "frappe.www.contact.send_message"):
			self.assertIn(frappe.get_attr(method), frappe.guest_methods, method)
		# Nothing is left open.
		self.assertEqual(privacy.OPEN, ())


_hooks = frappe.get_hooks
_get_all = frappe.get_all


def without_exc_id(body: str) -> str:
	"""An error answer without its exception's id (one per request)."""
	return re.sub(r"__frappe_exc_id[^0-9a-f]*[0-9a-f]+", "__frappe_exc_id", body)


class GuestSocket:
	"""A socket.io client of a guest (Engine.IO polling, Socket.IO packets by hand) on the site's
	namespace, as a browser without a session opens it: the guest's sid, Origin = Host = the site."""

	def __init__(self, url: str, site: str, sid: str = "Guest"):
		import engineio

		self.namespace = f"/{site}"
		self.received = []
		self.connected = False
		self.client = engineio.Client(request_timeout=10)
		self.client.on("message", self.on_message)
		self.client.connect(
			url,
			headers={"Host": site, "Origin": f"http://{site}", "Cookie": f"sid={sid}", "X-Frappe-Site-Name": site},
			transports=["polling"],
			engineio_path="socket.io",
		)
		self.client.send(f"0{self.namespace},")
		deadline = time.monotonic() + 10
		while not self.connected and time.monotonic() < deadline:
			time.sleep(0.1)
		if not self.connected:
			self.close()
			raise AssertionError(f"the guest's socket was not let in: {self.received}")

	def on_message(self, data):
		if not isinstance(data, str):
			return
		if data.startswith(f"0{self.namespace},"):
			self.connected = True
		elif data.startswith(f"2{self.namespace},"):
			# A Socket.IO EVENT packet (the Engine.IO message's type already taken off).
			self.received.append(json.loads(data[len(f"2{self.namespace},"):]))
		else:
			self.received.append(["<packet>", data])

	def events(self, wait_for: str, seconds: float = 10) -> list:
		"""The events received until `wait_for` came (then a second more), as [event, data]."""
		deadline = time.monotonic() + seconds
		while time.monotonic() < deadline and not any(item[0] == wait_for for item in self.received):
			time.sleep(0.1)
		time.sleep(1)
		got, self.received = [tuple(item[:2]) if len(item) > 1 else (item[0], None) for item in self.received], []
		return got

	def emit(self, event: str, *args):
		self.client.send(f"2{self.namespace}," + json.dumps([event, *args]))

	def close(self):
		try:
			self.client.disconnect()
		except Exception:
			pass
