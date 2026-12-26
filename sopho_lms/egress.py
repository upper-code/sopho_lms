# SPDX-FileCopyrightText: 2026 Egor Surov
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Outgoing calls a company site makes by itself (docs/site-policy.md, "Outgoing calls").

Frappe 16 and LMS 16.6 call out to other services from the server and load other sites' resources
into the browser. What a site does without its owner asking for it is switched off here, by the
means an app has -- never an edit of Frappe's or LMS's files:

- the IP lookup of LMS (`lms.lms.utils.get_country_code`: the visitor's address to ip-api.com, in
  plain HTTP) runs on a sign-up and whenever LMS prices a paid course or batch for someone without
  a country (a guest's catalogue included). LMS calls it from inside its functions, where no hook
  reaches, so the function is replaced in memory by one that finds no country
  (replace_country_lookup: before every request and every background job, in LMS's module and in
  those that bound it by name, or by an import hook as soon as LMS's module is loaded) -- the only
  LMS function sopho_lms replaces; check() says when it no longer can. The
  replacement holds in the whole process: also for another site the worker serves (on a bench of
  company sites every site has sopho_lms), and not before a worker's first request or job of a
  site with sopho_lms, nor in a bench console or `bench execute` (LMS prices nothing there);
- the code runner (`LMS Settings.livecode_url` empty -> LMS posts a learner's code to Frappe's
  falcon.frappe.io): a submission is refused while no runner is set
  (create_programming_exercise_submission, an override of LMS's endpoint);
- the onboarding answers LMS posts to school.frappe.io (`capture_user_persona`): kept on the site
  (an override; the setup page stops asking all the same);
- Frappe's update check (weekly, GitHub's API) and telemetry flag: System Settings
  disable_system_update_notification = 1 and enable_telemetry = 0 (SYSTEM_SETTINGS, set after
  install and after every migrate; Frappe's install turns telemetry on);
- Pulse telemetry, Sentry, Frappe Cloud's billing and AI gateway, the setup wizard's error mails
  run only with a key in the site config or the environment (ABSENT_CONFIG, ABSENT_ENVIRONMENT):
  check() reports one that is set;
- LMS's USD price (`show_usd_equivalent`: an exchange rate from api.frankfurter.app on every price
  shown): an owner may not turn it on (owner_policy.check_lms_settings), check() reports it on, as
  Frappe's push notification relay (SETTINGS_OFF);
- Crowdin's in-context translation script, which Frappe's pages load for the pseudo-language `eo`
  (a link with `?_lang=eo` is enough): the language of a request is never `eo` here
  (keep_crowdin_out, the first before_request hook), nor that of a page rendered before it -- an
  error page of Frappe's rate limit or of an earlier refusal (keep_crowdin_out_of_pages, the
  update_website_context hook) -- and check() reports the language enabled;
- LMS's certificate template loads Google Fonts into wkhtmltopdf on every PDF: LMS Certificate
  prints with sopho_lms's own template (CERTIFICATE_FORMAT, no outside resource) by default, and
  LMS's (LMS_CERTIFICATE_FORMAT) is disabled (apply_switches) -- a link that names it prints with
  the certificate's template (keep_pdf_requests_local); check() reports an enabled certificate
  template that names another host;
- the PDF generator a request names (`pdf_generator`: chrome downloads Chromium onto a bench that
  has none and fetches a print's outside resources from the server, PlutoPrint fetches Google
  Fonts) and the request's print font (a Google Font): taken out of the request of anyone but a
  System Manager (keep_pdf_requests_local, an auth hook), so a print uses its format's or Print Settings'
  generator; Print Settings on PlutoPrint, or on chrome without a Chromium on the bench, is set to
  wkhtmltopdf after install and every migrate (use_local_pdf_generator); check()
  reports either left, and a letter head or an enabled print style that names another host (a request may
  name either: `letterhead`, `style`).

Everything else that calls out does so on an explicit action of the site's owner or of a System
Manager -- a mail account, a payment gateway, Zoom or Google, Unsplash, a webhook, an AI provider
-- or carries the site's own work (mail through the site's SMTP, the Sopho connector): the
table there says which and why, and the host's own egress rules decide. check() also reads
LMS's, Frappe's and Payments' sources for the calls of HTTP, mail and AI clients (call_sites: a
syntactic search, not a proof -- a client reached another way is not seen) and reports a place
that is not in KNOWN_CALL_SITES: an update that adds an outgoing call is seen after migrate and by
the tests.
"""

import ast
import importlib
import importlib.abc
import importlib.util
import os
import pathlib
import re
import sys

import frappe
from frappe import _
from frappe.utils import cint

# Set after install and after every migrate (apply_switches); check() reports a changed value.
SYSTEM_SETTINGS = {
	# frappe.utils.change_log.check_for_update (weekly_long): GitHub's releases and security
	# advisories of every installed app's repository.
	"disable_system_update_notification": 1,
	# Frappe's install sets 1. Pulse (server queue and browser client) and the browser's Sentry
	# also need a key (ABSENT_CONFIG, ABSENT_ENVIRONMENT); off here all the same.
	"enable_telemetry": 0,
}

# Site config keys (the site's or the bench's common config) that make the site call out by itself.
ABSENT_CONFIG = {
	"pulse_api_key": "Pulse telemetry (Frappe's and LMS's events, the browser's client from the Pulse host)",
	"pulse_force_enabled": "Pulse telemetry on whatever System Settings say",
	"fc_communication_secret": "Frappe Cloud billing and site info (frappecloud.com)",
	"ai_keys": "Frappe Cloud's AI gateway for Flow (Grove)",
	"setup_wizard_exception_email": "the setup wizard's tracebacks mailed to this address",
	"error_report_email": "the desk's error reports, mailed by a user to this address",
	"push_relay_server_url": "Frappe's push notification relay",
}
# Site config keys reported by check() but not counted in the readiness card (card_problems): the
# keys Pilot writes for a site to call the bench's own Pilot (a Frappe Cloud v2 site,
# frappe.integrations.frappe_providers.cloud_settings.is_v2_site). With them LMS asks Pilot's billing
# every hour for its day-1 mail (on the bench, not out) and the trial feedback would go to the
# upstream vendor -- refused here whatever the keys (closed_features, replace_trial_feedback). The
# bench's own setting keeps them off its sites (allow_site_to_pilot_communication = false), and it is
# for the operator of such a bench to see that they stay away: a site is not counted unready for them.
REPORTED_CONFIG = {
	"pilot_endpoint": "the bench's Pilot address (with pilot_auth_token: a Frappe Cloud v2 site -- LMS's hourly billing question, the trial feedback's path)",
	"pilot_auth_token": "the site's Pilot token (with pilot_endpoint: a Frappe Cloud v2 site)",
}
# The start of a REPORTED_CONFIG line (card_problems leaves them out).
_REPORTED = "egress (not counted): "
# Environment variables of the bench's processes that do the same.
ABSENT_ENVIRONMENT = {
	"FRAPPE_SENTRY_DSN": "Sentry: every server error and, with telemetry on, the browser's",
}

# Settings that make the site call out when on: check() reports them on (the owner policy keeps an
# owner from turning show_usd_equivalent on; Frappe's are a System Manager's; demo_data_present is
# set by LMS's setup wizard, whoever runs it).
SETTINGS_OFF = {
	("LMS Settings", "show_usd_equivalent"): "an exchange rate from api.frankfurter.app on every price shown",
	("Push Notification Settings", "enable_push_notification_relay"): "Frappe's push notification relay (push_relay_server_url)",
	# LMS's setup wizard hook (create_demo_data) adds a sample course: its lessons embed YouTube, its
	# sample learners have addresses at a real mail domain (ash@ipp.com), which the site's mails then
	# reach. lms.lms.api.clear_demo_data removes it.
	("LMS Settings", "demo_data_present"): "LMS's sample course (YouTube embeds, sample learners at real mail domains)",
}

# LMS Certificate's print formats: LMS's own loads Google Fonts into wkhtmltopdf on every PDF; this
# app's (sopho_lms/sopho_lms/print_format/sopho_certificate) names no other host -- its fonts are the
# bench's (docs/operations.md, "Requirements to the host and its operator": fonts).
CERTIFICATE_DOCTYPE = "LMS Certificate"
CERTIFICATE_FORMAT = "Sopho Certificate"
LMS_CERTIFICATE_FORMAT = "Certificate"

# Frappe's pseudo-language whose pages load Crowdin's in-context translation script
# (templates/base.html, www/desk.html).
CROWDIN_LANGUAGE = "eo"

# The LMS function that looks a visitor's country up by IP (ip-api.com, plain HTTP).
COUNTRY_LOOKUP = ("lms.lms.utils", "get_country_code")
_HOOK = "sopho_lms.egress.before_request"
_JOB_HOOK = "sopho_lms.egress.before_job"
_PAGE_HOOK = "sopho_lms.egress.keep_crowdin_out_of_pages"
_AUTH_HOOK = "sopho_lms.egress.keep_pdf_requests_local"


class NoCodeRunner(frappe.ValidationError):
	pass


# --- The IP lookup -------------------------------------------------------------------------


def no_country_code():
	"""In place of LMS's get_country_code: no country is known (LMS's answer when its lookup fails).
	A price is then worked out without the buyer's country (no USD equivalent, no GST), and a new
	user gets no country -- as on a site whose lookup is out of reach."""
	return None


# The LMS modules that bind get_country_code by name at their top level (`from lms.lms.utils import
# get_country_code`): replaced in each of them too. check() compares the list with LMS's sources.
COUNTRY_LOOKUP_BOUND_IN = ("lms.lms.user",)

_original_country_lookup = None


def replace_country_lookup():
	"""Put no_country_code in place of LMS's get_country_code in its module and in the modules that
	bound it by name (COUNTRY_LOOKUP_BOUND_IN); a module that imports it later binds the
	replacement. Per process -- every site a worker serves (on a bench of company sites, all have
	sopho_lms). Run before every request and job, so cheap: a few lookups, no walk of sys.modules
	and no import of LMS -- while LMS's module is not loaded, an import hook (installed once per
	process) replaces the function as soon as the module has run: a background job is a fresh fork
	of the worker, and most jobs of a site never load LMS."""
	_replace_when_loaded(COUNTRY_LOOKUP[0], _replace_in)


def _replace_when_loaded(name: str, replace):
	"""Run replace(module) on the module now when it is loaded, else as soon as it has run (the
	import hook); never imports it."""
	with _import_lock(name):
		# Under Python's lock of that module, which an import of it holds from finding its loader
		# to running it: an import another thread has begun is done before the look, and one it
		# begins after finds the watch.
		module = sys.modules.get(name)
		if module is None:
			_watch_import(name, replace)
			return
	if getattr(getattr(module, "__spec__", None), "_initializing", False):
		# Another thread is running the module (its loader chosen before the watch, or the watch's
		# own): wait for that import on Python's module lock, then replace.
		try:
			module = importlib.import_module(name)
		except Exception:
			return
	replace(module)


def _import_lock(name: str):
	"""Python's per-module import lock (importlib's own, private: no public API holds it); a no-op
	lock where it is gone -- the _initializing wait above still covers an import under way."""
	try:
		from importlib._bootstrap import _ModuleLockManager

		return _ModuleLockManager(name)
	except Exception:
		import contextlib

		return contextlib.nullcontext()


def _replace_in(module):
	global _original_country_lookup
	current = getattr(module, COUNTRY_LOOKUP[1], None)
	if current is None:
		return
	first = current is not no_country_code
	if first:
		_original_country_lookup = current
		setattr(module, COUNTRY_LOOKUP[1], no_country_code)
	if _original_country_lookup is None:
		return
	# Once per process, when the original is first taken out: every module loaded by then (one
	# that binds the lookup and is not yet in COUNTRY_LOOKUP_BOUND_IN -- check() reports it -- was
	# loaded before this, e.g. by another app's hook). A millisecond or two, not per request.
	# The first look takes every name the original is bound to (`import ... as lookup`), the later
	# ones only LMS's own name in the listed modules.
	names = list(sys.modules) if first else COUNTRY_LOOKUP_BOUND_IN
	for name in names:
		if name == __name__:
			continue  # _original_country_lookup keeps the original, for check()
		bound = sys.modules.get(name)
		if bound is None:
			continue
		try:
			attributes = (
				[attribute for attribute, value in list(vars(bound).items()) if value is _original_country_lookup]
				if first
				else [COUNTRY_LOOKUP[1]] * (getattr(bound, COUNTRY_LOOKUP[1], None) is _original_country_lookup)
			)
			for attribute in attributes:
				setattr(bound, attribute, no_country_code)
		except Exception:
			continue  # a lazy module that refuses the look


class _ReplacingLoader(importlib.abc.Loader):
	"""The loader of a watched module, which runs its replacement once the module has run (a module
	it imports while it runs, and which binds the replaced function, is listed -- for LMS's lookup
	in COUNTRY_LOOKUP_BOUND_IN)."""

	def __init__(self, loader, replace=None):
		self._loader = loader
		self._replace = replace or _replace_in

	def create_module(self, spec):
		return self._loader.create_module(spec)

	def exec_module(self, module):
		self._loader.exec_module(module)
		self._replace(module)

	def __getattr__(self, name):
		# get_source, get_filename, is_package, get_resource_reader, ...
		return getattr(self._loader, name)


class _ImportWatch(importlib.abc.MetaPathFinder):
	"""Finds a watched module (watched: its name -> its replacement) through the other finders, with
	a loader that runs the replacement."""

	def __init__(self):
		self.watched = {}

	def find_spec(self, fullname, path, target=None):
		replace = self.watched.get(fullname)
		if replace is None:
			return None
		for finder in sys.meta_path:
			find = getattr(finder, "find_spec", None)
			if finder is self or isinstance(finder, _ImportWatch) or find is None:
				continue
			spec = find(fullname, path, target)
			if spec is not None:
				if spec.loader is not None and hasattr(spec.loader, "exec_module"):
					spec.loader = _ReplacingLoader(spec.loader, replace)
				return spec
		return None


def _watch_import(name: str, replace):
	watch = next((finder for finder in sys.meta_path if isinstance(finder, _ImportWatch)), None)
	if watch is None:
		watch = _ImportWatch()
		sys.meta_path.insert(0, watch)
	watch.watched[name] = replace


def _country_lookup_problems() -> list[str]:
	"""Puts the replacement in place itself (importing LMS's module) -- in a bench console or `bench
	execute` too -- and then reports where it could not: also a loaded module that still holds the
	original (a walk of sys.modules, only here), and an LMS module that binds the lookup by name and
	is not in COUNTRY_LOOKUP_BOUND_IN."""
	where = ".".join(COUNTRY_LOOKUP)
	try:
		module = importlib.import_module(COUNTRY_LOOKUP[0])
	except Exception as error:
		return [f"egress: {COUNTRY_LOOKUP[0]} cannot be imported ({error!r}): look for LMS's IP lookup anew"]
	replace_country_lookup()
	if getattr(module, COUNTRY_LOOKUP[1], None) is not no_country_code:
		return [f"egress: {where} is gone or not replaced: look for LMS's IP lookup (ip-api.com) anew"]
	problems = []
	from sopho_lms import lms_compat

	bound = {
		module_name
		for (module_name, _name), _key in lms_compat._static_aliases({COUNTRY_LOOKUP: "lookup"}).items()
		if module_name != COUNTRY_LOOKUP[0]
		# LMS's tests are never loaded on a site
		and not module_name.startswith("lms.tests")
		and ".test_" not in f".{module_name}"
	}
	problems += [
		f"egress: {name} binds LMS's IP lookup by name: add it to egress.COUNTRY_LOOKUP_BOUND_IN"
		for name in sorted(bound - set(COUNTRY_LOOKUP_BOUND_IN))
	]
	problems += [
		f"egress: {name} no longer binds LMS's IP lookup: drop it from egress.COUNTRY_LOOKUP_BOUND_IN"
		for name in sorted(set(COUNTRY_LOOKUP_BOUND_IN) - bound)
	]
	if _original_country_lookup is not None:
		for name, loaded in list(sys.modules.items()):
			if name == __name__:
				continue  # _original_country_lookup keeps the original, for check()
			try:
				names = [attribute for attribute, value in list(vars(loaded).items()) if value is _original_country_lookup]
			except Exception:
				continue  # no __dict__, or a lazy module that refuses it
			problems += [f"egress: {name}.{attribute} still runs LMS's IP lookup" for attribute in names]
	return problems


# --- Hooks ---------------------------------------------------------------------------------


def before_request():
	"""The first before_request hook (hooks.py): a refusal of a later hook answers with a page too."""
	keep_crowdin_out()
	replace_country_lookup()
	replace_trial_feedback()


def before_job(**kwargs):
	"""Frappe passes the job's method and kwargs (frappe.call keeps the ones a hook takes)."""
	replace_country_lookup()
	replace_trial_feedback()


# --- The trial feedback ---------------------------------------------------------------------

# The framework's delivery of a trial's feedback to the upstream vendor's sales CRM (crm.frappe.io,
# with the System Manager's name and address and a token Pilot signs): run by the job its endpoint
# queues (send_feedback) and by the hourly retry_pending_feedback (a scheduler job, no endpoint) --
# both call it by its name in its module. The endpoint is refused (closed_features); the function is
# replaced in memory as LMS's IP lookup is, so that a queued or retried feedback is never sent.
TRIAL_FEEDBACK = ("frappe.integrations.frappe_providers.trial_feedback", "deliver")

_original_trial_feedback = None


def no_trial_feedback(feedback=None, *args, **kwargs) -> bool:
	"""In place of the framework's deliver: nothing is sent; False is its answer to a failed send (a
	queued feedback stays queued and is cancelled after a day)."""
	return False


def replace_trial_feedback():
	"""Put no_trial_feedback in place of the framework's deliver, as replace_country_lookup does
	(before every request and job; an import hook while the module is not loaded). A framework
	before 16.68 has no such module: the watch then never fires."""
	_replace_when_loaded(TRIAL_FEEDBACK[0], _replace_trial_feedback_in)


def _replace_trial_feedback_in(module):
	"""The module's own name replaced; when the original is first taken out, also every name a module
	loaded by then bound it to (as LMS's IP lookup: once per process, not per request)."""
	global _original_trial_feedback
	current = getattr(module, TRIAL_FEEDBACK[1], None)
	if current is None or current is no_trial_feedback:
		return
	_original_trial_feedback = current
	setattr(module, TRIAL_FEEDBACK[1], no_trial_feedback)
	for name, bound in list(sys.modules.items()):
		if name == __name__ or bound is None:
			continue  # _original_trial_feedback keeps the original, for check()
		try:
			for attribute, value in list(vars(bound).items()):
				if value is current:
					setattr(bound, attribute, no_trial_feedback)
		except Exception:
			continue  # a lazy module that refuses the look


def _trial_feedback_problems() -> list[str]:
	"""Puts the replacement in place (importing the module) and reports where it could not, and a
	loaded module that still holds the original. Nothing on a framework without the module."""
	if importlib.util.find_spec(TRIAL_FEEDBACK[0]) is None:
		return []
	try:
		module = importlib.import_module(TRIAL_FEEDBACK[0])
	except Exception as error:
		return [f"egress: {TRIAL_FEEDBACK[0]} cannot be imported ({error!r}): look for the trial feedback's delivery anew"]
	replace_trial_feedback()
	if getattr(module, TRIAL_FEEDBACK[1], None) is not no_trial_feedback:
		return [f"egress: {'.'.join(TRIAL_FEEDBACK)} is gone or not replaced: look for the trial feedback's delivery (crm.frappe.io) anew"]
	problems = []
	if _original_trial_feedback is not None:
		for name, loaded in list(sys.modules.items()):
			if name == __name__:
				continue
			try:
				names = [attribute for attribute, value in list(vars(loaded).items()) if value is _original_trial_feedback]
			except Exception:
				continue
			problems += [f"egress: {name}.{attribute} still sends the trial feedback" for attribute in names]
	return problems


def _site_language() -> str:
	language = frappe.get_system_settings("language")
	return language if language and language != CROWDIN_LANGUAGE else "en"


def keep_crowdin_out():
	"""A request whose language came out as Crowdin's pseudo-language (`?_lang=eo`, a user's
	language) is answered in the site's language: Frappe's pages load cdn.crowdin.com's script
	for it. Frappe sets the language before the before_request hooks; the pages read it after."""
	if getattr(frappe.local, "lang", None) == CROWDIN_LANGUAGE:
		frappe.local.lang = _site_language()


def keep_crowdin_out_of_pages(context):
	"""update_website_context: every page rendered from a template (base.html, desk.html), an error
	page included -- also one answered before the before_request hooks of the apps ran (Frappe's
	rate limit) or by a refusal among them -- is in the site's language, not in Crowdin's."""
	try:
		keep_crowdin_out()
		language = getattr(frappe.local, "lang", None) or "en"
	except Exception:
		language = "en"  # an error page while the settings cannot be read: never fail it
	if not isinstance(context, dict):
		return
	boot = context.get("boot")
	if isinstance(boot, dict) and boot.get("lang") == CROWDIN_LANGUAGE:
		boot["lang"] = language
	if context.get("lang") == CROWDIN_LANGUAGE:
		context["lang"] = language


# What a request may not choose for a print unless a System Manager makes it: the PDF generator
# (frappe.get_print and printview read it from frappe.local.form_dict, whatever the endpoint), and
# the print font of `settings` (a Google Font, which chrome and PlutoPrint fetch from the server).
PDF_REQUEST_FIELD = "pdf_generator"
# The PDF generator Print Settings gets when its own would fetch from outside (use_local_pdf_generator):
# the bench's wkhtmltopdf.
LOCAL_PDF_GENERATOR = "wkhtmltopdf"
PRINT_SETTINGS_FIELD = ("settings", "print_font")


def keep_pdf_requests_local():
	"""Take the PDF generator and the print font out of the request (see PDF_REQUEST_FIELD) of
	anyone but a System Manager: a guest's certificate, or any user's print, is made by the
	generator its format or Print Settings names, with the format's fonts. An auth hook (hooks.py):
	Frappe runs those after an API key's or a token's sign-in, which follow the before_request hooks."""
	form = getattr(frappe.local, "form_dict", None)
	if not form:
		return
	_certificate_format_of_old_links(form)
	settings_key, font = PRINT_SETTINGS_FIELD
	settings = form.get(settings_key)
	parsed = None
	if settings:
		try:
			parsed = frappe.parse_json(settings)
		except Exception:
			parsed = None
	has_font = isinstance(parsed, dict) and font in parsed
	if PDF_REQUEST_FIELD not in form and not has_font:
		return
	if "System Manager" in frappe.get_roles():
		return
	form.pop(PDF_REQUEST_FIELD, None)
	if has_font:
		parsed = {key: value for key, value in parsed.items() if key != font}
		form[settings_key] = parsed if isinstance(settings, dict) else frappe.as_json(parsed)


def _certificate_format_of_old_links(form):
	"""A certificate's link that names LMS's template (`format=Certificate`: LMS's mail of a
	certificate issued before use_own_certificate moved it -- the mail carries the template of the
	day) prints with the certificate's template now, or CERTIFICATE_FORMAT: LMS's is disabled, and
	Frappe would answer the link "not found". For everyone -- a System Manager's too: the disabled
	format prints for nobody (re-enabled, check() reports it)."""
	if form.get("doctype") != CERTIFICATE_DOCTYPE or form.get("format") != LMS_CERTIFICATE_FORMAT:
		return
	name = form.get("name")
	template = frappe.db.get_value(CERTIFICATE_DOCTYPE, name, "template") if isinstance(name, str) and name else None
	form["format"] = template if template and template != LMS_CERTIFICATE_FORMAT else CERTIFICATE_FORMAT


# --- Overrides of LMS's endpoints ----------------------------------------------------------


@frappe.whitelist(methods=["POST"])
def capture_user_persona(responses: str):
	"""LMS's setup page sends the owner's onboarding answers to school.frappe.io: kept here -- only
	the mark that they were given is stored, as LMS stores it, so the page stops asking."""
	frappe.only_for("System Manager")
	frappe.db.set_single_value("LMS Settings", "persona_captured", True)
	frappe.clear_cache(doctype="LMS Settings")
	return {"message": {}}


@frappe.whitelist(methods=["POST"])
def create_programming_exercise_submission(exercise: str, submission: str, code: str):
	"""LMS's endpoint, refused while no code runner is set: LMS would post the learner's code to
	Frappe's falcon.frappe.io (lms.lms.code_runner.DEFAULT_RUNNER_URL). A System Manager sets
	LMS Settings.livecode_url to the site's runner."""
	from sopho_lms import lms_compat, owner_policy

	# Before LMS's own checks (the user, the exercise): a guest learns only that no runner is set,
	# which get_lms_settings (a guest's method) answers anyway with livecode_url itself.
	url = (frappe.db.get_single_value("LMS Settings", "livecode_url") or "").strip()
	# An http one from before the owner policy (stored_problems reports it) is refused as well.
	if not url or not owner_policy._https_url(url):
		frappe.throw(_("Programming exercises are not available on this site: no code runner is set."), NoCodeRunner)

	return lms_compat.get("create_programming_exercise_submission")(exercise, submission, code)


# --- Switches ------------------------------------------------------------------------------


def apply_switches():
	"""after_install and after_migrate: SYSTEM_SETTINGS, written past System Settings' hooks (as
	Frappe's own setup does) and only when they differ; and Crowdin's pseudo-language disabled.
	Print Settings' PDF generator is a step of its own (use_local_pdf_generator), as the
	certificate's template (use_own_certificate), so that a fault there never takes these back."""
	changed = False
	meta = frappe.get_meta("System Settings")
	for field, value in SYSTEM_SETTINGS.items():
		# A field Frappe no longer has is left alone (a stray row in tabSingles reads as "set"):
		# check() reports it gone.
		if meta.has_field(field) and cint(frappe.db.get_single_value("System Settings", field)) != value:
			frappe.db.set_single_value("System Settings", field, value)
			changed = True
	if changed:
		frappe.clear_cache(doctype="System Settings")
	if frappe.db.get_value("Language", CROWDIN_LANGUAGE, "enabled"):
		frappe.db.set_value("Language", CROWDIN_LANGUAGE, "enabled", 0)
		frappe.clear_cache(doctype="Language")


def use_local_pdf_generator():
	"""Print Settings' PDF generator (a print whose format names none gets it) on one that needs
	nothing from outside: PlutoPrint (it fetches Google Fonts) and chrome on a bench without Chromium
	(the first print would download it; a bench whose Chromium cannot be told counts as one without)
	become wkhtmltopdf. chrome on a bench with Chromium is kept, as is wkhtmltopdf and an empty
	value (Frappe reads it as wkhtmltopdf). After install and every migrate (install.after_migrate,
	a step of its own after apply_switches); the value read with a lock, so that a System Manager's
	choice saved meanwhile is decided on, not overwritten."""
	generator = frappe.db.get_single_value("Print Settings", "pdf_generator", cache=False, for_update=True)
	if generator == "chrome":
		try:
			on_bench = _chromium_on_bench()
		except Exception:
			# Not told is not there: check() then sees wkhtmltopdf, nothing to download.
			on_bench = False
		if on_bench:
			return
	elif generator != "PlutoPrint":
		return
	frappe.db.set_single_value("Print Settings", "pdf_generator", LOCAL_PDF_GENERATOR)
	frappe.clear_cache(doctype="Print Settings")


def _default_certificate_setter() -> str | None:
	return frappe.db.get_value(
		"Property Setter", {"doc_type": CERTIFICATE_DOCTYPE, "property": "default_print_format"}, "name"
	)


def use_own_certificate():
	"""LMS Certificate prints with CERTIFICATE_FORMAT: the default print format (LMS's Property
	Setter, which LMS gives every new certificate as its template) when it is LMS's own or unset --
	another one a System Manager chose stays, and check() reports it if it names another host --,
	certificates that name LMS's template moved to this one, and LMS's template disabled (a request
	can name it: `format=Certificate`). Written past the documents' hooks, as LMS's install writes
	them; nothing when the format is not there (check() reports it)."""
	if not frappe.db.exists("Print Format", CERTIFICATE_FORMAT):
		return
	setter = _default_certificate_setter()
	if not setter:
		frappe.make_property_setter(
			{
				"doctype": CERTIFICATE_DOCTYPE,
				"doctype_or_field": "DocType",
				"property": "default_print_format",
				"value": CERTIFICATE_FORMAT,
				"property_type": "Data",
			},
			validate_fields_for_doctype=False,
		)
	elif frappe.db.get_value("Property Setter", setter, "value") in (LMS_CERTIFICATE_FORMAT, "", None):
		frappe.db.set_value("Property Setter", setter, "value", CERTIFICATE_FORMAT)
	if frappe.db.exists(CERTIFICATE_DOCTYPE, {"template": LMS_CERTIFICATE_FORMAT}):
		frappe.db.set_value(
			CERTIFICATE_DOCTYPE,
			{"template": LMS_CERTIFICATE_FORMAT},
			"template",
			CERTIFICATE_FORMAT,
			update_modified=False,
		)
	if frappe.db.get_value("Print Format", LMS_CERTIFICATE_FORMAT, "disabled") == 0:
		frappe.db.set_value("Print Format", LMS_CERTIFICATE_FORMAT, "disabled", 1)
		frappe.clear_cache(doctype="Print Format")
	frappe.clear_cache(doctype=CERTIFICATE_DOCTYPE)


# An address of another host in a print format's template or style (a link, an @import, url()):
# with `//` (any scheme's case, or none), or a scheme without it (`https:host`, `https:/host`).
_ADDRESS = re.compile(r"""(?i)(?:(?:https?:)?//|https?:/?)(\[[0-9a-f:.]+\]|[^\s"'()<>/\\{}]+)""")


_DIVISION = re.compile(r"(?<=[\w)\]])//")
# Inside a Jinja expression or statement the operand may stand apart (`{{ n //10 }}`).
_JINJA = re.compile(r"\{[{%].*?[%}]\}", re.S)
_SPACED_DIVISION = re.compile(r"([\w)\]])\s+//")


def _outside_hosts(text: str) -> list[str]:
	"""The hosts other than the site's own that addresses in the text name (a name, an IPv4 or IPv6
	address, any case of the scheme, protocol-relative, a scheme without `//`, `\\` for `/` as
	browsers read it, HTML's character references). A heuristic: an address put together by Jinja
	from a variable, percent-encoded or in CSS escapes (`\\2f\\2f`) is not seen."""
	import html
	from urllib.parse import urlsplit

	own = urlsplit(frappe.utils.get_url()).hostname
	hosts = set()
	text = html.unescape(text).replace("\\", "/")
	# Jinja's integer division (`{{ n//10 }}`, `{{ (a)//2 }}`) is no address: a `//` right after a
	# name, a number or a closing bracket is dropped first (an address follows a quote, `=`, `(`,
	# `:` or a space -- `http://16843009/` is one).
	text = _JINJA.sub(lambda block: _SPACED_DIVISION.sub(r"\1 ", block.group(0)), text)
	for netloc in _ADDRESS.findall(_DIVISION.sub(" ", text)):
		try:
			host = urlsplit(f"//{netloc}").hostname
		except ValueError:
			continue
		if host and host != own and any(ch.isalnum() for ch in host):
			hosts.add(host)
	return sorted(hosts)


def _certificate_problems() -> list[str]:
	"""The certificate's template: CERTIFICATE_FORMAT there; the default LMS's own, unset or a
	format that is missing or disabled (another one a System Manager chose, or Standard, is judged
	by what it names); and no enabled template of LMS Certificate that names another host
	(wkhtmltopdf and chrome fetch it on every PDF). A disabled one is refused at print time."""
	problems = []
	if not frappe.db.exists("Print Format", CERTIFICATE_FORMAT):
		problems.append(f"egress: the print format {CERTIFICATE_FORMAT} is missing -- certificates print with LMS's (Google Fonts)")
	setter = _default_certificate_setter()
	default = frappe.db.get_value("Property Setter", setter, "value") if setter else None
	chosen = (
		frappe.db.get_value("Print Format", default, ["doc_type", "disabled"], as_dict=True)
		if default and default != "Standard"
		else None
	)
	if default in (None, "", LMS_CERTIFICATE_FORMAT) or (
		default != "Standard" and (not chosen or chosen.disabled or chosen.doc_type != CERTIFICATE_DOCTYPE)
	):
		problems.append(f"egress: LMS Certificate's default print format is {default!r}, not {CERTIFICATE_FORMAT!r}")
	for row in frappe.get_all(
		"Print Format",
		filters={"doc_type": CERTIFICATE_DOCTYPE, "disabled": 0},
		fields=["name", "html", "css", "format_data"],
	):
		hosts = _outside_hosts("\n".join(row.get(field) or "" for field in ("html", "css", "format_data")))
		if hosts:
			problems.append(
				f"egress: the certificate template {row.name} names another host, which a PDF may load: {', '.join(hosts)}"
			)
		problems += _generator_problems(f"the certificate template {row.name}", frappe.get_cached_doc("Print Format", row.name))
	return problems


def _letter_head_problems() -> list[str]:
	"""Letter heads and enabled print styles that name another host: a request names either for a
	print (`letterhead`, `style` of download_pdf and printview -- a guest's certificate too), and
	Frappe takes a letter head even when it is disabled. Both are a System Manager's documents."""
	problems = []
	for doctype, filters, fields in (
		("Letter Head", None, ("content", "footer", "header_script", "footer_script", "custom_css", "image", "footer_image")),
		("Print Style", {"disabled": 0}, ("css",)),
	):
		for row in frappe.get_all(doctype, filters=filters, fields=["name", *fields]):
			hosts = _outside_hosts("\n".join(row.get(field) or "" for field in fields))
			if hosts:
				problems.append(f"egress: the {doctype} {row.name} names another host, which a print may load: {', '.join(hosts)}")
	return problems


def _generator_problems(what: str, print_format=None) -> list[str]:
	"""The PDF generator a print with this format (None: one that names none) gets, as Frappe
	resolves it (frappe.utils.print_utils.resolve_pdf_generator: the builder's choice, the format's,
	Print Settings'): PlutoPrint fetches Google Fonts (Inter), chrome downloads Chromium onto a bench
	that has none (find_or_download_chromium_executable)."""
	try:
		from frappe.utils.print_utils import resolve_pdf_generator

		generator = resolve_pdf_generator(print_format)
		if generator == "PlutoPrint":
			return [f"egress: {what} prints with PlutoPrint -- it fetches Google Fonts (Inter) for a print"]
		if generator == "chrome" and not _chromium_on_bench():
			return [
				f"egress: {what} prints with chrome and the bench has no Chromium (chromium_path in the "
				"bench's config, or `bench setup-chrome`): the first print would download it"
			]
	except Exception as error:
		return [f"egress: cannot tell which PDF generator {what} gets ({error!r}): look at _generator_problems anew"]
	return []


def _print_problems() -> list[str]:
	"""Print Settings' PDF generator, the one a print gets when its format names none: chrome
	downloads Chromium onto a bench that has none (frappe.utils.print_utils.find_or_download_chromium_executable),
	PlutoPrint fetches Google Fonts (Inter) into the site."""
	# Empty: wkhtmltopdf, as frappe.utils.print_utils.resolve_pdf_generator reads it.
	generator = frappe.db.get_single_value("Print Settings", "pdf_generator") or "wkhtmltopdf"
	if generator == "PlutoPrint":
		return ["egress: Print Settings.pdf_generator is PlutoPrint -- it fetches Google Fonts (Inter) for a print"]
	try:
		on_bench = generator != "chrome" or _chromium_on_bench()
	except Exception as error:
		return [f"egress: cannot tell whether the bench has Chromium ({error!r}): look at _chromium_on_bench anew"]
	if not on_bench:
		return [
			"egress: Print Settings.pdf_generator is chrome and the bench has no Chromium "
			"(chromium_path in the bench's config, or `bench setup-chrome`): the first print would download it"
		]
	return []


def _chromium_on_bench() -> bool:
	import platform
	import shutil

	from frappe.utils.print_utils import EXECUTABLE_PATHS

	if shutil.which(frappe.get_common_site_config().get("chromium_path", "") or ""):
		return True
	executable = EXECUTABLE_PATHS.get(platform.system().lower())
	return bool(executable) and pathlib.Path(frappe.utils.get_bench_path(), "chromium", *executable).exists()


def check() -> list[str]:
	"""What would let the site call out by itself (after every migrate, and in the tests): a
	switch of SYSTEM_SETTINGS changed, a key of ABSENT_CONFIG or ABSENT_ENVIRONMENT set, a
	setting of SETTINGS_OFF on (or gone), Crowdin's pseudo-language enabled, LMS's IP lookup not
	replaced (or the hooks that replace it gone), and a place in LMS's, Frappe's or Payments'
	sources that opens a connection and is not in KNOWN_CALL_SITES -- or one listed there that is
	gone; and the overrides of create_programming_exercise_submission and capture_user_persona
	(OVERRIDES: every URL to LMS's originals overridden, the signatures -- lms_compat's check, also
	run there)."""
	problems = []
	meta = frappe.get_meta("System Settings")
	for field, value in SYSTEM_SETTINGS.items():
		if not meta.has_field(field):
			problems.append(f"egress: System Settings.{field} is gone -- look for the switch anew")
		elif cint(frappe.db.get_single_value("System Settings", field)) != value:
			problems.append(f"egress: System Settings.{field} is not {value}")
	for key, what in ABSENT_CONFIG.items():
		if frappe.conf.get(key):
			problems.append(f"egress: site config {key} is set -- {what}")
	for key, what in REPORTED_CONFIG.items():
		if frappe.conf.get(key):
			problems.append(f"{_REPORTED}site config {key} is set -- {what}")
	for key, what in ABSENT_ENVIRONMENT.items():
		if os.environ.get(key):
			problems.append(f"egress: environment {key} is set -- {what}")
	for (doctype, field), what in SETTINGS_OFF.items():
		if not frappe.db.exists("DocType", doctype) or not frappe.get_meta(doctype).has_field(field):
			problems.append(f"egress: {doctype}.{field} is gone -- look for the switch of {what} anew")
		elif frappe.db.get_single_value(doctype, field):
			problems.append(f"egress: {doctype}.{field} is on -- {what}")
	if frappe.db.get_value("Language", CROWDIN_LANGUAGE, "enabled"):
		problems.append(f"egress: Language {CROWDIN_LANGUAGE} is enabled -- Crowdin's script on every page")
	for hook, path, what in (
		("before_request", _HOOK, "LMS's IP lookup is not replaced, a request may be in Crowdin's language"),
		("before_job", _JOB_HOOK, "LMS's IP lookup is not replaced in jobs"),
		("auth_hooks", _AUTH_HOOK, "a request may choose a PDF generator and a print font"),
		("update_website_context", _PAGE_HOOK, "a page may load Crowdin's script"),
	):
		if path not in (frappe.get_hooks(hook) or []):
			problems.append(f"egress: the {hook} hook {path} is gone -- {what}")
	own = [path for path in frappe.get_hooks("before_request") or [] if path.startswith("sopho_lms.")]
	if own and own[0] != _HOOK:
		problems.append(f"egress: {_HOOK} is not sopho_lms's first before_request hook -- a refusal before it answers in Crowdin's language")
	problems += _country_lookup_problems()
	problems += _trial_feedback_problems()
	problems += _override_problems()
	problems += _caller_problems()
	problems += _certificate_problems()
	problems += _letter_head_problems()
	problems += _print_problems()
	problems += _app_problems()
	problems += _call_site_problems()
	from sopho_lms import closed_features

	problems += closed_features.check()
	return problems


def card_problems() -> list[str]:
	"""check() without the lines of REPORTED_CONFIG: what the readiness card counts (egressProblems)."""
	return [problem for problem in check() if not problem.startswith(_REPORTED)]


# Installed apps whose sources are not read here, and why. A connector (an app declaring a
# connector interface, connector.declares_interface) is not read either: its calls (the platform's
# endpoints) are its work, reviewed in its own repository.
APPS_NOT_SCANNED = {
	"sopho_lms": "this app: it calls out nowhere (its tests run under the network guard)",
}


def _app_problems() -> list[str]:
	"""An installed app whose sources nobody reviewed for outgoing calls (neither KNOWN_CALL_SITES
	nor APPS_NOT_SCANNED, nor a connector): hrms, wiki, insights... would call out on their own."""
	from sopho_lms import connector

	is_connector = connector.declares_interface

	return [
		f"egress: the installed app {app} is not reviewed for outgoing calls (egress.KNOWN_CALL_SITES, APPS_NOT_SCANNED)"
		for app in frappe.get_installed_apps()
		if app not in KNOWN_CALL_SITES and app not in APPS_NOT_SCANNED and not is_connector(app)
	]


# Functions whose call goes out only because of what their callers check first, and so the only
# functions that may call each (by the name's last part): a new caller would call out past that
# check. LMS's code runner -- run_once posts a learner's code; only the endpoint that is overridden
# (create_programming_exercise_submission: refused without a runner) reaches it -- and LMS's
# exchange rate, which only check_multicurrency asks for, with show_usd_equivalent on.
CALLERS = {
	"run_once": {"lms.lms.code_runner:run_test_cases"},
	"run_test_cases": {"lms.lms.api:run_submitted_code"},
	"run_submitted_code": {"lms.lms.api:make_new_exercise_submission", "lms.lms.api:update_exercise_submission"},
	"make_new_exercise_submission": {"lms.lms.api:create_programming_exercise_submission"},
	"update_exercise_submission": {"lms.lms.api:create_programming_exercise_submission"},
	"get_current_exchange_rate": {"lms.lms.utils:check_multicurrency"},
}


def _caller_problems() -> list[str]:
	"""A function of LMS that calls one of CALLERS' functions and is not listed there (it would
	reach the code runner past the override, or the exchange rate past show_usd_equivalent), a
	listed caller that no longer calls it, and one of CALLERS' functions that is an endpoint itself
	(decorated with frappe.whitelist: a request reaches it past every caller's check)."""
	problems = []
	references = _references("lms", set(CALLERS))
	problems += [
		f"egress: {site} is an endpoint (frappe.whitelist) -- a request reaches it past the check its callers make (egress.CALLERS)"
		for site, names in sorted(references.items())
		if _WHITELISTED in names
	]
	for callee, expected in CALLERS.items():
		found = {site for site, names in references.items() if any(n.rsplit(".", 1)[-1] == callee for n in names)}
		problems += [
			f"egress: {site} calls LMS's {callee} -- past the check its listed callers make (egress.CALLERS)"
			for site in sorted(found - expected)
		]
		problems += [
			f"egress: {site} no longer calls LMS's {callee}: review egress.CALLERS" for site in sorted(expected - found)
		]
	return problems


# The overrides of LMS's endpoints that would call out (lms_compat.OVERRIDDEN keys).
OVERRIDES = ("create_programming_exercise_submission", "capture_user_persona")


def _override_problems() -> list[str]:
	"""lms_compat's check of these overrides (every URL to the original overridden, the signatures),
	so that the readiness card (factory.info) counts a URL left to LMS's original as well."""
	from sopho_lms import lms_compat

	return [f"egress: {problem}" for problem in lms_compat._check_overrides(OVERRIDES)]


# --- Where Frappe, LMS and Payments open connections ---------------------------------------

# What opens a connection to another host, by its dotted name after the file's imports are
# resolved (`from requests import get` is requests.get): a reference counts, a call or not
# (`SMTP = smtplib.SMTP_SSL if ... else smtplib.SMTP`).
_CONNECTING = {
	"requests.get", "requests.post", "requests.put", "requests.patch", "requests.delete", "requests.head",
	"requests.options", "requests.request", "requests.Session", "requests.session",
	"requests.api.request", "requests.sessions.Session",
	"urllib.request.urlopen", "urllib.request.urlretrieve", "urllib.request.build_opener",
	"http.client.HTTPConnection", "http.client.HTTPSConnection",
	"httpx.get", "httpx.post", "httpx.put", "httpx.patch", "httpx.delete", "httpx.request", "httpx.stream",
	"httpx.Client", "httpx.AsyncClient",
	"aiohttp.ClientSession", "aiohttp.request",
	"smtplib.SMTP", "smtplib.SMTP_SSL", "imaplib.IMAP4", "imaplib.IMAP4_SSL", "poplib.POP3", "poplib.POP3_SSL",
	"socket.create_connection",
	"litellm.completion", "litellm.acompletion", "litellm.embedding", "litellm.aembedding",
}
# Libraries every call of which talks to a service (SDKs, OAuth clients): a call into them counts.
_CONNECTING_LIBRARIES = {
	"rauth", "requests_oauthlib", "oauthlib", "boto3", "botocore", "googleapiclient", "google_auth_oauthlib",
	"ldap3", "stripe", "razorpay", "braintree", "zeep", "paypalrestsdk", "twilio", "openai", "anthropic",
	"urllib3", "dropbox", "minio", "paramiko", "slack_sdk", "sendgrid", "pycurl", "websocket", "websockets",
	# Flow's harness (the framework 16.68: its model and embedding calls, which litellm made before);
	# its own sources are read as well (KNOWN_CALL_SITES["flow_harness"]).
	"flow_harness",
}
# Frappe's own helpers that connect, by their last name (wherever they are imported from).
_CONNECTING_HELPERS = {
	"make_request", "make_get_request", "make_post_request", "make_put_request", "make_patch_request",
	"make_delete_request", "get_request_session", "get_safe_request_session", "FrappeClient", "FrappeOAuth2Client",
}

# app -> "module:function" (the function, or Class.method, around the call) -> (how many connecting
# references it holds, why it may call out). Generated from the sources (call_sites) and reviewed:
# docs/site-policy.md, "Outgoing calls". A changed count -- one more call in a known function -- is reported too.
_ZOOM = "Zoom, for the live classes of an account the owner sets up (LMS Zoom Settings)"
_GOOGLE = "Google (OAuth, Calendar, Meet): Google Settings by a System Manager, then the accounts users connect"
_SYSTEM_MANAGER = "a System Manager's configuration (never the owner's)"
_GATEWAY = "a payment gateway a System Manager configures"
_COMMAND_LINE = "a bench command, not the site"
_HELPER = "a helper: its callers are listed"
_PRINT = "a print of a document a user may print (a guest: a published certificate)"
_MAIL = "the site's mail: the account the site's operator or a System Manager sets up"
_FLOW = "Flow's AI providers, a System Manager's -- Flow is closed on these sites (closed_features)"
_HARNESS = (
	"Flow's harness: the flow_server process, which a bench of company sites does not run, and Flow's calls into it "
	"-- Flow is closed on these sites (closed_features)"
)
KNOWN_CALL_SITES: dict[str, dict[str, tuple[int, str]]] = {
	"lms": {
		"lms.lms.api:capture_user_persona": (1, "off: overridden (capture_user_persona keeps the answers on the site)"),
		"lms.lms.api:request_google_access_token": (1, _GOOGLE),
		"lms.lms.api:revoke_google_token": (1, _GOOGLE),
		"lms.lms.api:save_calendar_tokens": (1, _GOOGLE),
		"lms.lms.code_runner:run_once": (1, "LMS Settings.livecode_url (a System Manager's); off while it is empty"),
		"lms.lms.doctype.lms_batch.lms_batch:authenticate": (1, _ZOOM),
		"lms.lms.doctype.lms_batch.lms_batch:create_live_class": (1, _ZOOM),
		"lms.lms.doctype.lms_batch.lms_batch:delete_zoom_meeting": (1, _ZOOM),
		"lms.lms.doctype.lms_live_class.lms_live_class:get_attendance": (1, _ZOOM),
		"lms.lms.utils:get_country_code": (1, "off: replaced in memory (replace_country_lookup)"),
		"lms.lms.utils:get_current_exchange_rate": (1, "only with LMS Settings.show_usd_equivalent on (SETTINGS_OFF)"),
		"lms.unsplash:make_unsplash_request": (1, "Unsplash, with the key the owner sets (LMS Settings.unsplash_access_key)"),
	},
	"payments": {
		"payments.payment_gateways.doctype.braintree_settings.braintree_settings:BraintreeSettings.configure_braintree": (1, _GATEWAY),
		"payments.payment_gateways.doctype.braintree_settings.braintree_settings:BraintreeSettings.create_charge_on_braintree": (1, _GATEWAY),
		"payments.payment_gateways.doctype.braintree_settings.braintree_settings:get_client_token": (1, _GATEWAY),
		"payments.payment_gateways.doctype.mpesa_settings.mpesa_connector:MpesaConnector.authenticate": (1, _GATEWAY),
		"payments.payment_gateways.doctype.mpesa_settings.mpesa_connector:MpesaConnector.get_balance": (1, _GATEWAY),
		"payments.payment_gateways.doctype.mpesa_settings.mpesa_connector:MpesaConnector.stk_push": (1, _GATEWAY),
		"payments.payment_gateways.doctype.paymob_settings.paymob_settings:PaymobSettings.create_order": (1, _GATEWAY),
		"payments.payment_gateways.doctype.paymob_settings.paymob_settings:PaymobSettings.get_payment_url": (1, _GATEWAY),
		"payments.payment_gateways.doctype.paypal_settings.paypal_settings:PayPalSettings.execute_set_express_checkout": (1, _GATEWAY),
		"payments.payment_gateways.doctype.paypal_settings.paypal_settings:PayPalSettings.validate_paypal_credentails": (1, _GATEWAY),
		"payments.payment_gateways.doctype.paypal_settings.paypal_settings:confirm_payment": (1, _GATEWAY),
		"payments.payment_gateways.doctype.paypal_settings.paypal_settings:create_recurring_profile": (1, _GATEWAY),
		"payments.payment_gateways.doctype.paypal_settings.paypal_settings:get_express_checkout_details": (1, _GATEWAY),
		"payments.payment_gateways.doctype.paypal_settings.paypal_settings:manage_recurring_payment_profile_status": (1, _GATEWAY),
		"payments.payment_gateways.doctype.paypal_settings.paypal_settings:validate_ipn_request": (1, _GATEWAY),
		"payments.payment_gateways.doctype.paytm_settings.paytm_settings:verify_transaction_status": (1, _GATEWAY),
		"payments.payment_gateways.doctype.razorpay_settings.razorpay_settings:RazorpaySettings.authorize_payment": (1, _GATEWAY),
		"payments.payment_gateways.doctype.razorpay_settings.razorpay_settings:RazorpaySettings.cancel_subscription": (1, _GATEWAY),
		"payments.payment_gateways.doctype.razorpay_settings.razorpay_settings:RazorpaySettings.create_order": (1, _GATEWAY),
		"payments.payment_gateways.doctype.razorpay_settings.razorpay_settings:RazorpaySettings.init_client": (1, _GATEWAY),
		"payments.payment_gateways.doctype.razorpay_settings.razorpay_settings:RazorpaySettings.setup_addon": (1, _GATEWAY),
		"payments.payment_gateways.doctype.razorpay_settings.razorpay_settings:RazorpaySettings.setup_subscription": (1, _GATEWAY),
		"payments.payment_gateways.doctype.razorpay_settings.razorpay_settings:RazorpaySettings.validate_razorpay_credentails": (1, _GATEWAY),
		"payments.payment_gateways.doctype.razorpay_settings.razorpay_settings:capture_payment": (2, _GATEWAY),
		"payments.payment_gateways.doctype.razorpay_settings.razorpay_settings:validate_payment_callback": (1, _GATEWAY),
		"payments.payment_gateways.doctype.stripe_settings.stripe_settings:StripeSettings.create_charge_on_stripe": (1, _GATEWAY),
		"payments.payment_gateways.doctype.stripe_settings.stripe_settings:StripeSettings.create_request": (1, _GATEWAY),
		"payments.payment_gateways.doctype.stripe_settings.stripe_settings:StripeSettings.validate_stripe_credentails": (1, _GATEWAY),
		"payments.payment_gateways.paymob.connection:AcceptConnection.__init__": (1, _GATEWAY),
		"payments.payment_gateways.stripe_integration:create_stripe_subscription": (1, _GATEWAY),
		"payments.payment_gateways.stripe_integration:create_subscription_on_stripe": (2, _GATEWAY),
	},
	"frappe": {
		"frappe.automation_engine.actions.core:_send_guarded_request": (1, _SYSTEM_MANAGER + ": an automation's webhook action"),
		"frappe.bundler:download_file": (1, _COMMAND_LINE),
		"frappe.bundler:get_assets_link": (1, _COMMAND_LINE),
		"frappe.core.doctype.file.utils:get_web_image": (1, "a thumbnail of a File attached by its URL, on a signed-in user's request (File.make_thumbnail; Frappe refuses private addresses)"),
		"frappe.core.doctype.sms_settings.sms_settings:send_request": (2, _SYSTEM_MANAGER),
		"frappe.email.doctype.email_account.email_account:EmailAccount.check_email_server_connection": (1, _MAIL),
		"frappe.email.doctype.email_domain.email_domain:EmailDomain.validate_incoming_server_conn": (4, _MAIL),
		"frappe.email.doctype.email_domain.email_domain:EmailDomain.validate_outgoing_server_conn": (2, _MAIL),
		"frappe.email.frappemail:FrappeMail.get_client": (2, _SYSTEM_MANAGER + ": a Frappe Mail account"),
		"frappe.email.oauth:Oauth.__init__": (3, _MAIL),
		"frappe.email.oauth:Oauth.connect": (2, _MAIL),
		"frappe.email.receive:EmailServer.connect_imap": (2, _MAIL),
		"frappe.email.receive:EmailServer.connect_pop": (2, _MAIL),
		"frappe.email.receive:EmailServer.logout": (1, _MAIL),
		"frappe.email.receive:EmailServer.retrieve_message": (1, _MAIL),
		"frappe.email.smtp:SMTPServer.session": (2, _MAIL),
		"frappe.flow.api.setup:_ask_with_key": (1, _FLOW),
		"frappe.flow.api.setup:_azure_refusal": (2, _FLOW),
		"frappe.flow.api.setup:_ollama_models": (1, _FLOW),
		"frappe.flow.api.setup:add_model": (1, _FLOW),
		"frappe.flow.api.setup:add_site_provider": (1, _FLOW + "; the upstream cloud's gateway, only with ai_keys (ABSENT_CONFIG)"),
		"frappe.flow.api.setup:connect": (1, _FLOW),
		"frappe.flow.daemon.client:DaemonClient.__init__": (1, "the bench's own Flow server (a Unix socket; a bench of company sites runs none) -- " + _FLOW),
		"frappe.flow.doctype.flow_model.flow_model:_detect_context_window": (1, _FLOW),
		"frappe.flow.doctype.flow_model.flow_model:_grove_models": (2, _FLOW + "; the upstream cloud's gateway, only with ai_keys (ABSENT_CONFIG)"),
		"frappe.flow.doctype.flow_model.flow_model:_live_models": (1, _FLOW),
		"frappe.flow.doctype.flow_model.flow_model:get_provider_models": (1, _FLOW),
		"frappe.flow.doctype.flow_provider.flow_provider:FlowProvider._validate_custom": (1, _FLOW),
		"frappe.flow.doctype.flow_session_attachment.flow_session_attachment:_model_sees_images": (1, _FLOW),
		"frappe.flow.doctype.flow_skill.flow_skill:skill_file": (1, _FLOW),
		"frappe.flow.doctype.flow_skill.flow_skill:sync_skills": (2, _FLOW),
		"frappe.flow.knowledge.embedder:_embed_batch": (1, _FLOW),
		"frappe.flow.knowledge.extract:_extract_url_source": (1, "a URL source of Flow's knowledge base -- " + _FLOW),
		"frappe.flow.lib.model:_send_ping": (2, _FLOW),
		"frappe.flow.lib.model:builtin_providers": (1, _FLOW),
		"frappe.flow.lib.model:ping_model": (3, _FLOW),
		"frappe.flow.lib.tool:Tool.__post_init__": (1, _FLOW),
		"frappe.flow.tools.builtins:search_docs": (1, _FLOW),
		"frappe.frappeclient:FrappeClient.__init__": (1, "a client of another Frappe site, for a System Manager's data tools"),
		"frappe.frappeclient:FrappeOAuth2Client.__init__": (1, "a client of another Frappe site, for a System Manager's data tools"),
		"frappe.installer:find_org": (2, _COMMAND_LINE),
		"frappe.integrations.doctype.connected_app.connected_app:ConnectedApp.get_backend_app_token": (2, _SYSTEM_MANAGER),
		"frappe.integrations.doctype.connected_app.connected_app:ConnectedApp.get_oauth2_session": (1, _SYSTEM_MANAGER),
		"frappe.integrations.doctype.connected_app.connected_app:ConnectedApp.get_openid_configuration": (1, _SYSTEM_MANAGER),
		"frappe.integrations.doctype.geolocation_settings.providers.geoapify:Geoapify.autocomplete": (1, _SYSTEM_MANAGER),
		"frappe.integrations.doctype.geolocation_settings.providers.here:Here.autocomplete": (1, _SYSTEM_MANAGER),
		"frappe.integrations.doctype.geolocation_settings.providers.nomatim:Nomatim.autocomplete": (1, _SYSTEM_MANAGER),
		"frappe.integrations.doctype.google_calendar.google_calendar:GoogleCalendar.get_access_token": (1, _GOOGLE),
		"frappe.integrations.doctype.google_calendar.google_calendar:authorize_access": (1, _GOOGLE),
		"frappe.integrations.doctype.google_calendar.google_calendar:get_google_calendar_object": (1, _GOOGLE),
		"frappe.integrations.doctype.ldap_settings.ldap_settings:LDAPSettings.authenticate": (1, _SYSTEM_MANAGER),
		"frappe.integrations.doctype.ldap_settings.ldap_settings:LDAPSettings.connect_to_ldap": (4, _SYSTEM_MANAGER),
		"frappe.integrations.doctype.ldap_settings.ldap_settings:LDAPSettings.fetch_ldap_groups": (3, _SYSTEM_MANAGER),
		"frappe.integrations.doctype.ldap_settings.ldap_settings:LDAPSettings.reset_password": (2, _SYSTEM_MANAGER),
		"frappe.integrations.doctype.slack_webhook_url.slack_webhook_url:send_slack_message": (1, _SYSTEM_MANAGER),
		"frappe.integrations.doctype.webhook.webhook:enqueue_webhook": (1, _SYSTEM_MANAGER),
		"frappe.integrations.frappe_providers.cloud_settings:PilotClient._request": (1, "the bench's own Pilot (pilot_endpoint, written by Pilot): Cloud Settings and Marketplace, a System Manager's"),
		"frappe.integrations.frappe_providers.email_oauth:connect_mailbox": (1, _SYSTEM_MANAGER),
		"frappe.integrations.frappe_providers.email_oauth:initiate_mailbox_connect": (1, _SYSTEM_MANAGER),
		"frappe.integrations.frappe_providers.frappecloud:get_remote_script": (1, _COMMAND_LINE),
		"frappe.integrations.frappe_providers.frappecloud_billing:post": (1, "only with fc_communication_secret (ABSENT_CONFIG)"),
		"frappe.integrations.frappe_providers.trial_feedback:deliver": (1, "off: replaced in memory (egress.replace_trial_feedback); its endpoint refused (closed_features)"),
		"frappe.integrations.google_oauth:GoogleOAuth.authorize": (1, _GOOGLE),
		"frappe.integrations.google_oauth:GoogleOAuth.get_google_service_object": (1, _GOOGLE),
		"frappe.integrations.google_oauth:GoogleOAuth.refresh_access_token": (1, _GOOGLE),
		"frappe.integrations.google_oauth:is_valid_access_token": (1, _GOOGLE),
		"frappe.integrations.oauth2:get_oauth_server": (1, "the site's own OAuth server (oauthlib, no connection)"),
		"frappe.integrations.utils:make_delete_request": (1, _HELPER),
		"frappe.integrations.utils:make_get_request": (1, _HELPER),
		"frappe.integrations.utils:make_patch_request": (1, _HELPER),
		"frappe.integrations.utils:make_post_request": (1, _HELPER),
		"frappe.integrations.utils:make_put_request": (1, _HELPER),
		"frappe.integrations.utils:make_request": (1, _HELPER),
		"frappe.parallel_test_runner:ParallelTestWithOrchestrator.call_orchestrator": (1, _COMMAND_LINE),
		"frappe.push_notification:PushNotification._send_post_request": (2, "Frappe's push relay, only with it switched on (SETTINGS_OFF, ABSENT_CONFIG)"),
		"frappe.realtime.auth:<module>": (1, "a type annotation (no connection)"),
		"frappe.realtime.auth:get_http_client": (2, "the bench's socket.io server asking the site itself"),
		"frappe.testing.parallel:_start_ephemeral_redis": (1, _COMMAND_LINE + " (the framework's parallel test runner, a local Redis)"),
		"frappe.utils.boilerplate:get_license_options": (1, _COMMAND_LINE),
		"frappe.utils.boilerplate:get_license_text": (1, _COMMAND_LINE),
		"frappe.utils.change_log:_get_latest_releases": (1, "off: System Settings.disable_system_update_notification (SYSTEM_SETTINGS)"),
		"frappe.utils.change_log:_get_security_issues": (1, "off: System Settings.disable_system_update_notification (SYSTEM_SETTINGS)"),
		"frappe.utils.commands:get_first_party_apps": (1, _COMMAND_LINE),
		"frappe.utils.csvutils:get_csv_content_from_google_sheets": (1, _SYSTEM_MANAGER + ": a Data Import from Google Sheets"),
		"frappe.utils.data:get_image_thumbnail_uri": (1, _PRINT + ": an image by its URL in a table of the printed document (Frappe refuses private addresses)"),
		"frappe.utils.oauth:get_oauth2_flow": (1, _SYSTEM_MANAGER + ": social sign-ins (Social Login Key)"),
		"frappe.utils.pdf_generator.cdp_connection:CDPSocketClient._connect": (1, "the bench's own Chromium's DevTools socket (127.0.0.1)"),
		"frappe.utils.pdf_generator.chrome_pdf_generator:ChromePDFGenerator.fetch_devtools_url": (1, "the bench's own Chromium (127.0.0.1)"),
		"frappe.utils.pdf_generator.page:_fetch_external_resource": (1, _PRINT + ": what the print's HTML loads from another host, on chrome and PlutoPrint (the certificate names none: _certificate_problems)"),
		"frappe.utils.print_utils:download_chromium": (1, "Chromium, on the first chrome print of a bench without one: the bench's operator sets it up (check(): _print_problems); a request cannot choose chrome (keep_pdf_requests_local)"),
		"frappe.utils.safe_exec:get_safe_request_session": (1, _HELPER),
		"frappe.utils.safe_exec:make_safe_request": (2, _SYSTEM_MANAGER + ": Server Scripts"),
		"frappe.utils.telemetry.pulse.transport:PulseHTTP._session": (1, "off: only with pulse_api_key (ABSENT_CONFIG) -- events queued before telemetry was switched off are sent with the key whatever enable_telemetry says"),
		"frappe.utils.typst_emitter:ensure_typst_fonts": (2, "Google Fonts for a Typst print format (a System Manager's) and for PlutoPrint's Inter (check(): _print_problems; a request cannot choose PlutoPrint)"),
		"frappe.utils:get_request_session": (1, _HELPER),
	},
	# Flow's harness (the framework's flow/harness/src/flow_harness, installed into the bench's
	# environment from the framework's checkout -- no app of its own).
	"flow_harness": {
		"flow_harness.agent.client_tools:_post": (1, _HARNESS),
		"flow_harness.cli.daemon:_session_state": (1, _COMMAND_LINE + " (the harness's own command line, `flow`)"),
		"flow_harness.cli.daemon:_wait_healthz": (1, _COMMAND_LINE + " (the harness's own command line, `flow`)"),
		"flow_harness.cli.daemon:teardown": (1, _COMMAND_LINE + " (the harness's own command line, `flow`)"),
		"flow_harness.cli.main:_latest_session_for_cwd": (1, _COMMAND_LINE + " (the harness's own command line, `flow`)"),
		"flow_harness.model.auth:AuthProvider.exchange": (1, _HARNESS),
		"flow_harness.model.auth:AuthProvider.refresh": (1, _HARNESS),
		"flow_harness.model.auth:post_token": (2, _HARNESS),
		"flow_harness.model.auth:resolve_oauth": (1, _HARNESS),
		"flow_harness.model.discovery:_codex_models": (1, _HARNESS),
		"flow_harness.model.discovery:_http_models": (1, _HARNESS),
		"flow_harness.model.discovery:_models_for_provider": (1, _HARNESS),
		"flow_harness.model.discovery:available_models": (2, _HARNESS),
		"flow_harness.model.embeddings:_post_once": (1, _HARNESS),
		"flow_harness.model.provider_apis.anthropic_messages:AnthropicMessagesModel._response": (1, _HARNESS),
		"flow_harness.model.provider_apis.provider_api:ProviderApiModel.__init__": (1, _HARNESS),
		"flow_harness.model.provider_apis.provider_api:ProviderApiModel._response": (1, _HARNESS),
		"flow_harness.model.provider_apis.provider_api:ProviderApiModel.run": (1, _HARNESS),
		"flow_harness.model.providers.codex:CodexAuthProvider.exchange": (1, _HARNESS),
		"flow_harness.model.providers.codex:CodexAuthProvider.refresh": (1, _HARNESS),
		"flow_harness.model.providers.codex:CodexModel.__init__": (1, _HARNESS),
		"flow_harness.model.providers.codex:CodexModel.load_model_limits": (1, _HARNESS),
		"flow_harness.tools.bundled.web_fetch:_get": (1, _HARNESS),
		"flow_harness.tools.bundled.web_search:<module>": (1, _HARNESS),
		"flow_harness.tools.bundled.web_search:_brave": (1, _HARNESS),
		"flow_harness.tools.bundled.web_search:_duckduckgo": (1, _HARNESS),
		"flow_harness.tools.bundled.web_search:_exa": (1, _HARNESS),
		"flow_harness.tools.bundled.web_search:_tavily": (1, _HARNESS),
		"flow_harness.tools.bundled.web_search:web_search": (1, _HARNESS),
	},
}


# path -> ((size, mtime), {what was looked for: "module:function" -> {name: references}}): the
# results of reading a file, not its syntax tree (the trees of Frappe, LMS and Payments would hold
# some hundreds of MB in every process that ran check()).
_SCANNED: dict[str, tuple[tuple[int, int], dict]] = {}


def _scan_file(module: str, package: str, path: pathlib.Path, wanted: frozenset | None) -> dict:
	"""What _Scanner finds in the file (wanted: None for the connecting names, else the plain names
	looked for), kept per process while its size and mtime stay the same."""
	stat = path.stat()
	key = (stat.st_size, stat.st_mtime_ns)
	cached = _SCANNED.get(str(path))
	if not cached or cached[0] != key:
		cached = _SCANNED[str(path)] = (key, {})
	if wanted not in cached[1]:
		tree = ast.parse(path.read_text(encoding="utf-8"))
		found: dict[str, dict[str, int]] = {}
		scanner = _Scanner(module, _imports(tree, package), found)
		scanner.wanted = set(wanted) if wanted is not None else None
		scanner.visit(tree)
		cached[1][wanted] = found
	return cached[1][wanted]


def _modules(app: str):
	"""(module, package, path) of every module of the app's package outside its tests."""
	spec = importlib.util.find_spec(app)
	if not spec or not spec.submodule_search_locations:
		return
	root = pathlib.Path(next(iter(spec.submodule_search_locations)))
	for path in sorted(root.rglob("*.py")):
		parts = (app, *path.relative_to(root).with_suffix("").parts)
		if any(part in ("tests", "test") for part in parts) or parts[-1].startswith("test_"):
			continue
		is_package = parts[-1] == "__init__"
		module = ".".join(parts[:-1] if is_package else parts)
		yield module, (module if is_package else module.rpartition(".")[0]), path


def _references(app: str, names: set[str]) -> dict[str, dict[str, int]]:
	""""module:function" -> {name: references} for the plain names given (their last part)."""
	found: dict[str, dict[str, int]] = {}
	for module, package, path in _modules(app):
		try:
			_merge(found, _scan_file(module, package, path, frozenset(names)))
		except (SyntaxError, UnicodeDecodeError, OSError):
			continue
	return found


def _merge(into: dict, found: dict):
	for site, counts in found.items():
		into_counts = into.setdefault(site, {})
		for name, count in counts.items():
			into_counts[name] = into_counts.get(name, 0) + count


def call_sites(app: str) -> dict[str, dict[str, int]]:
	""""module:function" (Class.method in a class) -> {connecting name: how many references} for
	every module of the app's package outside its tests. A syntactic search, not a proof: a client
	reached another way (an object handed in, getattr) is not seen. A client (_CONNECTING) counts
	wherever it is named, an SDK or one of Frappe's helpers where it is called. A site is named by
	the first two enclosing defs or classes (Class.method, outer.inner); deeper ones count to it.
	What each file holds is kept per process (by size and mtime): a second check reads only what changed."""
	found: dict[str, dict[str, int]] = {}
	for module, package, path in _modules(app):
		try:
			_merge(found, _scan_file(module, package, path, None))
		except (SyntaxError, UnicodeDecodeError, OSError):
			found.setdefault(f"{module}:<unreadable>", {})["unreadable"] = 1
	return found


def _imports(tree, package: str = "") -> dict[str, set[str]]:
	"""Local name -> every dotted name an import anywhere in the file binds it to. Scopes are not
	told apart: a name bound to a client in one function and to something else in another is
	read as either -- the search errs towards seeing a call."""
	names: dict[str, set[str]] = {}
	for node in ast.walk(tree):
		if isinstance(node, ast.Import):
			for alias in node.names:
				if alias.asname:
					names.setdefault(alias.asname, set()).add(alias.name)
				else:
					top = alias.name.split(".")[0]
					names.setdefault(top, set()).add(top)
		elif isinstance(node, ast.ImportFrom):
			source = node.module or ""
			if node.level:
				parts = package.split(".") if package else []
				base = parts[: len(parts) - (node.level - 1)] if node.level > 1 else parts
				source = ".".join([*base, *([node.module] if node.module else [])])
			for alias in node.names:
				if alias.name != "*" and source:
					names.setdefault(alias.asname or alias.name, set()).add(f"{source}.{alias.name}")
	return names


# What _Scanner records, looking for plain names, for a def of one of them that is an endpoint.
_WHITELISTED = "@frappe.whitelist"


class _Scanner(ast.NodeVisitor):
	# Set to a set of plain names: count references to those (by their last part) instead, and
	# record a def of one of them decorated with frappe.whitelist (_WHITELISTED).
	wanted: set[str] | None = None

	def __init__(self, module: str, imports: dict[str, set[str]], found: dict):
		self.module, self.imports, self.found, self.owner = module, imports, found, []

	def _enter(self, node):
		self.owner.append(node.name)
		if (
			self.wanted is not None
			and node.name in self.wanted
			and not isinstance(node, ast.ClassDef)
			and any(self._is_whitelist(decorator) for decorator in node.decorator_list)
		):
			self._record(_WHITELISTED)
		self.generic_visit(node)
		self.owner.pop()

	def _is_whitelist(self, decorator) -> bool:
		target = decorator.func if isinstance(decorator, ast.Call) else decorator
		return "frappe.whitelist" in self._resolve(target)

	visit_FunctionDef = visit_AsyncFunctionDef = visit_ClassDef = _enter

	def _record(self, name: str):
		site = f"{self.module}:{'.'.join(self.owner[:2]) or '<module>'}"
		counts = self.found.setdefault(site, {})
		counts[name] = counts.get(name, 0) + 1

	def _connecting(self, node) -> str | None:
		if self.wanted is not None:
			return next((n for n in self._resolve(node) if n.rsplit(".", 1)[-1] in self.wanted), None)
		return next((name for name in self._resolve(node) if name in _CONNECTING), None)

	def _wanted(self, node) -> bool:
		"""For the plain names looked for: every one the expression may be is recorded (a local name
		bound to two of them in different scopes counts for both)."""
		names = sorted({n for n in self._resolve(node) if n.rsplit(".", 1)[-1] in self.wanted})
		for name in names:
			self._record(name)
		return bool(names)

	def visit_Attribute(self, node):
		if self.wanted is not None:
			if not self._wanted(node):
				self.generic_visit(node)
			return
		if name := self._connecting(node):
			self._record(name)
			return  # its inner parts are the same reference
		self.generic_visit(node)

	def visit_Name(self, node):
		if self.wanted is not None:
			self._wanted(node)
			return
		if name := self._connecting(node):
			self._record(name)

	def visit_Call(self, node):
		if self.wanted is not None:
			self.generic_visit(node)
			return
		candidates = self._resolve(node.func)
		if not any(name in _CONNECTING for name in candidates):
			for name in candidates:
				# A library's calls of its own functions are not calls into it (flow_harness is read too).
				if name.split(".")[0] in _CONNECTING_LIBRARIES and name.split(".")[0] != self.module.split(".")[0]:
					self._record(f"{name.split('.')[0]} (library)")
					break
				if name.rsplit(".", 1)[-1] in _CONNECTING_HELPERS:
					self._record(name.rsplit(".", 1)[-1])
					break
		self.generic_visit(node)

	def _resolve(self, node) -> list[str]:
		"""Every dotted name the expression may be (sorted, for a stable count)."""
		names = []
		while isinstance(node, ast.Attribute):
			names.append(node.attr)
			node = node.value
		if not isinstance(node, ast.Name):
			return []
		rest = ".".join(reversed(names))
		heads = sorted(self.imports.get(node.id, {node.id}))
		return [f"{head}.{rest}" if rest else head for head in heads]


# The call sites of the older supported versions (the framework 16.62.2 with its flow_harness, LMS 16.6.0) where
# they differ from KNOWN_CALL_SITES: (the app whose version decides, the first version without them,
# package -> {site: (references, why)}; 0 references: not there then). This app meets
# either; drop this with the support for the older ones.
FORMER_CALL_SITES: tuple[str, str, dict[str, dict[str, tuple[int, str]]]] = (
	"frappe",
	"16.68.0",
	{
		"frappe": {
			"frappe.flow.api.setup:_azure_refusal": (0, _FLOW),
			"frappe.flow.api.setup:_check": (2, _FLOW),
			"frappe.flow.api.setup:add_model": (0, _FLOW),
			"frappe.flow.doctype.flow_model.flow_model:FlowModel.test_connection": (1, _FLOW),
			"frappe.flow.doctype.flow_model.flow_model:_detect_context_window": (0, _FLOW),
			"frappe.flow.doctype.flow_model.flow_model:_grove_models": (0, _FLOW),
			"frappe.flow.doctype.flow_model.flow_model:get_provider_models": (0, _FLOW),
			"frappe.flow.doctype.flow_provider.flow_provider:FlowProvider._validate_custom": (0, _FLOW),
			"frappe.flow.lib.model:_send_ping": (0, _FLOW),
			"frappe.flow.lib.model:builtin_providers": (0, _FLOW),
			"frappe.flow.lib.model:litellm_route": (1, _FLOW),
			"frappe.flow.lib.model:ping_model": (0, _FLOW),
			"frappe.integrations.frappe_providers.trial_feedback:deliver": (0, ""),
			"frappe.studio.ai.llm:complete": (1, _SYSTEM_MANAGER + ": Studio's AI key (Studio Settings)"),
			"frappe.studio.ai.llm:complete_with_tools": (1, _SYSTEM_MANAGER + ": Studio's AI key (Studio Settings)"),
			"frappe.testing.parallel:_start_ephemeral_redis": (0, ""),
		},
		"flow_harness": {
			"flow_harness.model.embeddings:_post_once": (0, ""),
			"flow_harness.model.litellm:LiteLLMModel._response": (1, _HARNESS),
			"flow_harness.model.litellm:LiteLLMModel._stream_response": (1, _HARNESS),
			"flow_harness.model.provider_apis.anthropic_messages:AnthropicMessagesModel._response": (0, ""),
			"flow_harness.model.provider_apis.provider_api:ProviderApiModel.__init__": (0, ""),
			"flow_harness.model.provider_apis.provider_api:ProviderApiModel._response": (0, ""),
			"flow_harness.model.provider_apis.provider_api:ProviderApiModel.run": (0, ""),
			"flow_harness.model.providers.codex:CodexModel._response": (1, _HARNESS),
			"flow_harness.model.providers.codex:CodexModel.run": (1, _HARNESS),
		},
	},
)


def known_call_sites() -> dict[str, dict[str, tuple[int, str]]]:
	"""KNOWN_CALL_SITES, with FORMER_CALL_SITES in place on the older versions."""
	from sopho_lms import lms_compat

	known = {app: dict(sites) for app, sites in KNOWN_CALL_SITES.items()}
	app, version, former = FORMER_CALL_SITES
	if lms_compat.older_than(app, version):
		for package, sites in former.items():
			for site, entry in sites.items():
				if entry[0]:
					known.setdefault(package, {})[site] = entry
				else:
					known.get(package, {}).pop(site, None)
	return known


def _call_site_problems() -> list[str]:
	problems = []
	for app, known in known_call_sites().items():
		if importlib.util.find_spec(app) is None:
			continue
		found = call_sites(app)
		for site in sorted(set(found) | set(known)):
			count = sum(found.get(site, {}).values())
			names = ", ".join(sorted(found.get(site, {})))
			if site not in known:
				problems.append(
					f"egress: {site} opens connections ({names}) and is not in egress.KNOWN_CALL_SITES: "
					"say whether it calls out by itself (docs/site-policy.md, Outgoing calls)"
				)
			elif not count:
				problems.append(f"egress: {site} no longer opens a connection: drop it from egress.KNOWN_CALL_SITES")
			elif count != known[site][0]:
				problems.append(
					f"egress: {site} holds {count} connecting references ({names}), {known[site][0]} reviewed: "
					"look at what changed and update egress.KNOWN_CALL_SITES"
				)
	return problems
