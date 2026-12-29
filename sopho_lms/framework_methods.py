# SPDX-FileCopyrightText: 2026 Egor Surov
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Which methods of the framework a signed-in person who is no System User calls (docs/site-policy.md, "Methods of
the framework").

The framework's methods serve its desk; a learner, a moderator or an author of LMS works on LMS's pages and has no
desk. They call METHODS, what LMS's pages, the framework's own pages and a client of its API use, and the methods the
framework opens to guests (public_access.GUEST_METHODS reviews those). Any other method of the framework is
refused with one answer, before an argument is read, by whatever name, route or relay a request asks for it
(guard_framework_methods, an auth hook). A method of an app -- LMS, this one, the company's -- and what an app
calls in Python are not concerned, nor are System Users.
"""

import re

import frappe
from frappe import _
from frappe.permissions import is_system_user

from sopho_lms import lms_compat

# More of the framework's methods, for a page of the company's own: a list of their names in the site config.
METHODS_CONFIG = "sopho_lms_framework_methods"

_DOCUMENTS = "LMS's pages and API clients: lists and documents, by the person's own permissions, as over REST"
_OWN = "LMS's pages: what the site keeps for the person themselves"
_LINKS = "a field that links to a document (LMS's forms, web forms): the documents the person may choose"
_INVITE = "LMS's list of members: an invitation, by the roles LMS lets invite (its hook user_invitation)"
_CALENDAR = "LMS's settings of a Google Calendar: who may change that calendar"
_WEB_FORMS = "a web form's page, of the person's own documents"
_DISCUSSIONS = "the framework's discussion: "
_ACCOUNT = "the framework's pages of the account"
_ROUTE = "the API's own routes, no whitelisted function: what a signed-in person may ask at all"
_FILES = "the framework's upload dialog on a web form: the files the person may list, and the folder of attachments"
_IMPORT = "LMS's import page: the fields and the template of a doctype the person may read (its records: may export)"
_DOCUMENT_METHOD = "a method of one document: after the read permission on it, and only one the framework allows"

# The framework's methods for people without desk access -> who calls it.
METHODS = {
	"frappe.api.v2.login": _ROUTE,
	"frappe.api.v2.logout": _ROUTE,
	"frappe.api.v2.run_doc_method": _DOCUMENT_METHOD,
	"frappe.apps.get_apps": "LMS's user menu: the apps the person may open",
	"frappe.auth.get_logged_user": "API clients: whose key it is",
	"frappe.client.delete": _DOCUMENTS,
	"frappe.client.get": _DOCUMENTS + " (by filters: document_names.get)",
	"frappe.client.get_count": _DOCUMENTS,
	"frappe.client.get_list": _DOCUMENTS,
	"frappe.client.get_value": _DOCUMENTS,
	"frappe.client.has_permission": "LMS's pages: whether to show a button",
	"frappe.client.insert": _DOCUMENTS,
	"frappe.client.rename_doc": "LMS's settings: a category's name",
	"frappe.client.save": _DOCUMENTS,
	"frappe.client.set_value": _DOCUMENTS,
	"frappe.client.validate_link_and_fetch": _LINKS,
	"frappe.core.api.file.get_files_by_search_text": _FILES,
	"frappe.core.api.file.get_files_in_folder": _FILES,
	"frappe.core.api.user_invitation.cancel_invitation": _INVITE,
	"frappe.core.api.user_invitation.get_pending_invitations": _INVITE,
	"frappe.core.api.user_invitation.invite_by_email": _INVITE,
	"frappe.core.api.user_invitation.resend_invitation": _INVITE,
	"frappe.core.doctype.custom_icon.custom_icon.get_custom_icons": "the framework's icon field in LMS's forms: the site's icons",
	"frappe.core.doctype.data_import.data_import.download_template": _IMPORT,
	"frappe.core.doctype.data_import.data_import.get_import_fields": _IMPORT,
	"frappe.desk.doctype.notification_log.notification_log.mark_all_as_read": _OWN,
	"frappe.desk.doctype.notification_log.notification_log.mark_as_read": _OWN,
	"frappe.desk.form.load.getdoctype": (
		"a link field, a web form's table, LMS's import page: the definition of a doctype's form (fields, permissions, "
		"form scripts, workflow) and the person's own settings of it; no document"
	),
	"frappe.desk.search.get_link_title": _LINKS,
	"frappe.desk.search.search_link": _LINKS,
	"frappe.desk.search.search_widget": _LINKS,
	"frappe.handler.run_doc_method": _DOCUMENT_METHOD,
	"frappe.integrations.doctype.google_calendar.google_calendar.authorize_access": _CALENDAR,
	"frappe.integrations.doctype.google_calendar.google_calendar.google_callback": _CALENDAR + " (Google's return)",
	"frappe.integrations.doctype.google_settings.google_settings.get_file_picker_settings": (
		"the framework's upload dialog on a web form: whether the site offers Google Drive"
	),
	"frappe.integrations.oauth2.approve": "the consent page of an app that signs in with this site",
	"frappe.onboarding.get_onboarding_status": _OWN,
	"frappe.onboarding.update_user_onboarding_status": _OWN,
	"frappe.sessions.clear": "LMS's profile page after a change of roles: the person's own cache",
	"frappe.website.doctype.discussion_reply.discussion_reply.delete_message": _DISCUSSIONS + "one's own replies, by the permission to delete them",
	"frappe.website.doctype.discussion_topic.discussion_topic.submit_discussion": (
		_DISCUSSIONS + "LMS checks the access to the lesson or batch when a reply is written or edited; one edits one's own"
	),
	"frappe.website.doctype.web_form.web_form.delete_multiple": _WEB_FORMS,
	"frappe.workflow.doctype.workflow_action.workflow_action.confirm_action": "the page behind a workflow mail's link, by the link's signature",
	"frappe.www.list.get_list_data": "a web form's list, by the person's own permissions",
	"frappe.www.third_party_apps.delete_client": _ACCOUNT + ": the person's own tokens of an app",
}
# What a relay (closed_features.RELAYS) runs of the framework's for them -> who asks for it.
QUERIES = {
	"frappe.contacts.doctype.address.address.address_query": "LMS's payment form: the addresses the person may read",
}
# Endpoints of the API map and the runner of a document's method, which the framework itself does not whitelist.
_NOT_WHITELISTED = frozenset({"frappe.api.v2.login", "frappe.api.v2.logout", "frappe.api.v2.run_doc_method", "frappe.handler.run_doc_method"})
# What the older supported framework lacks -> the version that brought it.
NOT_IN_OLDER_FRAMEWORK = {
	"frappe.core.doctype.custom_icon.custom_icon.get_custom_icons": "16.68.0",
}


# --- The guard ------------------------------------------------------------------------------------


def guard_framework_methods():
	"""auth_hooks: a method of the framework that is not for people without desk access is refused to them.
	(A guest: the framework refuses what it does not open.)"""
	request = getattr(frappe.local, "request", None)
	if request is None or request.method == "OPTIONS" or frappe.session.user == "Guest" or is_system_user():
		return
	from sopho_lms.closed_features import _function_of, _relays
	from sopho_lms.cross_site import api_call
	from sopho_lms.public_access import in_test_module

	form = frappe.local.form_dict or {}
	call = api_call(request, form)
	if not isinstance(call.method, str) or in_test_module(call.method):
		# (A test module's method is refused by public_access.guard_guest_requests; not imported here.)
		return
	if asks_a_script(call):
		return
	function = call.function or _function_of(call.method, doctype=call.doctype)
	if function is None:
		return  # the framework finds none either, and refuses the request
	if not may_call(function):
		refuse()
	argument = next((argument for relay, argument in _relays() if function is relay), None)
	named = form.get(argument) if argument else None
	if isinstance(named, str) and named and not in_test_module(named):
		# (Whether a relay follows an override depends on the framework's version.)
		for asked in (_function_of(named), _function_of(named, follows_override=False)):
			if asked is not None and of_the_framework(asked) and name_of(asked) not in QUERIES:
				refuse()


def asks_a_script(call) -> bool:
	"""Whether the framework runs an API Server Script of the site for the method's name: it looks for one before the
	function (frappe.handler.execute_cmd, frappe.api.v2.handle_rpc_call), a route of its own for one name apart."""
	from frappe.core.doctype.server_script.server_script_utils import get_server_script_map

	from sopho_lms.closed_features import _doctype_target, _target

	if call.function is not None:
		return False
	name = _doctype_target(call.doctype, call.method) if call.doctype else _target(call.method)
	return name in get_server_script_map().get("_api", {})


def refuse():
	frappe.flags.disable_traceback = True
	frappe.throw(_("This is not available on this site."), frappe.PermissionError)


def may_call(function) -> bool:
	"""Whether a signed-in person without desk access calls the function (one a request's method resolves to)."""
	return not of_the_framework(function) or name_of(function) in METHODS or _open_to_guests(function) or name_of(function) in added()


def added() -> frozenset:
	"""The methods the site config adds."""
	names = frappe.conf.get(METHODS_CONFIG)
	return frozenset(name for name in names if isinstance(name, str)) if isinstance(names, list) else frozenset()


def name_of(function) -> str:
	"""The function's own name, whatever name it was asked by."""
	return f"{getattr(function, '__module__', None)}.{getattr(function, '__qualname__', None)}"


def of_the_framework(function) -> bool:
	return (getattr(function, "__module__", None) or "frappe").split(".")[0] == "frappe"


def _open_to_guests(function) -> bool:
	return _among(function, frappe.guest_methods)


def _among(function, functions) -> bool:
	try:
		return function in functions
	except TypeError:  # an attribute that is no function
		return False


# --- Checks ---------------------------------------------------------------------------------------

# A method's name in LMS's pages: a quoted name, or the address it is called at.
_NAMED = re.compile(r"""(?:["'`]|/api/(?:v[12]/)?method/|[?&]cmd=)(frappe(?:\.\w+)+)""")
_PAGES = (("frontend", "src"), ("lms", "www"), ("lms", "templates"))


def check() -> list[str]:
	"""The hook gone, a listed method gone, a method LMS's pages name that is not listed, an entry of the site
	config that names none (part of public_access.check)."""
	from sopho_lms.closed_features import _function_of, closed_module

	problems = []
	if f"{__name__}.guard_framework_methods" not in (frappe.get_hooks("auth_hooks") or []):
		problems.append(f"methods: the auth_hooks hook {__name__}.guard_framework_methods is gone")
	for name in (*METHODS, *QUERIES):
		if (brought_by := NOT_IN_OLDER_FRAMEWORK.get(name)) and lms_compat.older_than("frappe", brought_by):
			continue
		if not _is_method(name, _function_of(name, follows_override=False)):
			problems.append(f"methods: {name} is no longer a method of the framework -- review framework_methods.METHODS")
	named = named_by_lms()
	if named is None:
		problems.append("methods: LMS's pages cannot be read for the framework's methods they name")
	for name in sorted(named or ()):
		function = _function_of(name, follows_override=False)
		if function is None or not _among(function, frappe.whitelisted) or closed_module(function.__module__):
			continue
		if not may_call(function) and name_of(function) not in QUERIES:
			problems.append(f"methods: LMS's pages name {name}, which people without desk access may not call -- review framework_methods.METHODS")
	return problems + _config_problems()


def _is_method(name: str, function) -> bool:
	"""Whether the function is the framework's method of that very name (not one imported there under it)."""
	return function is not None and name_of(function) == name and (name in _NOT_WHITELISTED or _among(function, frappe.whitelisted))


def _config_problems() -> list[str]:
	from sopho_lms.closed_features import _function_of

	names = frappe.conf.get(METHODS_CONFIG)
	if names is None:
		return []
	if not isinstance(names, list):
		return [f"methods: site config {METHODS_CONFIG} is not a list (ignored)"]
	return [
		f"methods: site config {METHODS_CONFIG}: {name!r} is not the name of a method of the framework (ignored)"
		for name in names
		if not (isinstance(name, str) and name.startswith("frappe.") and _is_method(name, _function_of(name, follows_override=False)))
	]


def named_by_lms() -> set[str] | None:
	"""The names of the framework's that LMS's pages hold (its tests apart); None when they cannot be read."""
	from sopho_lms.public_access import _lms_root

	found = set()
	try:
		for parts in _PAGES:
			base = _lms_root().joinpath(*parts)
			if not base.is_dir():
				return None
			for path in base.rglob("*"):
				inside = path.relative_to(base).parts
				if path.suffix not in (".vue", ".js", ".ts", ".html", ".py") or {"node_modules", "tests", "__tests__"} & set(inside):
					continue
				if ".test." not in path.name and ".spec." not in path.name and path.is_file():
					found |= set(_NAMED.findall(path.read_text(encoding="utf-8", errors="replace")))
	except OSError:
		return None
	return found
