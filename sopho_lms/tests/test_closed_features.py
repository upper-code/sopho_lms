# SPDX-FileCopyrightText: 2026 Egor Surov
# SPDX-License-Identifier: AGPL-3.0-or-later

"""What a company site closes of the framework and LMS (closed_features.py): Flow, the MCP server and
LMS's OAuth client of the MCP gateway, the trial feedback to the upstream vendor; and a test module's
method refused to a signed-in user (public_access)."""

import importlib.util
from unittest.mock import patch

import frappe
from frappe.sessions import hash_sid
from lms.lms.test_helpers import BaseTestUtils

from sopho_lms import closed_features, egress, factory
from sopho_lms.tests.network import NoNetwork
from sopho_lms.tests.test_cross_site import call, drop_session, make_session


def user_doc() -> str:
	return frappe.as_json({"doctype": "User", "name": "Administrator"})


class TestClosedFeatures(NoNetwork, BaseTestUtils):
	def setUp(self):
		super().setUp()
		self.sid = make_session("Administrator")

	def tearDown(self):
		drop_session(self.sid)
		super().tearDown()

	def signed_in(self, method, path, data=None, query=None, sid=None, headers=None):
		sid = sid or self.sid
		token = frappe.cache.hget("session", hash_sid(sid)).csrf_token
		headers = {"X-Frappe-CSRF-Token": token, **(headers or {})}
		return call(method, path, "same-origin", data=data, query=query, sid=sid, headers=headers)

	def assert_closed(self, answer, what):
		self.assertEqual(answer["status"], 403, (what, answer.get("body", "")[:300]))
		self.assertIn("Closed", answer["body"], what)

	def test_flow_answers_no_one_by_any_name(self):
		# Administrator (a System Manager, past every permission hook), by the module's name, by
		# the package's re-export, by a doctype's module (v2), by `cmd` on a page.
		for method, path, query in (
			("GET", "/api/method/frappe.flow.api.api.is_enabled", None),
			("GET", "/api/method/frappe.flow.api.boot", None),
			("GET", "/api/v2/method/frappe.flow.api.setup.setup_options", None),
			("GET", "/api/v2/method/Flow Model/get_provider_models", None),
			("GET", "/api/method/frappe.flow.doctype.flow_tool.flow_tool.unavailable_tools", None),
			("GET", "/", {"cmd": "frappe.flow.api.api.list_sessions"}),
			("POST", "/api/method/frappe.flow.api.api.create_session", None),
		):
			self.assert_closed(self.signed_in(method, path, query=query), path)
		# A guest's chat and the daemon's callback, without a session.
		for method in ("frappe.flow.api.guest.start", "frappe.flow.daemon.callback.callback"):
			answer = call("POST", f"/api/method/{method}", "same-origin", data={"agent": "x"})
			self.assert_closed(answer, method)
		# The refusal is the closed modules' alone, and Frappe's own commands answer as before -- with
		# no message of the closure's look in their answer (frappe.get_attr throws for "ping").
		self.assertEqual(self.signed_in("GET", "/api/method/frappe.auth.get_logged_user")["status"], 200)
		for path in ("/api/method/ping", "/api/v2/method/ping"):
			answer = call("GET", path, "same-origin")
			self.assertEqual(answer["status"], 200, path)
			self.assertNotIn("_server_messages", answer["body"], path)
			self.assertNotIn("not installed", answer["body"], path)
		# A short name an app's override sends to a closed module's function is followed; Frappe's own
		# short commands are not looked up.
		real = frappe.override_whitelisted_method
		with patch.object(
			frappe, "override_whitelisted_method", lambda name: "frappe.flow.api.api.is_enabled" if name == "sopho_probe" else real(name)
		):
			self.assertTrue(closed_features.closed_method("sopho_probe"))
			self.assertFalse(closed_features.closed_method("ping"))
		# An override that sends a name to a test module's function is refused (public_access looks at
		# the name asked for only).
		with patch.object(
			frappe, "override_whitelisted_method", lambda name: "lms.tests.test_locked_reads.save_progress" if name == "sopho.probe" else real(name)
		):
			self.assertTrue(closed_features.closed_method("sopho.probe"))
		# A name of a closed module Frappe cannot resolve is refused all the same.
		self.assert_closed(self.signed_in("GET", "/api/method/frappe.flow.api.api.no_such_method"), "no_such_method")

	def test_a_trailing_slash_reaches_no_closed_method(self):
		"""Frappe's API map routes a path with a trailing slash to the method (strict_slashes off): the
		name is read as the map reads it, v1 and v2, a doctype's method too, and `cmd`."""
		paths = [
			"/api/method/frappe.flow.api.setup.setup_options/",
			"/api/v1/method/frappe.flow.api.setup.setup_options/",
			"/api/v2/method/frappe.flow.api.setup.setup_options/",
			"/api/v2/method/frappe.flow.api.setup.connect/",
			"/api/v2/method/Flow Model/get_provider_models/",
			"/api/v2/method/Flow Model/no_such_method/",
		]
		if importlib.util.find_spec("lms.lms.trial_feedback") is not None:
			paths.append("/api/v2/method/lms.lms.trial_feedback.email_support/")
		for path in paths:
			for method in ("GET", "POST"):
				self.assert_closed(self.signed_in(method, path, data={} if method == "POST" else None), f"{method} {path}")
		for cmd in ("frappe.flow.api.api.list_sessions/", "frappe.flow.api.setup.connect"):
			self.assert_closed(self.signed_in("POST", "/", data={"cmd": cmd}), cmd)
		# The names as cross_site and public_access read them: no slash left.
		from types import SimpleNamespace

		from sopho_lms.cross_site import api_call, called_method

		def read(path, http="GET", form=None):
			return called_method(SimpleNamespace(path=path, method=http), form or {})

		self.assertEqual(read("/api/v2/method/frappe.utils.print_format.download_pdf/"), (True, "frappe.utils.print_format.download_pdf"))
		self.assertEqual(read("/api/method/frappe.ping/x"), (True, "frappe.ping"))
		self.assertEqual(read("/api/v2/method/ping/"), (True, "ping"))
		self.assertEqual(read("/api/v2/method/login"), (True, "login"))
		self.assertEqual(read("/api/v2/method/upload_file", "POST"), (True, "upload_file"))
		self.assertEqual(read("/api/v2/method/run_doc_method/", "POST"), (True, "run_doc_method"))
		self.assertEqual(read("/api/v2/method/Flow Model/get_provider_models/"), (True, "Flow Model/get_provider_models"))
		self.assertEqual(read("/api/v2/document/User"), (True, None))
		self.assertEqual(read("/api/no/such/route"), (True, None))
		self.assertEqual(read("/app/user"), (False, None))
		self.assertEqual(read("/app/user", form={"cmd": "frappe.ping"}), (True, "frappe.ping"))
		call = api_call(SimpleNamespace(path="/api/v2/method/Flow Model/x/", method="GET"), {})
		self.assertEqual((call.doctype, call.method), ("Flow Model", "x"))
		# Frappe's own commands still answer with a trailing slash.
		answer = self.signed_in("GET", "/api/v2/method/ping/")
		self.assertEqual(answer["status"], 200, answer["body"][:300])

	def test_a_relay_runs_no_closed_or_test_modules_method(self):
		"""Frappe's functions that run a whitelisted function the request names (closed_features.RELAYS):
		upload_file's `method` (by every name and route of upload_file), the mapper's, the search's and
		the tree's -- refused for a closed module's and a test module's function."""
		flow, test = "frappe.flow.api.api.create_session", "lms.tests.test_locked_reads.save_progress"
		for target in (flow, test):
			for path, data in (
				("/api/method/upload_file", {"method": target}),
				("/api/method/frappe.handler.upload_file", {"method": target}),
				("/api/method/frappe.api.v2.upload_file", {"method": target}),
				("/api/v2/method/upload_file", {"method": target}),
				("/api/v2/method/upload_file/", {"method": target}),
				("/", {"cmd": "upload_file", "method": target}),
				("/api/method/frappe.model.mapper.make_mapped_doc", {"method": target, "source_name": "x"}),
				("/api/method/frappe.model.mapper.map_docs", {"method": target, "source_names": "[]", "target_doc": "{}"}),
				("/api/method/frappe.desk.search.search_link", {"doctype": "User", "txt": "x", "query": target}),
				("/api/v2/method/frappe.desk.search.search_widget", {"doctype": "User", "txt": "x", "query": target}),
				("/api/method/frappe.desk.treeview.get_all_nodes", {"doctype": "User", "label": "x", "parent": "x", "tree_method": target}),
				("/api/method/frappe.client.validate_link_and_fetch", {"doctype": "User", "docname": "x", "query": target}),
			):
				self.assert_closed(self.signed_in("POST", path, data=data), f"{path} {target}")
		# A route of its own runs its endpoint whatever an app's override says for the name (v2's
		# upload_file and run_doc_method): the endpoint's checks hold.
		real = frappe.override_whitelisted_method
		document = frappe.as_json({"doctype": "Flow Model", "name": "sopho-x", "model_id": "x/y"})
		with patch.object(
			frappe, "override_whitelisted_method", lambda name: "frappe.ping" if name in ("upload_file", "run_doc_method") else real(name)
		):
			self.assert_closed(self.signed_in("POST", "/api/v2/method/upload_file", data={"method": flow}), "v2 upload_file overridden")
			self.assert_closed(
				self.signed_in("POST", "/api/v2/method/run_doc_method", data={"method": "test_connection", "document": document}),
				"v2 run_doc_method overridden",
			)
		# v2's doctype method: the controller's function Frappe would run (its override first) is checked
		# as any -- a relay there, or a test module's function, is refused.
		from frappe.modules.utils import load_doctype_module

		controller = f"{load_doctype_module('User').__name__}.sopho_probe"
		for runs in ("frappe.handler.upload_file", test):
			with patch.object(frappe, "override_whitelisted_method", lambda name, runs=runs: runs if name == controller else real(name)):
				self.assert_closed(self.signed_in("POST", "/api/v2/method/User/sopho_probe", data={"method": flow}), runs)
		# A route of its own runs its endpoint: an override of its name to a closed module's function is
		# not what it runs.
		with patch.object(frappe, "override_whitelisted_method", lambda name: flow if name == "ping" else real(name)):
			answer = self.signed_in("GET", "/api/v2/method/ping")
			self.assertEqual(answer["status"], 200, answer["body"][:300])
		# A relay of another method is the relay's own business.
		answer = self.signed_in("POST", "/api/method/frappe.desk.search.search_link", data={"doctype": "User", "txt": "adm"})
		self.assertEqual(answer["status"], 200, answer["body"][:300])
		self.assertEqual(closed_features.check(), [])
		with patch.dict(closed_features.RELAYS, {"frappe.no_such_module.relay": "method"}):
			self.assertTrue(any("frappe.no_such_module.relay is gone" in problem for problem in closed_features.check()))
		# The API map's routes of a document's method are checked as well.
		with patch.object(closed_features, "_RUN_DOC_METHOD_RULE", "/api/v2/method/no_such_rule"):
			self.assertTrue(any("no_such_rule" in problem for problem in closed_features.check()))
		with patch.dict(closed_features.RELAYS, {"frappe.desk.search.search_link": "no_such_argument"}):
			self.assertTrue(any("search_link no longer takes no_such_argument" in problem for problem in closed_features.check()))
		import inspect

		with patch.object(inspect, "signature", side_effect=ValueError("sopho test")):
			self.assertTrue(any("arguments cannot be read" in problem for problem in closed_features.check()))
		with patch.object(closed_features, "_RPC_ENDPOINTS", ("frappe.api.v1.no_such_handler",)):
			self.assertTrue(any("frappe.api.v1.no_such_handler is gone" in problem for problem in closed_features.check()))
		with patch.object(closed_features, "_DOCUMENT_METHOD_ENDPOINTS", ("frappe.auth.get_logged_user",)):
			self.assertTrue(any("no longer routes to frappe.auth.get_logged_user" in problem for problem in closed_features.check()))

	def test_a_relay_named_to_a_relay_runs_nothing_and_an_override_is_checked_with_the_name(self):
		"""A relay told to run another relay runs what the second one is told (map_docs ->
		make_mapped_doc -> its `source_names` as the function, get_all_nodes -> make_mapped_doc): refused
		by function identity, whichever name or override reaches the second one. A relay is checked by
		the name as given and by its override, whichever the framework version follows."""
		flow = "frappe.flow.api.api.session"
		mapper = "frappe.model.mapper.make_mapped_doc"
		execute_event = "frappe.core.doctype.scheduled_job_type.scheduled_job_type.execute_event"
		job = frappe.get_all("Scheduled Job Type", filters={"method": ["like", "frappe.flow.%"]}, pluck="name")[0]
		# A run of the closed job by hand would enqueue it (force): none is, whatever the answer.
		from frappe.core.doctype.scheduled_job_type.scheduled_job_type import ScheduledJobType

		enqueue = patch.object(ScheduledJobType, "enqueue")
		queued = enqueue.start()
		self.addCleanup(enqueue.stop)
		for path, data in (
			("/api/method/frappe.model.mapper.map_docs", {"method": mapper, "source_names": frappe.as_json([flow]), "target_doc": "{}"}),
			("/api/v2/method/frappe.model.mapper.map_docs", {"method": mapper, "source_names": frappe.as_json([flow]), "target_doc": "{}"}),
			("/api/method/frappe.desk.treeview.get_all_nodes", {"doctype": flow, "label": "x", "parent": "x", "tree_method": mapper}),
			("/api/method/frappe.model.mapper.make_mapped_doc", {"method": "frappe.model.mapper.map_docs", "source_name": "x"}),
			("/api/method/frappe.desk.search.search_link", {"doctype": "User", "txt": "x", "query": "frappe.desk.search.search_widget"}),
			("/api/method/frappe.desk.search.search_widget", {"doctype": "User", "txt": "x", "query": "frappe.client.validate_link_and_fetch"}),
			("/api/method/frappe.model.mapper.map_docs", {"method": "frappe.api.v2.upload_file", "source_names": "[]", "target_doc": "{}"}),
			("/api/method/frappe.model.mapper.map_docs", {"method": "frappe.handler.upload_file", "source_names": "[]", "target_doc": "{}"}),
			# The relays' neighbours that carry their own checks: a document method's runner and the
			# run by hand of a scheduled job, which a relay would run with the request's other arguments.
			("/api/method/frappe.model.mapper.make_mapped_doc", {"method": "frappe.handler.run_doc_method", "source_name": "x"}),
			("/api/method/frappe.model.mapper.make_mapped_doc", {"method": execute_event, "source_name": frappe.as_json({"name": job})}),
			("/api/method/frappe.model.mapper.map_docs", {"method": execute_event, "source_names": frappe.as_json([frappe.as_json({"name": job})]), "target_doc": "{}"}),
			("/api/method/frappe.desk.treeview.get_all_nodes", {"doctype": "User", "label": "x", "parent": frappe.as_json({"name": job}), "tree_method": execute_event}),
			# A guest's form is sanitized after the hook: a name that becomes a closed one is refused as it stands.
			("/api/method/frappe.model.mapper.map_docs", {"method": "frappe.fl<script>1</script>ow.api.guest.start", "source_names": "[]", "target_doc": "{}"}),
			("/api/method/upload_file", {"method": "frappe.fl<script>1</script>ow.api.guest.start"}),
			("/", {"cmd": "frappe.desk.treeview.get_all_nodes", "doctype": "User", "label": "x", "parent": "x", "tree_method": "frappe.handler.upload_file"}),
		):
			self.assert_closed(self.signed_in("POST", path, data=data), f"{path} {data}")
		queued.assert_not_called()
		# The same, a guest's (no session): the sanitized name is the one refused, before any permission check.
		for path in ("/api/method/upload_file", "/api/method/frappe.handler.upload_file"):
			answer = call("POST", path, "same-origin", data={"method": "frappe.fl<script>1</script>ow.api.guest.start"})
			self.assert_closed(answer, f"guest {path}")
		# The relay's name reached through an override of another name.
		real = frappe.override_whitelisted_method
		with patch.object(frappe, "override_whitelisted_method", lambda name: mapper if name == "sopho.probe" else real(name)):
			self.assert_closed(
				self.signed_in(
					"POST", "/api/method/frappe.desk.treeview.get_all_nodes",
					data={"doctype": flow, "label": "x", "parent": "x", "tree_method": "sopho.probe"},
				),
				"an override to a relay",
			)
		# A closed function named as given, its override pointing to a harmless one (the framework 16.62.2
		# runs the name as given), and the other way round (16.68 runs the override).
		for named, overridden in (("frappe.flow.api.api.session", "frappe.ping"), ("sopho.probe", "frappe.flow.api.api.session")):
			with patch.object(frappe, "override_whitelisted_method", lambda name, named=named, overridden=overridden: overridden if name == named else real(name)):
				self.assert_closed(
					self.signed_in("POST", "/api/method/frappe.desk.search.search_link", data={"doctype": "User", "txt": "x", "query": named}),
					f"{named} -> {overridden}",
				)
		# A relay's call of a mapper that is no relay is the framework's own business (a missing
		# source: not the closure's refusal).
		mapper_of_lms = "lms.lms.doctype.lms_certificate_request.lms_certificate_request.create_lms_certificate_evaluation"
		# make_mapped_doc: the mapper ran and found no source (404); map_docs: it ran and refused the form's
		# string as its target (the mapper takes a dict, 417) -- the mapper was reached in both.
		for path, data, status, what in (
			("/api/method/frappe.model.mapper.make_mapped_doc", {"method": mapper_of_lms, "source_name": "sopho-no-such-request"}, 404, "DoesNotExistError"),
			("/api/method/frappe.model.mapper.map_docs", {"method": mapper_of_lms, "source_names": '["sopho-no-such-request"]', "target_doc": "{}"}, 417, "FrappeTypeError"),
		):
			answer = self.signed_in("POST", path, data=data)
			self.assertEqual(answer["status"], status, (path, answer["body"][:300]))
			self.assertIn(what, answer["body"], path)
			self.assertNotIn("Closed", answer["body"], path)
		# validate_link_and_fetch is a relay of its own (a GET on both frameworks): a closed function named by
		# its `query` is refused, a plain call (no query) answers.
		answer = self.signed_in("GET", "/api/method/frappe.client.validate_link_and_fetch", query={"doctype": "User", "docname": "x", "query": flow})
		self.assert_closed(answer, "validate_link_and_fetch GET")
		answer = self.signed_in("GET", "/api/method/frappe.client.validate_link_and_fetch", query={"doctype": "User", "docname": "Administrator"})
		self.assertEqual(answer["status"], 200, answer["body"][:300])
		# An app's override of a relay's own name is reported (the relay's identity no longer matches).
		real_hooks = frappe.get_hooks

		def hooks(hook=None, *args, **kwargs):
			found = real_hooks(hook, *args, **kwargs)
			if hook == "override_whitelisted_methods":
				return {**found, "frappe.desk.search.search_link": ["some_app.wrapper"]}
			return found

		self.assertEqual(closed_features.check(), [])
		with patch.object(frappe, "get_hooks", hooks):
			problems = closed_features.check()
		self.assertTrue(any("search_link, a relay, is overridden by an app" in problem for problem in problems), problems)

		# An override of one name of a relay to another name of the same function leaves it checked.
		def harmless(hook=None, *args, **kwargs):
			found = real_hooks(hook, *args, **kwargs)
			return {**found, "upload_file": ["frappe.handler.upload_file"]} if hook == "override_whitelisted_methods" else found

		with patch.object(frappe, "get_hooks", harmless):
			self.assertEqual(closed_features.check(), [])
		# ... under any name that reaches the relay: upload_file's short name and the v2 re-export.
		for alias in ("upload_file", "frappe.api.v2.upload_file"):

			def aliased(hook=None, *args, alias=alias, **kwargs):
				found = real_hooks(hook, *args, **kwargs)
				return {**found, alias: ["some_app.wrapper"]} if hook == "override_whitelisted_methods" else found

			with patch.object(frappe, "get_hooks", aliased):
				self.assertTrue(any(f"{alias}, a relay, is overridden" in problem for problem in closed_features.check()), alias)

	def test_flows_document_methods_answer_no_one_by_any_route(self):
		"""Administrator is past the permission hooks: a Flow document's method is refused by its route
		(FlowModel.test_connection would call out with the request's in-memory key)."""
		document = frappe.as_json({"doctype": "Flow Model", "name": "sopho-x", "model_id": "x/y"})
		for method, path, data in (
			("POST", "/api/method/run_doc_method", {"method": "test_connection", "docs": document}),
			("POST", "/api/method/run_doc_method/", {"method": "test_connection", "docs": document}),
			("POST", "/api/method/frappe.handler.run_doc_method", {"method": "test_connection", "dt": "Flow Model", "dn": "x"}),
			("POST", "/", {"cmd": "run_doc_method", "method": "test_connection", "docs": document}),
			("POST", "/api/v2/method/run_doc_method", {"method": "test_connection", "document": document}),
			("POST", "/api/v2/document/Flow Model/x/method/test_connection", {}),
			("POST", "/api/v2/document/Flow Knowledge Source/x/method/resync/", {}),
			("POST", "/api/resource/Flow Model/x", {"run_method": "test_connection"}),
			("POST", "/api/v1/resource/Flow Model/x/", {"run_method": "test_connection"}),
		):
			self.assert_closed(self.signed_in(method, path, data=data), path)
		# v1's read of a document runs `run_method` too (backward compatibility).
		for path in ("/api/resource/Flow Model/x", "/api/v1/resource/Flow Knowledge Source/x/"):
			self.assert_closed(self.signed_in("GET", path, query={"run_method": "test_connection"}), f"GET {path}")
		# The document run_doc_method picks: the handler's `dt` before its `docs`, v2's `document`.
		flow = frappe.as_json({"doctype": "Flow Model", "name": "x"})
		for path, data in (
			("/api/method/run_doc_method", {"method": "no_such_method", "dt": "User", "dn": "Administrator", "docs": flow}),
			("/api/v2/method/run_doc_method", {"method": "no_such_method", "document": user_doc(), "docs": flow, "dt": "Flow Model"}),
		):
			self.assertNotIn("Closed", self.signed_in("POST", path, data=data)["body"], path)
		# Another doctype's method by the same routes is not the closure's.
		user = user_doc()
		answer = self.signed_in("POST", "/api/method/run_doc_method", data={"method": "no_such_method", "docs": user})
		self.assertNotIn("Closed", answer["body"])
		self.assertTrue(closed_features.flow_doctype("Flow Model"))
		self.assertFalse(closed_features.flow_doctype("User"))

	def test_a_closed_modules_job_is_never_run_by_hand_nor_started_by_a_save(self):
		jobs = frappe.get_all("Scheduled Job Type", filters={"method": ["like", "frappe.flow.%"]}, pluck="name")
		self.assertTrue(jobs, "Flow's scheduled jobs")
		method = "frappe.core.doctype.scheduled_job_type.scheduled_job_type.execute_event"
		for path in (f"/api/method/{method}", f"/api/v2/method/{method}/"):
			self.assert_closed(self.signed_in("POST", path, data={"doc": frappe.as_json({"name": jobs[0]})}), path)
		self.assertTrue(closed_features.closed_job(jobs[0]))
		other = frappe.get_all("Scheduled Job Type", filters={"method": ["not like", "frappe.flow.%"]}, pluck="name", limit=1)[0]
		self.assertFalse(closed_features.closed_job(other))
		# A save -- a System Manager's in the desk, Administrator's, the framework's sync -- keeps it stopped.
		for value in (0, "0", False, ""):
			job = frappe.get_doc("Scheduled Job Type", jobs[0])
			job.stopped = value
			job.save()
			self.assertEqual(frappe.db.get_value("Scheduled Job Type", jobs[0], "stopped"), 1, repr(value))
		# A Server Script's job runs its script, whatever the name the framework made for it.
		self.assertFalse(closed_features.runs_closed_module("frappe.flow.x_daily", "A Server Script"))
		self.assertTrue(closed_features.runs_closed_module("frappe.flow.x.y", None))
		self.assertIn(closed_features._JOB_HOOK, frappe.get_hooks("doc_events")["Scheduled Job Type"]["before_validate"])

	def test_an_install_survives_a_failed_step_after_the_sync(self):
		from sopho_lms import install

		def fail():
			raise RuntimeError("sopho test: stop_jobs failed")

		before = frappe.db.count("Error Log")
		with patch.object(closed_features, "stop_jobs", fail):
			install.after_sync()
		self.assertGreater(frappe.db.count("Error Log"), before)
		# A step the database cannot undo to its savepoint (the transaction lost) fails the install.
		real = frappe.db.rollback

		def lost(*args, **kwargs):
			if kwargs.get("save_point"):
				raise RuntimeError("sopho test: savepoint does not exist")
			return real(*args, **kwargs)

		with patch.object(closed_features, "stop_jobs", fail), patch.object(frappe.db, "rollback", lost):
			with self.assertRaisesRegex(RuntimeError, "stop_jobs failed"):
				install.after_sync()
		frappe.db.rollback(save_point="sopho_after_sync")

	def test_the_versions_are_compared_padded(self):
		from sopho_lms import lms_compat

		self.assertFalse(lms_compat._older("16.8", "16.8.0"))
		self.assertFalse(lms_compat._older("16.8.0", "16.8"))
		self.assertTrue(lms_compat._older("16.6.0", "16.8"))
		self.assertTrue(lms_compat._older("16.8", "16.8.1"))
		self.assertFalse(lms_compat._older("16.10.0-dev", "16.8.0"))
		# An unreadable version: the newer version's lists (the stricter side), and check() says so.
		with patch.object(lms_compat, "installed_version", side_effect=AttributeError("__version__")):
			self.assertFalse(lms_compat.older_than("lms", "16.8.0"))
			self.assertTrue(any("version cannot be read" in problem for problem in lms_compat.check()))

	def test_the_mcp_server_answers_no_one_and_stays_off(self):
		# Refused by its path before anything runs, whatever enable_mcp says.
		for path in ("/api/v2/mcp", "/api/v2/mcp/", "/api/v2//mcp", "/api/v2/mcp/tools"):
			self.assert_closed(self.signed_in("POST", path, data={}), path)
		self.assertFalse(frappe.db.get_single_value(*closed_features.MCP_SWITCH))
		frappe.db.set_single_value(*closed_features.MCP_SWITCH, 1)
		self.assertTrue(any("enable_mcp is on" in problem for problem in closed_features.check()))
		closed_features.apply()
		self.assertFalse(frappe.db.get_single_value(*closed_features.MCP_SWITCH))
		self.assertEqual(closed_features.check(), [])

	def test_the_trial_feedback_is_refused_and_never_delivered(self):
		for module, method in (
			("frappe.integrations.frappe_providers.trial_feedback", "submit_trial_feedback"),
			("lms.lms.trial_feedback", "email_support"),
			("lms.lms.trial_feedback", "can_email_support"),
			("lms.lms.connector", "return_to_connector"),
		):
			if importlib.util.find_spec(module) is None:
				continue  # the framework 16.62 / LMS 16.6
			answer = self.signed_in("POST", f"/api/method/{module}.{method}", data={"app": "lms", "issue": "x", "return_to": "x"})
			self.assert_closed(answer, method)
		if importlib.util.find_spec(egress.TRIAL_FEEDBACK[0]) is None:
			return
		module = importlib.import_module(egress.TRIAL_FEEDBACK[0])
		egress.before_job(method="frappe.integrations.frappe_providers.trial_feedback.retry_pending_feedback", kwargs={})
		self.assertIs(module.deliver, egress.no_trial_feedback)
		self.assertFalse(module.deliver({"app": "lms"}))
		self.assertEqual(egress._trial_feedback_problems(), [])
		# A module that bound the original by name is reported (the hooks replace it in its own module).
		import sys
		import types

		late = types.ModuleType("sopho_lms_test_late_feedback")
		late.deliver = egress._original_trial_feedback
		sys.modules[late.__name__] = late
		try:
			self.assertIn(
				"egress: sopho_lms_test_late_feedback.deliver still sends the trial feedback", egress._trial_feedback_problems()
			)
		finally:
			del sys.modules[late.__name__]
		# The first replacement takes every name a loaded module bound the original to.
		early = types.ModuleType("sopho_lms_test_early_feedback")
		early.send = egress._original_trial_feedback
		sys.modules[early.__name__] = early
		try:
			with patch.object(module, "deliver", egress._original_trial_feedback):
				egress.before_job(method="frappe.email.queue.flush", kwargs={})
				self.assertIs(module.deliver, egress.no_trial_feedback)
			self.assertIs(early.send, egress.no_trial_feedback)
		finally:
			del sys.modules[early.__name__]
		# Put back by anyone: the next request's or job's hook replaces it again.
		with patch.object(module, "deliver", egress._original_trial_feedback):
			egress.before_request()
			self.assertIs(module.deliver, egress.no_trial_feedback)

	def test_pilots_keys_are_reported_but_hold_no_site(self):
		keys = {key: "x" for key in egress.REPORTED_CONFIG}
		with patch.dict(frappe.conf, keys):
			reported = [problem for problem in egress.check() if "pilot_" in problem]
			self.assertEqual(len(reported), 2, reported)
			self.assertEqual([problem for problem in egress.card_problems() if "pilot_" in problem], [])
			self.assertEqual(factory.info()["egressProblems"], 0)

	def test_flows_documents_are_closed_to_a_system_manager(self):
		user = self._create_user(f"sopho-closed-{frappe.generate_hash(length=6)}@example.com", "S", "M", ["System Manager"])
		tools = frappe.get_all("Flow Tool", pluck="name", limit=1)
		frappe.set_user(user.name)
		try:
			self.assertEqual(frappe.get_list("Flow Tool", limit=5), [])
			if tools:
				self.assertFalse(frappe.has_permission("Flow Tool", "read", doc=frappe.get_doc("Flow Tool", tools[0])))
			provider = frappe.new_doc("Flow Provider")
			self.assertFalse(frappe.has_permission("Flow Provider", "create", doc=provider))
			with self.assertRaises(frappe.PermissionError):
				frappe.get_doc({"doctype": "Flow Settings"}).save()
		finally:
			frappe.set_user("Administrator")

	def test_a_save_never_switches_flow_on_administrators_neither(self):
		name = f"sopho-closed-{frappe.generate_hash(length=6)}"
		agent = frappe.new_doc("Flow Agent")
		agent.name = name
		agent.db_insert()
		try:
			doc = frappe.get_doc("Flow Agent", name)
			doc.update({"enabled": 1, "public": 1})
			closed_features.keep_switched_off(doc)
			self.assertEqual((doc.enabled, doc.public), (0, 0))
			self.assertIn(
				"sopho_lms.closed_features.keep_switched_off",
				frappe.get_hooks("doc_events")["Flow Agent"]["before_validate"],
			)
			# As Frappe runs it before any save (the REST document routes, frappe.client, the desk --
			# Administrator's too): the document's hooks of before_validate.
			doc = frappe.get_doc("Flow Agent", name)
			doc.update({"enabled": 1, "public": 1})
			doc.run_method("before_validate")
			self.assertEqual((doc.enabled, doc.public), (0, 0))
		finally:
			frappe.db.delete("Flow Agent", {"name": name})
		# A whole save as Administrator: what is stored is off.
		model = frappe.new_doc("Flow Model")
		model.name = f"sopho-closed-model-{frappe.generate_hash(length=6)}"
		model.update({"model_id": "sopho/test", "enabled": 0})
		model.db_insert()
		agent = frappe.get_doc(
			{"doctype": "Flow Agent", "title": name, "model": model.name, "instructions": "x", "enabled": 1, "public": 1}
		).insert()
		self.assertEqual(frappe.db.get_value("Flow Agent", agent.name, ["enabled", "public"]), (0, 0))
		agent.reload()
		agent.update({"enabled": 1, "public": 1})
		agent.save()
		self.assertEqual(frappe.db.get_value("Flow Agent", agent.name, ["enabled", "public"]), (0, 0))

	def test_the_closed_modules_scheduled_jobs_are_stopped(self):
		jobs = frappe.get_all("Scheduled Job Type", filters={"method": ["like", "frappe.flow.%"]}, fields=["name", "stopped"])
		self.assertTrue(jobs, "Flow's scheduled jobs")
		self.assertTrue(all(job.stopped for job in jobs), jobs)
		self.assertEqual(closed_features.running_jobs(), [])
		frappe.db.set_value("Scheduled Job Type", jobs[0].name, "stopped", 0)
		self.assertTrue(any(jobs[0].name in problem for problem in closed_features.check()))
		closed_features.apply()
		self.assertEqual(closed_features.running_jobs(), [])
		# An install's sync of the jobs runs after after_install: after_sync stops them as well.
		from sopho_lms import install

		frappe.db.set_value("Scheduled Job Type", jobs[0].name, "stopped", 0)
		install.after_sync()
		self.assertEqual(closed_features.running_jobs(), [])

	def test_flows_switches_are_set_off_and_reported(self):
		name = f"sopho-closed-{frappe.generate_hash(length=6)}"
		agent = frappe.new_doc("Flow Agent")
		agent.name = name
		agent.update({"enabled": 1, "public": 1})
		agent.db_insert()
		try:
			problems = closed_features.check()
			self.assertTrue(any("Flow Agent row(s) with enabled on" in problem for problem in problems), problems)
			self.assertTrue(any("Flow Agent row(s) with public on" in problem for problem in problems), problems)
			closed_features.apply()
			self.assertEqual(frappe.db.get_value("Flow Agent", name, ["enabled", "public"]), (0, 0))
			self.assertEqual(closed_features.check(), [])
		finally:
			frappe.db.delete("Flow Agent", {"name": name})

	def test_the_gateways_client_is_deleted_and_reported(self):
		frappe.get_doc(
			{
				"doctype": "OAuth Client",
				"app_name": "ChatGPT and Claude",
				"redirect_uris": f"https://{closed_features.GATEWAY_HOST}/site/callback",
				"default_redirect_uri": f"https://{closed_features.GATEWAY_HOST}/site/callback",
				"scopes": "all",
			}
		).insert(set_name=closed_features.GATEWAY_CLIENT, ignore_permissions=True)
		self.assertTrue(any(closed_features.GATEWAY_CLIENT in problem for problem in closed_features.check()))
		self.assertGreater(factory.info()["egressProblems"], 0)
		closed_features.apply()
		self.assertFalse(frappe.db.exists("OAuth Client", closed_features.GATEWAY_CLIENT))
		self.assertEqual(closed_features.check(), [])
		# A client of another name with a redirect to the gateway's host goes too, with its tokens and
		# codes; another client's stay.
		def client(app, redirect):
			return frappe.get_doc(
				{"doctype": "OAuth Client", "app_name": app, "redirect_uris": redirect, "default_redirect_uri": redirect, "scopes": "all"}
			).insert(ignore_permissions=True)

		def token(doctype, client_name):
			row = frappe.new_doc(doctype)
			row.name = frappe.generate_hash(length=20)
			row.update({"client": client_name, "user": "Administrator", "scopes": "all"})
			row.db_insert()
			return row.name

		gateway = client("Gateway again", f"https://other.example.org/cb\nhttps://{closed_features.GATEWAY_HOST.upper()}/site/callback")
		keeper = client("Kept app", "https://kept.example.org/cb")
		gone = [token(doctype, gateway.name) for doctype in ("OAuth Bearer Token", "OAuth Authorization Code")]
		kept = [token(doctype, keeper.name) for doctype in ("OAuth Bearer Token", "OAuth Authorization Code")]
		self.assertEqual(closed_features.gateway_clients(), [gateway.name])
		closed_features.apply()
		self.assertFalse(frappe.db.exists("OAuth Client", gateway.name))
		self.assertFalse(frappe.db.exists("OAuth Bearer Token", gone[0]) or frappe.db.exists("OAuth Authorization Code", gone[1]))
		self.assertTrue(frappe.db.exists("OAuth Bearer Token", kept[0]) and frappe.db.exists("OAuth Authorization Code", kept[1]))
		self.assertTrue(frappe.db.exists("OAuth Client", keeper.name))
		# A client of another host that only mentions the gateway's is kept.
		other = frappe.get_doc(
			{
				"doctype": "OAuth Client",
				"app_name": "Another app",
				"redirect_uris": f"https://integration.example.org/callback/{closed_features.GATEWAY_HOST}",
				"default_redirect_uri": f"https://integration.example.org/callback/{closed_features.GATEWAY_HOST}",
				"scopes": "all",
			}
		).insert(ignore_permissions=True)
		closed_features.apply()
		self.assertTrue(frappe.db.exists("OAuth Client", other.name))
		self.assertEqual(closed_features.check(), [])

	def test_the_flow_page_goes_to_the_desk(self):
		for path in ("/flow", "/flow/", "/flow/sessions/x", "/flow.html"):
			answer = self.signed_in("GET", path)
			self.assertEqual(answer["status"], 302, path)
			self.assertTrue(answer["headers"]["Location"].endswith("/app"), (path, answer["headers"]["Location"]))
		# A page of another name that starts so is not redirected.
		for path in ("/flow.pdf", "/flowchart"):
			self.assertNotEqual(self.signed_in("GET", path)["status"], 302, path)

	def test_a_gone_hook_or_an_unlisted_doctype_is_reported(self):
		with patch.object(closed_features, "_REQUEST_HOOK", "sopho_lms.closed_features.no_such_hook"):
			self.assertTrue(any("before_request" in problem for problem in closed_features.check()))
		left_out, rest = closed_features.FLOW_DOCTYPES[0], closed_features.FLOW_DOCTYPES[1:]
		with patch.object(closed_features, "FLOW_DOCTYPES", rest):
			self.assertTrue(any(f"{left_out} is a doctype of Flow" in problem for problem in closed_features.check()))

	def test_a_test_modules_method_is_refused_to_a_signed_in_user(self):
		"""LMS's test modules import its endpoints (save_progress): a URL to the original, past the
		override -- refused to everyone, not only to a guest."""
		answer = self.signed_in("POST", "/api/method/lms.tests.test_locked_reads.save_progress", data={"lesson": "x"})
		self.assertEqual(answer["status"], 403, answer["body"][:300])
		self.assertIn("TestModuleRefused", answer["body"])
