# SPDX-FileCopyrightText: 2026 Egor Surov
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The upstream project's name where a person using a company site would see it, replaced by Sopho
LMS's own wording: people meet the site's own name (a link to the upstream documentation may keep its
address, its visible text names no upstream project). The licences and /sopho/source name upstream. Nothing
of the framework or LMS is patched; three means of an app:

- LMS's texts that name it (BRANDED_TEXTS): this app's translations replace them in the languages
  the sites use (`translations/en.csv`, `ru.csv`, `ka.csv`; a context-free entry, as
  public_access.REPLACED_TEXTS: it replaces the text wherever LMS shows it, which is the point). Every
  person picks their own language in the profile, and LMS's SPA gets its messages in it from
  `lms.lms.api.get_translations`: that method is overridden (`overrides`, `served`) so that its
  answer carries the replacement of each such text a language (de, fr…) has no translation of, or
  one that names the project (also glued to the letters of a word, as 安装Frappe or Frappeov: the
  name is looked for without a word boundary, `names_project`; an address such as
  docs.frappe.io is no visible name) -- the person keeps their language;
  Texts naming it that a guest, a learner, an instructor or the site's owner never sees -- a System
  Manager's setup, Frappe Cloud's menus, LMS's demo course, which `clean_demo` removes and check() reports -- are
  reviewed and kept (KEPT_TEXTS, with the reason and the files that use them);
- the footer of the framework's website pages (the sign-in page, error pages): its "Built on Frappe"
  is shown while Website Settings' `footer_powered` is empty -- add_footer (an
  update_website_context hook) gives the page BRAND instead, also for that upstream footer saved
  in the settings; a footer of the company's is kept. No database write;
- the site's name (`app_name` of Website Settings and of System Settings: the framework installs both
  as "Frappe"), which the sign-in page ("Login to …"), the desk, the welcome mail's header, LMS's
  page title, its sidebar and its PWA manifest show: set to BRAND after install and every migrate
  while it is empty or names the upstream project (apply). The operator sets the
  company's own name in Website Settings, maybe only there: this is the fallback, a name of the company's is
  kept, and once Website Settings holds one System Settings' `app_name` takes it too while it is
  empty, upstream, BRAND or still the copy this app made of an earlier company name (the last
  value copied is remembered, COPIED_KEY; LMS's course-interest mail signs with it); a System
  Manager's own different value there is never overwritten (the copy is forgotten once one is seen).
  It runs at install and every migrate: a company's name written after the install reaches System Settings at the
  next migrate, unless the operator sets both. The same fallback for the name an authenticator app shows for the
  site's two-factor codes (System Settings' `otp_issuer_name`, installed as "Frappe Framework");

check() reports what would bring the name back: a replaced text gone from LMS (its replacement no
longer does anything -- review what LMS shows now), a new LMS text naming the upstream project that
nobody reviewed or a kept one used in a new file, the footer's hook gone or the framework's footer
no longer printing footer_powered, the site's name empty or the upstream one (or System Settings' still
the fallback or a stale copy of an earlier company name while Website Settings holds the company's), the
translations method's override gone (or LMS's page loading its messages from another endpoint), and in the merged
translations of the sites' languages (LANGUAGES) a replacement that does not apply or an upstream
translation that adds the name to a text without it. Not a privacy or egress problem: it is
reported after every migrate (install.after_migrate, printed and in the Error Log) and by the tests
-- never counted in the readiness card (factory.info): a branding regression makes no site unready.

What neither sees (docs/branding.md): texts LMS shows without its translation function --
the onboarding panel's title, "Welcome to Frappe Learning" (a literal of LMS's source joined by the
framework's UI library), and the label of the "Frappe Mail" option among the owner's mail accounts;
LMS's SPA page prints nothing an app could add, so no app script reaches them --, the framework's
HTML comment and `generator` meta tag in a page's source, and the desk a System Manager uses."""

import functools
import html
import os
import re

import frappe

BRAND = "Sopho LMS"
FOOTER_HOOK = "sopho_lms.branding.add_footer"
# The upstream project's name as a person reads it (not frappe's module paths or headers).
NAME = re.compile(r"\bFrappe\b")
# The name in a translation's value (what a person reads in their language): without a word boundary,
# as Python's \b is Unicode-aware and misses a name glued to a letter of another script or to an ending
# (安装Frappe Learning, Frappeov, Frappeს) -- but not after an ASCII letter (a part of another word), and
# not in an address (https://docs.frappe.io/…, Frappe.io: a link to the upstream documentation may keep
# its target, the visible text may not). Capitalized (or all capitals) only: a lowercase "frappe" is
# code or an address (frappe.query_reports in the desk's help texts, a package name), no name read.
_NAME_ANYWHERE = re.compile(r"(?<![A-Za-z])(?:Frappe|FRAPPE)")
_ADDRESS_CHARS = r"[A-Za-z0-9._~:/?#@!$&*+,;=%\-]"
# An address starts at its scheme, or at a host name (labels of letters, digits and hyphens): a visible
# name just before it ("Frappe:https://…", "Frappe&nbsp;docs.frappe.io") is no part of it.
_ADDRESS = re.compile(
	rf"(?:https?://|www\.){_ADDRESS_CHARS}+"
	rf"|(?<![A-Za-z0-9.-])(?:[A-Za-z0-9-]+\.)*frappe\.(?:io|com|cloud|school|dev|org|net|ai|app)\b(?::\d+)?(?:[/?#]{_ADDRESS_CHARS}*)?",
	re.IGNORECASE,
)


def names_project(value) -> bool:
	"""Whether a translation's value names the upstream project where a person reads it (see
	_NAME_ANYWHERE); what is no text (None, a number) does not."""
	return isinstance(value, str) and bool(_NAME_ANYWHERE.search(_ADDRESS.sub(" ", value)))

# LMS's texts (as its sources pass them to the translation function) -> the English text shown
# instead (translations/en.csv; ru.csv and ka.csv translate the same keys).
BRANDED_TEXTS = {
	# The PWA's install prompt, every visitor on a phone.
	"Install Frappe Learning": "Install the app",
	# The site's owner, Settings -> Services: the code runner is a System Manager's on these sites
	# (owner_policy) and, while empty, programming exercises are refused (egress) -- no hosted server.
	"Address of the LiveCode server that runs the code learners write in programming exercises. Leave it blank to use Frappe's hosted server, or see https://docs.frappe.io/learning/falcon-self-hosting-guide to host your own.": (
		"Address of the LiveCode server that runs the code learners write in programming exercises. "
		"Only a System Manager sets it; while it is blank, programming exercises are not available on this site."
	),
	# An instructor setting a course's price without the Payments app: no marketplace here.
	"Selling a paid course or certificate needs the Payments app. Install it from the Frappe Marketplace, then turn on pricing here.": (
		"Selling a paid course or certificate needs the Payments app. Ask the site's administrator to install it, then turn on pricing here."
	),
	# The site's owner writing a batch's mail template: the editor's placeholder signs it.
	"<p>Dear {{ member_name }},</p>\n\n<p>You have been enrolled in our upcoming batch {{ batch_name }}.</p>\n\n<p>Thanks,</p>\n<p>Frappe Learning</p>": (
		"<p>Dear {{ member_name }},</p>\n\n<p>You have been enrolled in our upcoming batch {{ batch_name }}.</p>\n\n<p>Thanks,</p>\n<p>Sopho LMS</p>"
	),
	"Dear {{ member_name }},\n\nYou have been enrolled in our upcoming batch {{ batch_name }}.\n\nThanks,\nFrappe Learning": (
		"Dear {{ member_name }},\n\nYou have been enrolled in our upcoming batch {{ batch_name }}.\n\nThanks,\nSopho LMS"
	),
	# The site's owner, Settings -> Email Accounts, the upstream project's mail service: its texts say
	# "this mail service" (the option's own label is a literal of LMS's, untranslated: docs/branding.md).
	"Frappe Mail site": "Mail service site",
	"Send and receive through Frappe Mail": "Send and receive through this mail service",
	"Setting up Frappe Mail requires you to have an API key and API Secret of your email account. Read more": (
		"Setting up this mail service requires you to have an API key and API Secret of your email account. Read more"
	),
}

_SYSTEM_MANAGER_SETUP = "LMS's setup page (/lms/setup): a System Manager's only"
_FRAPPE_CLOUD = "shown on a Frappe Cloud site only"
_DAY1_MAIL = (
	"LMS's day-1 mail: sent only on a Frappe Cloud trial site (fc_communication_secret, or since LMS 16.8 Pilot's "
	"pilot_endpoint and pilot_auth_token -- egress.REPORTED_CONFIG reports those)"
)
_TRIAL_FEEDBACK = (
	"LMS's trial feedback panel: shown only on a Frappe Cloud trial site (Pilot's keys in the config), and its "
	"methods -- the framework's and LMS's -- are refused on these sites (closed_features)"
)
_TRIAL_FEEDBACK_TS = "frontend/src/utils/trialFeedback.ts"
_SETUP = "frontend/src/pages/Setup.vue"
_DROPDOWN = "frontend/src/components/Sidebar/UserDropdown.vue"
# LMS's texts naming the upstream project, reviewed and kept -> (why no one of the sites' people sees
# it, the files of LMS that use it): a kept text used in another file is reviewed again (check()).
KEPT_TEXTS = {
	"Frappe Learning": (_SYSTEM_MANAGER_SETUP, (_SETUP,)),
	"Set up Frappe Learning": (_SYSTEM_MANAGER_SETUP, (_SETUP,)),
	"Help improve Frappe Learning by sharing anonymous usage data": (_SYSTEM_MANAGER_SETUP, (_SETUP,)),
	"Where will you be using Frappe Learning?": (_SYSTEM_MANAGER_SETUP, ("frontend/src/utils/setupQuestions.js",)),
	'Are you sure you want to clear the demo data? This would delete the course "A guide  to Frappe Learning" along with all its associated data. This action cannot be undone.': (
		"only while LMS's demo course is on the site (the setup wizard makes it, site_operations.clean_demo clears it; check() "
		"reports a demo course still there); the text names that course's title",
		(_DROPDOWN,),
	),
	"Login to Frappe Cloud": (_FRAPPE_CLOUD, (_DROPDOWN,)),
	"Login to Frappe Cloud?": (_FRAPPE_CLOUD, (_DROPDOWN,)),
	"Are you sure you want to login to your Frappe Cloud dashboard?": (_FRAPPE_CLOUD, (_DROPDOWN,)),
	"Frappe Cloud": (_FRAPPE_CLOUD + " (the settings' Frappe Cloud group)", ("frontend/src/components/Settings/settings.ts",)),
	"I noticed you set up Frappe Learning yesterday. The next step is your first course: give it a name and add a lesson, and it starts taking shape.": (
		_DAY1_MAIL,
		("lms/lms/day1_email.py",),
	),
	"Product Engineer, Frappe": (_DAY1_MAIL, ("lms/templates/emails/lms_day1_next_step.html",)),
	"We'll email this to Frappe support with your site details.": (_TRIAL_FEEDBACK, (_TRIAL_FEEDBACK_TS,)),
	"Report it to Frappe support": (_TRIAL_FEEDBACK, (_TRIAL_FEEDBACK_TS,)),
	"Ask Frappe to contact us about plans": (_TRIAL_FEEDBACK, (_TRIAL_FEEDBACK_TS,)),
	"We'll email your Frappe Cloud account address.": (_TRIAL_FEEDBACK, (_TRIAL_FEEDBACK_TS,)),
	"Someone from Frappe will reach out about plans.": (_TRIAL_FEEDBACK, (_TRIAL_FEEDBACK_TS,)),
	"Frappe support will email you to follow up and help fix it.": (_TRIAL_FEEDBACK, (_TRIAL_FEEDBACK_TS,)),
	"Could not email Frappe support. Try again.": (_TRIAL_FEEDBACK, ("frontend/src/components/Modals/TrialFeedbackModal.vue",)),
	# The refusal of LMS's email_support and a row of its mail to the upstream vendor's support: the
	# method is refused on these sites before it runs (closed_features).
	"This site cannot email Frappe support.": (_TRIAL_FEEDBACK, ("lms/lms/trial_feedback.py",)),
	"Frappe Cloud team": (_TRIAL_FEEDBACK, ("lms/lms/trial_feedback.py",)),
}
# The older supported LMS's (16.6) texts and strings that LMS 16.8 no longer has, reviewed as above: kept
# while an LMS before FORMER_BEFORE is supported (this app meets either) -- and reported gone there as the
# current ones are; drop them with the support for LMS 16.6. The demo course's preview of LMS's setup page (a System
# Manager's), setupPreviewData.js, is gone from LMS 16.8.
FORMER_BEFORE = "16.8.0"
FORMER_KEPT_TEXTS = {
	"A guide to Frappe Learning": (_SYSTEM_MANAGER_SETUP + " (the preview of a demo course)", ("frontend/src/utils/setupPreviewData.js",)),
	"Learn how to build and run courses on Frappe Learning.": (
		_SYSTEM_MANAGER_SETUP + " (the preview of a demo course)",
		("frontend/src/utils/setupPreviewData.js",),
	),
}

# Strings of LMS's SPA naming the upstream project that it shows without its translation function
# (no translation reaches them), reviewed: (file, text) -> (why they stay, how many uses in the
# file). A new one, a new use, or one gone (LMS may have made it translatable) is reported by check().
KEPT_LITERALS = {
	("frontend/src/components/Sidebar/AppSidebar.vue", "Frappe Learning"): (
		"the title of LMS's onboarding panel for a Moderator, shown as 'Welcome to Frappe Learning': LMS's SPA page prints nothing "
		"an app could add, so no app reaches it (docs/branding.md)",
		1,
	),
	("frontend/src/components/Settings/EmailAccount/emailAccounts.ts", "Frappe Mail"): (
		"the label of the upstream mail service's option among the owner's mail accounts, and its key: unreachable as the above (docs/branding.md)",
		2,
	),
	("frontend/src/components/Sidebar/UserDropdown.vue", "Frappe"): ("compared with the site's name, never shown", 1),
	("frontend/src/pages/Setup.vue", "Frappe"): ("compared with the site's name, never shown (and a System Manager's page)", 1),
}
FORMER_KEPT_LITERALS = {
	("frontend/src/utils/setupPreviewData.js", "Frappe"): (_SYSTEM_MANAGER_SETUP + " (the preview of a demo course)", 1),
}


def kept_texts() -> dict:
	"""KEPT_TEXTS, with FORMER_KEPT_TEXTS on an LMS before FORMER_BEFORE."""
	from sopho_lms import lms_compat

	return {**KEPT_TEXTS, **FORMER_KEPT_TEXTS} if lms_compat.older_than("lms", FORMER_BEFORE) else dict(KEPT_TEXTS)


def kept_literals() -> dict:
	"""KEPT_LITERALS, with FORMER_KEPT_LITERALS on an LMS before FORMER_BEFORE."""
	from sopho_lms import lms_compat

	return {**KEPT_LITERALS, **FORMER_KEPT_LITERALS} if lms_compat.older_than("lms", FORMER_BEFORE) else dict(KEPT_LITERALS)
# LMS's demo course (made by the setup wizard): its title and texts name the upstream project.
DEMO_COURSE_TITLE = "A guide to Frappe Learning"
# LMS Settings' mark of demo data on the site: the owner's menu offers "Clear Demo Data" while set.
DEMO_FLAG = "demo_data_present"

# Where LMS's texts are read: its repository's folders but tests, built bundles and translations
# (the built files repeat frontend/src; a .pot or .po holds no text LMS shows of its own).
_SKIPPED_FOLDERS = {"node_modules", "tests", "test", "__pycache__", "e2e", "cypress", "playwright", "locale", "dist"}
_BUILT = os.path.join("lms", "public", "frontend")
_SUFFIXES = (".py", ".js", ".ts", ".vue", ".html", ".json")


# The framework's footer, which prints Website Settings' footer_powered in place of its own
# "Built on Frappe" (templates/includes/footer/footer_powered.html) when one is set.
FOOTER_TEMPLATE = ("templates", "includes", "footer", "footer_info.html")
_FOOTER_SLOT = re.compile(r"\{\{-?\s*footer_powered\s*(\|[^}]*)?-?\}\}")
_FOOTER_COMMENT = re.compile(r"\{#.*?#\}|<!--.*?-->", re.DOTALL)
# The upstream footer as a person reads it (footer_powered.html; a copy saved in the settings).
_UPSTREAM_FOOTER = re.compile(r"^(built|powered) (on|by) frappe( framework)?\.?$")
_TAG = re.compile(r"<[^>]*>")


def add_footer(context):
	"""update_website_context: the footer's "Built on Frappe" (the framework's footer_powered.html,
	shown while Website Settings' footer_powered is empty) replaced by BRAND -- also that upstream
	footer saved in the settings (read as its text, without tags); a footer of the company's is kept,
	whatever it names or links to. Never fails a page."""
	try:
		if not isinstance(context, dict):
			return
		footer = context.get("footer_powered")
		if not footer or (isinstance(footer, str) and _UPSTREAM_FOOTER.match(" ".join(html.unescape(_TAG.sub(" ", footer)).split()).casefold())):
			context["footer_powered"] = BRAND
	except Exception:
		return


def _footer_template() -> str | None:
	try:
		with open(frappe.get_app_path("frappe", *FOOTER_TEMPLATE), encoding="utf-8") as source:
			return source.read()
	except Exception:
		return None


# The settings fields holding the site's name: the website's (the pages, the mails, LMS), the
# system's (the desk; the sign-in page's fallback) and the issuer of two-factor codes (an
# authenticator app shows it next to the code).
SITE_NAME = ("Website Settings", "app_name")
SYSTEM_NAME = ("System Settings", "app_name")
NAME_SETTINGS = (SITE_NAME, SYSTEM_NAME, ("System Settings", "otp_issuer_name"))


# The upstream names a site's name may hold (the framework installs "Frappe" and "Frappe
# Framework"), compared without case: a company's own name is never taken for one.
UPSTREAM_NAMES = frozenset({"frappe", "frappe framework", "frappe learning", "frappe lms"})


def _unnamed(value) -> bool:
	"""A site's name that is none of the company's: empty, or one of UPSTREAM_NAMES."""
	value = value.strip().casefold() if isinstance(value, str) else ""
	return not value or value in UPSTREAM_NAMES


def _is_brand(value) -> bool:
	return isinstance(value, str) and value.strip().casefold() == BRAND.casefold()


# The company's name this app last copied into System Settings' app_name (a global default of the
# pseudo-user `__global`, not part of the desk's boot): the copy is told from a System Manager's own
# value by it, so that a company's rename reaches System Settings too.
COPIED_KEY = "sopho_system_name_copied"


def _copied(lock: bool = False) -> str:
	"""The name last copied (COPIED_KEY), read from the table itself, not from the defaults' cache."""
	table = frappe.qb.DocType("DefaultValue")
	query = frappe.qb.from_(table).where((table.parent == "__global") & (table.defkey == COPIED_KEY)).select(table.defvalue)
	rows = (query.for_update() if lock else query).run(pluck=True)
	return (rows[0] or "").strip() if rows else ""


def _stale_copy(current, company, copied: str) -> bool:
	"""System Settings' name is still the copy this app made of an earlier company name."""
	return bool(copied) and isinstance(current, str) and current.strip() == copied and isinstance(company, str) and company.strip() != copied


def apply() -> list[str]:
	"""After install and every migrate: the site's name (NAME_SETTINGS) BRAND while it is empty or
	the upstream project's -- a name of the company's own is kept as it is. And that
	company's name, once Website Settings holds it (the operator may set that field only), also in
	System Settings' while that one is empty, upstream, BRAND or the copy this app made of an
	earlier name (COPIED_KEY): LMS's course-interest mail reads it. A System Manager's own different
	value there is never overwritten, and the copy is forgotten once one is seen: no later rename
	takes that value over, whatever it is then equal to."""
	problems = []
	for doctype, field in NAME_SETTINGS:
		if not frappe.get_meta(doctype).has_field(field):
			problems.append(f"branding: {doctype}.{field} is gone -- look for the site's name anew")
		# Read under the row's lock, not from the cache: a name written meanwhile is kept.
		elif _unnamed(frappe.db.get_single_value(doctype, field, cache=False, for_update=True)):
			frappe.db.set_single_value(doctype, field, BRAND)
			frappe.clear_cache(doctype=doctype)
	source, target = SITE_NAME, SYSTEM_NAME
	if all(frappe.get_meta(doctype).has_field(field) for doctype, field in (source, target)):
		company = frappe.db.get_single_value(*source, cache=False, for_update=True)
		current = frappe.db.get_single_value(*target, cache=False, for_update=True)
		if not _unnamed(company) and not _is_brand(company):
			wanted = company.strip()
			copied = _copied(lock=True)
			if _unnamed(current) or _is_brand(current) or _stale_copy(current, company, copied):
				frappe.db.set_single_value(*target, wanted)
				frappe.clear_cache(doctype=target[0])
				frappe.db.set_global(COPIED_KEY, wanted)
			elif copied and not (isinstance(current, str) and current.strip() == wanted == copied):
				# A System Manager's own value (also one equal to the company's new name while the copy is
				# an earlier one: the origin of the equal value is unknown): the copy is forgotten, no later
				# rename takes it over, nor the earlier copy put back.
				frappe.db.set_global(COPIED_KEY, None)
	return problems


_SCRIPTS = (".js", ".ts", ".vue")


def _without_comments(suffix: str, source: str) -> str:
	"""A script as lms_literals reads the SPA's: no comments (`<!-- -->` of a Vue file, `//` and `/* */`
	of its scripts) and no style blocks."""
	from sopho_lms import public_access

	if suffix == ".vue":
		source = public_access._VUE_STYLE.sub("", public_access._HTML_COMMENT.sub("", source))
		return public_access._VUE_SCRIPT.sub(
			lambda match: match.group(1) + public_access._js_without_comments(match.group(2)) + match.group(3), source
		)
	return public_access._js_without_comments(source)


def _calls_of(path: str) -> list[str]:
	"""The texts of the translation calls in a JavaScript, TypeScript or Vue file, each call once:
	the framework runs two extractors on a `.js` file (its regular expression and the babel one, which
	both find most calls; get_messages_from_file adds their lists), so a text counts as often as the
	extractor that found it most -- never twice for one call, however their line numbers differ. A
	file is read without its comments (as lms_literals reads the SPA), whichever folder of LMS it
	is in -- the SPA, a doctype's script, LMS's public js: a call in a comment is no call. Not a parser
	(public_access._js_without_comments): a regular expression literal holding `/*` or a quote may
	hide the rest of a file -- a text lost so is reported gone (BRANDED_TEXTS) or, a new one, not seen."""
	from collections import Counter

	from frappe.gettext.extractors.utils import extract_messages_from_code
	from frappe.translate import extract_messages_from_javascript_code

	with open(path, encoding="utf-8", errors="replace") as source:
		code = source.read()
	code = _without_comments(os.path.splitext(path)[1].lower(), code)
	def texts(messages):
		# An escaped newline read as a newline (as lms_literals reads it): one text however an extractor spells it.
		return Counter(message[1].replace("\\n", "\n") for message in messages if isinstance(message[1], str))

	found = texts(extract_messages_from_code(code))
	if path.lower().endswith(".js"):
		found |= texts(extract_messages_from_javascript_code(code))
	return list(found.elements())


def lms_texts() -> dict[str, list[str]] | None:
	"""LMS's texts that name the upstream project (NAME), as its sources pass them to the
	translation function -- Frappe's own extractor, the one LMS's .pot is made with (an escaped
	newline read as a newline, as the browser gets it) -> where; None when LMS's sources cannot be
	read."""
	from frappe.translate import get_messages_from_file

	from sopho_lms.public_access import _lms_root

	found: dict[str, list[str]] = {}
	try:
		root = str(_lms_root())
		if not os.path.isdir(os.path.join(root, "frontend", "src")):
			return None
		frappe.flags.scanned_files = set()
		for base, folders, files in os.walk(root):
			folders[:] = [name for name in folders if name not in _SKIPPED_FOLDERS and not name.startswith(".")]
			if os.path.relpath(base, root).startswith(_BUILT):
				folders[:] = []
				continue
			for name in files:
				if not name.endswith(_SUFFIXES) or name.startswith("test_") or ".test." in name or ".spec." in name:
					continue
				path = os.path.join(base, name)
				relative = os.path.relpath(path, root)
				if name.endswith(_SCRIPTS):
					texts = _calls_of(path)
				else:
					texts = [message[1] for message in get_messages_from_file(path)]
				for text in texts:
					text = text.replace("\\n", "\n") if isinstance(text, str) else ""
					if NAME.search(text):
						found.setdefault(text, []).append(relative)
	except Exception:
		return None
	finally:
		frappe.flags.scanned_files = set()
	return found


# A string in quotes (a template literal may span lines), and a Vue template's text between tags.
_STRING = re.compile(r"""(['"])((?:(?!\1)[^\\\n]|\\.)*)\1|`((?:[^`\\]|\\.)*)`""")
_TEMPLATE = re.compile(r"<template\b[^>]*>(.*)</template\s*>", re.DOTALL | re.IGNORECASE)
_TEXT_NODE = re.compile(r">([^<>]+)<")
_MUSTACHE = re.compile(r"\{\{.*?\}\}", re.DOTALL)
# Header names are no text a person reads.
_HEADER = re.compile(r"^X-Frappe-")


def _strings(code: str):
	"""The strings of the code; a Vue attribute's expression that calls the translation function
	(`:label="__('…')"`) gives its own strings instead of itself."""
	for match in _STRING.finditer(code):
		text = match.group(2) if match.group(2) is not None else match.group(3)
		if "__(" in text and _STRING.search(text):
			yield from _strings(text)
		else:
			yield text


def lms_literals() -> dict[tuple[str, str], int] | None:
	"""The strings of LMS's SPA sources (frontend/src, tests apart; comments and style blocks left out,
	as public_access reads the SPA) that name the upstream project -- in quotes, and a Vue template's
	text between tags (its `{{ … }}` expressions apart) -> how often: (file relative to LMS's
	repository, text with escaped newlines read); None when they cannot be read. A translated text
	is among them too, once per call: check() subtracts the calls lms_texts() found in the file."""
	from sopho_lms import public_access

	found: dict[tuple[str, str], int] = {}
	try:
		root = public_access._lms_root()
		base = root / "frontend" / "src"
		if not base.is_dir():
			return None
		for path in sorted(base.rglob("*")):
			if path.suffix not in (".vue", ".js", ".ts") or {"node_modules", "tests", "__tests__"} & set(path.relative_to(base).parts):
				continue
			if ".test." in path.name or ".spec." in path.name or not path.is_file():
				continue
			source = path.read_text(encoding="utf-8", errors="replace")
			texts = []
			if path.suffix == ".vue":
				source = public_access._VUE_STYLE.sub("", public_access._HTML_COMMENT.sub("", source))
				scripts = "\n".join(public_access._js_without_comments(m.group(2)) for m in public_access._VUE_SCRIPT.finditer(source))
				template = public_access._VUE_SCRIPT.sub("", source)
				texts += list(_strings(scripts))
				for block in _TEMPLATE.findall(template):
					# A tag's attributes, the `{{ … }}` expressions and the text between tags apart: an
					# apostrophe in a text ("Don't") pairs with no quote of an attribute.
					for tag in _TAG.findall(block):
						texts += list(_strings(tag))
					for expression in _MUSTACHE.findall(block):
						texts += list(_strings(expression))
					texts += [node.strip() for node in _TEXT_NODE.findall(_MUSTACHE.sub(" ", block)) if node.strip()]
			else:
				texts += list(_strings(public_access._js_without_comments(source)))
			for text in texts:
				text = text.replace("\\n", "\n")
				if NAME.search(text) and not _HEADER.match(text):
					key = (str(path.relative_to(root)), text)
					found[key] = found.get(key, 0) + 1
	except Exception:
		return None
	return found


def _footer_slot_problems() -> list[str]:
	template = _FOOTER_COMMENT.sub("", _footer_template() or "")
	if _FOOTER_SLOT.search(template):
		return []
	return [
		f"branding: the framework's {'/'.join(FOOTER_TEMPLATE)} no longer prints footer_powered -- "
		"the website footer may say 'Built on Frappe' again; review how the footer is filled"
	]


def _literal_problems(texts: dict[str, list[str]]) -> list[str]:
	literals = lms_literals()
	if literals is None:
		return ["branding: LMS's SPA sources cannot be read -- its strings naming the upstream project are not checked"]
	problems = []
	# Per file: the occurrences of a text not passed to the translation function (its calls counted
	# by lms_texts() in that file), against the reviewed ones.
	shown = {}
	for (file, text), count in literals.items():
		untranslated = count - list(texts.get(text, ())).count(file)
		if untranslated > 0:
			shown[(file, text)] = untranslated
	reviewed = kept_literals()
	for (file, text), count in sorted(shown.items()):
		kept = reviewed.get((file, text))
		if kept is None:
			problems.append(f"branding: LMS's SPA shows {text[:80]!r} ({file}) without its translation function -- review it (KEPT_LITERALS)")
		elif count > kept[1]:
			problems.append(
				f"branding: LMS's SPA uses {text[:80]!r} {count} times in {file} without its translation function, "
				f"{kept[1]} reviewed -- review the new use (KEPT_LITERALS)"
			)
	for file, text in sorted(set(reviewed) - set(shown)):
		problems.append(f"branding: the kept string {text!r} is no longer in {file} -- review KEPT_LITERALS (LMS may translate it now)")
	return problems


def _demo_problems() -> list[str]:
	"""LMS's demo course (its texts name the upstream project), and LMS's mark of demo data, which
	shows the owner "Clear Demo Data" with the course's title: each reported."""
	problems = []
	if frappe.db.exists("LMS Course", {"title": DEMO_COURSE_TITLE}):
		problems.append(
			f"branding: a course titled {DEMO_COURSE_TITLE!r} is on the site -- LMS's demo course names the upstream project "
			"in its texts; when it is that course, clear it (LMS's Clear Demo Data)"
		)
	if frappe.get_meta("LMS Settings").has_field(DEMO_FLAG) and frappe.db.get_single_value("LMS Settings", DEMO_FLAG):
		problems.append(
			f"branding: LMS Settings.{DEMO_FLAG} is set -- the owner's menu offers 'Clear Demo Data', naming the demo course's "
			"title; clear the demo data (or the mark, when the course is gone)"
		)
	return problems


def check() -> list[str]:
	"""What would bring the upstream project's name back to the sites' people (the module's
	docstring). Reported after every migrate and by the tests; never counted in the readiness card.
	Each part runs on its own: one that fails or cannot read its sources leaves the others."""
	problems = []

	def run(part, step):
		# Each part under its own savepoint: a failed query (Postgres) must not spoil the next part's.
		try:
			frappe.db.savepoint("sopho_branding_check")
			problems.extend(step())
			frappe.db.release_savepoint("sopho_branding_check")
		except Exception as error:
			try:
				frappe.db.rollback(save_point="sopho_branding_check")
			except Exception:
				pass
			problems.append(f"branding: {part} check failed: {error!r}"[:300])

	def hooks():
		if FOOTER_HOOK not in (frappe.get_hooks("update_website_context") or []):
			return [f"branding: the update_website_context hook {FOOTER_HOOK} is gone -- the website pages say 'Built on Frappe'"]
		return []

	def names():
		found = [
			f"branding: {doctype}.{field} is empty or the upstream project's -- the site is named so (branding.apply sets it)"
			for doctype, field in NAME_SETTINGS
			if _unnamed(frappe.db.get_single_value(doctype, field))
		]
		# The company's name written after the last apply (the operator may set it after the migrate).
		company = frappe.db.get_single_value(*SITE_NAME)
		system = frappe.db.get_single_value(*SYSTEM_NAME)
		if not _unnamed(company) and not _is_brand(company):
			if _is_brand(system):
				found.append(
					f"branding: {SYSTEM_NAME[0]}.{SYSTEM_NAME[1]} is {BRAND!r} while {SITE_NAME[0]}.{SITE_NAME[1]} "
					f"is the company's {company!r} -- LMS's course-interest mail names the fallback (the next migrate's branding.apply copies it)"
				)
			elif _stale_copy(system, company, _copied()):
				found.append(
					f"branding: {SYSTEM_NAME[0]}.{SYSTEM_NAME[1]} is {system!r}, the copy of the company's earlier name, while "
					f"{SITE_NAME[0]}.{SITE_NAME[1]} is now {company!r} -- LMS's course-interest mail names the old one (the next migrate's branding.apply copies it)"
				)
		return found

	def sources():
		texts = lms_texts()
		if texts is None:
			return ["branding: LMS's sources cannot be read -- its texts naming the upstream project are not checked"]
		found = []
		for text in BRANDED_TEXTS:
			if text not in texts:
				found.append(f"branding: {text[:80]!r} (branding.BRANDED_TEXTS) is no longer a text of LMS -- review what LMS shows now")
		kept = kept_texts()
		for text in sorted(set(texts) - set(BRANDED_TEXTS) - set(kept)):
			found.append(
				f"branding: LMS's text {text[:80]!r} ({', '.join(sorted(set(texts[text]))[:2])}) names the upstream project -- "
				"replace it (BRANDED_TEXTS and the translations) or say why it stays (KEPT_TEXTS)"
			)
		for text, (_why, files) in kept.items():
			elsewhere = sorted(set(texts.get(text, ())) - set(files))
			if elsewhere:
				found.append(
					f"branding: the kept text {text[:80]!r} (branding.KEPT_TEXTS) is used in {', '.join(elsewhere[:2])} too -- "
					"review whether the sites' people see it there"
				)
		return found + _literal_problems(texts)

	run("hooks", hooks)
	run("footer", _footer_slot_problems)
	run("names", names)
	run("sources", sources)
	run("demo", _demo_problems)
	run("translations", translation_problems)
	run("translations method", _override_problems)
	return problems


LANGUAGES = ("en", "ru", "ka")


def _own_translations(language: str) -> dict[str, str]:
	from frappe.translate import get_translation_dict_from_file

	return get_translation_dict_from_file(frappe.get_app_path("sopho_lms", "translations", f"{language}.csv"), language, "sopho_lms")


# LMS's SPA gets its messages from this method (its page's `translations_url`: the framework v16 has
# no cached endpoint of its own) in the language of the signed-in user, else the system's -- any
# enabled Language, which only en, ru and ka have this app's replacements for.
TRANSLATIONS_METHOD = "lms.lms.api.get_translations"
# LMS's page (lms/www/_lms.py) says where its SPA loads the messages from: this function's answer.
TRANSLATIONS_URL_FUNCTION = "lms.www._lms.translations_url"
_TRANSLATIONS_ATTRIBUTE = "lms_get_translations"
TRANSLATIONS_OVERRIDE = f"sopho_lms.branding.{_TRANSLATIONS_ATTRIBUTE}"


def overrides() -> dict[str, str]:
	"""hooks.override_whitelisted_methods entry for LMS's translations method: the method's dotted
	name -> this module's method, built from LMS's on first use (__getattr__: served)."""
	return {TRANSLATIONS_METHOD: TRANSLATIONS_OVERRIDE}


@functools.cache
def _own_cached(code: str) -> dict[str, str]:
	"""This app's translations of a language, read once (a failed read is not kept: functools.cache
	does not cache an exception)."""
	return _own_translations(code)


def _replacement(language: str, text: str) -> str:
	"""The text shown instead of a replaced one: the language's own replacement (translations/<language>.csv
	of this app, whichever languages have one; the language's parent too: `ru-RU` takes ru's), else the English one."""
	for code in dict.fromkeys((language, re.split(r"[-_]", language)[0])):
		if not code:
			continue
		try:
			# A language without a file of this app's has no translations (an empty dictionary).
			own = _own_cached(code).get(text)
		except Exception:
			# An unreadable file of this app's: the English replacement (translation_problems reports it).
			own = None
		if own and not names_project(own):
			return own
	return BRANDED_TEXTS[text]


def branded_translations(translations, language: str):
	"""The messages of a language as LMS's SPA shows them, with the replacement of every BRANDED_TEXTS
	text whose translation is missing or empty (the SPA falls back to LMS's English text) or still
	names the upstream project: the language's own (en, ru, ka: this app's files, which already won
	in the merged translations unless another app's entry did) or the English one. The messages
	themselves are not changed (they are the shared cache's); any other text is left as it is."""
	if not isinstance(translations, dict):
		return translations
	fixes = {}
	for text in BRANDED_TEXTS:
		shown = translations.get(text)
		if not (isinstance(shown, str) and shown.strip() and not names_project(shown)):
			fixes[text] = _replacement(language or "en", text)
	return {**translations, **fixes} if fixes else translations


def served(original):
	"""LMS's translations method with the replacements for any language (branded_translations),
	whitelisted as LMS whitelists it (a guest method: the same answer for the same caller, only the
	texts of BRANDED_TEXTS differ). The answer as it is when the replacement fails. A method LMS no
	longer whitelists stays unpublished (the original function itself, as public_access.guarded)."""
	from frappe.translate import get_user_lang

	if original not in frappe.whitelisted:
		return original

	@functools.wraps(original)
	def translations(*args, **kwargs):
		answer = original(*args, **kwargs)
		try:
			return branded_translations(answer, get_user_lang())
		except Exception:
			return answer

	# functools.wraps is no decoration: the framework reads the signature through __wrapped__ and drops the
	# request's own arguments (cmd, v, lang) that the original takes none of; without it the call fails.
	translations.sopho_branded_translations = True
	return frappe.whitelist(
		allow_guest=original in frappe.guest_methods,
		xss_safe=original in frappe.xss_safe_methods,
		methods=frappe.allowed_http_methods_for_whitelisted_func.get(original),
	)(translations)


def __getattr__(name: str):
	"""This module's override of LMS's translations method (overrides()), built on first use and kept."""
	if name != _TRANSLATIONS_ATTRIBUTE:
		raise AttributeError(name)
	built = served(frappe.get_attr(TRANSLATIONS_METHOD))
	globals()[name] = built
	return built


def _override_problems() -> list[str]:
	"""LMS's translations method served with the replacements (hooks.override_whitelisted_methods),
	guest-callable as LMS's own is, and the page still loading the messages from it (its own
	translations_url, and the framework without an endpoint of its own)."""
	import frappe.translate

	problems = []
	if frappe.override_whitelisted_method(TRANSLATIONS_METHOD) != TRANSLATIONS_OVERRIDE:
		return [
			f"branding: /api/method/{TRANSLATIONS_METHOD} is not overridden by {TRANSLATIONS_OVERRIDE} -- "
			"a person whose language is none of en, ru and ka sees the upstream project's name"
		]
	original = frappe.get_attr(TRANSLATIONS_METHOD)
	if original not in frappe.whitelisted:
		return [f"branding: {TRANSLATIONS_METHOD} is no longer a whitelisted method of LMS -- review how its SPA gets its messages"]
	# Every other URL to LMS's function (a module of LMS that imports it at its top level) is overridden too.
	from sopho_lms import lms_compat, public_access

	try:
		aliases = {
			f"{module}.{name}"
			for (module, name) in lms_compat._static_aliases({tuple(TRANSLATIONS_METHOD.rsplit(".", 1)): "get_translations"})
		}
	except Exception as error:
		aliases = set()
		problems.append(f"branding: LMS's imports of its translations method cannot be read: {error!r}"[:300])
	for url in sorted(aliases):
		if not public_access.in_test_module(url) and frappe.override_whitelisted_method(url) != TRANSLATIONS_OVERRIDE:
			problems.append(f"branding: /api/method/{url} runs LMS's own translations method -- add it to branding.overrides()")
	served_method = frappe.get_attr(TRANSLATIONS_OVERRIDE)
	if not getattr(served_method, "sopho_branded_translations", False):
		problems.append(f"branding: {TRANSLATIONS_OVERRIDE} does not apply the replacements")
	if (
		served_method not in frappe.whitelisted
		or (served_method in frappe.guest_methods) != (original in frappe.guest_methods)
		or (served_method in frappe.xss_safe_methods) != (original in frappe.xss_safe_methods)
		or frappe.allowed_http_methods_for_whitelisted_func.get(served_method)
		!= frappe.allowed_http_methods_for_whitelisted_func.get(original)
	):
		problems.append(f"branding: {TRANSLATIONS_OVERRIDE} is not whitelisted as {TRANSLATIONS_METHOD} is")
	# LMS's page reads its endpoint from the framework when that one has a cached endpoint of its own:
	# the messages would no longer come from the method above.
	if hasattr(frappe.translate, "get_boot_translations"):
		problems.append(
			"branding: the framework has get_boot_translations -- LMS's page loads its messages from there, "
			"not from the overridden method: replace the texts of any language there too"
		)
	# ... and what the page says it loads them from (its own function, as the SPA's page gets it), the
	# query string apart: no other endpoint than the overridden method.
	try:
		url = frappe.get_attr(TRANSLATIONS_URL_FUNCTION)()
	except Exception as error:
		problems.append(
			f"branding: LMS's page's {TRANSLATIONS_URL_FUNCTION} cannot be read ({error!r}) -- review where its SPA gets its messages from"[:300]
		)
	else:
		if not isinstance(url, str) or url.split("?", 1)[0] != f"/api/method/{TRANSLATIONS_METHOD}":
			problems.append(
				f"branding: LMS's page loads its messages from {str(url)[:80]!r}, not from /api/method/{TRANSLATIONS_METHOD} -- "
				"replace the texts of any language there too"
			)
	return problems


def translation_problems() -> list[str]:
	"""What the sites' languages show (the merged translations every app's files make, as LMS's SPA
	and the pages get them): a replaced text shown otherwise than this app's translation says
	(another app's entry won over ours), also under a context (the framework's server-side lookup
	takes `<text>:<context>` first), and a text that does not name the upstream project translated
	into one that does (an upstream translation adding the name)."""
	from frappe.translate import get_all_translations

	problems = []
	for language in LANGUAGES:
		translations = get_all_translations(language) or {}
		own = _own_translations(language)
		for text in BRANDED_TEXTS:
			shown = translations.get(text)
			if not own.get(text) or shown != own[text] or names_project(shown):
				problems.append(f"branding: {text[:60]!r} is shown in {language!r} as {str(shown)[:60]!r} -- the replacement does not apply")
		for key, value in translations.items():
			if not isinstance(key, str) or not names_project(value):
				continue
			text = key.replace("\\n", "\n")
			if not NAME.search(text):
				problems.append(f"branding: {key[:60]!r} is translated in {language!r} as {value[:60]!r}, naming the upstream project")
			elif any(text.startswith(replaced + ":") for replaced in BRANDED_TEXTS):
				problems.append(f"branding: {key[:60]!r} (a replaced text under a context) is shown in {language!r} as {value[:60]!r}")
	return problems
