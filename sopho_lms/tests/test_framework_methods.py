# SPDX-FileCopyrightText: 2026 Egor Surov
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Which methods of the framework a person without desk access calls (framework_methods.py) and how they name a
document (document_names.guard_structured_names), through Frappe's WSGI application: what the pages ask for goes
on, anything else is refused alike, a System User gets the framework's answers. The fixtures are committed (the
requests run on their own connections) and deleted after the class: run on a disposable test site."""

import io
import json
import re
from types import SimpleNamespace
from unittest.mock import patch

import frappe
from frappe.sessions import hash_sid
from frappe.tests import IntegrationTestCase
from lms.lms.test_helpers import BaseTestUtils

from sopho_lms import closed_features, document_names, framework_methods, privacy, public_access
from sopho_lms.tests.network import NoNetwork
from sopho_lms.tests.test_cross_site import call, drop_session, make_session

REFUSAL = "This is not available on this site."
_ERROR_ID = re.compile(r"(__frappe_exc_id\W+)[0-9a-f]+")
PEOPLE = {"learner": [], "moderator": ["Moderator"], "manager": ["System Manager"]}
WITHOUT_DESK = ("learner", "moderator")
# A method of the framework's that nobody without desk access needs: it takes no argument and names nobody.
CLOSED = "frappe.core.doctype.user.user.get_timezones"
# What frappe-ui's resources call by default (listResource.js, documentResource.js, FileUploader).
FRAPPE_UI = (
	"frappe.client.get", "frappe.client.get_list", "frappe.client.insert", "frappe.client.set_value", "frappe.client.delete",
	"frappe.handler.run_doc_method", "frappe.handler.upload_file",
)
_IMPORT = "frappe.core.doctype.data_import.data_import"
# What LMS's built pages name beside that -> the page, which only a System User has (the import: from its first document,
# a Data Import, on).
SYSTEM_USER_PAGES = {
	**dict.fromkeys(
		(f"{_IMPORT}.{name}" for name in ("form_start_import", "get_import_logs", "get_import_status", "get_preview_from_template", "stop_data_import")),
		"the data import",
	),
	"frappe.client.get_single_value": "the site's setup",
	"frappe.core.doctype.user.user.set_first_password": "the site's setup",
	"frappe.desk.form.load.get_filtered_attachments": "a field no form of LMS has",
	"frappe.desk.form.utils.remove_attach": "the data import",
	"frappe.integrations.frappe_providers.frappecloud_billing.current_site_info": "the hosting's trial banner",
}


def names_in_a_script(text: str) -> set[str]:
	"""The names under `frappe` a built script holds, those put together from parts too: x=`frappe.a.module` and
	`${x}.method`. (A short name may hold another module in another function of the file: every pair counts.)"""
	modules = {}
	for held, module in re.findall(r"([\w$]+)\s*=\s*[\"'`](frappe(?:\.\w+)+)[\"'`]", text):
		modules.setdefault(held, set()).add(module)
	put_together = {f"{module}.{method}" for held, method in re.findall(r"\$\{([\w$]+)\}\.(\w+)", text) for module in modules.get(held, ())}
	return put_together | set(re.findall(r"frappe(?:\.\w+)+", text))


class TestFrameworkMethods(NoNetwork, IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.key = frappe.generate_hash(length=8)
		# An address of this run's own: the framework limits web forms and password changes by it.
		cls.address = f"2001:db8:{cls.key[:4]}:{cls.key[4:]}::1"
		cls.users, cls.sids, cls.made = {}, {}, []
		try:
			for who, roles in PEOPLE.items():
				cls.users[who] = BaseTestUtils._create_user(f"sopho-fm-{who}-{cls.key}@example.com", f"First{who}", "Last", roles).name
			cls.course = BaseTestUtils._create_course(title=f"Methods {cls.key}", instructor=cls.users["moderator"]).name
			chapter = BaseTestUtils._create_chapter(f"Chapter {cls.key}", cls.course).name
			cls.lesson = BaseTestUtils._create_lesson(f"Lesson {cls.key}", chapter, cls.course).name
			BaseTestUtils._create_enrollment(cls.users["learner"], cls.course)
			frappe.db.commit()
		except Exception:
			cls.remove_fixtures()
			raise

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
		users = list(cls.users.values()) or [""]
		for topic in frappe.get_all("Discussion Topic", {"owner": ("in", users)}, pluck="name"):
			frappe.db.delete("Discussion Reply", {"topic": topic})
			frappe.db.delete("Discussion Topic", {"name": topic})
		for name in frappe.get_all("File", {"owner": ("in", users)}, pluck="name"):
			frappe.delete_doc("File", name, ignore_permissions=True, force=True, delete_permanently=True)
		frappe.db.delete("Notification Log", {"for_user": ("in", users)})
		frappe.db.delete("LMS Category", {"category": ("like", f"%{cls.key}")})
		frappe.db.delete("LMS Enrollment", {"member": ("in", users)})
		frappe.db.delete("Course Instructor", {"instructor": ("in", users)})
		if getattr(cls, "course", None):
			frappe.db.delete("Course Lesson", {"course": cls.course})
			frappe.db.delete("Course Chapter", {"course": cls.course})
			frappe.db.delete("LMS Course", {"name": cls.course})
		subjects = frappe.get_all(privacy.SUBJECT, {"user": ("in", users)}, pluck="name")
		for user in cls.users.values():
			frappe.delete_doc("User", user, ignore_permissions=True, force=True, delete_permanently=True)
		for subject in subjects:
			frappe.db.delete(privacy.SUBJECT, {"name": subject})
		frappe.db.commit()

	def setUp(self):
		super().setUp()
		frappe.set_user("Administrator")
		frappe.db.rollback()
		self.sign_in()

	def sign_in(self):
		"""Sessions of the three: Frappe forgets every session with its cache (a rename clears it)."""
		for who, user in self.users.items():
			if who in self.sids:
				drop_session(self.sids[who])
			self.sids[who] = make_session(user)

	def ask(self, who, path, method="GET", **request):
		request["headers"] = {"X-Forwarded-For": self.address, **(request.get("headers") or {})}
		if method not in ("GET", "HEAD"):
			token = frappe.cache.hget("session", hash_sid(self.sids[who]))["csrf_token"]
			request["headers"]["X-Frappe-CSRF-Token"] = token
		return call(method, path, None, sid=self.sids[who], **request)

	def post(self, who, path, body, method="POST"):
		return self.ask(who, path, method, data=json.dumps(body), headers={"Content-Type": "application/json"})

	def message(self, who, name, /, **arguments):
		"""What a method answers the person with, called as LMS's pages call it."""
		answer = self.post(who, f"/api/method/{name}", arguments)
		self.assertEqual(answer["status"], 200, (who, name, answer["body"][:400]))
		return json.loads(answer["body"]).get("message")

	def assert_refused(self, answer, what):
		self.assertEqual(answer["status"], 403, (what, answer["body"][:300]))
		self.assertIn(REFUSAL, answer["body"], what)

	# --- The list -------------------------------------------------------------------------------------

	def test_what_lms_s_pages_name_is_allowed(self):
		named = {name for name in framework_methods.named_by_lms() if self.whitelisted(name)}
		# (The reading finds what it should: one name of each kind of page.)
		for name in ("frappe.client.insert", "frappe.desk.search.search_link", "frappe.sessions.clear", "frappe.utils.print_format.download_pdf"):
			self.assertIn(name, named)
		for name in (*named, *FRAPPE_UI):
			function = closed_features._function_of(name, follows_override=False)
			if not closed_features.closed_module(function.__module__):
				self.assertTrue(framework_methods.may_call(function) or name in framework_methods.QUERIES, name)

	def test_what_lms_s_built_pages_name_is_allowed(self):
		"""The scripts a browser gets hold the framework's and frappe-ui's components LMS uses, too."""
		built = public_access._lms_root() / "lms" / "public" / "frontend"
		if not built.is_dir():
			self.skipTest("LMS's pages are not built on this bench")
		found = set()
		for path in built.rglob("*.js"):
			found |= names_in_a_script(path.read_text(encoding="utf-8", errors="replace"))
		for name in (f"{_IMPORT}.download_template", f"{_IMPORT}.get_import_fields", "frappe.core.api.user_invitation.invite_by_email"):
			self.assertIn(name, found)
		named = {name for name in found if self.whitelisted(name)}
		self.assertGreater(len(named), 20)
		for name in named - set(SYSTEM_USER_PAGES):
			function = closed_features._function_of(name, follows_override=False)
			if not closed_features.closed_module(function.__module__):
				self.assertTrue(framework_methods.may_call(function) or name in framework_methods.QUERIES, name)

	def whitelisted(self, name) -> bool:
		function = closed_features._function_of(name, follows_override=False)
		return function is not None and framework_methods._among(function, frappe.whitelisted)

	def test_a_method_s_name_is_read_in_a_page(self):
		for text in ("'frappe.client.get'", "`/api/method/frappe.client.get?x=1`", 'href="/api/v2/method/frappe.client.get"', "/?a=b&cmd=frappe.client.get"):
			self.assertEqual(framework_methods._NAMED.findall(text), ["frappe.client.get"], text)
		script = "function a(){let x=`frappe.client`;b(`${x}.get`)}function c(){let x='frappe.desk.search';b(`${x}.search_link`,`${y}.z`)}"
		pairs = {f"{module}.{method}" for module in ("frappe.client", "frappe.desk.search") for method in ("get", "search_link")}
		self.assertLessEqual(pairs, names_in_a_script(script))

	def test_the_list_is_what_a_person_without_desk_access_calls(self):
		"""Of the framework's methods loaded here: the listed ones and the guests', no other."""
		config = self.config(None)
		config.start()
		self.addCleanup(config.stop)
		for function in list(frappe.whitelisted):
			if framework_methods.of_the_framework(function) and ".tests." not in function.__module__:
				listed = framework_methods.name_of(function) in framework_methods.METHODS
				self.assertIs(framework_methods.may_call(function), listed or function in frappe.guest_methods, function)
			elif not framework_methods.of_the_framework(function):
				self.assertTrue(framework_methods.may_call(function), function)

	# --- Refused ---------------------------------------------------------------------------------------

	def test_a_method_not_listed_is_refused_alike_by_every_way(self):
		ways = (
			("GET", f"/api/method/{CLOSED}", {}), ("POST", f"/api/method/{CLOSED}", {}), ("GET", f"/api/method/{CLOSED}/", {}),
			("GET", f"/api/v1/method/{CLOSED}", {}), ("GET", f"/api/v2/method/{CLOSED}", {}), ("POST", f"/api/v2/method/{CLOSED}", {}),
			("GET", f"/api/v2/method/User/{CLOSED.rpartition('.')[2]}", {}), ("GET", "/", {"cmd": CLOSED}), ("POST", "/", {"cmd": CLOSED}), ("GET", "/lms", {"cmd": CLOSED}),
		)
		for who in WITHOUT_DESK:
			self.assertNotEqual(frappe.db.get_value("User", self.users[who], "user_type"), "System User")
			for method, path, extra in ways:
				bodies = []
				for arguments in ({}, {"doctype": "User", "name": self.users["manager"]}, {"doctype": "User", "name": "nobody"}, {"filters": "no json"}):
					asked = {**extra, **arguments}
					answer = self.ask(who, path, method, **({"query": asked} if method == "GET" else {"data": asked}))
					self.assert_refused(answer, (who, method, path, arguments))
					bodies.append(_ERROR_ID.sub(r"\1", answer["body"]))
				self.assertEqual(len(set(bodies)), 1, (who, method, path))
			# Every method that is refused, before it runs: none is called here.
			for name in ("frappe.client.get_password", "frappe.desk.reportview.get", "frappe.desk.form.load.getdoc", "frappe.model.mapper.make_mapped_doc", "frappe.get_doc"):
				self.assert_refused(self.ask(who, f"/api/method/{name}"), (who, name))

	def test_a_method_not_listed_is_refused_when_another_runs_it(self):
		link = {"doctype": "LMS Course", "txt": "x"}
		relays = (
			("GET", "frappe.desk.search.search_link", {**link, "query": CLOSED}),
			("GET", "frappe.desk.search.search_widget", {**link, "query": CLOSED}),
			("GET", "frappe.client.validate_link_and_fetch", {"doctype": "LMS Course", "docname": "x", "query": CLOSED}),
			("POST", "upload_file", {"method": CLOSED}),
			# Also one they may call themselves: a query is another call.
			("GET", "frappe.desk.search.search_link", {**link, "query": document_names.GET}),
		)
		for who in WITHOUT_DESK:
			for method, name, asked in relays:
				self.assert_refused(self.ask(who, f"/api/method/{name}", method, **({"query": asked} if method == "GET" else {"data": asked})), (who, name))
		# An app's query and the listed one go on; the listed one is a query alone.
		for query in ("lms.lms.api.search_currencies", *framework_methods.QUERIES):
			doctype = "Currency" if query.startswith("lms.") else "Address"
			answer = self.ask("moderator", "/api/method/frappe.desk.search.search_link", query={"doctype": doctype, "txt": "", "query": query, "filters": "{}"})
			self.assertNotIn(REFUSAL, answer["body"], query)
			self.assertEqual(answer["status"], 200, (query, answer["body"][:300]))
		for query in framework_methods.QUERIES:
			self.assert_refused(self.ask("learner", f"/api/method/{query}"), query)

	def test_the_framework_answers_everybody_else(self):
		# A System User, whatever roles.
		self.assertEqual(frappe.db.get_value("User", self.users["manager"], "user_type"), "System User")
		self.assertIn("timezones", self.message("manager", CLOSED))
		answer = self.ask("manager", "/api/method/frappe.desk.search.search_widget", query={"doctype": "User", "txt": "", "query": CLOSED})
		self.assertNotIn(REFUSAL, answer["body"])
		answer = self.post("manager", "/api/method/frappe.client.get_list", {"doctype": "User", "name": {"a": "b"}})
		self.assertNotIn(REFUSAL, answer["body"])
		# A guest: the framework's own refusal, and what it opens.
		answer = call("GET", f"/api/method/{CLOSED}", None)
		self.assertEqual(answer["status"], 403)
		self.assertNotIn(REFUSAL, answer["body"])
		for who in WITHOUT_DESK:
			self.assertEqual(self.ask(who, "/api/method/frappe.client.get_time_zone")["status"], 200)
			self.assertEqual(self.ask(who, "/api/method/ping")["status"], 200)
			self.assertEqual(self.ask(who, "/api/v2/method/ping")["status"], 200)
			# A name the framework finds nothing under: its own answer.
			self.assertNotIn(REFUSAL, self.ask(who, "/api/method/frappe.no_such_method")["body"])

	def guard(self, name, rule=framework_methods.guard_framework_methods, /, **arguments):
		"""The rule itself, on a request made here: this process's site config and hooks."""
		request = SimpleNamespace(method="GET", path=f"/api/method/{name}", environ=None, headers={})
		with self.set_user(self.users["learner"]), patch.object(frappe.local, "request", request, create=True), patch.object(frappe.local, "form_dict", frappe._dict(arguments)):
			rule()

	def test_a_script_of_the_site_is_not_concerned(self):
		"""An API Server Script runs in the place of a function of the same name."""
		from frappe.core.doctype.server_script import server_script_utils

		asked = {"document": {"name": ["x"]}}
		for name in ("build_response", CLOSED):
			with self.assertRaises(frappe.PermissionError):
				self.guard(name)
			with patch.object(server_script_utils, "get_server_script_map", return_value={"_api": {name: "a script"}}):
				self.guard(name)
				self.guard(name, document_names.guard_structured_names, **asked)
				with self.assertRaises(frappe.PermissionError):
					self.guard("frappe.desk.form.load.getdoc")

	def test_an_override_does_not_change_who_is_asked(self):
		"""A name is an app's when the framework has it neither by itself nor after the override."""
		app_s, names = "lms.lms.api.get_badges", document_names.guard_structured_names
		self.guard(app_s, names, name=["x"])
		with patch.object(frappe, "override_whitelisted_method", side_effect=lambda name: document_names.GET + "_list" if name == app_s else name):
			with self.assertRaises(frappe.PermissionError):
				self.guard(app_s, names, name=["x"])

	def test_the_company_adds_a_method(self):
		guard = self.guard
		mapper = "frappe.model.mapper.make_mapped_doc"
		for value in (None, CLOSED, [3, "frappe.desk.form.load.getdoc"]):
			with self.config(value), self.assertRaises(frappe.PermissionError):
				guard(CLOSED)
		with self.config([CLOSED, mapper]):
			guard(CLOSED)
			guard("frappe.core.doctype.user.user.get_timezones", x="1")
			with self.assertRaises(frappe.PermissionError):
				guard("frappe.desk.form.load.getdoc")
			# What an added method runs for the request is not added with it.
			guard(mapper, method="lms.lms.api.get_badges")
			with self.assertRaises(frappe.PermissionError):
				guard(mapper, method=CLOSED)

	def config(self, value):
		return patch.dict(frappe.local.conf, {framework_methods.METHODS_CONFIG: value})

	# --- The pages' own requests -----------------------------------------------------------------------

	def test_the_requests_of_the_pages_go_on(self):
		text = json.dumps({"doctype": "Example", "name": ["a", "b"], "parent": {"c": "d"}})
		for who in WITHOUT_DESK:
			user = self.users[who]
			topic = self.message(who, "frappe.client.insert", doc={"doctype": "Discussion Topic", "title": text, "reference_doctype": "Course Lesson", "reference_docname": self.lesson})
			reply = self.message(who, "frappe.client.insert", doc=json.dumps({"doctype": "Discussion Reply", "topic": topic["name"], "reply": text}))
			self.assertIn("Example", reply["reply"])
			self.assertEqual(self.message(who, "frappe.client.get", doctype="Discussion Topic", name=topic["name"])["title"], topic["title"])
			filters = {"owner": user, "name": ["in", [topic["name"]]]}
			self.assertEqual(self.message(who, "frappe.client.get_list", doctype="Discussion Topic", filters=filters, fields=["name", "title"])[0]["name"], topic["name"])
			self.assertEqual(self.message(who, "frappe.client.get_count", doctype="Discussion Topic", filters=filters), 1)
			self.assertEqual(self.message(who, "frappe.client.get_value", doctype="Discussion Topic", filters=filters, fieldname=["name", "title"])["name"], topic["name"])
			self.assertIn("has_permission", self.message(who, "frappe.client.has_permission", doctype="LMS Course", docname=self.course))
			self.assertEqual(len(self.message(who, "frappe.desk.search.search_link", doctype="Course Chapter", txt=self.key)), 1)
			self.assertEqual(self.message(who, "frappe.website.doctype.discussion_topic.discussion_topic.submit_discussion", doctype="Course Lesson", docname=self.lesson, reply=text, title="x", topic_name=topic["name"]), topic["name"])
			self.message(who, "frappe.website.doctype.discussion_reply.discussion_reply.delete_message", reply_name=reply["name"])
			# One's own account, notifications and session.
			log = frappe.new_doc("Notification Log")
			log.update({"for_user": user, "subject": "x", "type": "Alert"})
			log.insert(ignore_permissions=True)
			frappe.db.commit()
			self.message(who, "frappe.desk.doctype.notification_log.notification_log.mark_as_read", docname=log.name)
			self.message(who, "frappe.desk.doctype.notification_log.notification_log.mark_all_as_read")
			frappe.db.rollback()
			self.assertEqual(frappe.db.get_value("Notification Log", log.name, "read"), 1)
			self.message(who, "frappe.onboarding.update_user_onboarding_status", steps="[]", appName="learning")
			self.assertIn("learning_onboarding_status", self.message(who, "frappe.onboarding.get_onboarding_status"))
			self.assertIsInstance(self.message(who, "frappe.apps.get_apps"), list)
			self.assertEqual(self.message(who, "frappe.auth.get_logged_user"), user)
			self.message(who, "frappe.sessions.clear") if who == "learner" else None
			# The profile's web form.
			answer = self.ask(who, "/api/method/frappe.website.doctype.web_form.web_form.accept", "POST", data={"web_form": "edit-profile", "data": json.dumps({"doctype": "User", "name": user, "first_name": "New", "last_name": text})})
			self.assertEqual(answer["status"], 200, (who, answer["body"][:300]))
			frappe.db.rollback()
			self.assertEqual(frappe.db.get_value("User", user, "first_name"), "New")
			# An upload, and the same by the framework's own names of it.
			for path in ("/api/method/upload_file", "/api/v2/method/upload_file"):
				answer = self.ask(who, path, "POST", data={"file": (io.BytesIO(b"text"), f"{self.key}.txt"), "is_private": "1"})
				self.assertEqual(answer["status"], 200, (who, path, answer["body"][:300]))
			for method, path in (("GET", "/api/resource/Discussion Topic"), ("GET", f"/api/v2/document/Discussion Topic/{topic['name']}"), ("GET", "/api/v2/doctype/Discussion Topic/count")):
				self.assertEqual(self.ask(who, path, method)["status"], 200, (who, path))

	def test_the_upload_dialog_lists_the_person_s_files(self):
		uploaded = {}
		for who in WITHOUT_DESK:
			answer = self.ask(who, "/api/method/upload_file", "POST", data={"file": (io.BytesIO(who.encode()), f"{who}-{self.key}.txt"), "is_private": "1"})
			self.assertEqual(answer["status"], 200, (who, answer["body"][:300]))
			uploaded[who] = json.loads(answer["body"])["message"]["name"]
		frappe.db.rollback()
		for who, name in uploaded.items():
			self.assertEqual(frappe.db.get_value("File", name, ["owner", "is_private"]), (self.users[who], 1))
		for who, name in uploaded.items():
			for method, asked in (("get_files_in_folder", {"folder": "Home", "page_length": 500}), ("get_files_by_search_text", {"text": self.key})):
				answer = self.message(who, f"frappe.core.api.file.{method}", **asked)
				listed = {file["name"] for file in (answer["files"] if isinstance(answer, dict) else answer)}
				self.assertIn(name, listed, (who, method))
				self.assertFalse(listed & (set(uploaded.values()) - {name}), (who, method))

	def test_the_change_of_a_password(self):
		from frappe.utils.password import check_password, update_password

		old, new = (f"{frappe.generate_hash(length=20)}-Aa1" for _ in range(2))
		update_password(self.users["learner"], old)
		frappe.db.commit()
		self.message("learner", "frappe.core.doctype.user.user.update_password", old_password=old, new_password=new)
		frappe.db.rollback()
		self.assertEqual(check_password(self.users["learner"], new), self.users["learner"])

	def test_a_moderator_edits(self):
		category = self.message("moderator", "frappe.client.insert", doc={"doctype": "LMS Category", "category": f"First {self.key}"})
		new = f"Second {self.key}"
		self.assertEqual(self.message("moderator", "frappe.client.rename_doc", doctype="LMS Category", old_name=category["name"], new_name=new), new)
		self.sign_in()
		text = json.dumps({"name": {"a": "b"}, "blocks": [{"name": ["x"]}]})
		for asked in ({"fieldname": "description", "value": text}, {"fieldname": {"description": text}}, {"fieldname": json.dumps({"description": text})}):
			answer = self.message("moderator", "frappe.client.set_value", doctype="LMS Course", name=self.course, **asked)
			self.assertEqual(answer["name"], self.course)
		document = self.message("moderator", "frappe.client.get", doctype="LMS Course", name=self.course)
		self.assertEqual(self.message("moderator", "frappe.client.save", doc=document)["name"], self.course)
		self.assertIsInstance(self.message("moderator", "frappe.client.get_list", doctype="LMS Category", fields=["name"]), list)
		# A document's method, by the framework's two ways.
		third, fourth = f"Third {self.key}", f"Fourth {self.key}"
		answer = self.post("moderator", "/api/method/run_doc_method", {"dt": "LMS Category", "dn": new, "method": "rename", "args": json.dumps({"name": third})})
		self.assertEqual(answer["status"], 200, answer["body"][:400])
		self.sign_in()
		document = self.message("moderator", "frappe.client.get", doctype="LMS Category", name=third)
		answer = self.post("moderator", "/api/v2/method/run_doc_method", {"document": document, "method": "rename", "kwargs": {"name": fourth}})
		self.assertEqual(answer["status"], 200, answer["body"][:400])
		self.sign_in()
		frappe.db.rollback()
		self.assertTrue(frappe.db.exists("LMS Category", fourth))
		self.message("moderator", "frappe.client.delete", doctype="LMS Category", name=fourth)
		# The import page: the template.
		self.message("moderator", f"{_IMPORT}.get_import_fields", doctype="LMS Course")
		asked = {"doctype": "LMS Course", "export_fields": json.dumps({"LMS Course": ["title"]}), "export_records": "blank_template", "file_type": "CSV"}
		answer = self.ask("moderator", f"/api/method/{_IMPORT}.download_template", query=asked)
		self.assertEqual(answer["status"], 200, answer["body"][:300])
		self.assertIn("Title", answer["body"])
		self.assertNotIn(self.key, answer["body"])
		# Without the rights on the doctype: the framework's refusal, no record.
		answer = self.ask("learner", f"/api/method/{_IMPORT}.download_template", query={**asked, "export_records": "all"})
		self.assertEqual(answer["status"], 403, answer["body"][:300])
		self.assertNotIn(REFUSAL, answer["body"])
		self.assertNotIn(f"Methods {self.key}", answer["body"])
		answer = self.ask("moderator", "/api/method/frappe.core.api.user_invitation.get_pending_invitations", query={"app_name": "lms"})
		self.assertEqual(answer["status"], 200, answer["body"][:300])

	# --- A document is named by its name ---------------------------------------------------------------

	def test_an_object_in_the_place_of_a_name_is_refused(self):
		for value in ({"a": "b"}, ["a", "b"], {}, []):
			document = {"doctype": "Discussion Topic", "name": value}
			rows = {"doctype": "Discussion Topic", "rows": [{"name": value}]}
			for path, body in (
				("/api/method/frappe.client.get", {"doctype": "Discussion Topic", "name": value}),
				("/api/method/frappe.client.insert", {"doc": document}), ("/api/method/frappe.client.insert", {"doc": json.dumps(document)}),
				("/api/method/frappe.client.save", {"doc": rows}), ("/api/method/frappe.client.insert", {"doc": {"doctype": "X", "parent": value}}),
				("/api/method/frappe.client.set_value", {"doctype": "Discussion Topic", "name": "x", "fieldname": {"name": value}}),
				("/api/method/run_doc_method", {"docs": json.dumps(document), "method": "x"}), ("/api/v2/method/run_doc_method", {"document": document, "method": "x"}),
				("/api/method/upload_file", {"doctype": "Discussion Topic", "docname": value}),
				("/api/method/frappe.website.doctype.web_form.web_form.accept", {"web_form": "x", "data": json.dumps(document)}),
				("/api/resource/Discussion Topic", document), ("/api/resource/Discussion Topic", {"data": document}), ("/api/v2/document/Discussion Topic", document),
			):
				self.assert_refused(self.post("learner", path, body), (path, body))
			row = {"rows": [{"name": value}]}
			for method, path in (("POST", "/api/resource/LMS Course"), ("PUT", f"/api/resource/LMS Course/{self.course}"), ("POST", "/api/v2/document/LMS Course"), ("PUT", f"/api/v2/document/LMS Course/{self.course}"), ("PATCH", f"/api/v2/document/LMS Course/{self.course}")):
				self.assert_refused(self.post("learner", path, row, method), (method, path))
			for name, arguments in (
				("frappe.client.rename_doc", ("old_name", "new_name")),
				("frappe.website.doctype.discussion_topic.discussion_topic.submit_discussion", ("topic_name", "reply_name")),
				("frappe.website.doctype.discussion_reply.discussion_reply.delete_message", ("reply_name",)),
				("frappe.integrations.doctype.google_calendar.google_calendar.authorize_access", ("g_calendar",)),
			):
				for argument in arguments:
					self.assert_refused(self.post("learner", f"/api/method/{name}", {argument: value}), (name, argument))
			for body in (document, {"data": json.dumps(document)}, {"data": document}):
				self.assert_refused(self.post("learner", "/api/resource/Discussion Topic/x", body, "PUT"), body)
			# The argument of a form, and a body that is JSON whatever it is called.
			answer = self.ask("learner", "/api/resource/Discussion Topic/x", "PUT", data={"data": json.dumps(document)})
			self.assert_refused(answer, "form")
			answer = self.ask("learner", "/api/resource/Discussion Topic/x", "PUT", data=json.dumps(document), headers={"Content-Type": "text/plain"})
			self.assert_refused(answer, "text")
			answer = self.post("learner", "/printview", document)
			self.assertEqual(answer["status"], 403, answer["body"][:300])

	def test_what_is_nested_too_deep_is_refused(self):
		for form in ({"doc": "[" * 100000}, {"docs": '{"a":' * 100000}):
			with self.assertRaises(RecursionError):
				document_names._names_by_objects(form)
		answer = self.ask("learner", "/api/method/frappe.client.insert", "POST", data={"doc": "[" * 100000})
		self.assert_refused(answer, "nested")

	def test_requests_that_name_documents_as_usual(self):
		rule, dump = document_names._names_by_objects, json.dumps
		for form in (
			{"doctype": "LMS Course", "filters": {"name": ["in", ["a", "b"]]}}, {"doctype": "LMS Course", "filters": dump({"name": ["in", ["a"]]})},
			{"doctype": "LMS Course", "name": "a", "fieldname": dump({"title": "x"})}, {"doc": dump({"doctype": "ToDo", "name": "a", "rows": [{"doctype": "X", "name": "b"}]})},
			# What a person writes is no document: code, an answer, a message, a field's value.
			{"exercise": "a", "code": dump({"name": {"first": "x"}})}, {"doc": {"doctype": "Discussion Reply", "reply": '{"name": ["x"]}'}},
			{"doc": dump({"doctype": "Discussion Reply", "reply": dump({"doctype": "Example", "name": ["a", "b"]})})},
			{"name": "a", "fieldname": "answer", "value": dump({"name": ["x"]})}, {"name": "a", "fieldname": "answer", "value": {"name": ["x"]}},
			{"doctype": "X", "filters": dump({"doctype": "Y", "name": ["in", ["a"]]}), "or_filters": {"doctype": "Y", "name": ["like", "a"]}},
			{"docs": "[not json"}, {"data": dump({"name": {"a": 1}})}, {"fieldname": '["name", "title"]'}, {},
		):
			self.assertFalse(rule(form), form)
		# A field of a document may be called as an argument is; a page takes what its app reads.
		from frappe.api import v1, v2

		form = {"title": "x", "document": dump({"name": {"a": 1}}), "fieldname": dump({"name": ["x"]}), "old_name": {"a": 1}}
		self.assertFalse(rule(form, SimpleNamespace(calls=True, endpoint=v2.create_doc)))
		with patch.object(v1, "get_request_form_data", return_value=form):
			self.assertFalse(rule({"data": dump(form)}, SimpleNamespace(calls=True, endpoint=v1.update_doc)))
		page = SimpleNamespace(calls=False, endpoint=None)
		self.assertFalse(rule({argument: {"name": ["x"]} for argument in ("document", "docs", "fieldname")}, page))
		self.assertTrue(rule({"doc": dump({"name": ["x"]})}, page))
		# An app's method takes what a person writes as it is.
		code = dump({"doctype": "Example", "name": ["a", "b"]})
		answer = self.post("learner", "/api/method/sopho_lms.privacy_requests.send", {"kind": "none", "message": code, "name": ["x"]})
		self.assertNotIn(REFUSAL, answer["body"])
		self.assertEqual(answer["status"], 417, answer["body"][:300])

	# --- The check ------------------------------------------------------------------------------------

	def test_the_check(self):
		config = self.config(None)
		config.start()
		self.addCleanup(config.stop)
		check = framework_methods.check
		self.assertEqual(check(), [])
		with patch.object(framework_methods, "check", return_value=["methods: x"]):
			self.assertIn("methods: x", public_access.check())
		hooks = {**frappe.get_hooks(), "auth_hooks": []}
		with patch.object(frappe, "get_hooks", side_effect=lambda name=None, default=None: hooks.get(name, default)):
			self.assertEqual(len(check()), 1)
		listed = framework_methods.METHODS
		for gone in ("frappe.client.no_such_method", "frappe.handler.ping", "frappe.client.delete_doc"):
			with patch.dict(listed, {gone: "x"}):
				self.assertEqual(check(), [f"methods: {gone} is no longer a method of the framework -- review framework_methods.METHODS"])
		without = {name: why for name, why in listed.items() if name != "frappe.sessions.clear"}
		with patch.object(framework_methods, "METHODS", without):
			self.assertEqual(len(check()), 1)
			self.assertIn("LMS's pages name frappe.sessions.clear", check()[0])
			with self.config(["frappe.sessions.clear"]):
				self.assertEqual(check(), [])
		with patch.object(framework_methods, "_PAGES", (("frontend", "no_such_folder"),)):
			self.assertIn("cannot be read", check()[0])
		for value, problems in ((CLOSED, 1), ([], 0), ([CLOSED], 0), ([3, "", "frappe.no.such", "ping", "lms.lms.api.get_badges", "frappe.client.delete_doc"], 6)):
			with self.config(value):
				self.assertEqual(len(check()), problems, value)
