# SPDX-FileCopyrightText: 2026 Egor Surov
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The sites' people never see the upstream project's name where this app can replace it
(branding.py): LMS's texts naming it are replaced in every language or reviewed and kept, the
website pages' footer says Sopho LMS, the site's name is set when empty; the pages, the PWA's
manifest and the welcome and password mails rendered as a visitor gets them."""

import email
import email.header
import re
from unittest.mock import patch

import frappe
from frappe.translate import MERGED_TRANSLATION_KEY, get_all_translations
from lms.lms.test_helpers import BaseTestUtils

from sopho_lms import branding, lms_compat
from sopho_lms.tests.network import NoNetwork
from sopho_lms.tests.test_cross_site import call, drop_session, make_session

HTML = {"Accept": "text/html"}
_INVISIBLE = re.compile(r"<!--.*?-->|<script\b.*?</script\s*>|<style\b.*?</style\s*>", re.DOTALL | re.IGNORECASE)


def shown(html: str) -> str:
	"""A page or a mail as a person sees it: no comments, scripts or style blocks (their text and
	the tags' attributes -- alt, title, a meta tag's content -- stay)."""
	return _INVISIBLE.sub("", html)


class TestBranding(NoNetwork, BaseTestUtils):
	def test_check_is_clean(self):
		self.assertEqual(branding.check(), [])

	def test_every_string_lms_s_spa_shows_untranslated_is_reviewed(self):
		literals = branding.lms_literals()
		self.assertIsNotNone(literals)
		self.assertEqual(branding._literal_problems(branding.lms_texts()), [])
		# The translated ones are seen too (and left out by their file); a header name is no text.
		self.assertIn(("frontend/src/components/InstallPrompt.vue", "Install Frappe Learning"), literals)
		self.assertFalse([text for _file, text in literals if text.startswith("X-Frappe-")])

	def test_the_scan_reads_a_vue_file_as_the_spa_shows_it(self):
		import pathlib
		import tempfile

		from sopho_lms import public_access

		with tempfile.TemporaryDirectory() as root:
			folder = pathlib.Path(root, "frontend", "src")
			folder.mkdir(parents=True)
			(folder / "A.vue").write_text(
				"<template><span>Don't forget</span><Button :label=\"__('Install Frappe Learning')\" />\n"
				"<p>Install Frappe Learning</p><!-- Frappe Comment --><b title=\"Frappe Title\">{{ __('Frappe Learning') }}</b></template>\n"
				"<script setup>\n// Frappe in a comment\nconst a = `multi\nline Frappe text`\n</script>\n",
				encoding="utf-8",
			)
			with patch.object(public_access, "_lms_root", return_value=pathlib.Path(root)):
				found = branding.lms_literals()
		file = "frontend/src/A.vue"
		self.assertEqual(
			found,
			{
				(file, "Install Frappe Learning"): 2,
				(file, "Frappe Title"): 1,
				(file, "Frappe Learning"): 1,
				(file, "multi\nline Frappe text"): 1,
			},
		)

	def test_a_js_call_is_counted_once_and_a_commented_one_not(self):
		"""The framework runs two extractors on a .js file (its regular expression and babel): one call
		is one use; a call in a comment is none, as the literal scan reads the file -- so a new
		untranslated use of a reviewed text is not masked by the translated calls."""
		import pathlib
		import tempfile

		from sopho_lms import public_access

		text = "Install Frappe Learning"
		with tempfile.TemporaryDirectory() as root:
			folder = pathlib.Path(root, "frontend", "src", "utils")
			folder.mkdir(parents=True)
			(folder / "a.js").write_text(
				f'const a = __("{text}")\n// __("{text}")\n/* __("{text}") */\nconst b = "{text}"\n', encoding="utf-8"
			)
			(folder / "c.ts").write_text(f'const a = __("{text}")\n// __("{text}")\n', encoding="utf-8")
			(folder / "B.vue").write_text(
				f"<template><!-- {{{{ __('{text}') }}}} --><p :title=\"__('{text}')\">{text}</p></template>\n"
				f"<script setup>\n// __('{text}')\nconst a = __('{text}')\n</script>\n",
				encoding="utf-8",
			)
			# Only translated: no use is untranslated.
			(folder / "d.js").write_text(f'const a = __("{text}")\nconst b = __("{text}")\n', encoding="utf-8")
			with patch.object(public_access, "_lms_root", return_value=pathlib.Path(root)):
				texts = branding.lms_texts()
				problems = branding._literal_problems(texts)
		self.assertEqual(
			sorted(texts[text]),
			["frontend/src/utils/B.vue"] * 2 + ["frontend/src/utils/a.js", "frontend/src/utils/c.ts"] + ["frontend/src/utils/d.js"] * 2,
		)
		shown = [problem for problem in problems if "SPA shows" in problem]
		# a.js: the call and the plain string; c.ts: the call only; B.vue: two calls and the text between tags.
		self.assertEqual(len(shown), 2, shown)
		self.assertTrue(any(f"shows {text!r} (frontend/src/utils/a.js) without its translation function" in p for p in shown), shown)
		self.assertTrue(any(f"shows {text!r} (frontend/src/utils/B.vue) without its translation function" in p for p in shown), shown)

	def test_a_commented_call_outside_the_spa_is_none_either(self):
		"""A doctype's script, LMS's public js and the like: a call in a comment is no call there as well
		(a text counted there would hide that the text is unreviewed or gone)."""
		import pathlib
		import tempfile

		from sopho_lms import public_access

		text = "Install Frappe Learning"
		with tempfile.TemporaryDirectory() as root:
			base = pathlib.Path(root)
			(base / "frontend" / "src").mkdir(parents=True)
			scripts = base / "lms" / "lms" / "doctype" / "lms_course"
			scripts.mkdir(parents=True)
			public = base / "lms" / "public" / "js"
			public.mkdir(parents=True)
			(scripts / "lms_course.js").write_text(f'// __("{text}")\n/* __("{text}") */\n', encoding="utf-8")
			(public / "a.js").write_text(f'// __("{text}")\nconst a = __("{text}")\n', encoding="utf-8")
			(public / "b.ts").write_text(f'/* __("{text}") */\nconst a = __("{text}")\n', encoding="utf-8")
			with patch.object(public_access, "_lms_root", return_value=base):
				texts = branding.lms_texts()
		self.assertEqual({key: sorted(files) for key, files in texts.items()}, {text: ["lms/public/js/a.js", "lms/public/js/b.ts"]})

	def test_a_js_text_with_a_newline_is_one_text_for_both_extractors(self):
		import pathlib
		import tempfile

		from sopho_lms import public_access

		text = "Thanks,\nFrappe Learning"
		with tempfile.TemporaryDirectory() as root:
			folder = pathlib.Path(root, "frontend", "src", "utils")
			folder.mkdir(parents=True)
			(folder / "m.js").write_text('const a = __("Thanks,\\nFrappe Learning")\nconst b = "Thanks,\\nFrappe Learning"\n', encoding="utf-8")
			with patch.object(public_access, "_lms_root", return_value=pathlib.Path(root)):
				texts = branding.lms_texts()
				problems = branding._literal_problems(texts)
		self.assertEqual(texts, {text: ["frontend/src/utils/m.js"]})
		self.assertTrue(any("SPA shows 'Thanks,\\nFrappe Learning'" in p and "m.js" in p for p in problems), problems)

	def test_a_person_in_any_language_gets_the_replacements(self):
		"""LMS's SPA gets its messages in the signed-in user's own language (get_translations): a
		language this app has no replacements for (de, fr: the translation is the upstream name's, or
		missing) gets them from the method's override; other texts stay, the language stays."""
		import copy

		from frappe.translate import get_all_translations

		method = branding.TRANSLATIONS_METHOD
		served = frappe.get_attr(branding.TRANSLATIONS_OVERRIDE)
		original = frappe.get_attr(method)
		self.assertEqual(frappe.override_whitelisted_method(method), branding.TRANSLATIONS_OVERRIDE)
		self.assertIsNot(served, original)
		self.assertTrue(served.sopho_branded_translations)
		# Whitelisted as LMS's is: a guest method, the same HTTP methods.
		self.assertIn(served, frappe.whitelisted)
		self.assertEqual(served in frappe.guest_methods, original in frappe.guest_methods)
		self.assertIn(original, frappe.guest_methods)
		self.assertEqual(
			frappe.allowed_http_methods_for_whitelisted_func.get(served), frappe.allowed_http_methods_for_whitelisted_func.get(original)
		)
		key = frappe.generate_hash(length=8)
		before_user = frappe.session.user
		try:
			# zh and hr: LMS's own translations glue the name to the letters of a word (安装Frappe Learning,
			# Frappeov): none of them is shown.
			for language in ("de", "fr", "zh", "hr"):
				frappe.set_user(before_user)
				user = self._create_user(f"sopho-lang-{language}-{key}@example.com", f"Zeb{key}", "L", ["LMS Student"])
				frappe.db.set_value("User", user.name, "language", language)
				frappe.clear_cache(user=user.name)
				frappe.set_user(user.name)
				raw = get_all_translations(language)
				raw_copy = copy.deepcopy(raw)
				self.assertEqual(frappe.translate.get_user_lang(), language)
				# The premise: LMS's own translations of the language show the name or have none.
				self.assertTrue(
					[text for text in branding.BRANDED_TEXTS if not raw.get(text) or branding.names_project(raw[text])], language
				)
				answer = served()
				for text, english in branding.BRANDED_TEXTS.items():
					# A translation of the language that does not name the project stays the language's.
					kept = raw.get(text)
					expected = kept if kept and kept.strip() and not branding.names_project(kept) else english
					self.assertEqual(answer[text], expected, (language, text))
					self.assertNotIn("Frappe", re.sub(r"https?://[^\s\"'<>]+", "", answer[text]), (language, text))
				# The way a request takes: the override is found by Frappe, whitelisted, run as this person.
				from frappe.handler import execute_cmd

				with patch.object(frappe.local, "request", frappe._dict(method="GET"), create=True):
					self.assertEqual(execute_cmd(method), answer)
				others = {key: value for key, value in answer.items() if key not in branding.BRANDED_TEXTS}
				self.assertEqual(others, {key: value for key, value in raw.items() if key not in branding.BRANDED_TEXTS})
				# The messages the cache holds are not touched, the language is the person's own.
				self.assertEqual(raw, raw_copy)
				self.assertEqual(frappe.translate.get_user_lang(), language)
		finally:
			frappe.set_user(before_user)
		# A guest (the site's language, en here): LMS's own answer, without a change.
		frappe.set_user("Guest")
		try:
			self.assertEqual(served(), original())
		finally:
			frappe.set_user(before_user)

	def test_the_replacement_follows_the_language_and_leaves_the_rest(self):
		texts = list(branding.BRANDED_TEXTS)
		first, second = texts[0], texts[1]
		translated = {
			first: "Frappe Learning installieren",  # names the project
			second: "   ",  # empty: the SPA falls back to LMS's English text
			"Other": "Frappe is shown here too",  # not a replaced text: left alone
			"Install": "Installieren",
		}
		given = dict(translated)
		answer = branding.branded_translations(translated, "de")
		self.assertEqual(translated, given)
		for text, english in branding.BRANDED_TEXTS.items():
			self.assertEqual(answer[text], english, text)
		self.assertEqual(answer["Other"], "Frappe is shown here too")
		self.assertEqual(answer["Install"], "Installieren")
		# A replaced text the language translates without the name stays the language's.
		answer = branding.branded_translations({**translated, first: "App installieren"}, "de")
		self.assertEqual(answer[first], "App installieren")
		# The name glued to the letters of a word (Python's \b does not see it there) is replaced as well; a
		# link to the upstream documentation keeps its address, its visible text does not.
		for glued in ("Frappe:https://docs.frappe.io/learning", "Frappe&nbsp;https://docs.frappe.io/learning", "Frappehttps://x.io/a", "安装Frappe Learning", "配置Frappe Mail需提供", "Frappeov poslužitelj", "Frappeს სერვერი", "FRAPPE-Server", "Ostavite prazno: Frappeov https://docs.frappe.io/learning/x"):
			self.assertTrue(branding.names_project(glued), glued)
			answer = branding.branded_translations({**translated, first: glued}, "zh")
			self.assertEqual(answer[first], branding.BRANDED_TEXTS[first], glued)
		for fine in ("docs.frappe.io?product=Frappe", "Hosten: docs.frappe.io:443/Frappe", "安装应用 https://docs.frappe.io/learning/guide 了解更多", "Hosten: docs.frappe.io/x", "www.frappe.io", "See https://Frappe.io/docs", "Formát: frappe.query_reports['X'] = {}", "pip install frappe", None, ""):
			self.assertFalse(branding.names_project(fine), fine)
		answer = branding.branded_translations({**translated, first: "安装应用 https://docs.frappe.io/learning/guide"}, "zh")
		self.assertEqual(answer[first], "安装应用 https://docs.frappe.io/learning/guide")
		# This app's own translation naming the project glued is not used for the replacement.
		branding._own_cached.cache_clear()
		try:
			with patch.object(branding, "_own_translations", side_effect=lambda code: {first: "安装Frappe Learning"} if code == "zh" else {}):
				self.assertEqual(branding.branded_translations({}, "zh")[first], branding.BRANDED_TEXTS[first])
		finally:
			branding._own_cached.cache_clear()
		# The language's own replacement where this app has one (also by its parent), else the English one.
		from sopho_lms.branding import _own_translations

		for language, code in (("ru", "ru"), ("ru-RU", "ru"), ("ka", "ka"), ("pt_BR", None), ("", None), ("de", None)):
			answer = branding.branded_translations({}, language)
			for text, english in branding.BRANDED_TEXTS.items():
				expected = _own_translations(code).get(text) if code else english
				self.assertEqual(answer[text], expected, (language, text))
				self.assertFalse(branding.names_project(answer[text]), (language, text))
		# Any language with a file of this app's (a company's own de.csv): its replacement wins over English.
		branding._own_cached.cache_clear()
		try:
			with patch.object(branding, "_own_translations", side_effect=lambda code: {first: "Eigener Text"} if code == "de" else {}):
				self.assertEqual(branding.branded_translations({}, "de-AT")[first], "Eigener Text")
				self.assertEqual(branding.branded_translations({}, "fr")[first], branding.BRANDED_TEXTS[first])
		finally:
			branding._own_cached.cache_clear()
		# An unreadable file of this app's: the English replacements still apply.
		branding._own_cached.cache_clear()
		try:
			with patch.object(branding, "_own_translations", side_effect=OSError("denied")):
				answer = branding.branded_translations({}, "ru")
			self.assertEqual(answer, dict(branding.BRANDED_TEXTS))
			# ... and a failed read is not kept: the next call reads the file again.
			answer = branding.branded_translations({}, "ru")
			self.assertEqual(answer[first], _own_translations("ru")[first])
		finally:
			branding._own_cached.cache_clear()
		# Nothing to replace: the same object back; an answer that is no dictionary is passed on.
		clean = {text: "Replaced" for text in texts}
		self.assertIs(branding.branded_translations(clean, "de"), clean)
		self.assertEqual(branding.branded_translations(None, "de"), None)

	def test_a_guest_gets_the_translations_through_the_override_over_http(self):
		import json

		# As LMS's page asks for it: with the translations version and the language in the query.
		for query in (None, {"v": "1", "lang": "de"}):
			answer = call("GET", f"/api/method/{branding.TRANSLATIONS_METHOD}", None, query=query)
			self.assertEqual(answer["status"], 200, answer["body"][:300])
			messages = json.loads(answer["body"])["message"]
			for text, english in branding.BRANDED_TEXTS.items():
				self.assertEqual(messages.get(text), english, text)

	def test_a_person_in_another_language_gets_the_replacements_over_http(self):
		"""Not the guest of an English site (en.csv already replaces there): the language of the request
		is German, whose own translations name the project or have none -- LMS's own method would
		send those, the override must replace them."""
		import json

		real = frappe.get_system_settings

		def german(field=None):
			return "de" if field == "language" else real(field)

		raw = get_all_translations("de")
		unreplaced = [text for text in branding.BRANDED_TEXTS if not raw.get(text) or branding.names_project(raw[text])]
		self.assertTrue(unreplaced)
		# The request runs in its own thread, in this process: the system's language seen there is German.
		with patch.object(frappe, "get_system_settings", german):
			answer = call("GET", f"/api/method/{branding.TRANSLATIONS_METHOD}", None, query={"v": "1", "lang": "de"})
		self.assertEqual(answer["status"], 200, answer["body"][:300])
		messages = json.loads(answer["body"])["message"]
		for text in unreplaced:
			self.assertEqual(messages.get(text), branding.BRANDED_TEXTS[text], text)
		for text in branding.BRANDED_TEXTS:
			self.assertNotIn("Frappe", re.sub(r"https?://[^\s\"'<>]+", "", messages.get(text)), text)
		# The rest is German, as LMS sends it.
		others = {key: value for key, value in messages.items() if key not in branding.BRANDED_TEXTS}
		self.assertEqual(others, {key: value for key, value in raw.items() if key not in branding.BRANDED_TEXTS})

	def test_check_reports_the_translations_override_gone(self):
		import frappe.translate

		self.assertEqual(branding._override_problems(), [])
		with patch.object(frappe, "override_whitelisted_method", return_value=branding.TRANSLATIONS_METHOD):
			problems = branding.check()
		self.assertEqual(len(problems), 1, problems)
		self.assertIn(f"/api/method/{branding.TRANSLATIONS_METHOD} is not overridden by {branding.TRANSLATIONS_OVERRIDE}", problems[0])
		# Served without the replacements, or no longer a guest method as LMS's is.
		original = frappe.get_attr(branding.TRANSLATIONS_METHOD)
		with patch.object(frappe, "get_attr", side_effect=lambda name, *a, **k: original):
			problems = branding._override_problems()
		self.assertTrue(any("does not apply the replacements" in problem for problem in problems), problems)
		served = frappe.get_attr(branding.TRANSLATIONS_OVERRIDE)
		with patch.object(frappe, "guest_methods", frappe.guest_methods - {served}):
			problems = branding._override_problems()
		self.assertEqual(len(problems), 1, problems)
		self.assertIn("is not whitelisted as", problems[0])
		# Another module of LMS that binds the function at its top level is one more URL to it.
		from sopho_lms import lms_compat

		with patch.object(lms_compat, "_static_aliases", return_value={("lms.lms.utils", "get_translations"): "get_translations"}):
			problems = branding._override_problems()
		self.assertEqual(len(problems), 1, problems)
		self.assertIn("/api/method/lms.lms.utils.get_translations runs LMS's own translations method", problems[0])
		# xss_safe and the allowed HTTP methods as the original's.
		with patch.object(frappe, "xss_safe_methods", frappe.xss_safe_methods ^ {served}):
			self.assertIn("is not whitelisted as", "".join(branding._override_problems()))
		with patch.object(frappe, "allowed_http_methods_for_whitelisted_func", {**frappe.allowed_http_methods_for_whitelisted_func, served: ["DELETE"]}):
			self.assertIn("is not whitelisted as", "".join(branding._override_problems()))
		# A failing replacement leaves LMS's answer as it is.
		with patch.object(branding, "branded_translations", side_effect=RuntimeError("x")):
			self.assertEqual(branding.served(original)(), original())
		# A method LMS no longer whitelists is left unpublished, as public_access.guarded does.
		def unlisted():
			return {}

		self.assertIs(branding.served(unlisted), unlisted)
		with patch.object(frappe, "whitelisted", [fn for fn in frappe.whitelisted if fn is not original]):
			problems = branding._override_problems()
		self.assertEqual(len(problems), 1, problems)
		self.assertIn("is no longer a whitelisted method of LMS", problems[0])
		# The framework's own cached endpoint: LMS's page loads its messages from there.
		with patch.object(frappe.translate, "get_boot_translations", create=True):
			problems = branding._override_problems()
		# LMS's page then says so too (its translations_url names that endpoint).
		self.assertEqual(len(problems), 2, problems)
		self.assertIn("get_boot_translations", problems[0])
		self.assertIn("/api/method/frappe.translate.get_boot_translations", problems[1])
		# What LMS's page says it loads the messages from: the overridden method, a query string tolerated.
		url = f"/api/method/{branding.TRANSLATIONS_METHOD}"
		self.assertEqual(frappe.get_attr(branding.TRANSLATIONS_URL_FUNCTION)().split("?", 1)[0], url)
		for fine in (url, f"{url}?v=1", f"{url}?v=1&lang=de"):
			with patch(branding.TRANSLATIONS_URL_FUNCTION, return_value=fine):
				self.assertEqual(branding._override_problems(), [], fine)
		for other in ("/api/method/lms.lms.api.get_translations_v2", "/api/method/frappe.translate.get_boot_translations?v=1", "", None):
			with patch(branding.TRANSLATIONS_URL_FUNCTION, return_value=other):
				problems = branding._override_problems()
			self.assertEqual(len(problems), 1, (other, problems))
			self.assertIn("LMS's page loads its messages from", problems[0])
		# A function gone, or one that fails, is a problem, not a crash.
		real_get_attr = frappe.get_attr

		def without_url(name, *args, **kwargs):
			if name == branding.TRANSLATIONS_URL_FUNCTION:
				raise AttributeError(name)
			return real_get_attr(name, *args, **kwargs)

		with patch.object(frappe, "get_attr", side_effect=without_url):
			problems = branding._override_problems()
		self.assertEqual(len(problems), 1, problems)
		self.assertIn(f"{branding.TRANSLATIONS_URL_FUNCTION} cannot be read", problems[0])
		with patch(branding.TRANSLATIONS_URL_FUNCTION, side_effect=RuntimeError("x")):
			self.assertIn("cannot be read", "".join(branding._override_problems()))
		self.assertEqual(branding._override_problems(), [])

	def test_every_lms_text_naming_the_upstream_project_is_reviewed(self):
		texts = branding.lms_texts()
		self.assertIsNotNone(texts)
		# The extractor read LMS's sources: texts of its SPA and of its Python are among them.
		self.assertIn("Install Frappe Learning", texts)
		self.assertIn("Product Engineer, Frappe", texts)
		self.assertEqual(sorted(set(texts) - set(branding.BRANDED_TEXTS) - set(branding.kept_texts())), [])
		self.assertEqual(sorted(set(branding.BRANDED_TEXTS) - set(texts)), [])
		self.assertEqual(set(branding.BRANDED_TEXTS) & set(branding.kept_texts()), set())
		# A kept text no longer in LMS is only a stale review, not a name shown. LMS 16.6 (the older
		# supported one) has no trial feedback panel yet.
		kept = branding.kept_texts()
		stale = set(kept) - set(texts)
		if lms_compat.older_than("lms", branding.FORMER_BEFORE):
			stale = {text for text in stale if kept[text][0] != branding._TRIAL_FEEDBACK}
		self.assertEqual(sorted(stale), [])

	def test_the_replaced_texts_name_no_upstream_project_in_any_language(self):
		frappe.cache.delete_value(MERGED_TRANSLATION_KEY)
		for text, english in branding.BRANDED_TEXTS.items():
			self.assertFalse(branding.names_project(english), english)
			self.assertEqual(get_all_translations("en").get(text), english)
			for language in ("ru", "ka"):
				translated = get_all_translations(language).get(text)
				self.assertTrue(translated, (language, text))
				self.assertFalse(branding.names_project(translated), (language, translated))
				self.assertNotEqual(translated, english, (language, text))
			# The mail templates' placeholders keep LMS's own placeholders.
			for placeholder in re.findall(r"\{\{ \w+ \}\}", text):
				for language in ("en", "ru", "ka"):
					self.assertIn(placeholder, get_all_translations(language).get(text), (language, placeholder))

	def test_check_reports_what_would_bring_the_name_back(self):
		texts = {text: ["frontend/src/x.vue"] for text in branding.BRANDED_TEXTS}
		texts.update({text: list(files) for text, (_why, files) in branding.kept_texts().items()})
		literals = {key: uses for key, (_why, uses) in branding.kept_literals().items()}
		# A translated text the literal scan sees as well: left out by its calls in the file.
		translated = list(branding.BRANDED_TEXTS)[-1]
		literals[("frontend/src/x.vue", translated)] = 1
		self.enterContext(patch.object(branding, "lms_literals", return_value=literals))
		with patch.object(branding, "lms_texts", return_value=texts):
			self.assertEqual(branding.check(), [])
		# A string LMS shows untranslated, and a kept one gone.
		with patch.object(branding, "lms_texts", return_value=texts), patch.object(
			branding, "lms_literals", return_value={**literals, ("frontend/src/pages/Lesson.vue", "Powered by Frappe"): 1}
		):
			self.assertEqual(len(branding.check()), 1)
			self.assertIn("shows 'Powered by Frappe' (frontend/src/pages/Lesson.vue) without its translation function", branding.check()[0])
		# A literal use beside a translated call of the same text in one file; a new use of a kept one.
		with patch.object(branding, "lms_texts", return_value=texts), patch.object(
			branding, "lms_literals", return_value={**literals, ("frontend/src/x.vue", translated): 2}
		):
			self.assertEqual(len(branding.check()), 1)
			self.assertIn("(frontend/src/x.vue) without its translation function", branding.check()[0])
		kept_literal, (_why, uses) = next(iter(branding.KEPT_LITERALS.items()))
		with patch.object(branding, "lms_texts", return_value=texts), patch.object(
			branding, "lms_literals", return_value={**literals, kept_literal: uses + 1}
		):
			self.assertEqual(len(branding.check()), 1)
			self.assertIn(f"{uses + 1} times in {kept_literal[0]} without its translation function, {uses} reviewed", branding.check()[0])
		gone = next(iter(branding.KEPT_LITERALS))
		with patch.object(branding, "lms_texts", return_value=texts), patch.object(
			branding, "lms_literals", return_value={k: v for k, v in literals.items() if k != gone}
		):
			self.assertEqual(branding.check(), [f"branding: the kept string {gone[1]!r} is no longer in {gone[0]} -- review KEPT_LITERALS (LMS may translate it now)"])
		# On the older supported LMS (16.6) its own reviewed literals are looked for too.
		former = next(iter(branding.FORMER_KEPT_LITERALS))
		with (
			patch.object(lms_compat, "older_than", return_value=True),
			patch.object(branding, "lms_texts", return_value={**texts, **{t: list(f) for t, (_w, f) in branding.FORMER_KEPT_TEXTS.items()}}),
			patch.object(branding, "lms_literals", return_value={k: v for k, v in literals.items() if k != former}),
		):
			self.assertEqual(
				branding.check(),
				[f"branding: the kept string {former[1]!r} is no longer in {former[0]} -- review KEPT_LITERALS (LMS may translate it now)"],
			)
		with patch.object(branding, "lms_texts", return_value=texts), patch.object(branding, "lms_literals", return_value=None):
			self.assertEqual(len(branding.check()), 1)
		# LMS's demo course left on the site, LMS's mark of demo data -- each, also while LMS's sources
		# cannot be read (the parts run on their own).
		with patch.object(branding, "lms_texts", return_value=None), patch.object(frappe.db, "exists", return_value=True):
			problems = branding.check()
		self.assertEqual(len(problems), 2, problems)
		self.assertIn("demo course", problems[1])
		before = frappe.db.get_single_value("LMS Settings", branding.DEMO_FLAG)
		try:
			frappe.db.set_single_value("LMS Settings", branding.DEMO_FLAG, 1)
			with patch.object(branding, "lms_texts", return_value=texts):
				self.assertEqual(len(branding.check()), 1)
				self.assertIn(f"LMS Settings.{branding.DEMO_FLAG} is set", branding.check()[0])
		finally:
			frappe.db.set_single_value("LMS Settings", branding.DEMO_FLAG, before)
		# A kept text used in a file nobody reviewed.
		kept = next(iter(branding.KEPT_TEXTS))
		with patch.object(branding, "lms_texts", return_value={**texts, kept: [*texts[kept], "frontend/src/pages/Lesson.vue"]}):
			self.assertEqual(len(branding.check()), 1)
			self.assertIn("is used in frontend/src/pages/Lesson.vue too", branding.check()[0])
		# The framework's footer no longer prints footer_powered.
		for template in ("Built on", "{# {{ footer_powered }} #}", "<!-- {{ footer_powered }} -->"):
			with patch.object(branding, "lms_texts", return_value=texts), patch.object(branding, "_footer_template", return_value=template):
				self.assertEqual(len(branding.check()), 1, template)
				self.assertIn("no longer prints footer_powered", branding.check()[0])
		for template in ("{{footer_powered}}", "{{- footer_powered -}}", "{{ footer_powered | safe }}"):
			with patch.object(branding, "lms_texts", return_value=texts), patch.object(branding, "_footer_template", return_value=template):
				self.assertEqual(branding.check(), [], template)
		with patch.object(branding, "lms_texts", return_value={**texts, "Built with Frappe": ["frontend/src/y.vue"]}):
			problems = branding.check()
		self.assertEqual(len(problems), 1)
		self.assertIn("'Built with Frappe' (frontend/src/y.vue) names the upstream project", problems[0])
		gone = next(iter(branding.BRANDED_TEXTS))
		with patch.object(branding, "lms_texts", return_value={k: v for k, v in texts.items() if k != gone}):
			self.assertEqual(len(branding.check()), 1)
			self.assertIn("is no longer a text of LMS", branding.check()[0])
		with patch.object(branding, "lms_texts", return_value=None):
			self.assertEqual(branding.check(), ["branding: LMS's sources cannot be read -- its texts naming the upstream project are not checked"])
		with patch.object(branding, "lms_texts", return_value=texts), patch.object(branding, "FOOTER_HOOK", "sopho_lms.branding.no_such_hook"):
			self.assertIn("update_website_context", branding.check()[0])
		with patch.object(branding, "lms_texts", side_effect=RuntimeError("x")):
			self.assertEqual(branding.check(), ["branding: sources check failed: RuntimeError('x')"])

	def test_the_translations_the_sites_show_are_checked(self):
		from frappe import translate

		real = translate.get_all_translations
		replaced = next(iter(branding.BRANDED_TEXTS))

		def upstream_wins(language):
			return {**real(language), replaced: "Install Frappe Learning", "Install": "Install Frappe"}

		def other_wording(language):
			return {**real(language), replaced: "Use the hosted server", f"{replaced}:provider": "Install Frappe Learning"}

		self.assertEqual(branding.translation_problems(), [])
		with patch.object(translate, "get_all_translations", upstream_wins):
			problems = branding.translation_problems()
		for language in branding.LANGUAGES:
			self.assertIn(f"branding: {replaced[:60]!r} is shown in {language!r} as 'Install Frappe Learning' -- the replacement does not apply", problems)
			self.assertIn(f"branding: 'Install' is translated in {language!r} as 'Install Frappe', naming the upstream project", problems)
		def glued(language):
			return {**real(language), "Install": "安装Frappe", "Hosted": "Frappeov server", "Docs": "See https://docs.frappe.io/x", replaced: "Frappeს"}

		with patch.object(translate, "get_all_translations", glued):
			problems = branding.translation_problems()
		for language in branding.LANGUAGES:
			self.assertIn(f"branding: 'Install' is translated in {language!r} as '安装Frappe', naming the upstream project", problems)
			self.assertIn(f"branding: 'Hosted' is translated in {language!r} as 'Frappeov server', naming the upstream project", problems)
			self.assertIn(f"branding: {replaced[:60]!r} is shown in {language!r} as 'Frappeს' -- the replacement does not apply", problems)
			self.assertFalse(any("'Docs'" in problem for problem in problems), problems)
		with patch.object(translate, "get_all_translations", other_wording):
			problems = branding.translation_problems()
		for language in branding.LANGUAGES:
			self.assertIn(f"branding: {replaced[:60]!r} is shown in {language!r} as 'Use the hosted server' -- the replacement does not apply", problems)
			self.assertIn(f"branding: {(replaced + ':provider')[:60]!r} (a replaced text under a context) is shown in {language!r} as 'Install Frappe Learning'", problems)

	def test_the_check_is_not_counted_in_the_readiness_card(self):
		"""A branding regression is reported, never a hold: privacy.check and egress.check do not run it."""
		from sopho_lms import egress, factory, privacy

		with patch.object(branding, "check", return_value=["branding: x"]) as check:
			card = factory.info()
			privacy.check()
			egress.check()
		check.assert_not_called()
		self.assertEqual(card["egressProblems"], factory.info()["egressProblems"])

	def test_the_site_s_name_is_set_only_while_empty_or_the_upstream_one(self):
		before = {setting: frappe.db.get_single_value(*setting) for setting in branding.NAME_SETTINGS}
		try:
			for doctype, field in branding.NAME_SETTINGS:
				# The site's own name (Website Settings') is none yet: System Settings' follows it otherwise.
				frappe.db.set_single_value(*branding.NAME_SETTINGS[0], branding.BRAND)
				for value in ("", None, "Frappe", " Frappe Framework ", "FRAPPE", "frappe lms"):
					frappe.db.set_single_value(doctype, field, value)
					self.assertTrue(any(f"{doctype}.{field} is empty" in p for p in branding.check()), value)
					self.assertEqual(branding.apply(), [])
					self.assertEqual(frappe.db.get_single_value(doctype, field), branding.BRAND)
				# A company's own name is kept, also one that holds the word.
				for value in ("Company Academy", "Frappe Street School"):
					frappe.db.set_single_value(doctype, field, value)
					branding.apply()
					self.assertEqual(frappe.db.get_single_value(doctype, field), value)
					self.assertFalse(any(f"{doctype}.{field}" in p for p in branding.check()), value)
		finally:
			for (doctype, field), value in before.items():
				frappe.db.set_single_value(doctype, field, value)
				frappe.clear_cache(doctype=doctype)

	def test_the_companys_name_reaches_system_settings_unless_one_set_its_own(self):
		"""The operator sets Website Settings' name only; LMS's course-interest mail reads
		System Settings': it follows while empty, upstream or the fallback, never over a System
		Manager's own value."""
		website, system = branding.NAME_SETTINGS[0], branding.NAME_SETTINGS[1]
		before = {setting: frappe.db.get_single_value(*setting) for setting in branding.NAME_SETTINGS}

		def run(website_name, system_name):
			frappe.db.set_single_value(*website, website_name)
			frappe.db.set_single_value(*system, system_name)
			self.assertEqual(branding.apply(), [])
			first = (frappe.db.get_single_value(*website), frappe.db.get_single_value(*system))
			# Idempotent.
			self.assertEqual(branding.apply(), [])
			self.assertEqual((frappe.db.get_single_value(*website), frappe.db.get_single_value(*system)), first)
			return first

		try:
			for current in ("", None, "Frappe", " Frappe Framework ", "Sopho LMS", " sopho lms "):
				self.assertEqual(run("Company Academy", current), ("Company Academy", "Company Academy"), current)
			self.assertEqual(run(" Company Academy ", ""), (" Company Academy ", "Company Academy"))
			# A System Manager's own value is kept, also the company's name in another form.
			for current in ("Our School", "Company Academy Ltd", "Frappe Street School"):
				self.assertEqual(run("Company Academy", current), ("Company Academy", current), current)
			# No company name yet: both are the fallback; the fallback is not taken for a name.
			for current in ("", "Frappe", "Our School"):
				for name in ("", None, "Frappe", "Sopho LMS"):
					expected = ("Sopho LMS", "Our School" if current == "Our School" else "Sopho LMS")
					self.assertEqual(run(name, current), expected, (name, current))
			# A company's name that holds the word is the company's.
			self.assertEqual(run("Frappe Street School", "Frappe"), ("Frappe Street School", "Frappe Street School"))
			# The profile writes the company's name after the last apply: reported until the next apply copies it.
			frappe.db.set_single_value(*website, "Company Academy")
			frappe.db.set_single_value(*system, "Sopho LMS")
			problems = [problem for problem in branding.check() if "course-interest" in problem]
			self.assertEqual(len(problems), 1, problems)
			branding.apply()
			self.assertFalse(any("app_name" in problem for problem in branding.check()))
		finally:
			for (doctype, field), value in before.items():
				frappe.db.set_single_value(doctype, field, value)
				frappe.clear_cache(doctype=doctype)

	def test_a_companys_rename_reaches_system_settings_unless_one_set_its_own(self):
		"""System Settings' name is a copy of the company's: refreshed after a rename while it still
		is the copy this app made (it is remembered); a System Manager's own different value stays."""
		website, system = branding.NAME_SETTINGS[0], branding.NAME_SETTINGS[1]
		before = {setting: frappe.db.get_single_value(*setting) for setting in branding.NAME_SETTINGS}
		marker = branding._copied()

		def stale():
			return [problem for problem in branding.check() if "copy of the company's earlier name" in problem]

		try:
			frappe.db.set_global(branding.COPIED_KEY, None)
			frappe.db.set_single_value(*website, "Old Academy")
			frappe.db.set_single_value(*system, "")
			self.assertEqual(branding.apply(), [])
			self.assertEqual(frappe.db.get_single_value(*system), "Old Academy")
			self.assertEqual(branding._copied(), "Old Academy")
			self.assertEqual(branding.apply(), [])
			self.assertEqual(branding._copied(), "Old Academy")
			self.assertEqual(stale(), [])
			# The rename: the copy is refreshed, and reported until then.
			frappe.db.set_single_value(*website, " New Academy ")
			self.assertEqual(len(stale()), 1, stale())
			self.assertEqual(branding.apply(), [])
			self.assertEqual(frappe.db.get_single_value(*system), "New Academy")
			self.assertEqual(branding._copied(), "New Academy")
			self.assertEqual(stale(), [])
			frappe.db.set_single_value(*website, "Third Academy")
			branding.apply()
			self.assertEqual(frappe.db.get_single_value(*system), "Third Academy")
			# A System Manager's own value is kept through a rename, and not reported.
			frappe.db.set_single_value(*system, "Our School")
			frappe.db.set_single_value(*website, "Fourth Academy")
			self.assertEqual(stale(), [])
			branding.apply()
			self.assertEqual(frappe.db.get_single_value(*system), "Our School")
			# Seen once, the System Manager's value is forgotten as a copy: the company's name becoming the
			# same value, and the earlier copy put back, are the System Manager's too -- no later rename takes them over.
			self.assertEqual(branding._copied(), "")
			frappe.db.set_single_value(*website, "Our School")
			branding.apply()
			frappe.db.set_single_value(*website, "Fifth Academy")
			branding.apply()
			self.assertEqual(frappe.db.get_single_value(*system), "Our School")
			self.assertEqual(branding._copied(), "")
			frappe.db.set_single_value(*system, "Third Academy")
			frappe.db.set_single_value(*website, "Sixth Academy")
			branding.apply()
			self.assertEqual(frappe.db.get_single_value(*system), "Third Academy")
			self.assertEqual(stale(), [])
			# The System Manager typed the company's new name over the copy, then put the earlier copy back: kept.
			frappe.db.set_single_value(*website, "Eighth Academy")
			frappe.db.set_single_value(*system, "Eighth Academy")
			frappe.db.set_global(branding.COPIED_KEY, "Seventh Academy")
			branding.apply()
			self.assertEqual(branding._copied(), "")
			frappe.db.set_single_value(*system, "Seventh Academy")
			frappe.db.set_single_value(*website, "Ninth Academy")
			branding.apply()
			self.assertEqual(frappe.db.get_single_value(*system), "Seventh Academy")
			# No marker and the same name as the company's (a copy of an earlier version, or typed by hand): kept.
			frappe.db.set_single_value(*system, "Sixth Academy")
			frappe.db.set_single_value(*website, "Seventh Academy")
			branding.apply()
			self.assertEqual(frappe.db.get_single_value(*system), "Sixth Academy")
		finally:
			frappe.db.set_global(branding.COPIED_KEY, marker or None)
			for (doctype, field), value in before.items():
				frappe.db.set_single_value(doctype, field, value)
				frappe.clear_cache(doctype=doctype)

	def test_the_footer_says_sopho_lms_unless_the_settings_set_one(self):
		self.assertIn(branding.FOOTER_HOOK, frappe.get_hooks("update_website_context"))
		context = frappe._dict()
		branding.add_footer(context)
		self.assertEqual(context.footer_powered, branding.BRAND)
		context = frappe._dict(footer_powered="The company")
		branding.add_footer(context)
		self.assertEqual(context.footer_powered, "The company")
		# The upstream footer saved in the settings is replaced too; a company's footer naming the word or
		# linking to the upstream documentation is kept.
		for footer in ('Built on <a href="https://frappeframework.com">Frappe</a>', "Powered by Frappe", "Built&nbsp;on&nbsp;Frappe"):
			context = frappe._dict(footer_powered=footer)
			branding.add_footer(context)
			self.assertEqual(context.footer_powered, branding.BRAND, footer)
		for footer in ("© Frappe Street School", 'Company Academy · <a href="https://docs.frappe.io/learning">Docs</a>'):
			context = frappe._dict(footer_powered=footer)
			branding.add_footer(context)
			self.assertEqual(context.footer_powered, footer)
		branding.add_footer(None)

	def test_the_pages_a_visitor_sees_name_no_upstream_project(self):
		self.assertTrue(frappe.db.get_single_value("Website Settings", "app_name"))
		pages, expected = {}, {"guest /sopho-no-such-page": 404}
		for path in ("/login", "/update-password", "/sopho/privacy", "/sopho-no-such-page", "/lms/courses"):
			pages[f"guest {path}"] = call("GET", path, None, headers=HTML)
		sid = make_session()
		try:
			for path in ("/me", "/third_party_apps", "/update-password", "/sopho/results"):
				pages[f"signed in {path}"] = call("GET", path, None, sid=sid, headers=HTML)
		finally:
			drop_session(sid)
		pages["manifest"] = call("GET", "/api/method/lms.lms.api.get_pwa_manifest", None)
		for name, answer in pages.items():
			self.assertEqual(answer["status"], expected.get(name, 200), (name, answer["body"][:300]))
			body = shown(answer["body"])
			self.assertTrue(body.strip(), name)
			found = branding.NAME.search(body)
			self.assertIsNone(found, (name, body[max(0, found.start() - 150) : found.end() + 50] if found else None))
		# The footer is there and says Sopho LMS (the hook's, not the site's name elsewhere on the page).
		footed = [name for name, answer in pages.items() if "footer-powered" in answer["body"]]
		self.assertIn("guest /login", footed)
		for name in footed:
			self.assertRegex(pages[name]["body"], r'footer-powered">\s*(\{%[^%]*%\}\s*)?' + re.escape(branding.BRAND), name)

	def test_the_welcome_and_password_mails_name_no_upstream_project(self):
		key = frappe.generate_hash(length=8)
		user = self._create_user(f"sopho-brand-{key}@example.com", f"Zeb{key}", "Q", ["LMS Student"])
		# The site's mail as an operator configures it (site config; queued only, NoNetwork).
		conf = frappe._dict({**frappe.local.conf, "mail_server": "smtp.example.invalid", "email_sender_name": "Company Academy"})
		with patch.object(frappe.local, "conf", conf):
			user.send_welcome_mail_to_user()
			user.password_reset_mail(frappe.utils.get_url("/update-password?key=x"))
		queued = frappe.get_all(
			"Email Queue",
			filters={"name": ["in", frappe.get_all("Email Queue Recipient", filters={"recipient": user.name}, pluck="parent")]},
			fields=["name", "message"],
		)
		self.assertEqual(len(queued), 2, queued)
		for row in queued:
			message = email.message_from_string(row.message)
			parts = [
				(part.get_content_type(), part.get_payload(decode=True).decode(part.get_content_charset() or "utf-8"))
				for part in message.walk()
				if part.get_content_type() in ("text/html", "text/plain")
			]
			self.assertEqual(sorted(kind for kind, _text in parts), ["text/html", "text/plain"], row.name)
			for kind, html in parts:
				found = branding.NAME.search(shown(html) if kind == "text/html" else html)
				self.assertIsNone(found, (row.name, html[max(0, found.start() - 150) : found.end() + 50] if found else None))
			subject = str(email.header.make_header(email.header.decode_header(message["Subject"])))
			self.assertIsNone(branding.NAME.search(subject), subject)
