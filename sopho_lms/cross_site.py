# SPDX-FileCopyrightText: 2026 Egor Surov
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Requests another site makes the visitor's browser send (docs/site-policy.md, "Requests from other sites").

A company site is a subdomain of one shared domain: every other company site is same-site to it,
and the browser sends the `sid` cookie (SameSite=Lax) with a top-level navigation from any of
them -- and from any other site, for a GET. Frappe's CSRF check covers only an unsafe request
that carries a session with a CSRF token; a whitelisted method answers GET by default, so a link
or a redirect elsewhere can run a method as the visitor, and a cross-site POST to the login signs
the visitor in as someone else (login CSRF: Frappe logs in inside HTTPRequest, before any
before_request hook and with no CSRF check, as the visitor has no session yet).

The browser says where a request comes from in `Sec-Fetch-Site`. Every request a browser sends
from another site (`cross-site`) or from a neighbouring company site (`same-site`) is refused
here when it:
- calls a method, by any entrance Frappe offers: `?cmd=` (in the query or the body, on any path:
  frappe.app routes it before any path, after the before_request hooks), and every path under `/api/` -- `/api/method`,
  `/api/v1/method`, `/api/v2/method` and the document, resource and MCP routes, which call
  document methods or write -- unless the method is one a mail or another site reaches by design
  (CROSS_SITE_METHODS, and the site config key sopho_lms_cross_site_methods);
- signs in (`/api/method/login`, `cmd=login`): refused in the before_login trigger, which
  LoginManager runs before it reads the credentials -- before a session is made or a failed
  attempt counted;
- writes (any method but GET and HEAD: POST, PUT, PATCH, DELETE, the framework's QUERY) anywhere
  else -- a page, a form -- unless its path is one a
  connector gives (exempt_paths: the paths the Sopho tool posts to across sites by design, e.g.
  the LTI connector's Deep Linking return).
A request without the header (an older browser, a machine client: the connector's token and score
endpoints) and a request of the site's own pages (`same-origin`) or typed in by the visitor
(`none`) pass. The refusal is 403 and its answer sets and deletes no cookie: a cross-site POST
comes without the Lax cookie, as Guest, and Frappe's `sid=Guest` would sign the visitor out.

A link to a method in a mail of this site's -- the invitation, the certificate, a personal data
download, a workflow action (CONFIRMABLE_METHODS, nothing else) -- opened from a web
mail or another site is a top-level navigation (GET or HEAD, `Sec-Fetch-Mode: navigate`,
`Sec-Fetch-Dest: document`). It is not run either: its 403 is a page of this site that names the
action and asks the visitor to continue, with a link to the same URL. Only a click on that page
runs the method -- the browser then sends `same-origin`. Any other method -- a whitelisted method
answers GET by default, and some commit by themselves (a GET is otherwise rolled back) or act
outside the database -- and a sign-in return (a social sign-in's, the e-mailed sign-in link, the
LDAP sign-in) get the plain 403: a page for them would put the method one click away from any
site. The page runs nothing, sets and deletes no cookie and may not be framed (X-Frame-Options,
frame-ancestors), and its link becomes active only after the page has been visible and focused
for a second: another site can neither run the method (the invitation signs in as the invited
user: login CSRF) nor plant or drop a session by navigating to it, nor put the link under the
visitor's click (clickjacking, a double click timed to open the page). The sign-in itself
(`/api/method/login`) is refused in before_login before this page is reached.
"""

import base64
import hashlib
import html
import re
from urllib.parse import quote

import frappe
from frappe import _
from werkzeug.exceptions import HTTPException
from werkzeug.wrappers import Response

TRUSTED_FETCH_SITES = ("same-origin", "none")
# A request of any other method (POST, PUT, PATCH, DELETE; QUERY, which the framework 16.68 takes
# as safe -- no CSRF check -- with a body; one no browser form sends) writes, as far as this module
# is concerned: refused from another site on any path. OPTIONS (a preflight) passes.
SAFE_HTTP_METHODS = ("GET", "HEAD")

# Methods a browser reaches from another site by design, all safe to run so: the ping, and the
# links and the read receipt in Frappe's own e-mails (an unsubscribe link carries its signature).
# A site that turns on a feature whose callbacks come from another site (social login, a
# payment gateway's return) adds their methods in the site config key below -- knowing that a
# login callback reached cross-site is a way to sign the visitor in as someone else.
CROSS_SITE_METHODS = frozenset(
	{
		"ping",
		"frappe.ping",
		"frappe.email.queue.unsubscribe",
		"frappe.core.doctype.communication.email.mark_email_as_seen",
	}
)
METHODS_CONFIG = "sopho_lms_cross_site_methods"

# The links Frappe's and LMS's own mails put a method in, and the action each one is, as the
# confirmation page names it: only these get the page when opened from another site. A method
# another app runs in place of one of these (override_whitelisted_methods) gets the plain 403.
CONFIRMABLE_METHODS = {
	# The invitation mail (User Invitation): accepting it signs in as the invited user.
	"frappe.core.api.user_invitation.accept_invitation": "accept an invitation to this site",
	# LMS's certificate mail.
	"frappe.utils.print_format.download_pdf": "download a document (a certificate)",
	# The personal data download mail (Frappe's own hooks run frappe.handler's download_file for it:
	# _FRAPPE_TARGETS).
	"frappe.utils.file_manager.download_file": "download your personal data",
	# (Frappe's personal data deletion mail: its link is overridden, privacy_requests.confirm_deletion --
	# from another site, the plain refusal.)
	# The workflow action mail: the method answers Frappe's own page to confirm the action on.
	"frappe.workflow.doctype.workflow_action.workflow_action.apply_action": "open a workflow action",
}

# A mail's method Frappe's own hooks (override_whitelisted_methods) run another method for.
_FRAPPE_TARGETS = {"frappe.utils.file_manager.download_file": "download_file"}

# The connector's paths a tool posts to from another site (docs/connector-interface.md): the site
# config key (a list of paths), which the connector writes.
PATHS_CONFIG = "sopho_connector_cross_site_paths"

# A rule of the framework's API map under `method/` (api_call reads a route of its own for one
# name -- v2's login, ping, upload_file... -- by its rule's text; the RPC routes by their endpoints).
# Every path under /api/ is a call, refused cross-site whatever it names.
_METHOD_PATH = re.compile(r"^/api/(?:v1/|v2/)?method/(.+)$")

_REFUSED_KEY = "sopho_lms.cross_site_refused"


class CrossSiteRefused(frappe.PermissionError):
	http_status_code = 403


class ConfirmationPage(HTTPException):
	"""The confirmation page, answered in place of the method -- still a refusal, 403 (a browser shows
	the page whatever the status) -- (frappe.app.application answers an
	HTTPException with its own response, rolls the transaction back and runs after_request)."""

	code = 403


# The page's one script: the link becomes active only after the page has been shown and focused
# for a whole second without a break -- hidden, or another window in front (blur), drops the link
# and the count starts again. A click meant for another window (a double click whose first half
# closes it, the page opened underneath, visible but unfocused) lands on no link. Allowed by its
# hash alone.
_ENABLE_SCRIPT = (
	"(function(){var a=document.getElementById('go'),b=document.getElementById('blocked'),t=null;"
	"if(b){b.parentNode.removeChild(b);}"
	"function ready(){return document.visibilityState==='visible'&&document.hasFocus();}"
	"function off(){if(t!==null){clearTimeout(t);t=null;}a.removeAttribute('href');"
	"a.setAttribute('aria-disabled','true');}"
	"function arm(){off();if(ready()){t=setTimeout(function(){t=null;if(ready()){"
	"a.setAttribute('href',a.getAttribute('data-href'));a.removeAttribute('aria-disabled');}},1000);}}"
	"window.addEventListener('focus',arm);window.addEventListener('blur',off);"
	"document.addEventListener('visibilitychange',arm);arm();})();"
)
_SCRIPT_HASH = base64.b64encode(hashlib.sha256(_ENABLE_SCRIPT.encode()).digest()).decode()
CONFIRMATION_HEADERS = {
	"Cache-Control": "no-store",
	"X-Frame-Options": "DENY",
	"X-Content-Type-Options": "nosniff",
	"Referrer-Policy": "no-referrer",
	"Content-Security-Policy": (
		f"default-src 'none'; script-src 'sha256-{_SCRIPT_HASH}'; frame-ancestors 'none'; "
		"base-uri 'none'; form-action 'none'"
	),
}


def fetch_site(request) -> str | None:
	"""The request's Sec-Fetch-Site, lower case; None without the header."""
	headers = getattr(request, "headers", None)
	value = headers.get("Sec-Fetch-Site") if headers is not None else None
	return value.strip().lower() if isinstance(value, str) else None


def from_another_site(request) -> bool:
	site = fetch_site(request)
	return site is not None and site not in TRUSTED_FETCH_SITES


def called_method(request, form_dict) -> tuple[bool, str | None]:
	"""(whether the request calls a method or an API route, the method's name when it names one
	-- None for an API route that names none). In the order frappe.app.application reads them:
	`cmd` first, on any path, then the /api/ paths, read as Frappe's API map routes them
	(api_call): a trailing slash, which the map lets past, is not part of the name; v2's
	`/method/<doctype>/<method>` is named "<doctype>/<method>"."""
	call = api_call(request, form_dict)
	return call.calls, call.name


class ApiCall:
	"""What a request calls, as Frappe would run it: `calls` (a method or an API route), `name`
	(the method's name the request gives, v2's doctype method as "<doctype>/<method>"; None when
	it names none), `method` and `doctype` (v2's `/method/<doctype>/<method>`: the two apart,
	`doctype` None otherwise), `endpoint` and `arguments` (the API map's route; None for `cmd`),
	`function` (what a route of its own for one name runs -- the framework looks no override up for
	it; None where the framework resolves the name, `cmd` and the RPC routes)."""

	__slots__ = ("calls", "name", "method", "doctype", "endpoint", "arguments", "function")

	def __init__(self, calls=False, name=None, method=None, doctype=None, endpoint=None, arguments=None, function=None):
		self.calls, self.name, self.method, self.doctype = calls, name, method, doctype
		self.endpoint, self.arguments, self.function = endpoint, arguments or {}, function


def api_call(request, form_dict) -> ApiCall:
	"""The request's call (ApiCall): `cmd` first, on any path (frappe.app.application), then a path
	under /api/ matched by Frappe's own API map (frappe.api.API_URL_MAP, the one frappe.api.handle
	matches -- strict_slashes off: `/api/v2/method/<name>/` is <name>'s route) for the request's
	HTTP method. A path the map does not route is a call that names nothing (Frappe answers 404 or
	405 and runs nothing)."""
	cmd = form_dict.get("cmd") if form_dict is not None else None
	if cmd:
		name = cmd if isinstance(cmd, str) else None
		return ApiCall(True, name, name)
	path = getattr(request, "path", "") or ""
	if not path.startswith("/api/"):
		return ApiCall()
	route = _api_route(request, path)
	if route is None:
		return ApiCall(True)
	rule, arguments = route
	endpoint = rule.endpoint
	from frappe.api import v1, v2

	if endpoint is v1.handle_rpc_call:
		# v1 takes the part before a slash (frappe.api.v1.handle_rpc_call).
		name = str(arguments.get("method") or "").split("/")[0] or None
		return ApiCall(True, name, name, None, endpoint, arguments)
	if endpoint is v2.handle_rpc_call:
		method, doctype = arguments.get("method"), arguments.get("doctype")
		if doctype:
			return ApiCall(True, f"{doctype}/{method}", method, doctype, endpoint, arguments)
		return ApiCall(True, method, method, None, endpoint, arguments)
	# A route of its own for one name (v2's login, logout, ping, upload_file, run_doc_method): it runs
	# its endpoint, whatever an app's override says for the name -- run_doc_method's is a lambda
	# around v2.run_doc_method.
	match = _METHOD_PATH.match(rule.rule)
	name = match.group(1).rstrip("/") if match and "<" not in match.group(1) else None
	function = (v2.run_doc_method if name == "run_doc_method" else endpoint) if name else None
	return ApiCall(True, name, name, None, endpoint, arguments, function)


def _api_route(request, path):
	"""(rule, arguments) of Frappe's API map for the request, None when it routes none."""
	from frappe.api import API_URL_MAP

	method = getattr(request, "method", None) or "GET"
	environ = getattr(request, "environ", None)
	try:
		if isinstance(environ, dict):
			adapter = API_URL_MAP.bind_to_environ(environ)
			return adapter.match(return_rule=True, method=method)
		return API_URL_MAP.bind("localhost").match(path, method=method, return_rule=True)
	except HTTPException:
		return None


def cross_site_methods() -> frozenset:
	extra = frappe.conf.get(METHODS_CONFIG) or []
	if not isinstance(extra, list):
		return CROSS_SITE_METHODS
	return CROSS_SITE_METHODS | {name for name in extra if isinstance(name, str) and name}


# The sign-in returns: a social sign-in's (its `state` is not bound to the browser) and the
# e-mailed sign-in link, which sign the visitor in as whoever the link is for. Reached from another
# site they stay refused, page or not -- a site that turns one on lists it in METHODS_CONFIG.
SIGN_IN_PREFIXES = ("frappe.integrations.oauth2_logins.", "frappe.www.login.login_via_")
# The sign-in itself (`/api/method/login`, `cmd=login`): refused in before_login before this
# module's before_request runs; named here too, so it never gets the page whatever Frappe's order.
# The LDAP sign-in takes the credentials from the request and signs in past LoginManager.login (no
# before_login) and commits by itself.
SIGN_IN_METHODS = frozenset({"login", "frappe.integrations.doctype.ldap_settings.ldap_settings.login"})


def signs_in(method) -> bool:
	"""Whether the method -- or the one Frappe runs for it, or the one ip_limits stands in for -- is a
	sign-in return. An API route that names no method is not."""
	if not isinstance(method, str) or not method:
		return False
	names = {method}
	try:
		names.add(frappe.override_whitelisted_method(method))
	except Exception:
		pass
	from sopho_lms.ip_limits import overrides

	# A method ip_limits stands in for (e.g. the e-mailed link) is the sign-in it stands in for:
	# every name that override serves counts (a method and its URL aliases).
	served: dict[str, set] = {}
	for name, target in overrides().items():
		served.setdefault(target, set()).add(name)
	for name in list(names):
		names |= served.get(name, set())
	return any(
		isinstance(name, str) and (name in SIGN_IN_METHODS or name.startswith(SIGN_IN_PREFIXES)) for name in names
	)


def reachable_cross_site(method) -> bool:
	"""Whether the method may be called from another site: its name is in the list, and so is the
	method Frappe runs for it (an app's override_whitelisted_methods may put another one behind a
	listed name)."""
	if not isinstance(method, str) or not method:
		return False
	allowed = cross_site_methods()
	return method in allowed and frappe.override_whitelisted_method(method) in allowed


def confirmable(method) -> str | None:
	"""The action a mail's link to the method is (CONFIRMABLE_METHODS), when the method is one and
	Frappe runs it or its own target for it (no other app's override puts another method behind the
	name), and it is no sign-in; None otherwise."""
	if not isinstance(method, str) or method not in CONFIRMABLE_METHODS:
		return None
	runs = frappe.override_whitelisted_method(method)
	if runs not in (method, _FRAPPE_TARGETS.get(method)) or signs_in(method):
		return None
	return CONFIRMABLE_METHODS[method]


def check() -> list[str]:
	"""Site config values of METHODS_CONFIG these rules leave out (after every migrate): a key that is
	not a list, an entry that is not a method name; a listed method Frappe runs another one for
	that is not listed (unreachable: both names are needed); a listed sign-in return (reachable from
	any site: a deliberate choice, said again after every migrate). The connector's paths:
	paths_problems(), counted by connector.check_connectors (with the installed connectors)."""
	problems = []
	extra = frappe.conf.get(METHODS_CONFIG)
	if isinstance(extra, list):
		allowed = cross_site_methods()
		for name in extra:
			if not isinstance(name, str) or not name:
				continue
			try:
				target = frappe.override_whitelisted_method(name)
			except Exception:
				target = name
			if target not in allowed:
				problems.append(f"site config {METHODS_CONFIG}: {name!r} runs {target!r}, which is not listed (unreachable)")
			if signs_in(name):
				problems.append(f"site config {METHODS_CONFIG}: {name!r} signs in -- reachable from any site (login CSRF)")
	if extra is not None:
		if not isinstance(extra, list):
			problems.append(f"site config {METHODS_CONFIG} is not a list (ignored)")
		else:
			problems += [
				f"site config {METHODS_CONFIG}: {entry!r} is not usable (ignored)"
				for entry in extra
				if not (isinstance(entry, str) and entry)
			]
	return problems


def paths_problems() -> list[str]:
	"""The connector's paths in the site config (PATHS_CONFIG) that these rules leave out: a value that
	is not a list, an entry that is not a page's path."""
	value = frappe.conf.get(PATHS_CONFIG)
	if value is None:
		return []
	if not isinstance(value, list):
		return [f"site config {PATHS_CONFIG} is not a list (ignored)"]
	return [f"site config {PATHS_CONFIG}: {entry!r} is not usable (ignored)" for entry in value if not usable_path(entry)]


def exempt_paths() -> frozenset:
	"""The paths a connector lets a tool post to from another site: the site config key's. Only a
	page's path -- one leading "/", not the site's root, no query, not under /api/ (methods are never
	exempt)."""
	configured = frappe.conf.get(PATHS_CONFIG) or []
	if not isinstance(configured, list):
		return frozenset()
	return frozenset(path for path in configured if usable_path(path))


def usable_path(path) -> bool:
	return (
		isinstance(path, str)
		and path.startswith("/")
		and path != "/"
		and not path.startswith("//")
		and not path.startswith("/api/")
		and path != "/api"
		and not any(ch in path for ch in "?#\\ ")
		and path.isprintable()
	)


def refuse_cross_site_requests():
	"""before_request: the refusals above but the login's (before_login), and the confirmation page
	for a method's link the visitor followed. Runs after HTTPRequest (the session resumed, the CSRF
	check passed) and before Frappe calls anything."""
	request = getattr(frappe.local, "request", None)
	if request is None or request.method == "OPTIONS" or not from_another_site(request):
		return
	calls, method = called_method(request, frappe.local.form_dict)
	if calls:
		if reachable_cross_site(method):
			return
		# The page is for a mail's link to one of its methods; any other method, an API route that
		# names none, and a sign-in get the plain refusal.
		action = confirmable(method)
		if action and top_level_navigation(request) and plain_path(request, method):
			_confirm(request, action)
		_refuse(request, _("This request cannot be made from another site."))
	if request.method not in SAFE_HTTP_METHODS and request.path not in exempt_paths():
		_refuse(request, _("This form cannot be sent from another site."))


def refuse_cross_site_login(login_manager=None):
	"""before_login (LoginManager.login runs it first, before the credentials are read): no
	sign-in from another site's page."""
	request = getattr(frappe.local, "request", None)
	if request is not None and from_another_site(request):
		_refuse(request, _("Signing in from another site is not allowed."))


def drop_refused_cookies(response=None, request=None):
	"""after_request: the answer to a refused request sets and deletes no cookie."""
	request = request or getattr(frappe.local, "request", None)
	environ = getattr(request, "environ", None)
	if isinstance(environ, dict) and environ.get(_REFUSED_KEY):
		from sopho_lms.owner_policy import _drop_cookies

		_drop_cookies()


def plain_path(request, method: str) -> bool:
	"""Whether the page's link, once the browser normalizes it, still calls the method checked: a
	path without "." or ".." segments (WSGI hands "%2e%2e%2f" over decoded, and the link carries it
	literally) and, under /api/, the method's own path with nothing after the name (v1 calls the
	part before a slash)."""
	path = getattr(request, "path", "") or ""
	if not path.startswith("/") or any(segment in (".", "..") for segment in path.split("/")):
		return False
	if path.startswith("/api/"):
		return path in (f"/api/method/{method}", f"/api/v1/method/{method}", f"/api/v2/method/{method}")
	return True


def top_level_navigation(request) -> bool:
	"""A link or a redirect the visitor follows in the browser's own window or tab: GET or HEAD,
	Sec-Fetch-Mode navigate, Sec-Fetch-Dest document (a frame, an image, a script or a fetch says
	otherwise)."""
	headers = getattr(request, "headers", None)
	if headers is None or request.method not in ("GET", "HEAD"):
		return False
	mode, dest = headers.get("Sec-Fetch-Mode"), headers.get("Sec-Fetch-Dest")
	return (
		isinstance(mode, str)
		and isinstance(dest, str)
		and mode.strip().lower() == "navigate"
		and dest.strip().lower() == "document"
	)


def same_url(request) -> str:
	"""The request's own URL on this site, as a path (never another host: leading slashes are
	collapsed, so "//host/..." stays on this site)."""
	path = "/" + (getattr(request, "path", "") or "").lstrip("/")
	query = (getattr(request, "environ", None) or {}).get("QUERY_STRING") or ""
	if isinstance(query, str):
		# WSGI hands the raw bytes over as latin-1.
		query = query.encode("latin-1", "replace")
	# Escapes kept as they came; a raw byte a browser left unescaped is escaped.
	query = quote(query, safe="/:@!$&'()*+,;=-._~?%")
	url = quote(path, safe="/:@!$&'()*+,;=-._~")
	return f"{url}?{query}" if query else url


def confirmation_page(request, action: str) -> Response:
	host = (getattr(request, "host", "") or "").strip()
	title = _("Continue on this site?")
	text = _("You opened a link to {0} on {1} from another site or from a mail.").format(_(action), host)
	warning = _(
		"Continue only if you opened this link yourself, from a mail of this site you were expecting "
		"(an invitation, a certificate). A link someone else gave you may sign you in to their "
		"account or act in yours."
	)
	blocked = _(
		"If Continue does not become a link while this page is in front, scripts are blocked on it: "
		"open the mail's link in a browser that runs them."
	)
	lang = getattr(frappe.local, "lang", None) or "en"
	body = (
		f"<!DOCTYPE html><html lang='{html.escape(str(lang), quote=True)}'><head><meta charset='utf-8'>"
		"<meta name='referrer' content='no-referrer'><meta name='robots' content='noindex, nofollow'>"
		"<meta name='viewport' content='width=device-width, initial-scale=1'>"
		f"<title>{html.escape(title)}</title></head><body><h1>{html.escape(title)}</h1>"
		f"<p>{html.escape(text)}</p><p>{html.escape(warning)}</p>"
		f"<p><a id='go' aria-disabled='true' data-href='{html.escape(same_url(request), quote=True)}'>"
		f"{html.escape(_('Continue'))}</a></p>"
		f"<p id='blocked'>{html.escape(blocked)}</p>"
		f"<noscript><p>{html.escape(_('Turn on JavaScript to continue.'))}</p></noscript>"
		f"<script>{_ENABLE_SCRIPT}</script></body></html>"
	)
	return Response(body, status=403, content_type="text/html; charset=utf-8", headers=CONFIRMATION_HEADERS)


def _confirm(request, action: str):
	"""Answer the confirmation page in place of the method, with no cookie."""
	from sopho_lms.owner_policy import _drop_cookies

	environ = getattr(request, "environ", None)
	if isinstance(environ, dict):
		environ[_REFUSED_KEY] = True
	_drop_cookies()
	try:
		page = confirmation_page(request, action)
	except Exception:
		# The page could not be made: the plain refusal, never a 500.
		_refuse(request, _("This request cannot be made from another site."))
	raise ConfirmationPage(response=page)


def _refuse(request, message: str):
	from sopho_lms.owner_policy import _drop_cookies

	environ = getattr(request, "environ", None)
	if isinstance(environ, dict):
		environ[_REFUSED_KEY] = True
	_drop_cookies()
	frappe.flags.disable_traceback = True
	frappe.throw(message, CrossSiteRefused)
