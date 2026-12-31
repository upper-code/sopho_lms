# SPDX-FileCopyrightText: 2026 Egor Surov
# SPDX-License-Identifier: AGPL-3.0-or-later

import json
import logging
import secrets
import unittest
from io import StringIO
from unittest.mock import patch

import frappe
import frappe.utils.logger

from sopho_lms import security_log
from sopho_lms.tests.network import NoNetwork
from sopho_lms.tests.test_cross_site import call


class TestSecurityLog(NoNetwork, unittest.TestCase):
	def new_logger(self, site=None):
		"""The framework's lms.security logger of a site as a new process has it, put back after the test."""
		logger = logging.getLogger(f"lms.security-{site or frappe.local.site or 'all'}")
		before = logger.handlers[:], logger.filters[:], logger.level, logger.propagate
		logger.handlers.clear()
		logger.filters.clear()

		def restore():
			for handler in logger.handlers:
				if handler not in before[0]:
					handler.close()
			logger.handlers[:], logger.filters[:] = before[0], before[1]
			logger.setLevel(before[2])
			logger.propagate = before[3]

		self.addCleanup(restore)
		return logger

	def test_denials(self):
		# The framework names and makes the logger; only its handlers are the test's. A process serves several sites.
		for site in ("first.invalid", "second.invalid", None):
			with self.subTest(site=site):
				own = self.new_logger(site or "all")
				outputs = [StringIO(), StringIO()]
				with (
					patch.object(frappe.local, "site", site),
					patch.dict(frappe.loggers, clear=True),
					patch(
						"frappe.utils.logger.create_handler",
						return_value=[logging.StreamHandler(output) for output in outputs],
					),
				):
					security_log.install_filter()
					security_log.install_filter()
					logger = frappe.logger("lms.security")
					self.assertIs(logger, own)
					self.assertEqual(len(logger.filters), 1)
					token = secrets.token_urlsafe()
					for prefix in ("", "/"):
						logger.error(
							"SCORM resource access denied: user=%s path=%s",
							"Guest",
							f"{prefix}scorm-play/{token}/index.html",
						)
					logger.error("Denied scorm-play/%s", token)
					logger.error("Ordinary %s", "entry")
				for output in outputs:
					value = output.getvalue()
					self.assertNotIn(token, value)
					self.assertEqual(
						value.splitlines(),
						[
							"SCORM resource access denied: user=Guest path=scorm-play/[redacted]/index.html",
							"SCORM resource access denied: user=Guest path=/scorm-play/[redacted]/index.html",
							"Denied scorm-play/[redacted]",
							"Ordinary entry",
						],
					)

	def deny(self, logger) -> tuple[str, str]:
		"""Logs a denial as LMS does: the token and the file asked for, both new, so that no earlier entry of a log
		file passes for this one."""
		token, name = secrets.token_urlsafe(), f"{secrets.token_hex(8)}.html"
		logger.error("SCORM resource access denied: user=%s path=%s", "Guest", f"scorm-play/{token}/{name}")
		for handler in logger.handlers:
			handler.flush()
		return token, name

	def assert_masked(self, output: str, token: str, name: str) -> str:
		"""The denial's one entry, masked."""
		self.assertNotIn(token, output)
		entries = [line for line in output.splitlines() if name in line]
		self.assertEqual(len(entries), 1)
		self.assertIn(f"scorm-play/[redacted]/{name}", entries[0])
		return entries[0]

	def test_the_frameworks_own_log_files_and_stream_are_masked(self):
		# The older framework of the two supported has no JSON logging.
		formats = [False, True] if hasattr(frappe.utils.logger, "json_logging") else [False]
		for json_logging in formats:
			with self.subTest(json_logging=json_logging):
				logger = self.new_logger()
				with (
					patch.dict(frappe.loggers, clear=True),
					patch.object(frappe.utils.logger, "json_logging", json_logging, create=True),
				):
					security_log.install_filter()
					self.assertIs(frappe.logger("lms.security"), logger)
					files = [handler.baseFilename for handler in logger.handlers if hasattr(handler, "baseFilename")]
					if not frappe.utils.logger.stream_logging:
						# The bench's log and the site's.
						self.assertEqual(len(files), 2)
					token, name = self.deny(logger)
					for path in files:
						with self.subTest(path=path), open(path) as log:
							entry = self.assert_masked(log.read(), token, name)
							if json_logging:
								self.assertIn(name, json.loads(entry)["message"])
							else:
								self.assertFalse(entry.lstrip().startswith("{"))
		logger = self.new_logger()
		with patch.dict(frappe.loggers, clear=True):
			security_log.install_filter()
			self.assertIs(frappe.utils.logger.get_logger("lms.security", stream_only=True), logger)
			output = StringIO()
			[handler] = logger.handlers
			handler.setStream(output)
			token, name = self.deny(logger)
			self.assert_masked(output.getvalue(), token, name)

	def test_a_request_passes_when_the_security_log_cannot_be_opened(self):
		# The framework's own logs open: without them no request gets as far as this app.
		logger = self.new_logger()
		open_file = logging.FileHandler._open

		def refuse_the_security_log(handler):
			if handler.baseFilename.endswith("lms.security.log"):
				raise PermissionError(handler.baseFilename)
			return open_file(handler)

		with (
			patch.dict(frappe.loggers, clear=True),
			patch.object(logging.FileHandler, "_open", refuse_the_security_log),
		):
			answer = call("GET", "/api/method/ping", "same-origin")
		self.assertEqual(answer["status"], 200, answer["body"])
		# Nothing was opened for it, and the request's logger is masked before LMS first writes.
		self.assertEqual(logger.handlers, [])
		self.assertEqual(len(logger.filters), 1)

	def test_a_filter_that_cannot_be_installed_fails_no_request(self):
		with patch("logging.getLogger", side_effect=OSError) as get_logger:
			security_log.install_filter()
		get_logger.assert_called_once()
