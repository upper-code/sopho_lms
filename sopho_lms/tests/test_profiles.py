# SPDX-FileCopyrightText: 2026 Egor Surov
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Who sees whose profile (profiles.py) and a document asked for by filters (document_names.py), through
Frappe's WSGI application: LMS's methods of a profile, its page's meta tags, the desk's lookups of users, a
certificate by the generic methods, frappe.client.get by filters. The fixtures are committed (the requests run on their own connections) and deleted after the class -- also when
the class's set-up fails: run on a disposable test site."""

import json
import re
from unittest.mock import patch

import frappe
from frappe.sessions import hash_sid
from frappe.tests import IntegrationTestCase
from lms.lms.test_helpers import BaseTestUtils

from sopho_lms import document_names, lms_compat, privacy, profiles, public_access
from sopho_lms.tests.network import NoNetwork
from sopho_lms.tests.test_cross_site import call, drop_session, make_session

HTML = {"Accept": "text/html"}
CERTIFICATE = profiles.CERTIFICATE
# key -> the roles of the person (LMS Student by LMS itself, taken from `roleless`).
PEOPLE = {
	# The viewers.
	"learner": [], "insider": [], "roleless": [], "moderator": ["Moderator"], "creator": ["Course Creator"],
	"examiner": ["Batch Evaluator"], "manager": ["System Manager"],
	# Instructors and evaluators: of a published course and batch, of an unpublished course and batch.
	"teacher": [], "tutor": [], "assessor": [], "batchassessor": [], "nameless": [],
	"hiddenteacher": [], "hiddentutor": [], "hiddenassessor": [], "former": [], "mistyped": [],
	# Authors of a review: of the published course, of the unpublished one.
	"reviewer": [], "hiddenreviewer": [],
	# Certified: published, not published, published and disabled.
	"certified": [], "unpublished": [], "disabled": [],
	"classmate": [],
}
# Frappe marks every error it answers with a random id.
_ERROR_ID = re.compile(r"(__frappe_exc_id\W+)[0-9a-f]+")
STAFF = ("moderator", "creator", "examiner", "manager")
SHOWN = {"teacher", "tutor", "assessor", "batchassessor", "reviewer", "certified"}
# To the learner enrolled in the unpublished course and batch, besides SHOWN.
SHOWN_INSIDE = {"hiddenteacher", "hiddentutor", "hiddenassessor", "hiddenreviewer"}


class TestProfiles(NoNetwork, IntegrationTestCase):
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
		make = BaseTestUtils
		cls.key = key = frappe.generate_hash(length=8)
		cls.users, cls.courses, cls.batches, cls.certificates, cls.reviews, cls.badges = {}, {}, {}, {}, [], []
		cls.sids = {}
		for who, roles in PEOPLE.items():
			user = make._create_user(f"sopho-prof-{who}-{key}@example.com", f"First{who}{key}", f"Last{who}{key}", roles)
			cls.users[who] = user.name
			frappe.db.set_value(
				"User", user.name, {"username": f"{who}{key}", "bio": f"Bio{who}{key}", "user_image": f"/files/{who}{key}.png"}
			)
		frappe.db.set_value("User", cls.users["nameless"], "username", None)
		frappe.db.delete("Has Role", {"parent": cls.users["roleless"]})
		frappe.clear_cache(user=cls.users["roleless"])
		for who in ("assessor", "batchassessor", "hiddenassessor"):
			make._create_evaluator(cls.users[who])
		for title, teacher, evaluator in (("open", "teacher", "assessor"), ("closed", "hiddenteacher", None)):
			course = make._create_course(title=f"Profiles {title} {key}", instructor=cls.users[teacher]).name
			cls.courses[title] = course
			if evaluator:
				frappe.db.set_value("LMS Course", course, "evaluator", cls.users[evaluator])
		course, closed = cls.courses["open"], cls.courses["closed"]
		cls.instructs(course, "LMS Course", "nameless")
		cls.instructs(course, "LMS Batch", "mistyped")
		cls.instructs(f"no-such-course-{key}", "LMS Course", "former")
		cls.instructs(f"no-such-batch-{key}", "LMS Batch", "former")
		for who in ("learner", "insider", "classmate", "reviewer", "certified", "unpublished", "disabled"):
			make._create_enrollment(cls.users[who], course)
		for who in ("insider", "hiddenreviewer"):
			make._create_enrollment(cls.users[who], closed)
		for title, tutor, evaluator in (("open", "tutor", "batchassessor"), ("closed", "hiddentutor", "hiddenassessor")):
			cls.batches[title] = make._create_batch(
				course, instructor=cls.users[tutor], title=f"Profiles {title} {key}", evaluator=cls.users[evaluator]
			).name
		make._create_batch_enrollment(cls.users["insider"], cls.batches["closed"])
		for who, reviewed in (("reviewer", course), ("hiddenreviewer", closed)):
			frappe.set_user(cls.users[who])
			review = {"doctype": "LMS Course Review", "course": reviewed, "rating": 0.8, "review": f"Review {who}"}
			cls.reviews.append(frappe.get_doc(review).insert(ignore_permissions=True).name)
			frappe.set_user("Administrator")
		for who, published in (("certified", 1), ("disabled", 1), ("unpublished", 0), ("learner", 0)):
			name = make._create_certificate(course, cls.users[who]).name
			frappe.db.set_value(CERTIFICATE, name, {"published": published, "evaluator": cls.users["assessor"]})
			cls.certificates[who] = name
		badge = frappe.new_doc("LMS Badge")
		badge.update({"title": f"Badge {key}", "description": "A badge", "image": "/files/badge.png", "enabled": 0})
		badge.name = badge.title
		badge.db_insert()
		for who in ("certified", "classmate"):
			row = frappe.new_doc("LMS Badge Assignment")
			row.update({"badge": badge.name, "member": cls.users[who], "issued_on": frappe.utils.nowdate(), "badge_description": f"For {who}"})
			row.name = f"sopho-prof-{who}-{key}"
			row.db_insert()
			cls.badges.append(row.name)
		frappe.db.set_value("User", cls.users["disabled"], "enabled", 0)
		frappe.db.set_value("LMS Course", closed, "published", 0)
		frappe.db.set_value("LMS Batch", cls.batches["closed"], "published", 0)
		frappe.db.commit()
		for who in ("learner", "insider", "roleless", *STAFF):
			cls.sids[who] = make_session(cls.users[who])
		cls.sids["Administrator"] = make_session("Administrator")

	@classmethod
	def instructs(cls, parent, parenttype, who):
		row = frappe.new_doc("Course Instructor")
		row.update({"parent": parent, "parenttype": parenttype, "parentfield": "instructors", "idx": 9, "instructor": cls.users[who]})
		row.name = frappe.generate_hash(length=10)
		row.db_insert()

	@classmethod
	def tearDownClass(cls):
		cls.remove_fixtures()
		super().tearDownClass()

	@classmethod
	def remove_fixtures(cls):
		frappe.set_user("Administrator")
		frappe.db.rollback()
		for sid in cls.sids.values():
			drop_session(sid)
		users, courses, batches = (list(found.values()) or [""] for found in (cls.users, cls.courses, cls.batches))
		frappe.db.delete("LMS Course Review", {"course": ("in", courses)})
		frappe.db.delete("LMS Badge Assignment", {"name": ("in", cls.badges or [""])})
		frappe.db.delete("LMS Badge", {"title": f"Badge {cls.key}"})
		frappe.db.delete(CERTIFICATE, {"member": ("in", users)})
		frappe.db.delete("DocShare", {"user": ("in", users)})
		frappe.db.delete("LMS Enrollment", {"member": ("in", users)})
		frappe.db.delete("LMS Batch Enrollment", {"member": ("in", users)})
		frappe.db.delete("Course Instructor", {"instructor": ("in", users)})
		frappe.db.delete("Batch Course", {"parent": ("in", batches)})
		frappe.db.delete("LMS Batch", {"name": ("in", batches)})
		frappe.db.delete("LMS Course", {"name": ("in", courses)})
		frappe.db.delete("Evaluator Schedule", {"parent": ("in", users)})
		frappe.db.delete("Course Evaluator", {"evaluator": ("in", users)})
		# The subjects first: deleting a user retires its subject, which then names no user.
		subjects = frappe.get_all(privacy.SUBJECT, {"user": ("in", users)}, pluck="name")
		for user in cls.users.values():
			frappe.delete_doc("User", user, ignore_permissions=True, force=True, delete_permanently=True)
		for subject in subjects:
			frappe.db.delete(privacy.SUBJECT, {"name": subject})
		frappe.db.commit()

	def setUp(self):
		super().setUp()
		self.give_back()
		self.addCleanup(self.give_back)

	def give_back(self):
		"""What a test wrote and did not commit, and what Frappe keeps of it in this process and in the cache."""
		frappe.set_user("Administrator")
		frappe.db.rollback()
		for user in self.users.values():
			frappe.cache.hdel("user_permissions", user)
		frappe.local.role_permissions = {}
		frappe.clear_messages()

	def committed(self, *rows):
		"""Rows the requests see, deleted after the test. Nothing else the test wrote is committed with them."""
		frappe.db.rollback()

		def delete():
			frappe.db.rollback()
			for row in rows:
				frappe.db.delete(row.doctype, {"name": row.name})
			frappe.db.commit()

		self.addCleanup(delete)
		for row in rows:
			row.db_insert()
		frappe.db.commit()

	def username(self, who) -> str:
		return "administrator" if who == "Administrator" else f"{who}{self.key}"

	def ask(self, viewer, path, method="GET", **request):
		if method != "GET":
			request["headers"] = {**(request.get("headers") or {}), "X-Frappe-CSRF-Token": self.csrf_token(viewer)}
		return call(method, path, None, sid=self.sids[viewer], **request)

	def csrf_token(self, viewer) -> str:
		return frappe.cache.hget("session", hash_sid(self.sids[viewer]))["csrf_token"]

	def method(self, viewer, name, /, **arguments):
		"""(status, message) of a method called by the viewer."""
		answer = self.ask(viewer, f"/api/method/{name}", query=arguments)
		return answer["status"], json.loads(answer["body"]).get("message")

	def details(self, viewer, who):
		return self.method(viewer, "lms.lms.api.get_profile_details", username=self.username(who))

	def assert_alike(self, first, second, names, what):
		"""Two answers equal byte for byte, but for the username each was asked about and the error's random id."""
		bodies = [_ERROR_ID.sub(r"\1", answer["body"]).replace(name, "<name>") for answer, name in zip((first, second), names, strict=True)]
		self.assertEqual(first["status"], second["status"], (what, first["body"][:300]))
		self.assertEqual(bodies[0], bodies[1], what)
		kept = [{k: v for k, v in answer["headers"].items() if k not in ("Date", "Content-Length", "Server-Timing")} for answer in (first, second)]
		for headers, name in zip(kept, names, strict=True):
			for header in headers:
				headers[header] = headers[header].replace(name, "<name>")
		self.assertEqual(kept[0], kept[1], what)

	# --- The rule ------------------------------------------------------------------------------------

	def test_whose_profile_each_person_sees(self):
		everyone = {*PEOPLE, "Administrator"}
		seen = {
			"learner": SHOWN | {"learner", "nameless"},
			"insider": SHOWN | SHOWN_INSIDE | {"insider", "nameless"},
			"roleless": SHOWN | {"roleless", "nameless"},
			**{who: everyone for who in (*STAFF, "Administrator")},
		}
		user = lambda who: self.users.get(who, who)  # noqa: E731
		for viewer, expected in seen.items():
			for who in everyone:
				self.assertIs(profiles.may_see_profile(user(who), user(viewer)), who in expected, (viewer, who))
		for who in everyone:
			self.assertFalse(profiles.may_see_profile(user(who), "Guest"), who)

	def test_a_teacher_sees_the_people_of_their_own_unpublished_course_and_batch(self):
		see = lambda who, viewer: profiles.may_see_profile(self.users[who], self.users[viewer])  # noqa: E731
		self.assertTrue(see("hiddenreviewer", "hiddenteacher"))
		self.assertTrue(see("hiddenassessor", "hiddentutor"))
		self.assertTrue(see("hiddentutor", "hiddenassessor"))
		self.assertFalse(see("hiddenteacher", "hiddentutor"))
		self.assertFalse(see("hiddenteacher", "teacher"))

	def test_every_profile_lms_links_a_learner_to_opens(self):
		for viewer in ("learner", "insider"):
			linked = set()
			for course in self.courses.values():
				linked |= {row["username"] for row in (self.method(viewer, "lms.lms.utils.get_course_details", course=course)[1] or {}).get("instructors", [])}
				linked |= {row["owner_details"]["username"] for row in self.method(viewer, "lms.lms.utils.get_reviews", course=course)[1]}
			for batch in self.batches.values():
				linked |= {row["username"] for row in (self.method(viewer, "lms.lms.utils.get_batch_details", batch=batch)[1] or {}).get("instructors", [])}
			participants = self.method(viewer, "lms.lms.api.get_certified_participants", page_length=500)[1]
			linked |= {row["username"] for row in participants if (row["username"] or "").endswith(self.key)}
			linked.discard(None)
			expected = {"teacher", "tutor", "reviewer", "certified"}
			if viewer == "insider":
				expected |= {"hiddenteacher", "hiddentutor", "hiddenreviewer"}
			self.assertEqual(linked, {self.username(who) for who in expected}, viewer)
			for username in linked:
				status, answer = self.method(viewer, "lms.lms.api.get_profile_details", username=username)
				self.assertEqual((status, answer["username"]), (200, username), viewer)

	# --- The method ----------------------------------------------------------------------------------

	def test_a_profile_shown_is_lms_s_answer(self):
		for who in SHOWN:
			status, answer = self.details("learner", who)
			self.assertEqual(status, 200, who)
			self.assertEqual(answer["full_name"], f"First{who}{self.key} Last{who}{self.key}")
			self.assertNotIn("name", answer)
			# A person without an LMS role gets the same, which LMS itself does not give them.
			self.assertEqual(self.details("roleless", who), (200, answer), who)
		for who in ("learner", "roleless"):
			status, answer = self.details(who, who)
			self.assertEqual((status, answer["name"]), (200, self.users[who]))
		for staff in STAFF:
			for who in ("classmate", "unpublished", "disabled", "hiddenteacher", "Administrator"):
				self.assertEqual(self.details(staff, who)[0], 200, (staff, who))

	def test_a_profile_not_shown_is_answered_as_a_username_nobody_has(self):
		name = "lms.lms.api.get_profile_details"
		addresses = (
			("GET", f"/api/method/{name}", {}), ("POST", f"/api/method/{name}", {}), ("GET", f"/api/method/{name}/", {}),
			("GET", f"/api/v1/method/{name}", {}), ("GET", f"/api/v2/method/{name}", {}), ("POST", f"/api/v2/method/{name}", {}),
			("GET", "/", {"cmd": name}), ("POST", "/", {"cmd": name}), ("GET", "/lms", {"cmd": name}),
		)
		hidden = ("classmate", "former", "mistyped", "hiddenteacher", "hiddentutor", "hiddenassessor", "hiddenreviewer", "unpublished", "disabled", "Administrator")
		for viewer in ("learner", "roleless"):
			for who in hidden:
				username = self.username(who)
				for method, path, extra in addresses if who == "classmate" else addresses[:1]:
					answers = []
					for asked in (username, "nobody-has-this"):
						data = {**extra, "username": asked}
						answers.append(self.ask(viewer, path, method, **({"query": data} if method == "GET" else {"data": data})))
					self.assert_alike(*answers, (username, "nobody-has-this"), (viewer, who, method, path))
					self.assertEqual(answers[0]["status"], 404, (viewer, who, path, answers[0]["body"][:300]))
					self.assertIn(f"User {username} not found", answers[0]["body"])
					self.assertNotIn(f"First{who}", answers[0]["body"])

	def test_an_empty_username_and_the_spaces_around_one(self):
		for username in ("", "  "):
			answer = self.ask("learner", "/api/method/lms.lms.api.get_profile_details", query={"username": username})
			self.assertEqual(answer["status"], 417, answer["body"][:300])
			self.assertIn("Username is required", answer["body"])
		for who, status in (("teacher", 200), ("classmate", 404)):
			answer = self.ask("learner", "/api/method/lms.lms.api.get_profile_details", query={"username": f" {self.username(who)} "})
			self.assertEqual(answer["status"], status, who)

	# --- Badges and certificates ----------------------------------------------------------------------

	def test_badges_of_a_profile(self):
		name = "lms.lms.api.get_badges"
		for member in (self.username("certified"), self.users["certified"]):
			status, answer = self.method("learner", name, member=member)
			self.assertEqual((status, [row["badge_description"] for row in answer]), (200, ["For certified"]))
		missing = self.ask("learner", f"/api/method/{name}", query={"member": "nobody-has-this"})
		self.assertEqual(json.loads(missing["body"]), {"message": []})
		for member in (self.username("classmate"), self.users["classmate"]):
			self.assert_alike(self.ask("learner", f"/api/method/{name}", query={"member": member}), missing, (member, "nobody-has-this"), member)
			self.assertEqual(len(self.method("moderator", name, member=member)[1]), 1)
		# One's own by the address in another case of letters, which LMS takes.
		with self.set_user(self.users["classmate"]):
			own = profiles.get_badges(self.users["classmate"].replace("sopho", "SOPHO"))
		self.assertEqual([row["badge_description"] for row in own], ["For classmate"])
		# LMS shows no badges without an LMS role: alike for everybody.
		asked = (self.username("classmate"), self.username("certified"), "nobody-has-this")
		answers = [self.ask("roleless", f"/api/method/{name}", query={"member": member}) for member in asked]
		self.assertEqual(answers[0]["status"], 403)
		self.assert_alike(answers[0], answers[2], (asked[0], asked[2]), "roleless")
		self.assert_alike(answers[1], answers[2], (asked[1], asked[2]), "roleless")

	def test_certificates_of_a_profile(self):
		name = "lms.lms.api.get_user_certificates"
		answer = self.method("learner", name, username=self.username("certified"))
		self.assertEqual((answer[0], [row["name"] for row in answer[1]]), (200, [self.certificates["certified"]]))
		# The same rows LMS lists for a moderator, and for a person without an LMS role.
		self.assertEqual(answer, self.method("moderator", name, username=self.username("certified")))
		self.assertEqual(answer, self.method("roleless", name, username=self.username("certified")))
		missing = self.ask("learner", f"/api/method/{name}", query={"username": "nobody-has-this"})
		self.assertEqual(json.loads(missing["body"]), {"message": []})
		for who in ("unpublished", "disabled"):
			hidden = self.ask("learner", f"/api/method/{name}", query={"username": self.username(who)})
			self.assert_alike(hidden, missing, (self.username(who), "nobody-has-this"), who)
			self.assertEqual(len(self.method("moderator", name, username=self.username(who))[1]), 1, who)
		# The learner's own, not published.
		own = self.method("learner", name, username=self.username("learner"))[1]
		self.assertEqual([row["name"] for row in own], [self.certificates["learner"]])
		# One's own without an LMS role: none, then one that is not published.
		self.assertEqual(self.method("roleless", name, username=self.username("roleless")), (200, []))
		frappe.db.set_value(CERTIFICATE, self.certificates["learner"], "member", self.users["roleless"])
		with self.set_user(self.users["roleless"]):
			own = profiles.get_user_certificates(self.username("roleless"))
		self.assertEqual([row["name"] for row in own], [self.certificates["learner"]])

	def test_certificates_of_a_profile_keep_the_reader_s_user_permissions(self):
		listed = lambda: [row["name"] for row in profiles.get_user_certificates(self.username("certified"))]  # noqa: E731
		for reader in (self.users["learner"], self.users["roleless"]):
			with self.set_user(reader):
				self.assertEqual(listed(), [self.certificates["certified"]])
			permission = {"doctype": "User Permission", "user": reader, "allow": "LMS Course", "for_value": self.courses["closed"]}
			frappe.get_doc(permission).insert(ignore_permissions=True)
			with self.set_user(reader):
				self.assertEqual(listed(), [], reader)
				# The place of the reader's own certificates is given back.
				self.assertIn(reader, profiles.certificate_query_conditions())

	def test_the_meta_tags_of_a_profile_s_address(self):
		name = "lms.lms.api.get_meta_info"
		rows = []
		addresses = {who: f"user/{self.username(who)}" for who in ("classmate", "teacher", "learner")}
		addresses |= {"part": f"{addresses['classmate']}/certificates", "course": f"courses/{self.courses['open']}", "nobody": f"user/nobody{self.key}"}
		for address in addresses.values():
			row = frappe.new_doc("Website Meta Tag")
			row.update({"parent": address, "parenttype": "Website Route Meta", "parentfield": "meta_tags", "key": "description", "value": f"About {address}"})
			row.name = frappe.generate_hash(length=10)
			rows.append(row)
		self.committed(*rows)
		ask = lambda viewer, address: self.ask(viewer, f"/api/method/{name}", query=dict(zip(("type", "route"), address.split("/", 1), strict=True)))  # noqa: E731
		tags = lambda viewer, address: [row["value"] for row in json.loads(ask(viewer, address)["body"])["message"]]  # noqa: E731
		untagged = ask("learner", "user/untagged")
		self.assertEqual((untagged["status"], json.loads(untagged["body"])), (200, {"message": []}))
		hidden = addresses["classmate"]
		# As the database matches the address: any case, spaces behind it.
		for address in (hidden, hidden.upper(), f"{hidden}  ", f"User/{self.username('classmate').title()} ", addresses["part"]):
			self.assertEqual(tags("moderator", address), [f"About {address.strip().lower()}"], address)
			for viewer in ("learner", "roleless"):
				self.assert_alike(ask(viewer, address), untagged, (address, "user/untagged"), (viewer, address))
		for who in ("teacher", "learner", "course", "nobody"):
			self.assertEqual(tags("learner", addresses[who]), [f"About {addresses[who]}"], who)

	# --- The page -------------------------------------------------------------------------------------

	def test_the_page_of_a_profile_not_shown_is_the_page_of_a_username_nobody_has(self):
		lms = public_access._lms_path()

		def pages(username):
			yield "GET", f"/{lms}/user/{username}", {}
			yield "GET", f"/{lms}/user/{username}/certificates", {}
			yield "GET", f"/%20{lms}/user/{username}", {}
			yield "GET", f"/{lms}/user/{username}.html", {}
			yield "POST", f"/{lms}/user/{username}", {"data": {"x": "1"}}
			yield "GET", f"/{lms}", {"query": {"app_path": f"user/{username}"}}
			yield "POST", f"/{lms}", {"data": {"app_path": f"user/{username}"}}

		nobody = "nobody-has-this"
		for viewer in ("learner", "roleless"):
			for who in ("classmate", "Administrator"):
				username = self.username(who)
				for (method, path, request), (_method, other, asked) in zip(pages(username), pages(nobody), strict=True):
					answer = self.ask(viewer, path, method, headers=HTML, **request)
					self.assertEqual(answer["status"], 200, path)
					self.assert_alike(answer, self.ask(viewer, other, method, headers=HTML, **asked), (username, nobody), (viewer, method, path, request))
					for word in (f"First{who}", f"Bio{who}", f"/files/{who}"):
						self.assertNotIn(word, answer["body"], (viewer, method, path))
		for viewer, who in (("learner", "teacher"), ("learner", "learner"), ("roleless", "roleless"), ("moderator", "classmate")):
			for method, path, request in pages(self.username(who)):
				answer = self.ask(viewer, path, method, headers=HTML, **request)
				for word in (f"First{who}", f"Bio{who}", f"/files/{who}"):
					self.assertIn(word, answer["body"], (viewer, method, path))

	def test_the_page_without_a_person_keeps_the_site_s_own_tags(self):
		"""The address of a profile not shown has no meta tags of its own, a title prefix (Website
		Settings) changes nothing, and a page that is not LMS's keeps its own."""
		username = self.username("classmate")
		context = frappe._dict(name="web_page", meta={"title": "Mine"})
		with self.set_user(self.users["learner"]), patch.dict(frappe.local.form_dict, {"app_path": f"user/{username}"}):
			profiles.keep_page_meta(context)
			self.assertEqual(context.meta, {"title": "Mine"})
			expected = frappe._dict(lms_compat.get("spa_page_context")())
			self.assertIn("First", expected.meta["title"])
			page = frappe._dict(name="_lms", meta=expected.meta, title="Prefix - Title")
			profiles.keep_page_meta(page)
			self.assertEqual(frappe.form_dict.app_path, f"user/{username}")
			frappe.form_dict.app_path = "user/nobody-has-this"
			self.assertEqual(page.meta, lms_compat.get("spa_page_context")().meta)
			# Tags the site keeps for the address itself are not written either.
			tags = {"doctype": "Website Route Meta", "__newname": f"user/{username}", "meta_tags": [{"key": "title", "value": "Kept"}]}
			frappe.get_doc(tags).insert(ignore_permissions=True)
			frappe.form_dict.app_path = f"user/{username}"
			kept = frappe._dict(name="_lms", meta=lms_compat.get("spa_page_context")().meta)
			self.assertEqual(kept.meta["title"], "Kept")
			profiles.keep_page_meta(kept)
			self.assertEqual(kept.meta, page.meta)

	# --- The desk's methods ----------------------------------------------------------------------------

	def test_the_desk_s_lookups_of_users_are_a_system_user_s(self):
		lookups = (
			("frappe.desk.form.load.get_user_info_for_viewers", {"users": json.dumps([self.users["classmate"]])}),
			("frappe.email.get_recipient_avatars", {"emails": json.dumps([self.users["classmate"]])}),
			("frappe.desk.search.get_names_for_mentions", {"search_term": "First"}),
		)
		for name, query in lookups:
			path = f"/api/method/{name}"
			for viewer in ("learner", "moderator"):
				answers = [self.ask(viewer, path, query=asked) for asked in (query, {})]
				self.assertEqual(answers[0]["status"], 403, (viewer, name, answers[0]["body"][:300]))
				self.assert_alike(*answers, ("<name>", "<name>"), (viewer, name))
			self.assertEqual(self.ask("Administrator", path, query=query)["status"], 200, name)
		self.assertEqual(frappe.db.get_value("User", self.users["manager"], "user_type"), "System User")
		answer = self.method("manager", lookups[0][0], **lookups[0][1])[1]
		self.assertEqual(answer[self.users["classmate"]]["name"], self.users["classmate"])

	# --- Certificates by the generic methods -----------------------------------------------------------

	def generic(self, viewer, who):
		"""Every generic way to a certificate: (what, status, body)."""
		name, member = self.certificates[who], self.users[who]
		listed = {"doctype": CERTIFICATE, "fields": '["name", "member", "evaluator", "owner"]', "filters": json.dumps({"name": name})}
		for what, path, query in (
			("get", "/api/method/frappe.client.get", {"doctype": CERTIFICATE, "name": name}),
			("get by filters", "/api/method/frappe.client.get", {"doctype": CERTIFICATE, "filters": json.dumps({"member": member})}),
			("get_list", "/api/method/frappe.client.get_list", listed),
			("get_list by the member", "/api/method/frappe.client.get_list", {**listed, "filters": json.dumps({"member": member})}),
			("get_value", "/api/method/frappe.client.get_value", {"doctype": CERTIFICATE, "fieldname": "member", "filters": json.dumps({"name": name})}),
			("validate_link", "/api/method/frappe.client.validate_link_and_fetch", {"doctype": CERTIFICATE, "docname": name, "fields_to_fetch": '["member", "owner"]'}),
			("resource", f"/api/resource/{CERTIFICATE}/{name}", {}),
			("resource list", f"/api/resource/{CERTIFICATE}", {k: v for k, v in listed.items() if k != "doctype"}),
			("document", f"/api/v2/document/{CERTIFICATE}/{name}", {}),
			("document list", f"/api/v2/document/{CERTIFICATE}", {k: v for k, v in listed.items() if k != "doctype"}),
		):
			answer = self.ask(viewer, path, query=query)
			yield what, answer["status"], answer["body"]

	def test_a_certificate_by_the_generic_methods_is_its_learner_s_and_the_staff_s(self):
		addresses = [self.users["certified"], self.users["unpublished"], self.users["assessor"]]
		for viewer in ("learner", "insider"):
			for who in ("certified", "unpublished"):
				for what, status, body in self.generic(viewer, who):
					self.assertIn(status, (404,) if what == "get by filters" else (200, 403), (viewer, who, what, body[:300]))
					for address in addresses:
						if (what, address) != ("get by filters", self.users[who]):  # the answer repeats the filters asked by
							self.assertNotIn(address, body, (viewer, who, what))
		# The learner's own, though it is not published.
		for what, status, body in self.generic("learner", "learner"):
			self.assertEqual(status, 200, (what, body[:300]))
			self.assertIn(self.users["learner"], body, what)
		for staff in ("moderator", "creator", "examiner"):
			for what, status, body in self.generic(staff, "certified"):
				self.assertEqual(status, 200, (staff, what, body[:300]))
				self.assertIn(self.users["certified"], body, (staff, what))
		# LMS's dialog of an evaluation (Event.vue) asks so.
		filters = {"member": self.users["certified"], "course": self.courses["open"], "batch_name": ["is", "not set"]}
		status, answer = self.method("examiner", "frappe.client.get", doctype=CERTIFICATE, filters=json.dumps(filters))
		self.assertEqual((status, answer["name"]), (200, self.certificates["certified"]))

	def test_a_document_that_names_another_learner_is_judged_by_the_stored_row(self):
		doc = frappe.get_doc(CERTIFICATE, self.certificates["certified"])
		learner = self.users["learner"]
		doc.member = learner
		self.assertFalse(profiles.certificate_has_permission(doc, "read", learner))
		doc.set("__islocal", 1)
		self.assertFalse(profiles.certificate_has_permission(doc, "read", learner))
		self.assertTrue(profiles.certificate_has_permission(doc, "read", self.users["certified"]))
		self.assertTrue(profiles.certificate_has_permission(frappe.new_doc(CERTIFICATE), "create", learner))

	def test_a_certificate_given_to_another_learner_is_that_learner_s(self):
		doc = frappe.get_doc(CERTIFICATE, self.certificates["unpublished"])
		before, after = self.users["unpublished"], self.users["insider"]
		reads = lambda user: (  # noqa: E731
			frappe.has_permission(CERTIFICATE, "read", doc.name, user=user),
			frappe.get_list(CERTIFICATE, filters={"name": doc.name}, pluck="name", user=user) == [doc.name],
		)
		third = self.users["classmate"]
		frappe.share.add_docshare(CERTIFICATE, doc.name, third, flags={"ignore_share_permission": True})
		doc.save(ignore_permissions=True)
		self.assertEqual((reads(before), reads(after), reads(third)), ((True, True), (False, False), (True, True)))
		with self.set_user(self.users["moderator"]):
			doc = frappe.get_doc(CERTIFICATE, doc.name)
			doc.member = after
			doc.save()
		# Whom the staff shared it with keeps it.
		self.assertEqual((reads(before), reads(after), reads(third)), ((False, False), (True, True), (True, True)))
		told = frappe.get_all("Comment", {"reference_doctype": CERTIFICATE, "reference_name": doc.name, "comment_type": "Unshared"}, pluck="content")
		self.assertEqual(len(told), 1)
		self.assertIn(f"Firstunpublished{self.key}", told[0])

	def test_a_published_certificate_is_still_printed(self):
		def prints(viewer, who):
			return self.ask(viewer, "/printview", query={"doctype": CERTIFICATE, "name": self.certificates[who]}, headers=HTML)

		for viewer, who in (("learner", "certified"), ("learner", "learner"), ("moderator", "unpublished")):
			page = prints(viewer, who)
			self.assertEqual(page["status"], 200, (viewer, who, page["body"][:300]))
			self.assertIn(f"First{who}{self.key}", page["body"])
		self.assertEqual(prints("learner", "unpublished")["status"], 403)
		# Frappe's standard format, which prints the fields as they are: by name for another person.
		query = {"doctype": CERTIFICATE, "name": self.certificates["certified"], "format": "Standard"}
		for viewer, by_name in (("learner", True), ("insider", True), ("moderator", False)):
			page = self.ask(viewer, "/printview", query=query, headers=HTML)
			self.assertEqual(page["status"], 200, page["body"][:300])
			self.assertIn(f"Firstcertified{self.key}", page["body"], viewer)
			for who in ("certified", "assessor"):
				(self.assertNotIn if by_name else self.assertIn)(self.users[who], page["body"], (viewer, who))
		own = self.ask("learner", "/printview", query={**query, "name": self.certificates["learner"]}, headers=HTML)
		self.assertIn(self.users["learner"], own["body"])
		# LMS's page of a certificate leads to its print.
		answer = self.ask("learner", "/certificate", query={"certificate_id": self.certificates["certified"]}, headers=HTML)
		self.assertIn(answer["status"], (301, 302))
		self.assertIn(self.certificates["certified"], answer["headers"]["Location"])

	# --- A document by filters (document_names.py) ----------------------------------------------------

	def by_filters(self, viewer, doctype, filters, **more):
		return self.ask(viewer, "/api/method/frappe.client.get", query={"doctype": doctype, "filters": json.dumps(filters), **more})

	def make_live_class(self):
		row = frappe.new_doc("LMS Live Class")
		row.update({"title": f"Live {self.key}", "host": self.users["hiddentutor"], "batch_name": self.batches["closed"], "date": frappe.utils.nowdate()})
		row.name = f"sopho-prof-live-{self.key}"
		row.owner = self.users["hiddentutor"]
		self.committed(row)
		return row.name

	def test_a_document_of_another_person_by_filters_is_answered_as_none(self):
		self.make_live_class()
		nobody = "nobody-has-this"
		asked = (
			(CERTIFICATE, "member", self.users["certified"]), (CERTIFICATE, "member", self.users["unpublished"]),
			("LMS Enrollment", "member", self.users["classmate"]), ("LMS Batch Enrollment", "member", self.users["insider"]),
			("LMS Live Class", "host", self.users["hiddentutor"]), ("User", "name", self.users["classmate"]),
			# A child row, whose parent the framework asks for.
			("LMS Batch Enrollment", "batch", self.batches["closed"]), ("Has Role", "parent", self.users["moderator"]),
		)
		for doctype, field, value in asked:
			self.assertTrue(frappe.db.exists(doctype, {field: value}), (doctype, value))
			for viewer in ("learner", "roleless"):
				for shape in (lambda f, v: {f: v}, lambda f, v: {f: ["like", f"{v}%"]}, lambda f, v: [[f, "=", v]]):
					for more in ({}, {"parent": "User"}):
						answers = [self.by_filters(viewer, doctype, shape(field, looked), **more) for looked in (value, nobody)]
						self.assert_alike(*answers, (value, nobody), (viewer, doctype, field, more))
						# (The framework answers 403 where the person may not read the doctype at all.)
						self.assertIn(answers[0]["status"], (403, 404), (viewer, doctype, answers[0]["body"][:300]))
		self.assertEqual(self.by_filters("learner", CERTIFICATE, {"member": self.users["certified"]})["status"], 404)

	def test_every_address_of_the_method_answers_so(self):
		name = document_names.GET
		value, nobody = self.users["classmate"], "nobody-has-this"
		for method, path, extra in (
			("POST", f"/api/method/{name}", {}), ("GET", f"/api/v1/method/{name}", {}), ("GET", f"/api/v2/method/{name}", {}), ("GET", "/", {"cmd": name}),
		):
			answers = []
			for member in (value, nobody):
				data = {**extra, "doctype": "LMS Enrollment", "filters": json.dumps({"member": member})}
				answers.append(self.ask("learner", path, method, **({"query": data} if method == "GET" else {"data": data})))
			self.assertEqual(answers[0]["status"], 404, (path, answers[0]["body"][:300]))
			self.assert_alike(*answers, (value, nobody), path)

	def test_one_s_own_document_by_filters_is_found(self):
		learner, course = self.users["learner"], self.courses["open"]
		for doctype, filters in (
			(CERTIFICATE, {"member": learner}), (CERTIFICATE, {"course": course}), (CERTIFICATE, [["course", "=", course]]),
			(CERTIFICATE, {"member": learner, "course": course, "batch_name": ["is", "not set"]}), ("LMS Enrollment", {"member": learner}),
		):
			answer = self.by_filters("learner", doctype, filters)
			self.assertEqual(answer["status"], 200, (doctype, filters, answer["body"][:300]))
			found = json.loads(answer["body"])["message"]
			self.assertEqual((found["doctype"], found["member"]), (doctype, learner), filters)
			# The whole document, as by its name.
			self.assertEqual(found, self.method("learner", document_names.GET, doctype=doctype, name=found["name"])[1])
		# By a name, in either argument, and an empty list: the framework's answers.
		own, other = self.certificates["learner"], self.certificates["certified"]
		self.assertEqual(self.method("learner", document_names.GET, doctype=CERTIFICATE, filters=json.dumps(own))[1]["name"], own)
		self.assertEqual(self.method("learner", document_names.GET, doctype=CERTIFICATE, name=other)[0], 403)
		self.assertEqual(self.by_filters("learner", CERTIFICATE, [])["status"], 404)

	def test_a_system_user_gets_the_framework_s_answers_by_filters(self):
		from frappe import client

		with self.set_user(self.users["learner"]):
			settings = frappe.get_meta("LMS Settings")
			self.assertTrue(settings.issingle)
			with patch.object(client, "get", return_value="the framework's") as original, patch.object(document_names, "_first_listed") as listed:
				self.assertEqual(document_names.get("LMS Settings", filters={"x": 1}), "the framework's")
				self.assertEqual(document_names.get("LMS Settings"), "the framework's")
				original.assert_called_with("LMS Settings", None, None, None)
				listed.assert_not_called()
		with self.set_user(self.users["manager"]), patch.object(document_names, "_first_listed") as listed:
			for who in ("classmate", "learner"):
				self.assertEqual(document_names.get("LMS Enrollment", filters={"member": self.users[who]})["member"], self.users[who])
			listed.assert_not_called()
		# The newest first, for both.
		newest = lambda: document_names.get("LMS Enrollment", filters={"member": self.users["insider"]})["name"]  # noqa: E731
		names = []
		for user in ("manager", "insider"):
			with self.set_user(self.users[user]):
				names.append(newest())
		self.assertEqual(names[0], names[1])
		self.assertEqual(names[0], client.get("LMS Enrollment", filters={"member": self.users["insider"]})["name"])

	# --- The realtime rooms (discussions.realtime_has_permission) -------------------------------------

	def test_the_room_of_a_doctype_is_a_system_user_s(self):
		name = "frappe.realtime.has_permission"
		for viewer in ("learner", "roleless", "moderator"):
			self.assertNotEqual(frappe.db.get_value("User", self.users[viewer], "user_type"), "System User")
			for doctype in (CERTIFICATE, "LMS Course", "Discussion Reply"):
				self.assertEqual(self.method(viewer, name, doctype=doctype, name="")[0], 403, (viewer, doctype))
		self.assertEqual(self.method("manager", name, doctype="LMS Course", name=""), (200, True))
		# The room of one document: by the reader's permissions, as the framework decides.
		self.assertEqual(self.method("learner", name, doctype=CERTIFICATE, name=self.certificates["learner"]), (200, True))
		self.assertEqual(self.method("learner", name, doctype="LMS Enrollment", name=frappe.db.get_value("LMS Enrollment", {"member": self.users["learner"]})), (200, True))
		self.assertEqual(self.method("learner", name, doctype=CERTIFICATE, name=self.certificates["certified"])[0], 403)

	# --- The checks -----------------------------------------------------------------------------------

	def test_the_checks_of_documents_and_rooms(self):
		from frappe import client
		from frappe.model.qb_query import DatabaseQuery

		from sopho_lms import discussions

		self.assertEqual((document_names.check(), discussions.check()), ([], []))
		self.assertIn("documents: x", self.checked(document_names, ["documents: x"]))
		self.assertIn("public: x", self.checked(discussions, ["public: x"]))
		self.assertEqual(lms_compat._check_overrides(["get_meta_info"]), [])
		hooks = frappe.get_hooks()
		for hook, value in (("auth_hooks", []), ("override_whitelisted_methods", {})):
			without = {**hooks, hook: value}
			with patch.object(frappe, "get_hooks", side_effect=lambda name=None, default=None, without=without: without.get(name, default)):
				self.assertEqual(len(document_names.check()), 1, hook)
		with patch.object(client, "get", new=lambda doctype, other: None):
			self.assertTrue(any("no longer matches" in problem for problem in document_names.check()))
		with patch.object(client, "get", new=None):
			self.assertTrue(any("is gone" in problem for problem in document_names.check()))
		with patch("frappe.api.v1.get_request_form_data", new=lambda request: None):
			self.assertEqual(len(document_names.check()), 1)
		with patch("frappe.api.v2.update_doc", new=lambda doctype: None):
			self.assertIn("frappe.api.v2.update_doc", document_names.check()[0])
		with patch.object(DatabaseQuery, "execute", new=lambda self, filters: None):
			self.assertTrue(any("no longer called so" in problem for problem in document_names.check()))
		with patch("frappe.model.qb_query.DatabaseQuery", new=None):
			self.assertEqual(len(document_names.check()), 1)
		# What the framework lists and does not open is answered as none.
		with self.set_user(self.users["learner"]), patch.object(document_names, "_first_listed", return_value=self.certificates["certified"]):
			with self.assertRaises(frappe.DoesNotExistError):
				document_names.get(CERTIFICATE, filters={"member": "x"})
		with patch.object(client, "another_get", new=client.get, create=True):
			self.assertEqual(document_names.check(), ["documents: /api/method/frappe.client.another_get runs frappe.client.get: add it to override_whitelisted_methods"])
		for changed in (lambda doctype: None, lambda doctype, *, name, ptype: None, lambda name, doctype, ptype="read": None, None):
			with patch("frappe.realtime.has_permission", new=changed):
				self.assertEqual(len(discussions.check()), 1)
		with patch.object(discussions, "_ASKS_WITHOUT_A_NAME", re.compile("no such text")):
			self.assertEqual(len(discussions.check()), 2)

	def checked(self, module, found) -> list[str]:
		with patch.object(module, "check", return_value=found):
			return public_access.check()

	def test_the_checks(self):
		self.assertEqual(profiles.check(), [])
		self.assertEqual(lms_compat._check_overrides(["get_profile_details", "get_badges", "get_user_certificates"]), [])
		hooks = frappe.get_hooks()
		for hook, key in (("update_website_context", None), ("has_permission", CERTIFICATE), ("permission_query_conditions", CERTIFICATE)):
			without = {**hooks, hook: {**hooks[hook], key: []} if key else []}
			with patch.object(frappe, "get_hooks", side_effect=lambda name=None, default=None, without=without: without.get(name, default)):
				self.assertEqual(len(profiles.check()), 1, hook)
		for event in ("before_print", "on_update"):
			events = {**hooks["doc_events"], CERTIFICATE: {**hooks["doc_events"][CERTIFICATE], event: []}}
			without = {**hooks, "doc_events": events}
			with patch.object(frappe, "get_hooks", side_effect=lambda name=None, default=None, without=without: without.get(name, default)):
				self.assertEqual(len(profiles.check()), 1, event)
		for helper in ("resolve_user", "has_lms_role"):
			with patch(".".join(lms_compat.USED[helper]), new=lambda name, other: None):
				problems = profiles.check()
				self.assertEqual(len(problems), 1, helper)
				self.assertIn(helper, problems[0])
		# A method of LMS that is gone is reported, and the check goes on.
		with patch.dict(lms_compat.USED, {"get_badges": ("lms.lms.api", "no_such_method")}):
			self.assertTrue(any("no_such_method is missing" in problem for problem in lms_compat.check()))
		with patch.dict(lms_compat.USED, {"spa_page_context": ("lms.www._lms", "get_meta")}):
			self.assertEqual(len(profiles.check()), 1)
		with patch("lms.lms.api.get_badges", new=lambda member, other: None):
			self.assertTrue(any("no longer matches LMS's get_badges" in p for p in lms_compat._check_overrides(["get_badges"])))
