# SPDX-FileCopyrightText: 2026 Egor Surov
# SPDX-License-Identifier: AGPL-3.0-or-later

import logging
import secrets
import unittest
from io import StringIO
from unittest.mock import patch

import frappe

from sopho_lms.security_log import install_filter
from sopho_lms.tests.network import NoNetwork


class TestSecurityLog(NoNetwork, unittest.TestCase):
	def test_denials(self):
		for site in ("first", "second"):
			logger = logging.Logger(site)
			outputs = [StringIO(), StringIO()]
			for output in outputs:
				logger.addHandler(logging.StreamHandler(output))
			with patch.object(frappe, "logger", return_value=logger) as get_logger:
				install_filter()
				install_filter()
				get_logger.assert_called_with("lms.security")
			self.assertEqual(len(logger.filters), 1)
			token = secrets.token_urlsafe()
			for prefix in ("", "/"):
				logger.warning(
					"SCORM resource access denied: user=%s path=%s",
					"Guest",
					f"{prefix}scorm-play/{token}/index.html",
				)
			logger.warning("Denied scorm-play/%s", token)
			logger.warning("Ordinary %s", "entry")
			for output in outputs:
				value = output.getvalue()
				self.assertFalse(token in value)
				self.assertEqual(
					value.splitlines(),
					[
						"SCORM resource access denied: user=Guest path=scorm-play/[redacted]/index.html",
						"SCORM resource access denied: user=Guest path=/scorm-play/[redacted]/index.html",
						"Denied scorm-play/[redacted]",
						"Ordinary entry",
					],
				)
