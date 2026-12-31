# SPDX-FileCopyrightText: 2026 Egor Surov
# SPDX-License-Identifier: AGPL-3.0-or-later

import logging
import re
from contextlib import suppress

import frappe


def _mask_play_token(record):
	message = record.getMessage()
	if "scorm-play/" in message:
		record.msg = re.sub(r"scorm-play/[^/]+", "scorm-play/[redacted]", message)
		record.args = ()
	return True


def install_filter():
	# The filter goes on the logger that frappe.logger("lms.security") will use for this site, found by the name the
	# framework gives it (frappe.utils.logger.get_logger). Asking the framework for it would open the log files, and
	# one that cannot be opened would fail every request. addFilter ignores a function already installed.
	with suppress(Exception):
		site = getattr(frappe.local, "site", None)
		logging.getLogger(f"lms.security-{site or 'all'}").addFilter(_mask_play_token)
