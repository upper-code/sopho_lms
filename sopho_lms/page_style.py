# SPDX-FileCopyrightText: 2026 Egor Surov
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The look of the app's pages under /sopho/ (www/sopho/*.html, templates/sopho_page.html): one
stylesheet of the app's own, `public/css/sopho_pages.css`, and the LMS SPA's light or dark theme
(`public/js/sopho_theme.js`, in <head>: LMS keeps the choice in the browser's localStorage, which
the server cannot read), served by the bench's web server from
`sites/assets/sopho_lms/` (the link `bench build` makes to the app's
`public/` folder), and the links back into LMS's SPA.

The stylesheet is a plain file, not an esbuild bundle: no build step is needed for it to be served,
and a bench that never built the app still renders every page (unstyled, but whole). Its URL
carries a hash of its content (`?v=`), so a browser and a proxy that keep /assets/ for long never
serve an old copy after an update. Nothing is loaded from another host, and the pages carry no
inline style (no `style` attribute, no <style> element of their own) and no inline script of
this module (the theme is a file).

add_page_style (the update_website_context hook) puts the stylesheet, the theme's script and the
body class `sopho-page` on every page rendered for these paths -- Frappe's own error and refusal pages
answered there (404, 403, a 409 of the gradebook) included, which the stylesheet restyles
only under that class. Frappe's account pages reached from /me (THEMED_PATHS) get the theme's
script alone. The CSV export's refusal page (gradebook.refusal_page) links both itself."""

import functools
import hashlib
import os

import frappe

STYLESHEET = "/assets/sopho_lms/css/sopho_pages.css"
THEME_SCRIPT = "/assets/sopho_lms/js/sopho_theme.js"
BODY_CLASS = "sopho-page"
# The paths of this app's pages (hooks.website_route_rules and www/sopho/): a path is one of them
# when it is the prefix itself or goes on below it.
PAGE_PATHS = (
	"/sopho/gradebook",
	"/sopho/course",
	"/sopho/p",
	"/sopho/placement",
	"/sopho/results",
	"/sopho/privacy",
	"/sopho/source",
)


def asset_file(url: str) -> str | None:
	"""The file a /assets/sopho_lms/ URL is served from (the link to the app's public/ folder);
	None for any other URL."""
	prefix = "/assets/sopho_lms/"
	path = url.split("?", 1)[0]
	if not path.startswith(prefix):
		return None
	return os.path.join(frappe.get_app_path("sopho_lms", "public"), *path[len(prefix) :].split("/"))


@functools.cache
def _version(url: str) -> str:
	try:
		with open(asset_file(url), "rb") as source:
			return hashlib.sha256(source.read()).hexdigest()[:12]
	except (OSError, TypeError):
		return "0"


def versioned(url: str) -> str:
	"""The asset's URL with its content's hash (read once per process: a new version of the app
	comes with a restart)."""
	return f"{url}?v={_version(url)}"


def stylesheet_url() -> str:
	return versioned(STYLESHEET)


def theme_script_url() -> str:
	return versioned(THEME_SCRIPT)


# Frappe's own account pages, reached from /me (Frappe's "My Account"): they follow
# [data-theme="dark"] by themselves (website.bundle.css), so they get the theme's script only --
# nothing else of the app's look.
THEMED_PATHS = ("/me", "/update-profile", "/update-password", "/third_party_apps")


def _under(path, prefixes) -> bool:
	"""Whether the path is one of the prefixes or below one -- read as Frappe's resolver reads a
	page's path: a trailing slash, a `.html` ending and the case of the letters do not matter
	(/sopho/gradebook.html is the list of gradebooks; /sopho/placement?placement= the placement's
	page)."""
	if not isinstance(path, str):
		return False
	path = path.strip().lower().rstrip("/")
	if path.endswith(".html"):
		path = path[: -len(".html")]
	path = path or "/"
	return any(path == prefix or path.startswith(prefix + "/") for prefix in prefixes)


def is_page_path(path) -> bool:
	return _under(path, PAGE_PATHS)


def is_themed_path(path) -> bool:
	"""A path that gets the LMS SPA's theme: the app's pages and Frappe's account pages."""
	return _under(path, PAGE_PATHS + THEMED_PATHS)


def add_page_style(context):
	"""update_website_context: on a page of the app's paths the stylesheet, the theme's script and
	the body class; on Frappe's account pages (THEMED_PATHS) the theme's script alone. Never fails
	a page (an error page included): anything unexpected leaves it as Frappe renders it."""
	try:
		request = getattr(frappe.local, "request", None)
		path = getattr(request, "path", None) if request is not None else None
		if not isinstance(context, dict) or not is_themed_path(path):
			return
		# Never kept in Frappe's page cache (a 404's is one for every path): the page's look
		# depends on the path asked for.
		context["no_cache"] = 1
		# The theme before the first paint: a script file at the top of <head> -- head_html, which
		# templates/includes/head.html prints before the stylesheets, as every page does (some,
		# update-password.html and error.html, replace the block head_include), after the Website
		# Settings' own head_html.
		script = f'<script src="{theme_script_url()}"></script>'
		head = str(context.get("head_html") or "")
		if script not in head:
			context["head_html"] = head + script
		if not is_page_path(path):
			return
		url = stylesheet_url()
		# A new list: the one in the context may be the hooks' own, shared between requests.
		links = [link for link in (context.get("web_include_css") or []) if link != url]
		context["web_include_css"] = [*links, url]
		classes = str(context.get("body_class") or "").split()
		if BODY_CLASS not in classes:
			context["body_class"] = " ".join([*classes, BODY_CLASS])
	except Exception:
		return


def skip_page_cache():
	"""before_request: a page of these paths is neither read from nor written to Frappe's page
	cache (website_page::<path>, one entry for every 404): served from a cache filled for another
	path, it would carry that path's look."""
	request = getattr(frappe.local, "request", None)
	if request is not None and is_themed_path(getattr(request, "path", None)):
		frappe.local.no_cache = 1


def lms_url(path: str = "") -> str:
	"""The address of an LMS SPA page under the site's lms_path (LMS's get_lms_route); "/lms/…"
	when LMS moved its helper (lms_compat.check() reports that)."""
	from sopho_lms import lms_compat

	try:
		return lms_compat.get("get_lms_route")(path)
	except Exception:
		return "/lms" + (f"/{path.lstrip('/')}" if path else "")


def lms_links(context, course: str | None = None):
	"""The way back into LMS for the page's header: the course list and, for a course, its page."""
	from urllib.parse import quote

	context.lms_courses_url = lms_url("courses")
	context.lms_course_url = lms_url("courses/" + quote(course, safe="")) if isinstance(course, str) and course else None
	return context
