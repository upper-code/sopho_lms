# SPDX-FileCopyrightText: 2026 Egor Surov
# SPDX-License-Identifier: AGPL-3.0-or-later

"""A SCORM play token sent beside the address (docs/site-policy.md, "SCORM play token in a header").

LMS plays a package from /scorm-play/<token>/<course>/<package>/<file>. A proxy may instead ask for
/scorm-play/-/<course>/<package>/<file> and send the token in the header X-Sopho-Play-Token: the address is put
back before LMS resolves the page. Nothing is granted by it: LMS checks the token as it checks one in the address."""

import re
from contextlib import suppress

import frappe

HEADER = "X-Sopho-Play-Token"
ASIDE_PREFIX = "/scorm-play/-/"
_TOKEN = re.compile(r"[0-9a-f]{32}")


def restore_address():
	"""before_request: for ASIDE_PREFIX with a well-formed token in HEADER, the request's path becomes LMS's own;
	any other request is left as it is. The framework's hooks have run by now: its monitor and recorder hold the
	address as it came."""
	request = getattr(frappe.local, "request", None)
	if request is None or not request.path.startswith(ASIDE_PREFIX):
		return
	token = request.headers.get(HEADER, "")
	if not _TOKEN.fullmatch(token):
		return
	# Werkzeug makes these from the path when first asked, and keeps them: asked now, the framework's web log, which
	# reads them after the answer, has the address as it came.
	_ = request.base_url
	# A query of raw bytes that are no UTF-8 has no full_path: the web log fails on it with either address.
	with suppress(UnicodeDecodeError):
		_ = request.full_path
	request.path = f"/scorm-play/{token}/{request.path.removeprefix(ASIDE_PREFIX)}"
