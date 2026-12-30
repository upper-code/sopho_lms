# SPDX-FileCopyrightText: 2026 Egor Surov
# SPDX-License-Identifier: AGPL-3.0-or-later

from urllib.parse import quote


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
	elif response.mimetype == "text/html" and path.split("/", 2)[1] in {"lms", "sopho"}:
		# Multiple enforced policies intersect. Keep Frappe bootstrap scripts working.
		headers.add(
			"Content-Security-Policy",
			"script-src 'self' 'unsafe-inline'; script-src-attr 'none'; "
			"base-uri 'self'; object-src 'none'; frame-ancestors 'self'",
		)
