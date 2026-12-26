# SPDX-FileCopyrightText: 2026 Egor Surov
# SPDX-License-Identifier: AGPL-3.0-or-later

"""What the framework and LMS offer that a company site closes (docs/site-policy.md, "Closed
features"), by the means an app has -- never an edit of the framework's or LMS's files:

- Flow, the framework's AI assistant (`frappe/flow`: its doctypes, its API, the `/flow` page, its
  triggers, the `flow_server` process and the `flow_harness` package it runs -- a bench
  of company sites runs no `flow_server`). Closed for everyone, a System Manager included:
  - every method of the framework's Flow modules that a request names (`frappe.flow.*`, under any name that reaches one:
    `frappe.flow.api.boot` too, a doctype's method by `/api/v2/method/<doctype>/<method>`, a path
    with a trailing slash -- the route read as Frappe's API map reads it, cross_site.api_call -- and
    a name one of Frappe's relays runs, RELAYS: upload_file's `method`, the mapper's, the search's
    and the tree's -- the name and its override both checked; a relay told to run a relay, a document
    method's runner or the run by hand of a job refused, and a name that is no dotted path refused)
    is refused before it runs (refuse_closed_methods, a before_request hook) -- the
    guest chat, the daemon's callback and the setup's connection to an AI provider included (the
    framework's own hook `frappe.flow.triggers.dispatch`, which a document's insert, update, submit,
    cancel and delete run, stays: with every trigger switched off it enqueues nothing);
  - its doctypes (FLOW_DOCTYPES) are refused by a permission hook (`has_permission`: no document of
    them is read, made, changed or deleted through the desk, the REST API or a document's method;
    `permission_query_conditions`: no list shows a row) -- the framework lets Administrator past
    every permission hook: a Flow document's method is refused to him by its routes too
    (run_doc_method, v1's `run_method` -- POST, or GET by its read --, v2's
    `/document/<doctype>/<name>/method/<m>`), but he
    still reads, saves and deletes Flow's documents (a save keeps the switches off, below); a
    System Manager still has the doctypes' role permissions, so the desk shows him Flow's launcher
    (frappe.flow.launcher checks those), a button whose every call is refused;
  - after install and every migrate (apply) its chat models, providers, agents (and their public
    chat), triggers and the knowledge sources' daily sync are switched off, so that Flow cannot chat
    (`frappe.flow.lib.model.is_enabled`), and a save -- Administrator's too, by any route -- cannot
    switch one on again (keep_switched_off, a before_validate hook); the scheduled jobs of the closed
    modules (Flow's triggers, its knowledge sources' daily sync -- which rebuilds every source, a URL
    one fetched again, when the vector store is missing -- and the trial feedback's hourly retry) are
    stopped (Scheduled Job Type.stopped, which the framework's sync of the jobs keeps), kept stopped
    by every save (keep_jobs_stopped) and never run by hand (execute_event refused for them; a
    Server Script's job runs its script, never one of these); and
    the `/flow` page is redirected to the desk (redirects);
- the framework's MCP server (`/api/v2/mcp`, on by default: `System Settings.enable_mcp`), through
  which an AI app -- ChatGPT, Claude, through the upstream vendor's gateway -- reads and writes the
  site as the user who signed it in: `enable_mcp` set to 0 after install and every migrate, and the
  path refused before anything runs (refuse_closed_methods), whatever LMS's `block_endpoints` lets
  through;
- LMS's OAuth client for that gateway (`mcp-gateway`, `scopes=all`, a redirect to
  `mcp.bom.frappe.cloud`; LMS makes it on install and every migrate -- `lms.lms.connector`): deleted
  after install and every migrate (this app's after_migrate runs after LMS's), with its tokens and
  authorization codes; LMS's method that sends a signed-in user back to the gateway is refused;
- the trial feedback to the upstream vendor (docs/site-policy.md, "Closed features"): the framework's
  `submit_trial_feedback` (its sales CRM) and LMS's `email_support` / `can_email_support` (a mail to
  its support with the sender's name and address, through the site's own mail) -- every method of
  their modules refused; the framework's delivery job is replaced in memory (egress.py).

check() reports what is open again -- Flow able to chat, a switched-on row of FLOW_SWITCHES, MCP on,
the gateway's client, a running job of a closed module, a hook gone, a relay or a document method's
function the framework no longer has or its API map no longer routes to (look anew), an app's override of a relay's own name, a doctype of Flow's module not in FLOW_DOCTYPES -- and egress.check()
counts its lines (the readiness card's egressProblems: a site with any is not ready), as it counts a
switched-on outgoing setting: the switches are set after every migrate, so a line means someone
turned one back on, or an update brought something new.
"""

import re
from urllib.parse import urlsplit

import frappe
from frappe import _

# The modules whose methods are refused for everyone (a module and everything under it): Flow, LMS's
# gateway return, the trial feedback of the framework and of LMS. A module an older framework or
# LMS lacks closes nothing (the trial feedback and the gateway came with the framework 16.68, LMS 16.8).
CLOSED_MODULES = {
	"frappe.flow": "Flow, the framework's AI assistant",
	"lms.lms.connector": "LMS's return to the upstream MCP gateway",
	"frappe.integrations.frappe_providers.trial_feedback": "the framework's trial feedback to the upstream vendor's sales CRM",
	"lms.lms.trial_feedback": "LMS's trial issue mailed to the upstream vendor's support",
}
# The framework's MCP server: every path under it (`/api/v2/mcp`, also with a trailing slash).
MCP_PATH = "/api/v2/mcp"

# Flow's doctypes (module Flow, the framework 16.62 and 16.68 alike) refused by the permission hooks;
# check() reports one of the module not listed. Child tables are read with their parent's permission.
FLOW_MODULE = "Flow"
FLOW_DOCTYPES = (
	"Flow Agent",
	"Flow Agent Memory",
	"Flow Knowledge Base",
	"Flow Knowledge Chunk",
	"Flow Knowledge Settings",
	"Flow Knowledge Source",
	"Flow Model",
	"Flow Provider",
	"Flow Run",
	"Flow Session",
	"Flow Settings",
	"Flow Skill",
	"Flow Tool",
	"Flow Trigger",
)
_PERMISSION_HOOK = "sopho_lms.closed_features.no_permission"
_SWITCH_HOOK = "sopho_lms.closed_features.keep_switched_off"
_QUERY_HOOK = "sopho_lms.closed_features.no_rows"
_REQUEST_HOOK = "sopho_lms.closed_features.refuse_closed_methods"
_JOB_HOOK = "sopho_lms.closed_features.keep_jobs_stopped"
_JOB_DOCTYPE = "Scheduled Job Type"

# Switched off after install and every migrate: doctype -> the fields set to 0 on every row. A chat
# model, a provider, an agent (and its public chat for guests), a trigger (it runs an agent on a
# document's event or a schedule), a knowledge source's daily sync (a URL source is fetched again).
FLOW_SWITCHES = {
	"Flow Model": ("enabled",),
	"Flow Provider": ("enabled",),
	"Flow Agent": ("enabled", "public"),
	"Flow Trigger": ("enabled",),
	"Flow Knowledge Source": ("auto_sync",),
}
# The framework's cache key of Flow's "can chat" (frappe.flow.lib.model.ENABLED_CACHE_KEY).
_FLOW_ENABLED_CACHE_KEY = "flow_enabled"
# The `/flow` page and its routes (`/flow/<path>`), as the website reads the path (no leading slash).
FLOW_PAGE = "/flow"

# LMS's OAuth client for the upstream MCP gateway (lms.lms.connector.CLIENT_ID), and the gateway's host:
# a client whose redirect goes there is deleted too.
GATEWAY_CLIENT = "mcp-gateway"
GATEWAY_HOST = "mcp.bom.frappe.cloud"
MCP_SWITCH = ("System Settings", "enable_mcp")


class Closed(frappe.PermissionError):
	pass


# --- Hooks ---------------------------------------------------------------------------------------


def refuse_closed_methods():
	"""before_request: refused (403) before anything runs, for everyone: the MCP path; a method of
	CLOSED_MODULES by the function Frappe would run, whatever name reaches it (the route read as
	Frappe's API map reads it: cross_site.api_call); a method of a closed module or of a test module
	that one of Frappe's relays would run for a name in the request (RELAYS; a relay named to a relay
	too); a document's method of
	a Flow doctype by any of Frappe's routes for one (Administrator, whom the framework lets past the
	permission hooks, included); a run by hand of a closed module's scheduled job."""
	request = getattr(frappe.local, "request", None)
	if request is None:
		return
	path = re.sub(r"/{2,}", "/", getattr(request, "path", "") or "")
	if path.rstrip("/") == MCP_PATH or path.startswith(MCP_PATH + "/"):
		_refuse()
	from sopho_lms.cross_site import api_call

	form = frappe.local.form_dict or {}
	call = api_call(request, form)
	if not call.calls:
		return
	if call.function is not None:
		# A route of its own runs its endpoint: no override of the name counts.
		if closed_module(getattr(call.function, "__module__", None)):
			_refuse()
	elif call.doctype is not None:
		if closed_method(call.method, doctype=call.doctype):
			_refuse()
	elif isinstance(call.name, str) and call.name and closed_method(call.name):
		_refuse()
	if call.endpoint in _document_method_endpoints() and flow_doctype(call.arguments.get("doctype")):
		_refuse()
	# v1's read of a document runs a method with `run_method` (backward compatibility).
	if call.endpoint is _attr(_READ_DOC) and "run_method" in form and flow_doctype(call.arguments.get("doctype")):
		_refuse()
	from sopho_lms.public_access import in_test_module

	# The function itself, for the relays and runners below: a route's own (call.function), else the
	# one Frappe resolves for the name -- a doctype's controller function too; a test module's never
	# imported here (public_access refuses it by its name; closed_method an override's to one).
	function = call.function
	if function is None:
		if not isinstance(call.method, str) or not call.method:
			return
		if call.doctype is None and (in_test_module(call.method) or in_test_module(_target(call.method))):
			return
		if call.doctype is not None and in_test_module(_doctype_target(call.doctype, call.method) or ""):
			return
		function = _function_of(call.method, doctype=call.doctype)
	if function is None:
		return
	relays = _relays()
	# By identity: a function the name resolves to can be any attribute (a list is no dict key).
	argument = next((argument for relay, argument in relays if function is relay), None)
	named = form.get(argument) if argument else None
	if isinstance(named, str) and named and _relay_runs_closed(named, relays):
		_refuse()
	runners = _document_method_runners()
	if function in runners and flow_doctype(_doctype_of(_document_argument(function, form))):
		_refuse()
	if function is _attr(_EXECUTE_EVENT) and closed_job(_name_of(form.get("doc"))):
		_refuse()


# Frappe's whitelisted functions that run another whitelisted function the request names: the
# function -> the argument naming it (upload_file reads `method` from the request's form). Frappe
# runs the named function itself, past the hooks of a request: _relay_runs_closed checks it. Found by
# grepping the framework 16.62.2 and 16.68 for `frappe.get_attr(`, `frappe.call(` and
# `override_whitelisted_method(` and reading the whitelisted functions among the hits (`frappe.client.
# validate_link_and_fetch` hands its `query` to search_widget) -- the list is what that read found,
# not a proof that no other exists; check() reports a relay that changed, and the sources of a new
# framework version are read again.
RELAYS = {
	"frappe.handler.upload_file": "method",
	"frappe.model.mapper.make_mapped_doc": "method",
	"frappe.model.mapper.map_docs": "method",
	"frappe.desk.search.search_widget": "query",
	"frappe.desk.search.search_link": "query",
	"frappe.client.validate_link_and_fetch": "query",
	"frappe.desk.treeview.get_all_nodes": "tree_method",
}
# A name a relay is asked to run, as a dotted path of identifiers (a guest's form is sanitized later).
_DOTTED_NAME = re.compile(r"[^\W\d]\w*(?:\.[^\W\d]\w*)*")
# Relays whose argument is no parameter of the function (it reads the request's form).
_FORM_RELAYS = ("frappe.handler.upload_file",)
# The routes that run a document's whitelisted method named in the request (v1's `/api/resource/
# <doctype>/<name>` POST with run_method, v2's `/api/v2/document/<doctype>/<name>/method/<m>`), and
# the functions that do so for a document the request gives (`run_doc_method`: the handler's by
# `/api/method/run_doc_method` and `cmd`, with `docs` or `dt`; v2's by `/api/v2/method/run_doc_method`,
# with `document`).
_DOCUMENT_METHOD_ENDPOINTS = ("frappe.api.v1.execute_doc_method", "frappe.api.v2.execute_doc_method")
_DOCUMENT_METHOD_RUNNERS = ("frappe.handler.run_doc_method", "frappe.api.v2.run_doc_method")
# The API map's RPC routes, which cross_site.api_call reads the method's name of (by these endpoints).
_RPC_ENDPOINTS = ("frappe.api.v1.handle_rpc_call", "frappe.api.v2.handle_rpc_call")
# v1's read of a document, which runs `run_method` when the request names one.
_READ_DOC = "frappe.api.v1.read_doc"
# The route of v2's run_doc_method (a lambda: checked by its rule in the API map).
_RUN_DOC_METHOD_RULE = "/api/v2/method/run_doc_method"
# A System Manager's run of a scheduled job by hand (enqueued past `stopped`).
_EXECUTE_EVENT = "frappe.core.doctype.scheduled_job_type.scheduled_job_type.execute_event"


def _attr(name: str):
	try:
		return frappe.get_attr(name)
	except Exception:
		return None


def _relays() -> list:
	"""RELAYS as (function, argument) pairs (one the framework no longer has is left out; check() says
	so). A list, compared by identity: a function is not assumed hashable."""
	return [(function, argument) for name, argument in RELAYS.items() if (function := _attr(name)) is not None]


def _relay_runs_closed(named: str, relays: list) -> bool:
	"""Whether a relay asked to run the name would run what is closed: a test module's function, a
	closed module's, or one that must never run through a relay -- another relay (it runs what it is
	told: the mapper's make_mapped_doc named to map_docs, which runs its `source_names` as the
	function), a document-method runner or the run by hand of a scheduled job (their own checks read
	the request's arguments of the function the request names, not of one a relay is told to run). Both
	the name as given and its override are checked, whichever the framework version follows (16.68's
	search_widget follows an override, 16.62.2's does not). A name that is no dotted path of
	identifiers is refused: a guest's form is sanitized after this hook (`<script>x</script>` taken out
	of a name), and the name that results is the one the relay runs."""
	from sopho_lms.public_access import in_test_module

	if not _DOTTED_NAME.fullmatch(named) or in_test_module(named):
		return True
	never = (*(relay for relay, _ in relays), *_document_method_runners(), *filter(None, (_attr(_EXECUTE_EVENT),)))
	for name in dict.fromkeys((named, _target(named))):
		if in_test_module(name) or closed_method(name, follows_override=False):
			return True
		function = _function_of(name, follows_override=False)
		if function is not None and any(function is other for other in never):
			return True
	return False


def _overridden_relays(overrides) -> list[str]:
	"""The names in `overrides` (hooks.override_whitelisted_methods) that reach a relay and that an app
	sends to a function that is no longer that relay."""
	relays = [relay for relay, _ in _relays()]
	found = []
	for name in overrides:
		own = _function_of(name, follows_override=False)
		if any(own is relay for relay in relays) and _function_of(name) is not own:
			found.append(name)
	return found


def _document_method_endpoints() -> tuple:
	return tuple(function for name in _DOCUMENT_METHOD_ENDPOINTS if (function := _attr(name)) is not None)


def _document_method_runners() -> tuple:
	return tuple(function for name in _DOCUMENT_METHOD_RUNNERS if (function := _attr(name)) is not None)


def flow_doctype(doctype) -> bool:
	"""Whether the doctype is one of Flow's (FLOW_DOCTYPES, or a doctype of Flow's module: its child
	tables too)."""
	if not isinstance(doctype, str) or not doctype:
		return False
	return doctype in FLOW_DOCTYPES or frappe.db.get_value("DocType", doctype, "module") == FLOW_MODULE


def _parsed(value):
	if isinstance(value, str):
		try:
			return frappe.parse_json(value)
		except Exception:
			return value
	return value


def _document_argument(function, form):
	"""The document a run_doc_method would run a method of, as that function picks it: the
	handler's `dt` when given, else its `docs`; v2's `document`."""
	if function is _attr("frappe.api.v2.run_doc_method"):
		return form.get("document")
	return form.get("dt") or form.get("docs")


def _doctype_of(value) -> str | None:
	"""A document's doctype as run_doc_method reads it: `dt` itself, `docs` / `document` a document
	(a dict, or its JSON)."""
	value = _parsed(value)
	if isinstance(value, dict):
		value = value.get("doctype")
	return value if isinstance(value, str) else None


def _name_of(value) -> str | None:
	"""execute_event's `doc` (JSON of the job): its name."""
	value = _parsed(value)
	name = value.get("name") if isinstance(value, dict) else None
	return name if isinstance(name, str) else None


def closed_job(name) -> bool:
	"""Whether the Scheduled Job Type of that name runs a method of CLOSED_MODULES."""
	if not isinstance(name, str) or not name:
		return False
	row = frappe.db.get_value("Scheduled Job Type", name, ["method", "server_script"], as_dict=True)
	return bool(row) and runs_closed_module(row.method, row.server_script)


def runs_closed_module(method, server_script=None) -> bool:
	"""Whether a scheduled job runs a function of CLOSED_MODULES: by its method -- a Server Script's
	job (Scheduler Event) runs its script, whatever the name the framework made for it."""
	return not server_script and closed_module((method or "").rpartition(".")[0])


def closed_method(method: str, doctype: str | None = None, follows_override: bool = True) -> bool:
	"""Whether the function Frappe would run for the method's name is in CLOSED_MODULES -- or, when it
	cannot be resolved here, whether the name Frappe runs is in one (Frappe then fails the request
	too). With `doctype` (v2's `/method/<doctype>/<method>`): a method of a Flow doctype is refused
	whether it resolves or not, another doctype's by its controller module's function. A test
	module's name asked for is left to public_access's refusal (not imported here; a relay's is refused
	by refuse_closed_methods); one an override sends a name to is refused here. A name Frappe runs without a dot (its own commands: ping, login, upload_file,
	run_doc_method -- an app's override of one is followed) is not looked up. `follows_override`
	False: the name as it is (a relay's check looks at the name and its override apart)."""
	from sopho_lms.public_access import in_test_module

	if doctype is not None:
		if flow_doctype(doctype):
			return True
		target = _doctype_target(doctype, method)
		if target is None:
			return False  # no such doctype's module: Frappe fails the request itself
		if in_test_module(target):
			# An override of the controller's name to a test module's function (not imported here).
			return True
		return closed_module(_module_of(method, doctype=doctype))
	if not isinstance(method, str) or not method:
		return False
	target = _target(method) if follows_override else method
	if in_test_module(method) or "." not in target:
		return False
	if in_test_module(target):
		# An override to a test module's function: public_access refuses by the name asked for only.
		return True
	module = _module_of(method, follows_override=follows_override)
	if module is None:
		return closed_module(target.rpartition(".")[0]) or closed_module(method.rpartition(".")[0])
	return closed_module(module)


def _refuse():
	frappe.flags.disable_traceback = True
	frappe.throw(_("This is not available on this site."), Closed)


def _function_of(method: str, doctype: str | None = None, follows_override: bool = True):
	"""The function Frappe would run for the method's name (its override first, as frappe.handler
	and the API do; a name without a dot is one of frappe.handler's commands; with `doctype`, v2's
	doctype method in the doctype's controller module); None when Frappe would not find one (it
	refuses the request itself). A message the failed look left (frappe.get_attr throws for a name
	whose first part is no app) is taken back: the request's own answer must not carry it."""
	messages = getattr(frappe.local, "message_log", None)
	before = len(messages) if isinstance(messages, list) else None
	try:
		if doctype is not None:
			from frappe.modules.utils import load_doctype_module

			method = f"{load_doctype_module(doctype).__name__}.{method}"
		target = frappe.override_whitelisted_method(method) if follows_override else method
		if "." not in target:
			from frappe import handler

			return getattr(handler, target, None)
		return frappe.get_attr(target)
	except Exception:
		if before is not None and isinstance(getattr(frappe.local, "message_log", None), list):
			del frappe.local.message_log[before:]
		return None


def _doctype_target(doctype: str, method: str) -> str | None:
	"""The name Frappe runs for v2's `/method/<doctype>/<method>`: the controller module's function,
	its override first; None when the doctype has no module (Frappe fails the request)."""
	messages = getattr(frappe.local, "message_log", None)
	before = len(messages) if isinstance(messages, list) else None
	try:
		from frappe.modules.utils import load_doctype_module

		return _target(f"{load_doctype_module(doctype).__name__}.{method}")
	except Exception:
		if before is not None and isinstance(getattr(frappe.local, "message_log", None), list):
			del frappe.local.message_log[before:]
		return None


def _target(method: str) -> str:
	"""The name Frappe runs for the method's name (its override, read from the hooks: no import)."""
	try:
		target = frappe.override_whitelisted_method(method)
	except Exception:
		return method
	return target if isinstance(target, str) else method


def _module_of(method: str, doctype: str | None = None, follows_override: bool = True) -> str | None:
	"""The module of the function Frappe would run for the method's name (_function_of); None when
	Frappe would not find one, or for one of frappe.handler's own commands (a name without a dot)."""
	if doctype is None and "." not in (_target(method) if follows_override else method):
		return None
	function = _function_of(method, doctype=doctype, follows_override=follows_override)
	return getattr(function, "__module__", None) if function is not None else None


def closed_module(module: str | None) -> bool:
	return isinstance(module, str) and any(module == name or module.startswith(name + ".") for name in CLOSED_MODULES)


def no_permission(doc=None, ptype=None, user=None, debug=False) -> bool:
	"""has_permission (Flow's doctypes): refused, to anyone the framework asks the hooks for."""
	return False


def no_rows(user=None, doctype=None) -> str:
	"""permission_query_conditions (Flow's doctypes): no row in any list."""
	return "1=0"


def keep_switched_off(doc, method=None):
	"""before_validate (FLOW_SWITCHES' doctypes): a save -- any route, Administrator's included, the
	framework's own sync of its built-in agents too -- leaves Flow's switches off."""
	for field in FLOW_SWITCHES.get(doc.doctype, ()):
		if doc.get(field):
			doc.set(field, 0)


def keep_jobs_stopped(doc, method=None):
	"""before_validate (Scheduled Job Type): a job of CLOSED_MODULES stays stopped by any save -- a
	System Manager's in the desk, the framework's own sync of the jobs, which saves a new one."""
	if runs_closed_module(doc.get("method"), doc.get("server_script")):
		doc.set("stopped", 1)


def doc_events() -> dict:
	"""hooks.doc_events entries for FLOW_SWITCHES' doctypes and the scheduled jobs."""
	return {**{doctype: {"before_validate": _SWITCH_HOOK} for doctype in FLOW_SWITCHES}, _JOB_DOCTYPE: {"before_validate": _JOB_HOOK}}


def permission_hooks() -> tuple[dict, dict]:
	"""(has_permission, permission_query_conditions) for hooks.py."""
	return {doctype: _PERMISSION_HOOK for doctype in FLOW_DOCTYPES}, {doctype: _QUERY_HOOK for doctype in FLOW_DOCTYPES}


def redirects() -> list[dict]:
	"""hooks.website_redirects: the `/flow` page (also as `/flow.html`) and its routes -> the desk
	(302); a page of another name that starts so (`/flow.pdf`, `/flowchart`) is not touched."""
	return [{"source": rf"{re.escape(FLOW_PAGE)}(?:/.*|(?:[ /]*\.html)*)", "target": "/app", "redirect_http_status": 302}]


# --- After install and every migrate -------------------------------------------------------------


def apply():
	"""Flow's switches off (FLOW_SWITCHES), MCP off, the gateway's OAuth client deleted. Written past
	the documents' hooks (a Flow Model's validate may ask its provider), only where they differ."""
	for doctype, fields in FLOW_SWITCHES.items():
		if not frappe.db.exists("DocType", doctype):
			continue
		meta = frappe.get_meta(doctype)
		for field in fields:
			if meta.has_field(field) and frappe.db.exists(doctype, {field: 1}):
				frappe.db.set_value(doctype, {field: 1}, field, 0, update_modified=False)
	_clear_flow_caches()
	stop_jobs()
	doctype, field = MCP_SWITCH
	if frappe.get_meta(doctype).has_field(field) and frappe.db.get_single_value(doctype, field):
		frappe.db.set_single_value(doctype, field, 0)
		frappe.clear_cache(doctype=doctype)
	for client in gateway_clients():
		for linked in ("OAuth Bearer Token", "OAuth Authorization Code"):
			if not frappe.db.exists("DocType", linked):
				continue
			# Read first, plainly (the `client` column has no index: a locking delete by it would scan
			# and lock the other clients' rows), then by name -- usually there is none.
			names = frappe.get_all(linked, filters={"client": client}, pluck="name")
			if names:
				frappe.db.delete(linked, {"name": ["in", names]})
		frappe.delete_doc("OAuth Client", client, ignore_permissions=True, force=True, delete_permanently=True)


def _clear_flow_caches():
	"""The framework's own clearing of Flow's "can chat" and of its triggers' cache (now and after the
	transaction ends; the rows were written past the documents' hooks), the key alone where gone."""
	try:
		from frappe.flow.lib.model import clear_enabled_cache
	except ImportError:
		frappe.cache.delete_value(_FLOW_ENABLED_CACHE_KEY)
	else:
		clear_enabled_cache()
	try:
		from frappe.flow.triggers.triggers import clear_trigger_cache
	except ImportError:
		return
	clear_trigger_cache()


def gateway_clients() -> list[str]:
	"""LMS's client for the gateway (by its name), and any OAuth client with a redirect to the
	gateway's host (each of its redirect URIs read as an address: the host itself, not a mention)."""
	if not frappe.db.exists("DocType", "OAuth Client"):
		return []
	names = set(frappe.get_all("OAuth Client", filters={"name": GATEWAY_CLIENT}, pluck="name"))
	for row in frappe.get_all("OAuth Client", filters={"redirect_uris": ["like", f"%{GATEWAY_HOST}%"]}, fields=["name", "redirect_uris"]):
		if any(_host(uri) == GATEWAY_HOST for uri in (row.redirect_uris or "").split()):
			names.add(row.name)
	return sorted(names)


def _host(uri: str) -> str | None:
	try:
		return urlsplit(uri.strip()).hostname
	except ValueError:
		return None


def stop_jobs():
	"""The scheduled jobs of CLOSED_MODULES stopped: after every migrate (apply), and after an install's
	sync of the jobs, which runs after after_install (install.after_sync)."""
	for job in running_jobs():
		frappe.db.set_value("Scheduled Job Type", job, "stopped", 1, update_modified=False)


def _route_problems() -> list[str]:
	"""The framework's API map still routes a document's method to the endpoints refused here (by
	their functions; v2's run_doc_method, a lambda, by its rule), and upload_file to its own."""
	from frappe.api import API_URL_MAP

	rules = list(API_URL_MAP.iter_rules())
	endpoints, paths = {rule.endpoint for rule in rules}, {rule.rule for rule in rules}
	problems = [
		f"closed: the framework's API map no longer routes to {name} -- look anew for how it names a method"
		for name in (*_RPC_ENDPOINTS, *_DOCUMENT_METHOD_ENDPOINTS, _READ_DOC, "frappe.handler.upload_file")
		if (function := _attr(name)) is not None and function not in endpoints
	]
	# A relay still takes the argument naming the function (upload_file reads its form, not an argument).
	import inspect

	for name, argument in RELAYS.items():
		function = _attr(name)
		if name in _FORM_RELAYS or function is None:
			continue
		try:
			parameters = inspect.signature(inspect.unwrap(function)).parameters
		except (TypeError, ValueError):
			problems.append(f"closed: {name}'s arguments cannot be read -- look anew for what it runs")
			continue
		if argument not in parameters:
			problems.append(f"closed: {name} no longer takes {argument} -- look anew for what it runs")
	if _RUN_DOC_METHOD_RULE not in paths:
		problems.append(f"closed: the framework's API map has no {_RUN_DOC_METHOD_RULE} -- look anew for its document method routes")
	return problems


def running_jobs() -> list[str]:
	"""The scheduled jobs of CLOSED_MODULES that are not stopped (Scheduled Job Type names)."""
	return sorted(
		row.name
		for row in frappe.get_all("Scheduled Job Type", filters={"stopped": 0}, fields=["name", "method", "server_script"])
		if runs_closed_module(row.method, row.server_script)
	)


# --- check() -------------------------------------------------------------------------------------


def check() -> list[str]:
	"""What is open again (the module's docstring); egress.check() counts these lines."""
	problems = []
	if _REQUEST_HOOK not in (frappe.get_hooks("before_request") or []):
		problems.append(f"closed: the before_request hook {_REQUEST_HOOK} is gone -- Flow's methods, MCP and the trial feedback answer")
	switches = frappe.get_hooks("doc_events") or {}
	for doctype in FLOW_SWITCHES:
		if _SWITCH_HOOK not in ((switches.get(doctype) or {}).get("before_validate") or []):
			problems.append(f"closed: the before_validate hook of {doctype} is gone -- a save may switch Flow on")
	if _JOB_HOOK not in ((switches.get(_JOB_DOCTYPE) or {}).get("before_validate") or []):
		problems.append(f"closed: the before_validate hook of {_JOB_DOCTYPE} is gone -- a save may start a closed module's job")
	problems += [
		f"closed: {name} is gone -- look anew for what runs a function the request names"
		for name in (*RELAYS, *_RPC_ENDPOINTS, *_DOCUMENT_METHOD_ENDPOINTS, _READ_DOC, *_DOCUMENT_METHOD_RUNNERS, _EXECUTE_EVENT)
		if _attr(name) is None
	]
	# An app's override of a name that reaches a relay (its own, the short `upload_file`, the v2
	# re-export) that runs another function in its place: the relay's argument is no longer read (the
	# function a request runs is no relay by identity). An override to another name of the same relay
	# is harmless.
	overridden = frappe.get_hooks("override_whitelisted_methods") or {}
	problems += [
		f"closed: {name}, a relay, is overridden by an app ({overridden[name]}) -- what it is asked to run is no longer checked: look anew"
		for name in _overridden_relays(overridden)
	]
	problems += _route_problems()
	problems += [
		f"closed: the scheduled job {job} of a closed module runs (closed_features.apply stops it)"
		for job in running_jobs()
	]
	permission, query = frappe.get_hooks("has_permission") or {}, frappe.get_hooks("permission_query_conditions") or {}
	for doctype in FLOW_DOCTYPES:
		if _PERMISSION_HOOK not in permission.get(doctype, []) or _QUERY_HOOK not in query.get(doctype, []):
			problems.append(f"closed: the permission hooks of {doctype} are gone -- Flow's documents are open")
	tables = set(frappe.get_all("DocType", filters={"module": FLOW_MODULE, "istable": 1}, pluck="name"))
	for doctype in sorted(set(frappe.get_all("DocType", filters={"module": FLOW_MODULE}, pluck="name")) - tables - set(FLOW_DOCTYPES)):
		problems.append(f"closed: {doctype} is a doctype of Flow not in closed_features.FLOW_DOCTYPES -- its documents are open")
	if not any(rule.get("source") == redirects()[0]["source"] for rule in frappe.get_hooks("website_redirects") or []):
		problems.append("closed: the redirect of the /flow page is gone")
	for doctype, fields in FLOW_SWITCHES.items():
		if not frappe.db.exists("DocType", doctype):
			continue
		meta = frappe.get_meta(doctype)
		for field in fields:
			if meta.has_field(field) and (count := frappe.db.count(doctype, {field: 1})):
				problems.append(f"closed: {count} {doctype} row(s) with {field} on -- Flow (closed_features.apply sets it to 0)")
	try:
		from frappe.flow.lib.model import is_enabled
	except ImportError:
		is_enabled = None
	if is_enabled is not None:
		if is_enabled():
			problems.append("closed: Flow can chat on this site (frappe.flow.lib.model.is_enabled) -- a model, a provider or ai_keys")
	doctype, field = MCP_SWITCH
	if not frappe.get_meta(doctype).has_field(field):
		problems.append(f"closed: {doctype}.{field} is gone -- look for the MCP server's switch anew")
	elif frappe.db.get_single_value(doctype, field):
		problems.append(f"closed: {doctype}.{field} is on -- the MCP server lets AI apps read and write the site")
	problems += [
		f"closed: the OAuth client {client} of the upstream MCP gateway is on the site (closed_features.apply deletes it)"
		for client in gateway_clients()
	]
	return problems
