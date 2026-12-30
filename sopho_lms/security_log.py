# SPDX-FileCopyrightText: 2026 Egor Surov
# SPDX-License-Identifier: AGPL-3.0-or-later

import re

import frappe


def _mask_play_token(record):
	message = record.getMessage()
	if "scorm-play/" in message:
		record.msg = re.sub(r"scorm-play/[^/]+", "scorm-play/[redacted]", message)
		record.args = ()
	return True


def install_filter():
	# Frappe caches loggers per site. addFilter ignores a function already installed.
	frappe.logger("lms.security").addFilter(_mask_play_token)
