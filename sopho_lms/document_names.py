# SPDX-FileCopyrightText: 2026 Egor Surov
# SPDX-License-Identifier: AGPL-3.0-or-later

"""A document asked for by something other than its name (docs/site-policy.md, "Documents by filters").

For a person who is no System User (System Users: the framework as it is):

- get (hooks.override_whitelisted_methods, frappe.client.get): called with filters and no name, it finds the
  first document the filters match among those the framework lists for the person, and answers with it. When
  there is none, or that one may not be opened, the answer is the framework's for a document that is not there.
- guard_structured_names (auth_hooks): a document is named by its name. A request that gives an object or a
  list in its place -- to a method of the framework, the REST API or a page (`/printview`) -- is refused before
  anything is read. Which methods they call at all: framework_methods.py.
"""

import inspect
import json

import frappe
from frappe import _
from frappe.permissions import is_system_user

from sopho_lms import framework_methods, lms_compat

GET = "frappe.client.get"
# The keys a document's name is given by: in a document and its rows, and in the request's own arguments.
_NAME_KEYS = ("name", "docname", "parent")
_NAME_ARGUMENTS = (*_NAME_KEYS, "library_file_name", "old_name", "new_name", "topic_name", "reply_name", "g_calendar")
# The arguments that hold a document, or a list of them, as an object or as JSON; `fieldname` holds values for one
# (frappe.client.set_value: several fields in the place of a field's name).
_DOCUMENTS = ("doc", "docs", "document", "fieldname")


# --- frappe.client.get ----------------------------------------------------------------------------


@frappe.whitelist()
def get(
	doctype: str,
	name: str | int | None = None,
	filters: str | list | dict | None = None,
	parent: str | None = None,
):
	from frappe import client

	if name or is_system_user() or not (filters or filters == {}):
		return client.get(doctype, name, filters, parent)
	asked = frappe.parse_json(filters)
	# (A plain value is a name; an empty list matches nothing.)
	if not isinstance(asked, dict | list) or asked == [] or frappe.get_meta(doctype).issingle:
		return client.get(doctype, name, filters, parent)
	messages, error_message = len(frappe.local.message_log), frappe.flags.error_message
	try:
		found = _first_listed(doctype, asked, parent)
		if found is not None:
			return client.get(doctype, found)
	except (frappe.PermissionError, frappe.DoesNotExistError):
		pass
	# One answer, whatever the reason: the framework's for a document that is not there (Document.load_from_db).
	del frappe.local.message_log[messages:]
	frappe.flags.error_message = error_message
	frappe.throw(_("{0} {1} not found").format(_(doctype), asked), frappe.DoesNotExistError(doctype=doctype))


def _first_listed(doctype: str, filters: dict | list, parent: str | None):
	"""The name of the document the framework's own lookup takes first (the newest, by a dict of filters;
	in the doctype's order, by a list), of those it lists for the person; None when there is none."""
	order = {"order_by": "creation desc"} if isinstance(filters, dict) else {}
	names = frappe.get_list(doctype, filters=filters, pluck="name", limit=1, parent_doctype=parent, **order)
	return names[0] if names else None


# --- Filters in the place of a name ---------------------------------------------------------------


def guard_structured_names():
	"""auth_hooks: the request of a signed-in person, no System User's, that gives an object or a list for a
	document's name is refused, before any argument is used. An app's own method (LMS's, this app's) is not
	concerned: what it takes is its own data."""
	request = getattr(frappe.local, "request", None)
	if request is None or request.method == "OPTIONS" or frappe.session.user == "Guest" or is_system_user():
		return
	from sopho_lms.cross_site import api_call

	form = frappe.local.form_dict or {}
	call = api_call(request, form)
	try:
		if _asks_an_app(call):
			return
		structured = _names_by_objects(form, call)
	except RecursionError:  # nested too deep to be read
		structured = True
	if structured:
		framework_methods.refuse()


def _asks_an_app(call) -> bool:
	"""Whether the method asked for is an app's or a script of the site: not the framework's, by the name's own
	function (which an app may override) and by the one that runs; no page or document."""
	from sopho_lms.closed_features import _function_of
	from sopho_lms.public_access import in_test_module

	if not isinstance(call.method, str) or in_test_module(call.method):
		return False
	if framework_methods.asks_a_script(call):
		return True
	asked = [call.function] if call.function else [_function_of(call.method, call.doctype, follows) for follows in (False, True)]
	return not any(map(framework_methods.of_the_framework, asked))


def _names_by_objects(form: dict, call=None) -> bool:
	if not _saves_a_document(call) and _structured(form, _NAME_ARGUMENTS):
		return True
	return any(_structured(document) or any(map(_structured, _rows(document))) for document in _documents(form, call))


def _documents(form: dict, call):
	"""The documents the request's arguments hold. Their fields are not read further: a text is what a person wrote."""
	from frappe.api import v1

	if _saves_a_document(call):  # one, of any fields
		given = [v1.get_request_form_data() if call.endpoint in (v1.create_doc, v1.update_doc) else form]
	elif call is not None and not call.calls:  # a page: /printview, which a site's routes may serve under other paths
		given = [_parsed(form.get("doc"))]
	else:
		given = [_parsed(form.get(key)) for key in (*_DOCUMENTS, *(("data",) if "web_form" in form else ()))]
	for value in given:
		yield from (document for document in (value if isinstance(value, list) else [value]) if isinstance(document, dict))


def _saves_a_document(call) -> bool:
	"""Whether the request creates or changes a document over REST."""
	from frappe.api import v1, v2

	return call is not None and call.endpoint in (v1.create_doc, v1.update_doc, v2.create_doc, v2.update_doc)


def _rows(document: dict):
	return (row for value in document.values() if isinstance(value, list) for row in value)


def _structured(value, keys=_NAME_KEYS) -> bool:
	return isinstance(value, dict) and any(isinstance(value.get(key), dict | list) for key in keys)


def _parsed(value):
	"""The object or list a text holds as JSON; anything else as it is."""
	if isinstance(value, str) and value.lstrip()[:1] in ("{", "["):
		try:
			return json.loads(value)
		except ValueError:
			return None
	return value


# --- Checks ---------------------------------------------------------------------------------------


def check() -> list[str]:
	"""What the two rules lean on that is gone (part of public_access.check)."""
	from frappe import client

	problems = []
	if frappe.override_whitelisted_method(GET) != f"{__name__}.get":
		problems.append(f"documents: {GET} is not overridden by {__name__}.get")
	if f"{__name__}.guard_structured_names" not in (frappe.get_hooks("auth_hooks") or []):
		problems.append(f"documents: the auth_hooks hook {__name__}.guard_structured_names is gone")
	original = getattr(client, "get", None)
	if original is None:
		return [*problems, f"documents: {GET} is gone -- review document_names.get"]
	theirs, mine = inspect.signature(original), inspect.signature(get)
	if lms_compat._shape(theirs) != lms_compat._shape(mine):
		problems.append(f"documents: {__name__}.get{mine} no longer matches {GET}{theirs}"[:300])
	from frappe.api import v1, v2

	create, update = ("create_doc", ("a doctype",)), ("update_doc", ("a doctype", "a name"))
	for api, (name, arguments) in ((v1, ("get_request_form_data", ())), (v1, create), (v1, update), (v2, create), (v2, update)):
		try:
			inspect.signature(getattr(api, name)).bind(*arguments)
		except Exception as error:
			problems.append(f"documents: {api.__name__}.{name} is no longer called so: {error!r}"[:300])
	try:
		execute = frappe.get_attr("frappe.model.qb_query.DatabaseQuery").execute
		inspect.signature(execute).bind(None, filters={}, pluck="name", limit=1, parent_doctype=None, order_by="")
	except Exception as error:
		problems.append(f"documents: frappe.get_list is no longer called so: {error!r}"[:300])
	# Another name of the original is one more URL to it (a test module's is none: public_access refuses it).
	from sopho_lms.public_access import in_test_module

	aliases = {f"{module}.{name}" for module, name in lms_compat._static_aliases({("frappe.client", "get"): GET})}
	aliases |= lms_compat.loaded_names(original, ("frappe", *frappe.get_installed_apps()))
	for alias in sorted(aliases - {GET}):
		if not in_test_module(alias) and frappe.override_whitelisted_method(alias) != f"{__name__}.get":
			problems.append(f"documents: /api/method/{alias} runs {GET}: add it to override_whitelisted_methods")
	return problems
