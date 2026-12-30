# SPDX-FileCopyrightText: 2026 Egor Surov
# SPDX-License-Identifier: AGPL-3.0-or-later

import re
from contextlib import suppress
from urllib.parse import quote, urlsplit

import frappe

# The scripts of other hosts that LMS's pages load. A lesson's video plays in Plyr, which adds the SDK of the
# video's host to the page: www.youtube.com/iframe_api, which loads the rest from the same host, and
# player.vimeo.com/api/player.js. An embedded frame (a course's preview, other video hosts) needs no entry.
VIDEO_SCRIPTS = ("https://www.youtube.com", "https://player.vimeo.com")
# What may stand in the policy: a name and a port, no wildcard and nothing that ends the directive.
_ORIGIN = re.compile(r"[a-z0-9]([a-z0-9.-]*[a-z0-9])?\.?(:[0-9]{1,5})?")


def protect(response=None, request=None):
	if response is None or request is None:
		return
	headers = response.headers
	headers["X-Content-Type-Options"] = "nosniff"
	path = request.path
	if path.startswith(("/files/", "/private/files/")):
		headers.add("Content-Security-Policy", "sandbox; default-src 'none'; base-uri 'none'")
		if response.mimetype in {"text/html", "application/xhtml+xml", "image/svg+xml", "application/xml", "text/xml"}:
			if headers.get("Content-Disposition", "").lower().split(";")[0].strip() != "attachment":
				name = quote(path.rsplit("/", 1)[-1], safe="")
				headers["Content-Disposition"] = f"attachment; filename*=UTF-8''{name}"
	elif response.mimetype == "text/html" and (area := path.split("/", 2)[1]) in {"lms", "sopho"}:
		# LMS is one page for all its routes: a lesson opened from the course list keeps the list's policy.
		# This app's own pages load nothing from other hosts.
		sources = ["'self'", "'unsafe-inline'"]
		if area == "lms":
			# LMS's tab of a person's roles (ProfileRoles.vue) reads and saves each role through eval.
			sources += ["'unsafe-eval'", *VIDEO_SCRIPTS, *runner_scripts()]
		# Multiple enforced policies intersect. Keep Frappe bootstrap scripts working.
		headers.add(
			"Content-Security-Policy",
			f"script-src {' '.join(sources)}; script-src-attr 'none'; "
			"base-uri 'self'; object-src 'none'; frame-ancestors 'self'",
		)


def runner_scripts() -> list[str]:
	"""The origin of the site's code runner, whose livecode.js the page of a programming exercise loads. None is
	set: LMS would load its vendor's, which stays blocked."""
	try:
		# As LMS reads it for the page.
		url = frappe.get_cached_value("LMS Settings", None, "livecode_url")
		parts = urlsplit((url or "").strip())
	except Exception:
		# The hooks after this one take cookies off the answer: they run whatever happens here, a log that cannot
		# be written included.
		with suppress(Exception):
			frappe.logger("sopho_lms").warning("The code runner's address could not be read", exc_info=True)
		return []
	host = parts.netloc.lower()
	return [f"https://{host}"] if parts.scheme == "https" and _ORIGIN.fullmatch(host) else []
