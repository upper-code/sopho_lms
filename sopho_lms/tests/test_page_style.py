# SPDX-FileCopyrightText: 2026 Egor Surov
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The look of the app's pages (page_style.py): its stylesheet and the theme's script are the app's
own files, served from /assets/sopho_lms/ with their content's hash, loading nothing from another
host; the hook puts them on the app's paths (and the script alone on Frappe's account pages, /me
and the pages it links); the pages' texts have a Russian translation. The pages through Frappe's
WSGI application are in test_gradebook (TestGradebookHttp.test_the_pages_load_the_apps_look)."""

import ast
import csv
import hashlib
import importlib.util
import os
import re
from types import SimpleNamespace
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from sopho_lms import page_style
from sopho_lms.tests.network import NoNetwork

# A URL of another host in CSS or JS: a scheme, a protocol-relative URL, an @import.
FOREIGN = re.compile(r"(?i)(https?:|//[a-z0-9.-]+\.[a-z]|@import|url\(\s*['\"]?(?!/assets/|data:))")


def literals(path: str) -> list[str]:
	"""The texts a template or a module passes to _() as a literal ("text:context" with a context)."""
	text = open(path, encoding="utf-8").read()
	if path.endswith(".py"):
		found = []
		tree = ast.parse(text)
		# A text kept in a module's constant (`_(NAME_KEPT)`) is a literal too.
		constants = {
			target.id: node.value.value
			for node in tree.body
			if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str)
			for target in node.targets
			if isinstance(target, ast.Name)
		}
		for node in ast.walk(tree):
			if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "_" and node.args:
				first = node.args[0]
				if isinstance(first, ast.Name):
					first = ast.Constant(constants.get(first.id))
				if isinstance(first, ast.Constant) and isinstance(first.value, str):
					context = next((k.value.value for k in node.keywords if k.arg == "context"), None)
					found.append(f"{first.value}:{context}" if context else first.value)
		return found
	found = []
	for match in re.finditer(r"""_\(\s*("(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*')(\s*,\s*context\s*=\s*"([^"]*)")?""", text):
		value = ast.literal_eval(match.group(1))
		found.append(f"{value}:{match.group(3)}" if match.group(3) else value)
	return found


def pot_texts(path: str) -> set[str]:
	"""The msgid of every entry of a .pot file, whatever its context."""
	found, text, field = set(), None, None

	def flush():
		nonlocal text
		if text:
			found.add(text)
		text = None

	with open(path, encoding="utf-8") as source:
		for line in source:
			if line.startswith("msgctxt "):
				flush()
				field = "context"
			elif line.startswith("msgid_plural "):
				field = None
			elif line.startswith("msgid "):
				if text is not None and field != "context":
					flush()
				field, text = "text", ast.literal_eval(line[6:])
			elif line.startswith("msgstr"):
				field = None
			elif line.startswith('"') and field == "text":
				text += ast.literal_eval(line)
	flush()
	return found


def used_texts() -> dict[str, dict[str, set[str]]]:
	"""The texts each of Frappe, LMS and Payments passes to its translation function, translated into
	the language or not, whatever the context (Frappe looks a text up under its context first and
	then without one, so an entry of ours without a context answers a use with any): the app's
	.pot file, and the sources Frappe's own extractor reads -- every Python, JS, TS, Vue and HTML
	file of the app's repository (Frappe's `ui`, LMS's `frontend/src`) and the built files LMS
	serves to the browser -- so a text newer than a .pot is seen too. The extractor is Frappe's
	regular expression, as it is for the .pot: a call it cannot read is not seen."""
	from frappe.translate import get_messages_from_file

	skipped = {"node_modules", "tests", "test", "__pycache__", "e2e", "cypress", "playwright"}
	found = {}
	frappe.flags.scanned_files = set()
	try:
		for app in upstream_apps():
			package = frappe.get_app_path(app)
			texts = found[app] = {"pot": set(), "source": set()}
			pot = os.path.join(package, "locale", "main.pot")
			if os.path.isfile(pot):
				texts["pot"] = pot_texts(pot)
			for base, folders, files in os.walk(os.path.dirname(package)):
				folders[:] = [name for name in folders if name not in skipped and not name.startswith(".")]
				for name in files:
					if name.endswith((".py", ".js", ".ts", ".vue", ".html")) and not name.startswith("test_") and ".test." not in name:
						texts["source"] |= {
							text for _file, text, _context, _line in get_messages_from_file(os.path.join(base, name))
						}
	finally:
		frappe.flags.scanned_files = set()
	return found


def upstream_apps() -> list[str]:
	"""Payments is optional."""
	return [app for app in ("frappe", "lms", "payments") if importlib.util.find_spec(app)]


class TestPageStyle(NoNetwork, IntegrationTestCase):
	def hooked(self, path, **context):
		context = frappe._dict(context)
		with patch.object(frappe.local, "request", SimpleNamespace(path=path), create=True):
			page_style.add_page_style(context)
		return context

	def test_the_paths(self):
		for path in ("/sopho/gradebook", "/sopho/gradebook/", "/sopho/gradebook/c-1", "/sopho/course/x", "/sopho/p/abc",
			"/sopho/results", "/sopho/privacy", "/sopho/gradebook.html", "/sopho/placement", "/Sopho/Results/"):
			self.assertTrue(page_style.is_page_path(path), path)
			self.assertTrue(page_style.is_themed_path(path), path)
		for path in ("/me", "/update-profile/a@example.com", "/update-password", "/third_party_apps"):
			self.assertFalse(page_style.is_page_path(path), path)
			self.assertTrue(page_style.is_themed_path(path), path)
		for path in ("/sopho/courses", "/sopho/pp", "/sopho/inbox", "/lms", "/lms/courses", "/meeting", "/", "", None, 1):
			self.assertFalse(page_style.is_themed_path(path), path)

	def test_the_hook_puts_the_files_on_the_apps_pages_only(self):
		self.assertIn("sopho_lms.page_style.add_page_style", frappe.get_hooks("update_website_context"))
		shared = ["/assets/x.css"]
		page = self.hooked("/sopho/gradebook/c-1", web_include_css=shared, head_html="<meta name=x>", body_class="a")
		self.assertEqual(page.web_include_css, ["/assets/x.css", page_style.stylesheet_url()])
		self.assertEqual(shared, ["/assets/x.css"], "the hooks' own list is not changed")
		self.assertEqual(page.head_html, f'<meta name=x><script src="{page_style.theme_script_url()}"></script>')
		self.assertEqual(page.body_class, "a sopho-page")
		self.assertEqual(page.no_cache, 1)
		# Frappe's account pages: the theme's script alone.
		account = self.hooked("/me", web_include_css=shared)
		self.assertIn(page_style.theme_script_url(), account.head_html)
		self.assertEqual(account.web_include_css, shared)
		self.assertEqual(account.no_cache, 1)
		self.assertNotIn("body_class", account)
		other = self.hooked("/lms", web_include_css=shared)
		self.assertEqual(dict(other), {"web_include_css": shared})
		# Twice (a page and its error page) is once; no request, nothing.
		again = self.hooked("/sopho/results", web_include_css=[page_style.stylesheet_url()])
		page_style.add_page_style(again)
		self.assertEqual(again.web_include_css, [page_style.stylesheet_url()])
		with patch.object(frappe.local, "request", None, create=True):
			bare = frappe._dict()
			page_style.add_page_style(bare)
		self.assertEqual(bare, {})

	def test_no_page_of_these_paths_comes_from_or_goes_to_the_page_cache(self):
		self.assertEqual(frappe.get_hooks("before_request")[-1], "sopho_lms.page_style.skip_page_cache")
		for path, expected in (("/sopho/gradebook/missing", 1), ("/update-password", 1), ("/about", None)):
			with patch.object(frappe.local, "request", SimpleNamespace(path=path), create=True), patch.object(
				frappe.local, "no_cache", None, create=True
			):
				page_style.skip_page_cache()
				self.assertEqual(frappe.local.no_cache, expected, path)

	def test_the_csv_keeps_its_texts_on_a_russian_site(self):
		"""The page's texts the export shares are translated under the context "Sopho" only: on a
		Russian site the CSV's headers and values are what Frappe's and LMS's translations made them
		before the app had any -- csv_header and csv_row as the export calls them, every state."""
		from frappe.translate import get_translations_from_apps

		from sopho_lms import gradebook

		others = get_translations_from_apps("ru", upstream_apps())

		def theirs(text):
			return others.get(text) or text

		states = [gradebook.SCORED_STATE, gradebook.NOT_SCORED_STATE, gradebook.UNKNOWN_STATE,
			gradebook.AWAITING_STATE, gradebook.GRADING_FAILED_STATE, gradebook.NONE_RECEIVED_STATE]
		cols = [frappe._dict(title="Exam", historic=False), frappe._dict(title="Old", historic=True)]
		rows = [
			frappe._dict(full_name="A", email="a@example.com", enrolled=enrolled, enabled=enabled, progress=None,
				certificate=certificate, cells=[frappe._dict(current=50, best=60, state=state, passed=passed, count=1, at="t")] * 2)
			for enrolled, enabled, certificate, passed, state in [
				(index % 2 == 0, index % 3 == 0, index % 2 == 1, index % 2 == 0, state) for index, state in enumerate(states)
			]
		]
		lang = frappe.local.lang
		frappe.local.lang = "ru"
		try:
			header = gradebook.csv_header(cols)
			lines = [gradebook.csv_row(row) for row in rows]
			page = gradebook.state_label(gradebook.SCORED_STATE, gradebook.PAGE_CONTEXT)
		finally:
			frappe.local.lang = lang
		expected = [theirs("Learner"), theirs("E-mail"), theirs("Enrolment"), theirs("Account")]
		for title in ("Exam", theirs("{0} (earlier)").format("Old")):
			expected += [theirs(text).format(title) for text in ("{0}: current, %", "{0}: best, %", "{0}: score",
				"{0}: passed", "{0}: scores received", "{0}: last result (UTC)")]
		self.assertEqual(header, expected + [theirs("LMS progress, %"), theirs("Certificate")])
		labels = {
			gradebook.SCORED_STATE: "graded", gradebook.NOT_SCORED_STATE: "no score", gradebook.UNKNOWN_STATE: "0 or no score",
			gradebook.AWAITING_STATE: "awaiting grading", gradebook.GRADING_FAILED_STATE: "grading failed",
			gradebook.NONE_RECEIVED_STATE: "no score received",
		}
		for row, line in zip(rows, lines, strict=False):
			cell = [50, 60, theirs(labels[row.cells[0].state]), theirs("yes" if row.cells[0].passed else "no"), 1, "t"]
			self.assertEqual(line, [
				"A", "a@example.com", theirs("enrolled" if row.enrolled else "not enrolled"),
				theirs("active" if row.enabled else "disabled"), *cell, *cell, "", theirs("yes" if row.certificate else "no"),
			])
		# The page's own word is the app's translation.
		self.assertEqual(page, "оценено")

	def test_the_files_are_the_apps_own_and_load_nothing_from_outside(self):
		for url in (page_style.stylesheet_url(), page_style.theme_script_url()):
			path = page_style.asset_file(url)
			self.assertTrue(path and os.path.isfile(path), url)
			with open(path, "rb") as source:
				content = source.read()
			self.assertEqual(url.split("?v=")[1], hashlib.sha256(content).hexdigest()[:12])
			self.assertIsNone(FOREIGN.search(content.decode()), url)
		self.assertIsNone(page_style.asset_file("/assets/frappe/x.css"))

	def test_the_refusal_page_of_the_csv_carries_the_look(self):
		from sopho_lms import gradebook

		response = gradebook.refusal_page(gradebook.ExportTooLarge(), "c<1>")
		body = response.get_data(as_text=True)
		self.assertIn(f'href="{page_style.stylesheet_url()}"', body)
		self.assertIn(f'src="{page_style.theme_script_url()}"', body)
		self.assertIn('href="/sopho/gradebook/c%3C1%3E"', body)
		self.assertNotIn("style=", body)

	def test_every_text_of_the_pages_has_a_russian_translation(self):
		from frappe.translate import get_translation_dict_from_file, get_translations_from_apps

		path = frappe.get_app_path("sopho_lms", "translations", "ru.csv")
		with open(path, encoding="utf-8", newline="") as source:
			rows = list(csv.reader(source))
		self.assertTrue(all(len(row) in (2, 3) and row[0] and row[1] for row in rows))
		# As Frappe reads a row: an empty third column is no context.
		keys = [f"{row[0]}:{row[2]}" if len(row) == 3 and row[2] else row[0] for row in rows]
		self.assertEqual(len(keys), len(set(keys)))
		ours = get_translation_dict_from_file(path, "ru", "sopho_lms", throw=True)
		others = get_translations_from_apps("ru", upstream_apps())
		# A text another app translates is left to it: ours would replace theirs everywhere (but the
		# texts this app replaces on purpose: public_access.REPLACED_TEXTS, and LMS's texts naming the
		# upstream project, branding.BRANDED_TEXTS).
		from sopho_lms.branding import BRANDED_TEXTS
		from sopho_lms.public_access import REPLACED_TEXTS as SIGN_UP_TEXTS

		REPLACED_TEXTS = {**SIGN_UP_TEXTS, **BRANDED_TEXTS}

		self.assertEqual([key for key in ours if key in others and key not in REPLACED_TEXTS], [])
		# A text without a context takes the place of the same text in every app, with or without a
		# context there: also where the other apps use it and have no translation (LMS's SPA shows
		# "Not attempted" and "pass at {0}%", Frappe "Page {0}", as they are; an entry of ours would
		# translate them there).
		by_app = used_texts()
		for app in ("frappe", "lms"):
			self.assertGreater(len(by_app[app]["pot"]), 1000, f"the .pot file of {app} was not read")
			self.assertGreater(len(by_app[app]["source"]), 1000, f"the sources of {app} were not read")
		used = set().union(*(texts for app in by_app.values() for texts in app.values()))
		# A row with an empty third column has no context either (Frappe's reading of it).
		without_context = [row[0] for row in rows if len(row) == 2 or not row[2]]
		self.assertEqual([key for key in without_context if key in used and key not in REPLACED_TEXTS], [])
		# The English and Georgian files replace texts of other apps by design, and only the reviewed
		# ones (public_access.REPLACED_TEXTS, branding.BRANDED_TEXTS), each of them in each file.
		for language in ("en", "ka"):
			with open(frappe.get_app_path("sopho_lms", "translations", f"{language}.csv"), encoding="utf-8", newline="") as source:
				language_rows = list(csv.reader(source))
			self.assertTrue(all(len(row) in (2, 3) and row[0] and row[1] for row in language_rows), language)
			self.assertEqual([row[0] for row in language_rows if row[0] not in REPLACED_TEXTS], [], language)
			own = [row[0] for row in language_rows if len(row) == 2 or not row[2]]
			self.assertEqual([key for key in own if key in used and key not in REPLACED_TEXTS], [], language)
			self.assertEqual(sorted(set(REPLACED_TEXTS) - set(own)), [], f"a replaced text has no {language} entry")
			self.assertEqual(len(own), len(set(own)), language)
		folders = [frappe.get_app_path("sopho_lms", "www", "sopho"), frappe.get_app_path("sopho_lms", "templates")]
		files = [
			os.path.join(folder, name)
			for folder in folders
			for name in sorted(os.listdir(folder))
			if name.endswith((".html", ".py"))
		]
		# The messages the course page shows as the server sent them (placements.update_placement and
		# the placement's validation) are texts of the app's as well.
		files += [
			frappe.get_app_path("sopho_lms", "placements.py"),
			frappe.get_app_path("sopho_lms", "sopho_lms", "doctype", "sopho_placement", "sopho_placement.py"),
		]
		missing = [
			(os.path.basename(path), text)
			for path in files
			for text in literals(path)
			if text not in ours and text not in others
		]
		self.assertEqual(missing, [])
