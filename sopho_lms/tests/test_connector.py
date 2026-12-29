# SPDX-FileCopyrightText: 2026 Egor Surov
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The connector interface (docs/connector-interface.md): its spec block against the code, and
every answer as JSON -- the property that lets the connector move behind HTTP later."""

import ast
import inspect
import json
import pathlib
import re
from unittest.mock import patch
from urllib.parse import quote

import frappe
from frappe.tests import IntegrationTestCase
from lms.lms.test_helpers import BaseTestUtils

from sopho_lms import connector, cross_site, overrides, results
from sopho_lms.certificate import guard_certificate
from sopho_lms.gate import SophoCertificateBlocked
from sopho_lms.tests.network import NoNetwork

DOC = pathlib.Path(__file__).resolve().parents[2] / "docs" / "connector-interface.md"
# The fences stand on lines of their own; the content ends with a newline.
SPEC = re.compile(r"<!-- interface-spec:begin -->\n```text\n(.*?\n)```\n<!-- interface-spec:end -->", re.S)


SPEC_BEGIN = "<!-- interface-spec:begin -->"
SPEC_END = "<!-- interface-spec:end -->"
# Tooling may read this line as plain text: an unsigned integer, no leading zeros.
VERSION_LINE = re.compile(r"version (0|[1-9][0-9]*)")


# Every bare sopho_* string of the app's modules (the tests aside): its own name, its config keys, and the
# names of savepoints, flags, caches and locals. A name that is not here may be another app's.
OWN_NAMES = frozenset("""
	sopho_lms sopho_lms_choose_material_url sopho_lms_connector_interface sopho_lms_cross_site_methods
	sopho_lms_cross_site_paths sopho_lms_framework_methods sopho_lms_launch_url sopho_lms_lesson_move sopho_lms_payment_retention_years sopho_lms_public_surfaces
	sopho_lms_reissue_url sopho_lms_source_url
	sopho_connector_choose_material_url sopho_connector_cross_site_paths sopho_connector_launch_url
	sopho_connector_reissue_url sopho_reissue
	sopho_after_migrate_branding sopho_after_migrate_check sopho_after_migrate_egress sopho_after_migrate_subjects
	sopho_after_sync sopho_archive_write sopho_branded_translations sopho_branding_check sopho_completion
	sopho_completion_mark sopho_course_key sopho_create_placement sopho_gate_checked sopho_guest_view
	sopho_interface_depth sopho_logged_url_hooks sopho_owner_policy_audit sopho_owner_policy_readiness sopho_privacy
	sopho_privacy_locking sopho_scheduler_state sopho_sidebar_link sopho_site_operation sopho_subject
	sopho_subject_write sopho_system_name_copied
""".split())


def foreign_names(source: str, own: frozenset | None) -> list[str]:
	"""Where a module's text may name another sopho_* app: an import, a dotted path or an app argument
	into one; with `own`, also a bare sopho_* string that is none of these."""
	found = []
	for node in ast.walk(ast.parse(source)):
		# A dot after a module's or an app's bare name: `sopho_reissue` alone is a config key.
		if isinstance(node, ast.Import):
			names = [f"{alias.name}." for alias in node.names]
		elif isinstance(node, ast.ImportFrom):
			names = [f"{node.module or ''}."]
		elif isinstance(node, ast.Call):
			function = getattr(node.func, "attr", getattr(node.func, "id", ""))
			keywords = ("app", "app_name", "name", "modulename") if function in ("import_module", "get_module") else ("app", "app_name")
			named = [keyword.value for keyword in node.keywords if keyword.arg in keywords]
			# get_hooks(hook, default, app_name)
			named += node.args[2:] if function == "get_hooks" else node.args if len(keywords) == 4 else []
			names = [f"{value.value}." for value in named if isinstance(value, ast.Constant)]
		elif isinstance(node, ast.Constant) and isinstance(node.value, str):
			names = [node.value]
			if own is not None and re.fullmatch(r"sopho_\w+", node.value) and node.value not in own:
				found.append(node.value)
		else:
			continue
		found += [name for name in names if re.match(r"sopho_(?!lms(\.|_test_))\w+\.(?!(json|py|csv|html|css|js)$)", name)]
	return found


def read_spec(text: str) -> dict:
	"""{"version": int, "provides": {name: line}, "hooks": {name: line}, "config": {name: line}, "lost": str}
	from the spec block.

	Exactly one block and exactly one `version N` line in it, N strict (VERSION_LINE, the raw
	line: no indentation or trailing space); nothing is overwritten silently."""
	if text.count(SPEC_BEGIN) != 1 or text.count(SPEC_END) != 1:
		raise AssertionError(
			f"expected exactly one interface-spec block, found {text.count(SPEC_BEGIN)} begin / {text.count(SPEC_END)} end markers"
		)
	match = SPEC.search(text)
	if not match:
		raise AssertionError("no interface-spec block")
	spec = {"version": None, "provides": {}, "hooks": {}, "config": {}, "lost": None}
	# split("\n"), not splitlines(): a form feed or U+2028 is no line break for a reader line by line.
	for raw in match.group(1).split("\n"):
		line = raw.strip()
		if not line:
			continue
		kind, _, rest = line.partition(" ")
		if kind == "version":
			if spec["version"] is not None:
				raise AssertionError("more than one version line in the interface-spec block")
			found = VERSION_LINE.fullmatch(raw)
			if not found:
				raise AssertionError(f"malformed version line: {raw!r}")
			spec["version"] = int(found.group(1))
		elif kind in ("provides", "hook", "config"):
			section = spec[{"provides": "provides", "hook": "hooks", "config": "config"}[kind]]
			name = rest.partition("(")[0]
			if name in section:
				raise AssertionError(f"{kind} {name} is declared twice")
			section[name] = rest
		elif kind == "lost":
			if spec["lost"] is not None:
				raise AssertionError("more than one lost line in the interface-spec block")
			spec["lost"] = rest
		else:
			raise AssertionError(f"unknown spec line: {line}")
	if spec["version"] is None:
		raise AssertionError("no version line in the interface-spec block")
	return spec


def render(name: str, function) -> str:
	"""name(a, b=None): the parameters as Python writes them (kinds included), no annotations."""
	signature = inspect.signature(function)
	bare = [param.replace(annotation=inspect.Parameter.empty) for param in signature.parameters.values()]
	return name + str(signature.replace(parameters=bare, return_annotation=inspect.Signature.empty))


def as_json(value):
	"""The value after a JSON round trip; fails on anything that is not JSON -- including a
	frappe._dict, which json.dumps would let pass as a dict."""

	def plain(item):
		if isinstance(item, dict):
			assert type(item) is dict, f"not a plain dict: {type(item)}"
			for key, inner in item.items():
				assert type(key) is str, f"not a str key: {key!r}"
				plain(inner)
		elif isinstance(item, list):
			assert type(item) is list, f"not a plain list: {type(item)}"
			for inner in item:
				plain(inner)
		else:
			assert item is None or type(item) in (str, int, float, bool), f"not JSON: {item!r}"

	plain(value)
	return json.loads(json.dumps(value, allow_nan=False))


class TestSpec(NoNetwork, IntegrationTestCase):
	def test_the_code_matches_the_spec_block(self):
		spec = read_spec(DOC.read_bytes().decode("utf-8"))
		self.assertEqual(spec["version"], connector.INTERFACE_VERSION)
		public = {
			name: render(name, function)
			for name, function in vars(connector).items()
			if inspect.isfunction(function)
			and function.__module__ == connector.__name__
			and not name.startswith("_")
			# Called by sopho_lms itself, not by the connector.
			and name
			not in (
				"launch_url",
				"choose_material_url",
				"reissue_url",
				"check_connectors",
				"status_card",
				"connector_apps",
				"declares_interface",
			)
		}
		self.assertEqual(public, spec["provides"])
		# What the connector reads as data: the same lines, and only the registered functions.
		self.assertEqual(set(connector.PROVIDED), set(public))
		self.assertEqual(as_json(connector.interface_functions()), spec["provides"])
		self.assertEqual(
			spec["hooks"], {connector.CONNECTOR_HOOK: connector.CONNECTOR_HOOK, connector.INTERFACE_HOOK: connector.INTERFACE_HOOK}
		)
		self.assertEqual(frappe.get_hooks(connector.CONNECTOR_HOOK, app_name="sopho_lms"), [connector.__name__])
		self.assertEqual(
			spec["config"],
			{
				**{key: f"{key}({placeholder})" for key, placeholder in connector.URL_CONFIGS.items()},
				cross_site.PATHS_CONFIG: cross_site.PATHS_CONFIG,
			},
		)
		self.assertEqual(spec["lost"], connector.TRANSACTION_LOST["status"])

	def test_a_config_line_that_differs_is_seen(self):
		text = DOC.read_bytes().decode("utf-8").replace(
			"config sopho_connector_launch_url(placement)", "config sopho_connector_launch_url(member)"
		)
		self.assertNotEqual(read_spec(text)["config"][connector.LAUNCH_URL_CONFIG], f"{connector.LAUNCH_URL_CONFIG}(placement)")
		with self.assertRaises(AssertionError):
			read_spec(DOC.read_bytes().decode("utf-8").replace(
				"provides get_placement(placement)\n", "provides get_placement(placement)\nprovides get_placement(x)\n"
			))
		with self.assertRaises(AssertionError):
			read_spec(DOC.read_bytes().decode("utf-8").replace("lost transaction_lost\n", "lost transaction_lost\nlost x\n"))

	def test_sopho_lms_names_no_connector_code(self):
		"""The connector is reached through hooks and site config only: no other app whose name
		begins as this one's (sopho_*) is named here -- not imported, not in a dotted path or an app
		argument, and not as a bare string either."""
		root = pathlib.Path(connector.__file__).resolve().parent
		for path in sorted(root.rglob("*.py")):
			own = None if "tests" in path.relative_to(root).parts else OWN_NAMES
			self.assertEqual(foreign_names(path.read_text(encoding="utf-8"), own), [], str(path))
		# What the reading catches, on a made-up app.
		for source in (
			'if "sopho_madeup" in frappe.get_installed_apps():\n\tpass\n',
			"import sopho_madeup\n",
			'frappe.get_attr("sopho_madeup.api.launch")\n',
			'frappe.get_hooks("doc_events", app_name="sopho_madeup")\n',
		):
			self.assertNotEqual(foreign_names(source, OWN_NAMES), [], source)

	def test_a_spec_line_that_differs_is_seen(self):
		text = DOC.read_bytes().decode("utf-8").replace(
			"provides get_placement(placement)", "provides get_placement(placement, extra=None)"
		)
		self.assertNotEqual(read_spec(text)["provides"]["get_placement"], render("get_placement", connector.get_placement))

	def test_a_parameter_kind_that_differs_is_seen(self):
		"""The connector passes every argument by keyword: interface_functions() shows a parameter's
		kind, so a change of it differs from the spec's line."""
		line = read_spec(DOC.read_bytes().decode("utf-8"))["provides"]["authoring_url"]

		def positional_only(lesson, placement=None, /):
			return None

		def keyword_only(lesson, *, placement=None):
			return None

		def variadic(lesson, placement=None, *args, **kwargs):
			return None

		for function, expected in (
			(positional_only, "authoring_url(lesson, placement=None, /)"),
			(keyword_only, "authoring_url(lesson, *, placement=None)"),
			(variadic, "authoring_url(lesson, placement=None, *args, **kwargs)"),
		):
			with patch.dict(connector.PROVIDED, {"authoring_url": function}):
				offered = connector.interface_functions()["authoring_url"]
			self.assertEqual(offered, expected)
			self.assertNotEqual(offered, line)

	def test_the_version_line_is_strict_and_unique(self):
		text = DOC.read_bytes().decode("utf-8")
		version = f"version {connector.INTERFACE_VERSION}\n"
		self.assertEqual(text.count(SPEC_BEGIN), 1)
		self.assertEqual(text.count(SPEC_END), 1)
		body = text.partition(SPEC_BEGIN)[2].partition(SPEC_END)[0]
		self.assertEqual([line for line in body.split("\n") if line.startswith("version")], [version.strip()])
		self.assertEqual(read_spec(text)["version"], connector.INTERFACE_VERSION)
		block = f"{SPEC_BEGIN}\n```text\n{version}provides interface_version()\n```\n{SPEC_END}\n"
		self.assertEqual(read_spec(block)["version"], connector.INTERFACE_VERSION)
		bad_versions = [
			"version 02", "version +2", "version -2", "version 2.0", "version 2 ", " version 2", "version  2",
			"version 0x2", "version \u0662", "version", "version 2 3", "Version 2", "version 00", "version 2\x0b",
			"version 2\x0c", "version 2\u2028", "version 2\r",
		]
		for bad in bad_versions:
			with self.subTest(bad=bad), self.assertRaises(AssertionError):
				read_spec(f"{SPEC_BEGIN}\n```text\n{bad}\nprovides interface_version()\n```\n{SPEC_END}\n")

		def synthetic(*lines):
			return f"{SPEC_BEGIN}\n```text\n" + "".join(f"{line}\n" for line in lines) + f"```\n{SPEC_END}\n"

		for good in (0, 7, 10, 123):
			self.assertEqual(read_spec(synthetic(f"version {good}", "provides interface_version()"))["version"], good)
		with self.assertRaises(AssertionError):  # a second version line is not silently overwritten
			read_spec(synthetic("version 2", "version 3"))
		with self.assertRaises(AssertionError):  # nor a falsy first one
			read_spec(synthetic("version 0", "version 2"))
		with self.assertRaises(AssertionError):  # even the same value twice
			read_spec(synthetic("version 2", "version 2"))
		with self.assertRaises(AssertionError):  # the closing fence ends a line of its own
			read_spec(f"{SPEC_BEGIN}\n```text\nversion 2\nprovides interface_version()```\n{SPEC_END}\n")
		for extra in (SPEC_BEGIN, SPEC_END):  # a lone extra marker
			with self.assertRaises(AssertionError):
				read_spec(block + extra + "\n")
		with self.assertRaises(AssertionError):  # a missing marker
			read_spec(block.replace(SPEC_END, ""))
		with self.assertRaises(AssertionError):
			read_spec(block.replace(SPEC_BEGIN, ""))
		with self.assertRaises(AssertionError):  # no version line
			read_spec(block.replace(version, ""))
		with self.assertRaises(AssertionError):  # two blocks
			read_spec(block + block)
		with self.assertRaises(AssertionError):  # no block
			read_spec("no block here")


class Fixtures(NoNetwork, BaseTestUtils):
	"""Real LMS fixtures (LMS's own helpers), each test in their savepoint. No tests of its own."""

	def setUp(self):
		super().setUp()
		key = frappe.generate_hash(length=6)
		self.author = self._create_user(f"sopho-c-author-{key}@example.com", "Author", "T", ["Course Creator"]).name
		self.other = self._create_user(f"sopho-c-other-{key}@example.com", "Other", "T", ["Course Creator"]).name
		self.moderator = self._create_user(f"sopho-c-mod-{key}@example.com", "Mod", "T", ["Moderator"]).name
		self.member = self._create_user(f"sopho-c-member-{key}@example.com", "Member", "T", ["LMS Student"]).name
		self.stranger = self._create_user(f"sopho-c-stranger-{key}@example.com", "Stranger", "T", ["LMS Student"]).name
		self.course = self._create_course(title=f"Sopho connector {key}", instructor=self.author).name
		self.chapter = self._create_chapter(f"Chapter {key}", self.course).name
		self._create_chapter_reference(self.course, self.chapter)
		self.lesson = self._create_lesson(f"Lesson {key}", self.chapter, self.course).name
		self._create_lesson_reference(self.chapter, self.lesson)
		self._create_enrollment(self.member, self.course)

	def tearDown(self):
		frappe.db.after_commit.reset()
		super().tearDown()

	def placement(self) -> dict:
		answer = as_json(connector.create_placement(self.lesson, "  exam  ", self.author))
		self.assertEqual(answer["status"], "created")
		return answer["placement"]


class TestInterface(Fixtures):
	def test_create_placement_is_for_a_course_instructor(self):
		place = self.placement()
		self.assertEqual(
			(place["title"], place["lesson"], place["course"], place["active"], place["required"]),
			("exam", self.lesson, self.course, True, True),
		)
		self.assertEqual(as_json(connector.get_placement(place["name"])), place)
		for user in (self.other, self.moderator, self.member):
			self.assertEqual(connector.create_placement(self.lesson, "exam", user), {"status": "forbidden"})
		self.assertEqual(connector.create_placement("no-such-lesson", "exam", self.author), {"status": "unknown_lesson"})
		self.assertEqual(connector.create_placement(self.lesson, " ", self.author)["status"], "invalid")

	def test_a_scorm_lesson_is_refused_as_an_answer(self):
		frappe.db.set_value("Course Chapter", self.chapter, "is_scorm_package", 1)
		answer = as_json(connector.create_placement(self.lesson, "exam", self.author))
		self.assertEqual(answer["status"], "invalid")
		self.assertFalse(frappe.db.exists("Sopho Placement", {"lesson": self.lesson}))

	def test_placements_for_a_lesson_or_a_course(self):
		place = self.placement()
		self.assertEqual(as_json(connector.placements_for(lesson=self.lesson)), [place])
		self.assertEqual(as_json(connector.placements_for(course=self.course)), [place])
		self.assertEqual(connector.placements_for(), [])
		self.assertEqual(connector.placements_for(lesson=self.lesson, course=self.course), [])
		self.assertIsNone(connector.get_placement("no-such-placement"))

	def test_launch_roles_come_from_lms_data(self):
		place = self.placement()
		context = as_json(connector.launch_context(place["name"], self.author))
		self.assertEqual((context["role"], context["reason"]), ("instructor", "instructor"))
		self.assertEqual(context["lesson"]["name"], self.lesson)
		self.assertEqual(context["course"]["name"], self.course)

		self.assertEqual(connector.launch_context(place["name"], self.member)["role"], "learner")
		# An instructor enrolled as a student is an instructor only.
		self._create_enrollment(self.author, self.course)
		self.assertEqual(connector.launch_context(place["name"], self.author)["role"], "instructor")

		for user, reason in (
			(self.stranger, "not_enrolled"),
			(self.moderator, "not_enrolled"),
			(self.other, "not_enrolled"),
			("Guest", "unknown_user"),
			("nobody@example.com", "unknown_user"),
		):
			context = as_json(connector.launch_context(place["name"], user))
			self.assertEqual((context["role"], context["reason"]), (None, reason), user)
		self.assertEqual(connector.launch_context("no-such-placement", self.member)["reason"], "unknown_placement")

	def test_no_learner_launch_of_an_inactive_placement_or_a_disabled_user(self):
		place = self.placement()
		frappe.db.set_value("Sopho Placement", place["name"], "active", 0)
		self.assertEqual(connector.launch_context(place["name"], self.member)["reason"], "inactive")
		self.assertEqual(connector.launch_context(place["name"], self.author)["role"], "instructor")
		frappe.db.set_value("Sopho Placement", place["name"], "active", 1)
		frappe.db.set_value("User", self.member, "enabled", 0)
		self.assertEqual(connector.launch_context(place["name"], self.member)["reason"], "unknown_user")

	def test_a_withdrawn_enrolment_ends_the_learner_role(self):
		place = self.placement()
		frappe.db.delete("LMS Enrollment", {"course": self.course, "member": self.member})
		self.assertEqual(connector.launch_context(place["name"], self.member)["reason"], "not_enrolled")

	def test_record_result_answers_and_completes_the_lesson(self):
		place = self.placement()
		result = {
			"score_given": 90,
			"score_maximum": 100,
			"activity_progress": "Completed",
			"grading_progress": "FullyGraded",
			"timestamp": "2026-12-04T10:00:00.5Z",
		}
		answer = as_json(connector.record_result(place["name"], self.member, result))
		self.assertEqual((answer["status"], answer["passed"], answer["applied"]), ("accepted", True, True))
		self.assertEqual(answer["completion"], "completed")
		self.assertEqual(
			frappe.db.get_value("LMS Course Progress", {"lesson": self.lesson, "member": self.member}, "status"),
			"Complete",
		)
		self.assertEqual(as_json(connector.record_result(place["name"], self.member, result))["status"], "duplicate")
		self.assertEqual(
			as_json(connector.record_result(place["name"], self.member, {**result, "score_given": 10}))["status"],
			"conflict",
		)
		older = {**result, "score_given": 10, "timestamp": "2026-12-04T09:00:00Z"}
		self.assertEqual(as_json(connector.record_result(place["name"], self.member, older))["status"], "stale")
		self.assertEqual(as_json(connector.recompute_completion(self.member, self.lesson)), "already_complete")

		current = as_json(connector.current_results(place["name"]))
		self.assertEqual(
			current,
			[
				{
					"member": self.member,
					"score_given": 90.0,
					"score_maximum": 100.0,
					"comment": None,
					"timestamp": "2026-12-04T10:00:00.500000Z",
					"passed": True,
					"score_given_present": True,
				}
			],
		)
		self.assertEqual(connector.current_results(place["name"], members=[self.stranger]), [])

	def test_refusals_are_answers_and_write_nothing(self):
		place = self.placement()
		good = {
			"score_given": 90,
			"score_maximum": 100,
			"activity_progress": "Completed",
			"grading_progress": "FullyGraded",
			"timestamp": "2026-12-04T10:00:00Z",
		}
		for args, status in (
			(("no-such-placement", self.member, good), "unknown_placement"),
			((place["name"], "nobody@example.com", good), "unknown_member"),
			((place["name"], "Guest", good), "unknown_member"),
			((place["name"], self.member, {**good, "userId": "sub"}), "invalid"),
			((place["name"], self.member, {**good, "timestamp": "2026-12-04T10:00:00"}), "invalid"),
			((place["name"], self.member, "not json"), "invalid"),
		):
			answer = as_json(connector.record_result(*args))
			self.assertEqual(answer["status"], status, args)
		for source in ("LTI", "AGS"):
			self.assertEqual(as_json(connector.record_result(place["name"], self.member, good, source=source))["status"], "invalid")
		self.assertFalse(frappe.db.exists("Sopho External Result", {"placement": place["name"]}))
		self.assertEqual(connector.recompute_completion("nobody@example.com", self.lesson), "unknown_member")
		self.assertEqual(connector.recompute_completion(self.member, "no-such-lesson"), "unknown_lesson")
		self.assertEqual(connector.recompute_completion(self.member, self.lesson), "other_sopho_pending")


class TestPlacementsOfAuthors(Fixtures):
	"""The author as the placement's owner, required, switching a replaced placement off, the authors' page to
	return to, the neutral source label."""

	def test_a_placement_made_without_a_session_is_the_authors(self):
		frappe.db.sql(
			"""insert into `tabLMS Course Progress` (name, creation, modified, owner, modified_by, docstatus, idx,
			lesson, chapter, course, member, status)
			values (%s, now(), now(), 'Administrator', 'Administrator', 0, 0, %s, %s, %s, %s, 'Partially Complete')""",
			("sopho-test-" + frappe.generate_hash(length=6), self.lesson, self.chapter, self.course, self.member),
		)
		frappe.set_user("Guest")
		try:
			answer = as_json(connector.create_placement(self.lesson, "exam", self.author))
			self.assertEqual(frappe.session.user, "Guest")
		finally:
			frappe.set_user("Administrator")
		self.assertEqual(answer["status"], "created")
		name = answer["placement"]["name"]
		self.assertEqual(frappe.db.get_value("Sopho Placement", name, ["owner", "modified_by"]), (self.author, self.author))
		# The note on_update leaves about the removed progress rows is the author's too.
		self.assertEqual(
			frappe.db.get_value("Comment", {"reference_doctype": "Sopho Placement", "reference_name": name}, "owner"),
			self.author,
		)

	def test_a_placement_that_is_not_required_holds_nothing(self):
		answer = as_json(connector.create_placement(self.lesson, "live lesson", self.author, required=False))
		self.assertEqual((answer["status"], answer["placement"]["required"]), ("created", False))
		self.assertNotEqual(connector.recompute_completion(self.member, self.lesson), "other_sopho_pending")
		for value in (0, 1, "false", None):
			self.assertEqual(connector.create_placement(self.lesson, "x", self.author, required=value)["status"], "invalid", value)
		self.assertEqual(len(connector.placements_for(lesson=self.lesson)), 1)

	def placement_in(self, course) -> str:
		answer = as_json(connector.create_placement(self.lesson, "exam", self.author))
		self.assertEqual(answer["placement"]["course"], course)
		return answer["placement"]["name"]

	def test_the_authoring_url_is_the_courses_page_at_the_lesson(self):
		place = self.placement()
		from urllib.parse import quote

		base = f"/sopho/course/{quote(self.course, safe='')}#"
		at_lesson = base + quote(f"lesson-{self.lesson}", safe="-")
		self.assertEqual(as_json(connector.authoring_url(self.lesson)), at_lesson)
		self.assertEqual(connector.authoring_url(self.lesson, place["name"]), base + quote(f"placement-{place['name']}", safe="-"))
		self.assertEqual(connector.authoring_url(self.lesson, "no-such-placement"), at_lesson)
		self.assertIsNone(connector.authoring_url("no-such-lesson"))
		self.assertIsNone(connector.authoring_url(None))
		for lesson in (self.lesson, "no-such-lesson"):
			with self.assertRaises(ValueError):
				connector.authoring_url(lesson, 42)
		frappe.db.set_value("Course Lesson", self.lesson, "course", None)
		self.assertIsNone(connector.authoring_url(self.lesson))

	def test_a_result_is_labelled_external(self):
		place = self.placement()
		connector.record_result(place["name"], self.member, {
			"score_given": 90, "score_maximum": 100, "activity_progress": "Completed",
			"grading_progress": "FullyGraded", "timestamp": "2026-12-04T10:00:00Z",
		})
		self.assertEqual(frappe.db.get_value("Sopho External Result", {"placement": place["name"]}, "source"), "External")

	def test_results_labelled_ags_before_are_relabelled(self):
		from sopho_lms.patches.v1 import neutral_source

		place = self.placement()
		connector.record_result(place["name"], self.member, {
			"score_given": 90, "score_maximum": 100, "activity_progress": "Completed",
			"grading_progress": "FullyGraded", "timestamp": "2026-12-04T10:00:00Z",
		})
		row = frappe.db.get_value("Sopho External Result", {"placement": place["name"]}, "name")
		frappe.db.set_value("Sopho External Result", row, "source", "AGS", update_modified=False)
		neutral_source.execute()
		self.assertEqual(frappe.db.get_value("Sopho External Result", row, "source"), "External")


class TestCoursePage(Fixtures):
	def context(self, user, course=None):
		from sopho_lms.www.sopho import course as page

		frappe.set_user(user)
		frappe.local.form_dict = frappe._dict(course=course) if course else frappe._dict()
		try:
			return page.get_context(frappe._dict())
		finally:
			frappe.set_user("Administrator")
			frappe.local.form_dict = frappe._dict()

	def test_an_author_sees_the_lessons_their_placements_and_the_choose_button(self):
		place = self.placement()
		with patch.dict(frappe.local.conf, {connector.CHOOSE_URL_CONFIG: "/lti/deep-link?lesson={lesson}"}):
			chapters = self.context(self.author, self.course).chapters
		lesson = chapters[0].lessons[0]
		self.assertEqual(
			(lesson.name, lesson.number, lesson.choose_url),
			(self.lesson, "1-1", "/lti/deep-link?lesson=" + quote(self.lesson, safe="")),
		)
		self.assertTrue(lesson.url.endswith(f"/courses/{self.course}/learn/1-1"), lesson.url)
		self.assertEqual([row.name for row in lesson.placements], [place["name"]])
		self.assertEqual([row.name for row in self.context(self.author).courses], [self.course])

	def test_a_moderator_sees_the_page_without_the_choose_button(self):
		with patch.dict(frappe.local.conf, {connector.CHOOSE_URL_CONFIG: "/lti/deep-link?lesson={lesson}"}):
			lesson = self.context(self.moderator, self.course).chapters[0].lessons[0]
		self.assertEqual((lesson.choose_url, lesson.reason), (None, "not_instructor"))
		# Every course is listed for a Moderator, who may open any course's page.
		self.assertIn(self.course, [row.name for row in self.context(self.moderator).courses])

	def test_the_buttons_rule_is_lesson_contexts(self):
		"""The page reads the outline in batch; its rule must stay lesson_context's."""
		from sopho_lms.www.sopho import course as page

		def reasons(user):
			frappe.set_user(user)
			try:
				return [lesson.reason for lesson in page.outline(self.course, user)[0].lessons]
			finally:
				frappe.set_user("Administrator")

		expected = lambda user: [connector.lesson_context(self.lesson, user)["reason"]]  # noqa: E731
		for user in (self.author, self.moderator, self.member):
			self.assertEqual(reasons(user), expected(user), user)
		frappe.db.set_value("Course Lesson", self.lesson, "is_scorm_package", 1)
		self.assertEqual(reasons(self.author), expected(self.author))
		frappe.db.set_value("Course Lesson", self.lesson, "is_scorm_package", 0)
		# The lesson's chapter field pointing at another course's chapter, then at none.
		other = self._create_course(title=f"Sopho rule {frappe.generate_hash(length=6)}", instructor=self.author).name
		elsewhere = self._create_chapter(f"Elsewhere {frappe.generate_hash(length=6)}", other).name
		for chapter in (elsewhere, None):
			frappe.db.set_value("Course Lesson", self.lesson, "chapter", chapter)
			self.assertEqual(reasons(self.author), expected(self.author), chapter)
			self.assertEqual(reasons(self.author), ["no_course"], chapter)
		frappe.db.set_value("Course Lesson", self.lesson, "chapter", self.chapter)
		frappe.db.set_value("Course Lesson", self.lesson, "course", None)
		self.assertEqual(reasons(self.author), ["no_course"])
		self.assertEqual(connector.lesson_context(self.lesson, self.author)["reason"], "no_course")

	def test_without_lms_route_helper_the_page_lists_lessons_without_links(self):
		from sopho_lms import lms_compat

		with patch.dict(lms_compat.USED, {"get_lms_route": ("lms.lms.utils", "no_such_function")}), patch.object(frappe, "log_error"):
			lesson = self.context(self.author, self.course).chapters[0].lessons[0]
		self.assertEqual((lesson.name, lesson.url), (self.lesson, None))

	def test_a_guest_is_sent_to_log_in(self):
		for course, target in ((self.course, f"/sopho/course/{self.course}"), (None, "/sopho/course")):
			with self.assertRaises(frappe.Redirect):
				self.context("Guest", course)
			self.assertEqual(frappe.local.flags.redirect_location, "/login?redirect-to=" + target)

	def test_a_placement_page_points_its_author_at_the_course_page(self):
		from sopho_lms.www.sopho import placement as page

		def authoring_course(user, name):
			frappe.set_user(user)
			frappe.local.form_dict = frappe._dict(placement=name)
			try:
				return page.get_context(frappe._dict()).authoring_course
			finally:
				frappe.set_user("Administrator")
				frappe.local.form_dict = frappe._dict()

		place = self.placement()
		self.assertEqual(authoring_course(self.author, place["name"]), self.course)
		self.assertIsNone(authoring_course(self.member, place["name"]))
		# The lesson moved on (the placement stayed in its course): the lesson's course page, where
		# the placement shows, for an author of it.
		other = self._create_course(title=f"Sopho page moved {frappe.generate_hash(length=6)}", instructor=self.other).name
		frappe.db.set_value("Course Chapter", self.chapter, "course", other)
		frappe.db.set_value("Course Lesson", self.lesson, "course", other)
		self.assertEqual(authoring_course(self.other, place["name"]), other)
		# The lesson's course not known (its two records disagree): the placement's own course.
		frappe.db.set_value("Course Lesson", self.lesson, "course", self.course)
		self.assertEqual(authoring_course(self.author, place["name"]), self.course)

	def test_a_placement_saved_with_another_course_says_whether_it_has_results(self):
		"""Both saved with another course than the lesson's (the lesson moved here): both stay there
		(a placement is pinned to its course when it is made); the page says which has
		results."""
		scored = self.placement()
		connector.record_result(scored["name"], self.member, {
			"score_given": 90, "score_maximum": 100, "activity_progress": "Completed",
			"grading_progress": "FullyGraded", "timestamp": "2026-12-04T10:00:00Z",
		})
		unscored = as_json(connector.create_placement(self.lesson, "exam, no results", self.author))["placement"]

		def found():
			lesson = self.context(self.author, self.course).chapters[0].lessons[0]
			return {row.name: (row.moved, row.scored) for row in lesson.placements}

		self.assertEqual(found(), {scored["name"]: (False, False), unscored["name"]: (False, False)})
		other = self._create_course(title=f"Sopho page old {frappe.generate_hash(length=6)}", instructor=self.author).name
		for name in (scored["name"], unscored["name"]):
			frappe.db.set_value("Sopho Placement", name, "course", other)
		self.assertEqual(found(), {scored["name"]: (True, True), unscored["name"]: (True, False)})
		# A save keeps the course it was made in, results or not.
		doc = frappe.get_doc("Sopho Placement", unscored["name"])
		doc.title = "exam, renamed"
		doc.save(ignore_permissions=True)
		self.assertEqual(frappe.db.get_value("Sopho Placement", unscored["name"], "course"), other)

	def test_the_results_page_links_an_author_to_the_course_pages(self):
		from sopho_lms.www.sopho import results as page

		def links(user):
			frappe.set_user(user)
			frappe.local.form_dict = frappe._dict()
			try:
				return page.get_context(frappe._dict()).authors_courses
			finally:
				frappe.set_user("Administrator")

		self.assertEqual([links(user) for user in (self.author, self.moderator, self.member)], [True, True, False])

	def test_others_do_not_see_the_page(self):
		for user in (self.member, self.other):
			with self.assertRaises(frappe.PermissionError):
				self.context(user, self.course)
		with self.assertRaises(frappe.PageDoesNotExistError):
			self.context(self.author, "no-such-course")
		self.assertEqual(self.context(self.member).courses, [])


class TestInterfaceEdges(Fixtures):
	def test_lesson_context_is_for_an_instructor_of_a_lesson_that_takes_content(self):
		context = as_json(connector.lesson_context(self.lesson, self.author))
		self.assertEqual((context["role"], context["reason"]), ("instructor", "instructor"))
		self.assertEqual((context["lesson"]["name"], context["course"]["name"]), (self.lesson, self.course))
		for user, reason in (
			(self.member, "not_instructor"),
			(self.moderator, "not_instructor"),
			("Guest", "unknown_user"),
			("nobody@example.com", "unknown_user"),
		):
			self.assertEqual(connector.lesson_context(self.lesson, user)["reason"], reason, user)
		self.assertEqual(connector.lesson_context("no-such-lesson", self.author)["reason"], "unknown_lesson")
		frappe.db.set_value("Course Chapter", self.chapter, "is_scorm_package", 1)
		self.assertEqual(connector.lesson_context(self.lesson, self.author)["reason"], "scorm")

	def test_lesson_context_without_a_user_answers_the_course_and_writes_nothing(self):
		"""The connector's link_reissue_fields patch reads the course (name, context_key) with no user."""
		tables = ("Sopho Course Key", "Sopho Placement")
		counts = lambda: [frappe.db.count(table) for table in tables]  # noqa: E731
		title = frappe.db.get_value("LMS Course", self.course, "title")
		lesson_title = frappe.db.get_value("Course Lesson", self.lesson, "title")

		def expect(key, lesson=self.lesson, user=None):
			before, writes = counts(), frappe.db.transaction_writes
			context = as_json(connector.lesson_context(lesson, user))
			self.assertEqual(
				context,
				{
					"lesson": {"name": lesson, "title": lesson_title},
					"course": {"name": self.course, "title": title, "context_key": key},
					"user": None,
					"role": None,
					"reason": "unknown_user",
				},
				user,
			)
			self.assertEqual((counts(), frappe.db.transaction_writes), (before, writes), user)

		for user in (None, "", "Guest", 5):
			expect(None, user=user)  # no key yet, and none is made
			self.assertFalse(frappe.db.exists("Sopho Course Key", {"course": self.course}))
		key = connector.reserve_context_key(self.lesson)["context_key"]
		expect(key)
		# A SCORM lesson is still answered as unknown_user: the user is looked at before the lesson's kind.
		frappe.db.set_value("Course Chapter", self.chapter, "is_scorm_package", 1)
		expect(key)
		frappe.db.set_value("Course Chapter", self.chapter, "is_scorm_package", 0)
		# No lesson, no course: the same refusals as for any user, and still nothing is written.
		frappe.db.set_value("Course Lesson", self.lesson, "course", None)
		before, writes = counts(), frappe.db.transaction_writes
		answer = connector.lesson_context("no-such-lesson", None)
		self.assertEqual((answer["reason"], answer["lesson"], answer["course"]), ("unknown_lesson", None, None))
		answer = connector.lesson_context(self.lesson, None)
		self.assertEqual((answer["reason"], answer["course"]), ("no_course", None))
		self.assertEqual(answer["lesson"], {"name": self.lesson, "title": lesson_title})
		self.assertEqual((counts(), frappe.db.transaction_writes), (before, writes))

	def test_a_disabled_instructor_creates_nothing(self):
		frappe.db.set_value("User", self.author, "enabled", 0)
		self.assertEqual(connector.create_placement(self.lesson, "exam", self.author), {"status": "forbidden"})
		self.assertEqual(connector.create_placement(self.lesson, "exam", "Guest"), {"status": "forbidden"})
		self.assertFalse(frappe.db.exists("Sopho Placement", {"lesson": self.lesson}))

	def move_lesson(self, chapter_only=False):
		"""The lesson's chapter (and, unless chapter_only, the lesson's own course field) to a new
		course taught by self.other, with self.stranger enrolled in it."""
		other = self._create_course(title=f"Sopho connector moved {frappe.generate_hash(length=6)}", instructor=self.other)
		frappe.db.set_value("Course Chapter", self.chapter, "course", other.name)
		if not chapter_only:
			frappe.db.set_value("Course Lesson", self.lesson, "course", other.name)
		self._create_enrollment(self.stranger, other.name)
		return other.name

	def test_a_lesson_moved_to_another_course_launches_in_no_role(self):
		place = self.placement()
		other = self.move_lesson()
		for user in (self.author, self.other, self.member, self.stranger):
			context = as_json(connector.launch_context(place["name"], user))
			self.assertEqual((context["role"], context["reason"], context["user"]), (None, "moved", user), user)
			self.assertEqual(context["course"]["name"], other)

		# A placement made now, by an instructor of the new course, is saved with the new course;
		# it launches for that instructor and for a learner of the new course, and the certificate
		# of the new course requires it, not the old one's.
		self.assertEqual(connector.create_placement(self.lesson, "exam", self.author), {"status": "forbidden"})
		answer = as_json(connector.create_placement(self.lesson, "exam 2", self.other))
		self.assertEqual((answer["status"], answer["placement"]["course"]), ("created", other))
		new = answer["placement"]["name"]
		self.assertEqual(connector.launch_context(new, self.other)["role"], "instructor")
		self.assertEqual(connector.launch_context(new, self.stranger)["role"], "learner")
		self.assertEqual(connector.launch_context(new, self.member)["reason"], "not_enrolled")
		from sopho_lms.gate import required_placements_in_course

		self.assertIn(new, [row.name for row in required_placements_in_course(other)])
		self.assertNotIn(new, [row.name for row in required_placements_in_course(self.course)])

	def test_a_result_for_a_moved_placement_completes_nothing(self):
		place = self.placement()
		other = self.move_lesson()
		self._create_enrollment(self.member, other)
		answer = as_json(connector.record_result(place["name"], self.member, {
			"score_given": 90, "score_maximum": 100, "activity_progress": "Completed",
			"grading_progress": "FullyGraded", "timestamp": "2026-12-04T10:00:00Z",
		}))
		self.assertEqual((answer["status"], answer["passed"], answer["completion"]), ("accepted", True, "moved"))
		self.assertFalse(frappe.db.exists("LMS Course Progress", {"lesson": self.lesson, "member": self.member}))

		# The pass belongs to the old course: no path completes the lesson in the new one with it --
		# not a recompute, not the learner's own save_progress, not the new course's certificate.
		self.assertEqual(connector.recompute_completion(self.member, self.lesson), "other_sopho_pending")
		frappe.set_user(self.member)
		try:
			overrides.save_progress(self.lesson, other)
		finally:
			frappe.set_user("Administrator")
		self.assertFalse(frappe.db.exists("LMS Course Progress", {"lesson": self.lesson, "member": self.member}))
		with self.assertRaises(SophoCertificateBlocked):
			guard_certificate(frappe.get_doc({"doctype": "LMS Certificate", "member": self.member, "course": other}))

		# The placement has a result: it is pinned to the old course. Re-saved (as a Moderator may),
		# it stays there; it is switched off, and the exam placed anew in the new course -- a new
		# placement (a new grade column) that a pass scored in the new course completes.
		doc = frappe.get_doc("Sopho Placement", place["name"])
		doc.title = "exam, old course"
		doc.save(ignore_permissions=True)
		self.assertEqual(doc.course, self.course)
		self.assertEqual(connector.launch_context(place["name"], self.stranger)["reason"], "moved")
		doc.active = 0
		doc.save(ignore_permissions=True)
		new = as_json(connector.create_placement(self.lesson, "exam, new course", self.other))["placement"]
		self.assertEqual(new["course"], other)
		self.assertEqual(connector.recompute_completion(self.member, self.lesson), "other_sopho_pending")
		again = as_json(connector.record_result(new["name"], self.member, {
			"score_given": 90, "score_maximum": 100, "activity_progress": "Completed",
			"grading_progress": "FullyGraded", "timestamp": "2026-12-04T11:00:00Z",
		}))
		self.assertEqual((again["passed"], again["completion"]), (True, "completed"))
		guard_certificate(frappe.get_doc({"doctype": "LMS Certificate", "member": self.member, "course": other}))

	def test_results_stay_with_the_course_they_were_scored_in(self):
		"""The old course's author keeps its history, the new course's starts empty, the learner
		keeps the pass; a placement with a result is not pointed at another course's lesson."""
		from sopho_lms.certificate import sopho_course_summary
		from sopho_lms.www.sopho import results as page

		place = self.placement()
		connector.record_result(place["name"], self.member, {
			"score_given": 90, "score_maximum": 100, "activity_progress": "Completed",
			"grading_progress": "FullyGraded", "timestamp": "2026-12-04T10:00:00Z",
		})
		other = self.move_lesson()

		def rows(course=None, user=self.author):
			"""A course's results in its gradebook (the cells with a result), the learner's own on
			their results page."""
			from sopho_lms.www.sopho import gradebook

			frappe.set_user(user)
			frappe.local.form_dict = frappe._dict(course=course) if course else frappe._dict()
			try:
				if course:
					context = gradebook.get_context(frappe._dict())
					return [
						(row.member, col.name, item.passed)
						for row in context.rows
						for col, item in zip(context.columns, row.cells, strict=False)
						if item.count
					]
				return [(row.member, row.placement, row.passed) for row in page.get_context(frappe._dict()).rows]
			finally:
				frappe.set_user("Administrator")

		self.assertEqual(rows(self.course), [(self.member, place["name"], True)])
		self.assertEqual(rows(other, user=self.other), [])
		self.assertEqual(rows(user=self.member), [(self.member, place["name"], True)])
		self.assertTrue(sopho_course_summary(self.member, self.course).all_passed is False)  # the lesson left the course
		self.assertEqual(sopho_course_summary(self.member, other)["items"][0].passed, False)

		# Pointing the placement at a lesson of another course is refused; it keeps its course.
		key = frappe.generate_hash(length=4)
		chapter = self._create_chapter(f"Other chapter {key}", other).name
		lesson = self._create_lesson(f"Other lesson {key}", chapter, other).name
		doc = frappe.get_doc("Sopho Placement", place["name"])
		doc.lesson = lesson
		with self.assertRaises(frappe.ValidationError):
			doc.save(ignore_permissions=True)

		# A placement without results stays in the course it was made in too (pinned at
		# creation), and is not switched on while its lesson is in another course.
		fresh = as_json(connector.create_placement(self.lesson, "exam, no results", self.other))["placement"]
		frappe.db.set_value("Sopho Placement", fresh["name"], {"course": self.course, "active": 0})
		doc = frappe.get_doc("Sopho Placement", fresh["name"])
		doc.title = "exam, stays"
		doc.save(ignore_permissions=True)
		self.assertEqual(doc.course, self.course)
		doc.active = 1
		with self.assertRaises(frappe.ValidationError):
			doc.save(ignore_permissions=True)

		# Only an author of both courses (or a Moderator) changes the moved placement.
		frappe.set_user(self.other)
		try:
			doc = frappe.get_doc("Sopho Placement", place["name"])
			doc.active = 0
			with self.assertRaises(frappe.PermissionError):
				doc.save()
		finally:
			frappe.set_user("Administrator")

	def test_answers_do_not_depend_on_the_callers_session(self):
		"""The connector's request runs as a technical user without roles (or as Guest)."""
		place = self.placement()
		before = {
			"launch_learner": connector.launch_context(place["name"], self.member),
			"launch_instructor": connector.launch_context(place["name"], self.author),
			"lesson": connector.lesson_context(self.lesson, self.author),
		}
		for session in ("Guest", self.stranger):
			frappe.set_user(session)
			try:
				after = {
					"launch_learner": connector.launch_context(place["name"], self.member),
					"launch_instructor": connector.launch_context(place["name"], self.author),
					"lesson": connector.lesson_context(self.lesson, self.author),
				}
			finally:
				frappe.set_user("Administrator")
			self.assertEqual(after, before, session)
		frappe.set_user("Guest")
		try:
			answer = connector.record_result(place["name"], self.member, {
				"score_given": 90, "score_maximum": 100, "activity_progress": "Completed",
				"grading_progress": "FullyGraded", "timestamp": "2026-12-04T10:00:00Z",
			})
			self.assertEqual(frappe.session.user, "Guest")
		finally:
			frappe.set_user("Administrator")
		self.assertEqual((answer["status"], answer["completion"]), ("accepted", "completed"))

	def test_a_lesson_whose_records_of_its_course_disagree_takes_no_launch(self):
		"""Only the chapter moved: LMS reads access by the lesson's field and progress by the
		chapter. No course, so nothing is placed or launched there."""
		place = self.placement()
		self.move_lesson(chapter_only=True)
		self.assertEqual(connector.lesson_context(self.lesson, self.other)["reason"], "no_course")
		self.assertEqual(connector.lesson_context(self.lesson, self.author)["reason"], "no_course")
		self.assertEqual(connector.create_placement(self.lesson, "exam", self.other), {"status": "unknown_lesson"})
		for user in (self.author, self.other, self.member):
			self.assertEqual(connector.launch_context(place["name"], user)["reason"], "no_lesson", user)

		# The author of the old course no longer manages the placement.
		doc = frappe.get_doc("Sopho Placement", place["name"])
		self.assertFalse(frappe.has_permission("Sopho Placement", "write", doc, user=self.author))
		frappe.set_user(self.author)
		try:
			doc.pass_percent = 10
			with self.assertRaises(frappe.PermissionError):
				doc.save()
		finally:
			frappe.set_user("Administrator")

		# A late passing result is kept, but no progress is written for a lesson without a course.
		answer = connector.record_result(place["name"], self.member, {
			"score_given": 90, "score_maximum": 100, "activity_progress": "Completed",
			"grading_progress": "FullyGraded", "timestamp": "2026-12-04T10:00:00Z",
		})
		self.assertEqual((answer["status"], answer["passed"], answer["completion"]), ("accepted", True, "no_course"))
		self.assertEqual(connector.recompute_completion(self.member, self.lesson), "no_course")
		self.assertFalse(frappe.db.exists("LMS Course Progress", {"lesson": self.lesson, "member": self.member}))

	def test_a_deleted_lesson_leaves_a_placement_without_a_launch(self):
		place = self.placement()
		# Deleted around on_trash: the placement still names the lesson.
		frappe.db.delete("Course Lesson", {"name": self.lesson})
		context = connector.launch_context(place["name"], self.author)
		self.assertEqual((context["role"], context["reason"]), (None, "no_lesson"))
		self.assertEqual(connector.get_placement(place["name"])["lesson"], self.lesson)

	def test_a_lesson_deleted_through_the_orm_unlinks_its_placement(self):
		place = self.placement()
		from sopho_lms.completion import unlink_deleted_lesson

		unlink_deleted_lesson(frappe._dict(name=self.lesson))
		after = connector.get_placement(place["name"])
		self.assertEqual((after["lesson"], after["active"], after["course"]), (None, False, self.course))
		self.assertEqual(connector.launch_context(place["name"], self.author)["reason"], "no_lesson")

	def test_placements_for_takes_names_only(self):
		self.placement()
		with self.assertRaises(ValueError):
			connector.placements_for(lesson=123, course=self.course)

	def test_a_refusal_keeps_the_callers_messages(self):
		place = self.placement()
		frappe.local.message_log.append({"message": "the caller's"})
		try:
			for mute in (False, True):
				with patch.dict(frappe.flags, {"mute_messages": mute}):
					answer = connector.record_result(place["name"], self.member, {"timestamp": "no"})
					self.assertEqual(answer["status"], "invalid")
					frappe.db.set_value("Course Chapter", self.chapter, "is_scorm_package", 1)
					with patch.object(connector, "lesson_context", return_value={"role": "instructor", "reason": "instructor"}):
						self.assertEqual(connector.create_placement(self.lesson, "exam", self.author)["status"], "invalid")
					frappe.db.set_value("Course Chapter", self.chapter, "is_scorm_package", 0)
				self.assertEqual(frappe.local.message_log[-1], {"message": "the caller's"}, mute)
		finally:
			frappe.local.message_log.pop()

	def test_members_must_be_a_list(self):
		place = self.placement()
		with self.assertRaises(ValueError):
			connector.current_results(place["name"], members=self.member)
		self.assertEqual(connector.current_results(place["name"], members=[]), [])

	def test_a_result_that_is_not_an_object_is_invalid(self):
		place = self.placement()
		valid = {
			"score_given": 90,
			"score_maximum": 100,
			"activity_progress": "Completed",
			"grading_progress": "FullyGraded",
			"timestamp": "2026-12-04T10:00:00Z",
		}
		for bad in (json.dumps(valid), None, [valid]):
			self.assertEqual(connector.record_result(place["name"], self.member, bad)["status"], "invalid")
		self.assertEqual(connector.record_result(place["name"], self.member, valid)["status"], "accepted")

	def test_a_concurrent_delete_is_an_answer_and_anything_else_missing_a_fault(self):
		place = self.placement()
		missing = frappe.DoesNotExistError("gone")

		real_get_value = frappe.db.get_value

		for error in (missing, frappe.LinkValidationError("gone")):
			for gone, status in (("Sopho Placement", "unknown_placement"), ("User", "unknown_member")):
				with patch.object(results, "_apply_score", side_effect=error):
					# The plain checks before apply_score see the row (this transaction's snapshot);
					# the locking re-check after it does not.
					def get_value(dt, *args, _gone=gone, **kwargs):
						if dt == _gone and kwargs.get("for_update"):
							return None
						return real_get_value(dt, *args, **kwargs)
					with patch.object(frappe.db, "get_value", side_effect=get_value):
						answer = connector.record_result(place["name"], self.member, {})
						self.assertEqual(answer["status"], status, (error, gone))
			with patch.object(results, "_apply_score", side_effect=error):
				with self.assertRaises(type(error)):
					connector.record_result(place["name"], self.member, {})

	def test_a_user_deleted_while_waiting_for_the_lock_is_unknown(self):
		place = self.placement()
		real_get_value = frappe.db.get_value

		def get_value(dt, *args, **kwargs):
			# The user's row is gone once the lock is granted (a concurrent delete committed).
			if dt == "User" and kwargs.get("for_update"):
				return None
			return real_get_value(dt, *args, **kwargs)

		with patch.object(frappe.db, "get_value", side_effect=get_value):
			answer = connector.record_result(place["name"], self.member, {
				"score_given": 90, "score_maximum": 100, "activity_progress": "Completed",
				"grading_progress": "FullyGraded", "timestamp": "2026-12-04T10:00:00Z",
			})
		self.assertEqual(answer, {"status": "unknown_member"})
		self.assertFalse(frappe.db.exists("Sopho External Result", {"placement": place["name"]}))

	def test_a_lesson_row_removed_around_lms_still_takes_results(self):
		place = self.placement()
		frappe.db.delete("Course Lesson", self.lesson)
		answer = as_json(connector.record_result(place["name"], self.member, {
			"score_given": 90, "score_maximum": 100, "activity_progress": "Completed",
			"grading_progress": "FullyGraded", "timestamp": "2026-12-04T10:00:00Z",
		}))
		self.assertEqual((answer["status"], answer["passed"], answer["completion"]), ("accepted", True, "no_course"))
		self.assertIsNone(frappe.db.get_value("Sopho External Result", answer["result"], "lesson"))

	def test_a_twin_written_meanwhile_keeps_the_callers_messages(self):
		"""The insert loses the race to a writer that did not queue on the User row: Frappe's
		"must be unique" message goes, the caller's stays (with mute_messages too)."""
		place = self.placement()
		result = {
			"score_given": 90, "score_maximum": 100, "activity_progress": "Completed",
			"grading_progress": "FullyGraded", "timestamp": "2026-12-04T10:00:00Z",
		}
		first = connector.record_result(place["name"], self.member, result)
		self.assertEqual(first["status"], "accepted")
		real_get_value = frappe.db.get_value
		seen = []

		def get_value(dt, filters=None, *args, **kwargs):
			# The first look for the same timestamp misses the twin (it was not committed yet).
			if dt == "Sopho External Result" and isinstance(filters, dict) and "score_timestamp" in filters and not seen:
				seen.append(filters)
				return None
			return real_get_value(dt, filters, *args, **kwargs)

		def insert(doc, *args, **kwargs):
			frappe.msgprint("Score Timestamp must be unique")
			raise frappe.UniqueValidationError(doc.doctype, doc.name, "duplicate")

		frappe.local.message_log.append({"message": "the caller's"})
		try:
			for mute in (False, True):
				seen.clear()
				with (
					patch.dict(frappe.flags, {"mute_messages": mute}),
					patch.object(frappe.db, "get_value", side_effect=get_value),
					patch("frappe.model.document.Document.insert", insert),
				):
					self.assertEqual(connector.record_result(place["name"], self.member, result)["status"], "duplicate")
				self.assertEqual(frappe.local.message_log[-1], {"message": "the caller's"}, mute)
		finally:
			frappe.local.message_log.pop()

	def test_a_refusal_after_the_row_was_written_leaves_no_placement(self):
		from sopho_lms.sopho_lms.doctype.sopho_placement.sopho_placement import SophoPlacement

		def on_update(doc):
			frappe.throw("refused after the write")

		with patch.object(SophoPlacement, "on_update", on_update):
			answer = connector.create_placement(self.lesson, "exam", self.author)
		self.assertEqual(answer["status"], "invalid")
		self.assertFalse(frappe.db.exists("Sopho Placement", {"lesson": self.lesson}))

	def test_a_lost_transaction_is_rolled_back_before_it_is_answered(self):
		calls = []

		def rollback(*args, save_point=None, **kwargs):
			calls.append(save_point)
			if save_point:
				raise RuntimeError("the transaction is gone")

		with (
			patch("sopho_lms.completion.complete_lesson_for", side_effect=RuntimeError("deadlock")),
			patch.object(frappe.db, "rollback", side_effect=rollback),
		):
			answer = connector.recompute_completion(self.member, self.lesson)
		self.assertEqual(answer, {"status": "transaction_lost"})
		# complete_safely's savepoint and whole rollback, then the interface's own (_provided).
		self.assertEqual(calls, [results.SAVEPOINT, None, None])

	def test_a_lost_transaction_is_the_callers_to_retry(self):
		place = self.placement()
		self.assertFalse(hasattr(connector, "TransactionLost"))
		with (
			patch.object(results, "_apply_score", side_effect=results.TransactionLost("deadlock")) as core,
			patch.object(frappe.db, "rollback") as rollback,
		):
			answer = connector.record_result(place["name"], self.member, {"timestamp": "2026-12-04T10:00:00Z"})
		self.assertEqual(as_json(answer), {"status": "transaction_lost"})
		self.assertEqual(core.call_count, 1)
		rollback.assert_called_once_with()
		# Other callers keep the retry of the whole score.
		with (
			patch.object(results, "_apply_score", side_effect=[results.TransactionLost("deadlock"), {"status": "accepted"}]) as core,
			patch.object(frappe.db, "rollback"),
		):
			self.assertEqual(results.apply_score(place["name"], self.member, {}), {"status": "accepted"})
		self.assertEqual(core.call_count, 2)

	def test_a_deadlock_of_any_function_is_answered_as_a_lost_transaction(self):
		"""A deadlock a function lets through (confirm_replacement's group locks, any locking read):
		the same answer, after a rollback; any other exception stays a fault."""
		from sopho_lms import reissue

		with (
			patch.object(reissue, "confirm", side_effect=frappe.QueryDeadlockError("deadlock")),
			patch.object(frappe.db, "rollback") as rollback,
		):
			self.assertEqual(connector.confirm_replacement("a", "b"), {"status": "transaction_lost"})
		rollback.assert_called_once_with()
		with patch.object(reissue, "confirm", side_effect=RuntimeError("fault")), patch.object(frappe.db, "rollback") as rollback:
			with self.assertRaises(RuntimeError):
				connector.confirm_replacement("a", "b")
		rollback.assert_not_called()
		# Only the outermost call answers it: create_placement's own call of lesson_context lets the
		# loss through, and create_placement answers it once -- never goes on with a marker for an answer.
		with (
			patch("sopho_lms.connector._lesson_course", side_effect=frappe.QueryDeadlockError("deadlock")),
			patch.object(frappe.db, "rollback") as rollback,
		):
			self.assertEqual(connector.create_placement(self.lesson, "exam", self.author), {"status": "transaction_lost"})
			self.assertEqual(connector.lesson_context(self.lesson, self.author), {"status": "transaction_lost"})
		# One whole rollback per outermost call (a rollback to a savepoint on the way aside).
		self.assertEqual(len([call for call in rollback.call_args_list if not call.args and not call.kwargs]), 2)
		self.assertEqual(getattr(frappe.local, connector._DEPTH), 0)


class TestHooks(NoNetwork, IntegrationTestCase):
	def test_without_a_site_config_there_is_no_url(self):
		with patch.dict(
			frappe.local.conf,
			{connector.LAUNCH_URL_CONFIG: None, connector.CHOOSE_URL_CONFIG: None, connector.REISSUE_URL_CONFIG: None},
		):
			self.assertIsNone(connector.launch_url("placement", "user@example.com"))
			self.assertIsNone(connector.choose_material_url("lesson", "user@example.com"))
			self.assertIsNone(connector.reissue_url("placement", "user@example.com"))

	def test_a_connector_hook_of_interface_2_is_not_called(self):
		"""The URL functions an older connector registers are never called: only the site config counts."""
		frappe.flags.sopho_test_launch_url = "/lti/start?placement=p1"
		try:
			with (
				self.patch_hooks({"sopho_lms_launch_url": [f"{__name__}._launch_url_probe"]}),
				patch.dict(frappe.local.conf, {connector.LAUNCH_URL_CONFIG: None}),
				patch.object(frappe, "get_attr", side_effect=AssertionError("a hook was called")),
			):
				self.assertIsNone(connector.launch_url("p1", "user@example.com"))
		finally:
			frappe.flags.sopho_test_launch_url = None

	def test_the_site_config_url_is_used_only_when_safe(self):
		for template, expected in (
			("/lti/start?placement={placement}", "/lti/start?placement=p%201%2Fx"),
			("https://lti.example/start?p={placement}", "https://lti.example/start?p=p%201%2Fx"),
			("/lti/start/fixed", "/lti/start/fixed"),
			(None, None),
			("", None),
			("//evil.example/{placement}", None),
			("/\\evil.example/x", None),
			("https://", None),
			("https://lti.example:99999/{placement}", None),
			("https://lti.example:port/{placement}", None),
			("https:///{placement}", None),
			("/lti/start {placement}", None),
			("/lti/start\n{placement}", None),
			("javascript:alert(1)", None),
			("http://plain.example/{placement}", None),
		):
			with patch.dict(frappe.local.conf, {connector.LAUNCH_URL_CONFIG: template}):
				self.assertEqual(connector.launch_url("p 1/x", "u@example.com"), expected, template)
		with patch.dict(frappe.local.conf, {connector.LAUNCH_URL_CONFIG: "/lti/start?placement={placement}"}):
			for name in ("", None, 7):
				self.assertIsNone(connector.launch_url(name, "u@example.com"), name)

	def test_each_url_has_its_own_template_and_placeholder(self):
		with patch.dict(
			frappe.local.conf,
			{
				connector.LAUNCH_URL_CONFIG: None,
				connector.CHOOSE_URL_CONFIG: "https://lti.example/dl?l={lesson}",
				connector.REISSUE_URL_CONFIG: "/lti/deep-link?replaces={placement}",
			},
		):
			self.assertEqual(connector.choose_material_url("l 1/x", "u@example.com"), "https://lti.example/dl?l=l%201%2Fx")
			self.assertEqual(connector.reissue_url("p/1", "u@example.com"), "/lti/deep-link?replaces=p%2F1")
			# The launch template is the launch's alone.
			self.assertIsNone(connector.launch_url("p1", "u@example.com"))

	def test_an_unusable_url_is_logged_once_per_request(self):
		"""A page asking for every lesson logs an unusable template once."""
		with (
			patch.dict(frappe.local.conf, {connector.CHOOSE_URL_CONFIG: "http://plain.example/{lesson}"}),
			patch.object(frappe, "log_error") as log,
		):
			frappe.local.flags.pop("sopho_logged_url_hooks", None)
			self.assertIsNone(connector.choose_material_url("l1", "user@example.com"))
			self.assertIsNone(connector.choose_material_url("l2", "user@example.com"))
		self.assertEqual(log.call_count, 1)

	def test_connectors_are_checked_per_app(self):
		written = {
			connector.CHOOSE_URL_CONFIG: "/lti/deep-link?lesson={lesson}",
			connector.REISSUE_URL_CONFIG: "/lti/deep-link?replaces={placement}",
			cross_site.PATHS_CONFIG: ["/lti/dl-return", "/lti/auth"],
		}

		def check(registrations: dict, config="/lti/start?placement={placement}", conf=None) -> list[str]:
			"""registrations: app -> {hook: [values]}"""

			def get_hooks(hook=None, default=None, app_name=None):
				return list(registrations.get(app_name, {}).get(hook, []))

			with (
				patch.object(frappe, "get_installed_apps", return_value=["frappe", "sopho_lms", *registrations]),
				patch.object(frappe, "get_hooks", side_effect=get_hooks),
				patch.dict(frappe.local.conf, {connector.LAUNCH_URL_CONFIG: config, **written, **(conf or {})}),
			):
				return connector.check_connectors(), connector.connector_apps()

		V = str(connector.INTERFACE_VERSION)
		lti = {"lti": {connector.INTERFACE_HOOK: [V]}}
		keys = (connector.LAUNCH_URL_CONFIG, *written)
		unset = dict.fromkeys(keys)
		self.assertEqual(check(lti), ([], ["lti"]))
		self.assertEqual(check({}, conf=unset), ([], []))
		# Another version.
		problems, apps = check({"lti": {connector.INTERFACE_HOOK: ["2"]}})
		self.assertEqual((len(problems), apps), (1, ["lti"]))
		# A connector of interface 2 or before: each of its old hooks is reported, and it is still a
		# connector (not taken for an unknown app by egress and public_access).
		for hook in connector.OLD_HOOKS:
			problems, apps = check({"lti": {hook: ["2"]}})
			self.assertEqual((len(problems), apps), (1, ["lti"]), hook)
			self.assertIn(hook, problems[0])
		problems, _apps = check({"lti": {connector.INTERFACE_HOOK: [V], "sopho_lms_launch_url": ["x.y"]}})
		self.assertEqual(len(problems), 1)
		# Another app naming a connector module.
		problems, _apps = check({"lti": {connector.INTERFACE_HOOK: [V]}, "other": {connector.CONNECTOR_HOOK: ["other.api"]}})
		self.assertEqual(len(problems), 1)
		# The site config templates.
		self.assertEqual(check(lti, config="https://lti.example/{placement}")[0], [])
		self.assertEqual(len(check(lti, config="http://lti.example/{placement}")[0]), 1)
		self.assertEqual(len(check(lti, config="//evil.example/{placement}")[0]), 1)
		self.assertEqual(len(check(lti, config="/lti/start?placement={lesson}")[0]), 1)
		# No connector installed: each key left set is reported (a forced removal runs no uninstall hook).
		left = {connector.LAUNCH_URL_CONFIG: "/lti/start?placement={placement}", **written}
		for key in keys:
			problems = check({}, conf={**unset, key: left[key]})[0]
			self.assertEqual(len(problems), 1, key)
			self.assertIn(f"{key} is set, but no connector is installed", problems[0])
			# The advice to remove never comes without this: the common file is other sites' too.
			self.assertIn("common_site_config.json is shared with other sites", problems[0])
		self.assertEqual(len(check({})[0]), 4)
		# An empty value gives no button and lets no path through: not set.
		self.assertEqual(check({}, conf={**unset, connector.LAUNCH_URL_CONFIG: "", cross_site.PATHS_CONFIG: []}), ([], []))
		# A connector installed: each of its four keys must be there (it writes them on migrate).
		self.assertEqual(len(check(lti, config=None)[0]), 1)
		for key in written:
			problems = check(lti, conf={key: None})[0]
			self.assertEqual(len(problems), 1, key)
			self.assertIn(key, problems[0])
		# The cross-site paths: an unusable entry always, no usable path with a connector installed.
		self.assertEqual(len(check(lti, conf={cross_site.PATHS_CONFIG: ["/lti/auth", "/api/x"]})[0]), 1)
		self.assertEqual(len(check(lti, conf={cross_site.PATHS_CONFIG: "/lti/auth"})[0]), 2)
		self.assertEqual(len(check(lti, conf={cross_site.PATHS_CONFIG: ["/api/x"]})[0]), 2)
		# Two apps declaring a connector interface: one set of keys for the site -- an older one too.
		self.assertEqual(len(check({"a": {connector.INTERFACE_HOOK: [V]}, "b": {connector.INTERFACE_HOOK: [V]}})[0]), 1)
		mixed = check({"a": {connector.INTERFACE_HOOK: [V]}, "b": {"sopho_lms_launch_url": ["x.y"]}})[0]
		self.assertEqual(len(mixed), 2)  # b's old hook, and two connectors
		self.assertEqual(len(check({"a": {"sopho_lms_launch_url": ["x.y"]}, "b": {"sopho_lms_reissue_url": ["x.y"]}})[0]), 3)
		# One app with both kinds of hooks is one connector.
		self.assertEqual(len(check({"a": {connector.INTERFACE_HOOK: [V], "sopho_lms_launch_url": ["x.y"]}})[0]), 1)
		# This app's migrate does not ask for the keys (the connector's migrate may come after it).
		with (
			patch.object(frappe, "get_installed_apps", return_value=["frappe", "sopho_lms", "lti"]),
			patch.object(frappe, "get_hooks", side_effect=lambda hook=None, default=None, app_name=None: [V] if (hook, app_name) == (connector.INTERFACE_HOOK, "lti") else []),
			patch.dict(frappe.local.conf, {key: None for key in (*connector.URL_CONFIGS, cross_site.PATHS_CONFIG)}),
		):
			self.assertEqual(connector.check_connectors(config=False), [])
			self.assertEqual(len(connector.check_connectors()), 4)
		# Nor does it report keys left with no connector: the card does.
		with (
			patch.object(frappe, "get_installed_apps", return_value=["frappe", "sopho_lms"]),
			patch.dict(frappe.local.conf, left),
		):
			self.assertEqual(connector.check_connectors(config=False), [])


def _launch_url_probe(placement, user):
	return frappe.flags.sopho_test_launch_url
