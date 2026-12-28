# SPDX-FileCopyrightText: 2026 Egor Surov
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Rate limits per IP and a school behind one NAT (ip_limits.py)."""

import ipaddress
import json
import os
import random
from types import SimpleNamespace
from unittest.mock import patch

import frappe
from frappe.rate_limiter import rate_limit
from frappe.tests import IntegrationTestCase

from sopho_lms import ip_limits, lms_compat, public_access
from sopho_lms.tests.network import NoNetwork

LIMITED = f"{__name__}.limited"


@frappe.whitelist(allow_guest=True, methods=["GET"])
@rate_limit(limit=2, seconds=60)
def limited(value: str | None = None):
	return f"ran {value}"


def some_ip() -> str:
	return f"10.{random.randrange(256)}.{random.randrange(256)}.{random.randrange(1, 255)}"


class TestIpLimits(NoNetwork, IntegrationTestCase):
	def setUp(self):
		super().setUp()
		self.path = os.path.join(frappe.local.site_path, ip_limits.CONFIG_FILE)
		self.assertFalse(os.path.exists(self.path), "a test site has no allow-list of its own")
		self.forget_logged()

	def forget_logged(self):
		for kind in ("allow-list", "sign-in-soften", "sign-in-reset"):
			frappe.cache.delete(frappe.cache.make_key(ip_limits._LOGGED_KEY + kind))

	def tearDown(self):
		if os.path.exists(self.path):
			os.remove(self.path)
		ip_limits._files.clear()
		super().tearDown()

	def write(self, entries):
		with open(self.path, "w", encoding="utf-8") as handle:
			json.dump(entries, handle)

	def test_the_allow_list_takes_valid_entries_only(self):
		valid, problems = ip_limits.parse(
			[
				{"cidr": "203.0.113.0/24", "multiplier": 20, "note": "school"},
				{"cidr": "2001:db8::/48", "multiplier": 2.5},
				{"cidr": "203.0.113.7/24", "multiplier": 2},  # host bits set
				{"cidr": "10.0.0.0/8", "multiplier": 2},  # wider than /16
				{"cidr": "::/0", "multiplier": 2},
				{"cidr": "2001:db8::/32", "multiplier": 2},  # wider than /48
				{"cidr": "198.51.100.0/24", "multiplier": 0},
				{"cidr": "198.51.100.0/24", "multiplier": 1000},
				{"cidr": "198.51.100.0/24", "multiplier": True},
				{"cidr": "198.51.100.0/24", "multiplier": "20"},
				{"cidr": "198.51.100.0/24", "multiplier": 2, "note": 5},
				"203.0.113.0/24",
			]
		)
		self.assertEqual(
			valid,
			[(ipaddress.ip_network("203.0.113.0/24"), 20), (ipaddress.ip_network("2001:db8::/48"), 2.5)],
		)
		self.assertEqual(len(problems), 10)
		self.assertEqual(ip_limits.parse({"cidr": "203.0.113.0/24"})[0], [])
		self.assertEqual(ip_limits.parse(ValueError("broken"))[0], [])

	def test_the_client_behind_the_hosts_edge_gets_its_networks_multiple(self):
		"""The chain the host is to have (docs/operations.md, requirements to the host): the edge on the bench's
		host overwrites X-Forwarded-For with the address it was connected from and reaches the bench over loopback
		-- the framework's request_ip (16.62: the first element; 16.68: from the right, past the host's and private
		proxies) is the client's, and its network's multiple applies."""
		from frappe.auth import HTTPRequest
		from werkzeug.test import EnvironBuilder
		from werkzeug.wrappers import Request

		self.write([{"cidr": "203.0.113.0/24", "multiplier": 20}])

		def request_ip(forwarded_for: str, peer: str = "127.0.0.1") -> tuple[str, float]:
			"""The framework's request_ip for the request, and the multiple ip_limits takes from it."""
			environ = EnvironBuilder(path="/api/method/ping", headers={"X-Forwarded-For": forwarded_for}).get_environ()
			environ["REMOTE_ADDR"] = peer
			saved = getattr(frappe.local, "request", None), getattr(frappe.local, "request_ip", None)
			frappe.local.request = Request(environ)
			try:
				with patch.object(frappe, "_dev_server", False):
					HTTPRequest.set_request_ip(object.__new__(HTTPRequest))
				return frappe.local.request_ip, ip_limits.multiplier()
			finally:
				frappe.local.request, frappe.local.request_ip = saved

		# The edge's $remote_addr, and the same with the bench's nginx appending the edge's loopback.
		for chain in ("203.0.113.7", "203.0.113.7, 127.0.0.1"):
			self.assertEqual(request_ip(chain), ("203.0.113.7", 20), chain)
		try:
			from frappe.utils.ip_network import get_client_ip  # noqa: F401 -- the framework 16.68
		except ImportError:
			return
		# 16.68: what a client wrote to the left of the edge's address names no one; a public peer is
		# the client whatever the header says.
		self.assertEqual(request_ip("198.51.100.66, 203.0.113.7"), ("203.0.113.7", 20))
		self.assertEqual(request_ip("203.0.113.7", peer="198.51.100.9"), ("198.51.100.9", 1))

	def test_the_file_is_read_again_when_it_changes(self):
		self.assertEqual(ip_limits.multiplier("203.0.113.9"), 1)
		self.write([{"cidr": "203.0.113.0/24", "multiplier": 20}, {"cidr": "203.0.113.0/25", "multiplier": 30}])
		self.assertEqual(ip_limits.multiplier("203.0.113.9"), 30)
		self.assertEqual(ip_limits.multiplier("203.0.113.200"), 20)
		self.assertEqual(ip_limits.multiplier("::ffff:203.0.113.200"), 20)
		self.assertEqual(ip_limits.multiplier("198.51.100.1"), 1)
		self.assertEqual(ip_limits.multiplier("not an ip"), 1)
		self.write([{"cidr": "203.0.113.0/24", "multiplier": 3}])
		self.assertEqual(ip_limits.multiplier("203.0.113.9"), 3)
		# A broken file counts as empty (and is logged).
		with open(self.path, "w", encoding="utf-8") as handle:
			handle.write("[{")
		self.assertEqual(ip_limits.multiplier("203.0.113.9"), 1)
		os.remove(self.path)
		self.assertEqual(ip_limits.multiplier("203.0.113.9"), 1)

	def run_limited(self, function, ip: str, times: int) -> int:
		"""How many of `times` calls pass the rate limit for the IP."""
		passed = 0
		with patch.object(frappe.local, "request", SimpleNamespace(method="GET"), create=True), patch.object(
			frappe.local, "request_ip", ip, create=True
		):
			for _ in range(times):
				try:
					function(value="x")
					passed += 1
				except frappe.RateLimitExceededError:
					pass
		return passed

	def test_an_allow_listed_network_gets_its_multiple_of_the_limit_on_the_same_counter(self):
		built = ip_limits.build(LIMITED)
		self.assertIsNot(built, limited)
		self.assertIn(built, frappe.whitelisted)
		self.assertIn(built, frappe.guest_methods)
		# The original's methods (a tuple since the framework 16.68, with QUERY beside GET).
		self.assertEqual(
			set(frappe.allowed_http_methods_for_whitelisted_func[built]), set(frappe.allowed_http_methods_for_whitelisted_func[limited])
		)
		self.assertIn("GET", frappe.allowed_http_methods_for_whitelisted_func[built])
		self.assertEqual(ip_limits.limit_of(limited)["limit"], 2)

		plain = some_ip()
		self.assertEqual(self.run_limited(built, plain, 4), 2)
		listed = some_ip()
		with patch.object(ip_limits, "entries", lambda: [(ipaddress.ip_network(listed + "/32"), 3)]):
			self.assertEqual(self.run_limited(built, listed, 8), 6)
			# LMS's own method and the override count together: one counter per method.
			other = some_ip()
			self.assertEqual(self.run_limited(limited, other, 1), 1)
		with patch.object(ip_limits, "entries", lambda: [(ipaddress.ip_network(other + "/32"), 3)]):
			self.assertEqual(self.run_limited(built, other, 8), 5)
		# Not limited per IP as expected (a key, per user): served as LMS serves it.
		self.assertIsNone(ip_limits.limit_of(probe_with_key))

	def test_every_limited_lms_method_is_overridden_by_its_multiple(self):
		hooks = frappe.get_hooks("override_whitelisted_methods")
		self.assertEqual(lms_compat._check_rate_limits(), [])
		self.assertTrue(set(lms_compat.FRAPPE_RATE_LIMITED) <= set(lms_compat.rate_limited()))
		for method in lms_compat.rate_limited():
			if method in lms_compat.NOT_IN_OLDER_LMS and lms_compat.older_than("lms", lms_compat.NOT_IN_OLDER_LMS[method]):
				continue  # LMS 16.6, the older supported version
			original = frappe.get_attr(method)
			override = frappe.get_attr(hooks[method][-1])
			self.assertIsNot(override, original, method)
			self.assertEqual(frappe.override_whitelisted_method(method), hooks[method][-1])
			self.assertIn(override, frappe.whitelisted)
			self.assertEqual(override in frappe.guest_methods, original in frappe.guest_methods, method)
			self.assertEqual(
				frappe.allowed_http_methods_for_whitelisted_func[override],
				frappe.allowed_http_methods_for_whitelisted_func[original],
				method,
			)
			inner = ip_limits.limit_of(override)["function"]
			# A method that shows people to a guest: LMS's function inside its guest view (public_access.py).
			if method in public_access.GUEST_VIEWS:
				self.assertEqual(inner.sopho_guest_view, public_access.GUEST_VIEWS[method], method)
				inner = inner.__wrapped__
			answered_here = lms_compat.ANSWERED_HERE.get(method)
			self.assertIs(inner, frappe.get_attr(answered_here) if answered_here else ip_limits.limit_of(original)["function"], method)
			self.assertEqual(ip_limits.limit_of(override)["counter"], ip_limits.limit_of(original)["counter"])
		# A URL LMS's own hook sends to a limited method gets the same override.
		for url, method in lms_compat.RATE_LIMITED_URLS.items():
			self.assertEqual(frappe.override_whitelisted_method(url), ip_limits.overrides()[method])
		with patch.object(lms_compat, "_rate_limited_in_sources", return_value={"lms.lms.api.new_limited"}):
			self.assertTrue(any("new_limited" in problem for problem in lms_compat._check_rate_limits()))
		with patch.dict(lms_compat.RATE_LIMITED, {"lms.lms.utils.get_courses": (5, 60)}):
			self.assertTrue(any("get_courses" in problem for problem in lms_compat._check_rate_limits()))

	def test_a_school_gets_its_multiple_of_the_sign_in_lockout(self):
		from frappe.auth import LoginAttemptTracker

		ip = some_ip()
		settings = {"allow_consecutive_login_attempts": 2, "allow_login_after_fail": 60}

		def fail():
			ip_limits.before_login()
			LoginAttemptTracker(ip, 2, 60).add_failure_attempt()

		def allowed() -> bool:
			ip_limits.before_login()
			return LoginAttemptTracker(ip, 2, 60).is_user_allowed()

		try:
			with patch.object(frappe, "get_system_settings", side_effect=settings.get), patch.object(
				frappe.local, "request_ip", ip, create=True
			), patch.object(ip_limits, "entries", lambda: [(ipaddress.ip_network(ip + "/32"), 3)]):
				# Frappe locks after more than the setting's failures; the school after more than 3 times it.
				for _ in range(6):
					fail()
					self.assertTrue(allowed())
				fail()
				self.assertFalse(allowed())
				self.assertFalse(allowed())
				# The state expires with the window: one hash with its expiry.
				ttl = frappe.cache.ttl(frappe.cache.make_key(ip_limits._LOGIN_KEY + ip))
				self.assertTrue(0 < ttl <= 61, ttl)
				# A success from the IP starts over, as Frappe's own count does.
				LoginAttemptTracker(ip, 2, 60).add_success_attempt()
				ip_limits.on_login()
				self.assertTrue(allowed())
			# Without the allow-list, Frappe's own count stands.
			with patch.object(frappe, "get_system_settings", side_effect=settings.get), patch.object(
				frappe.local, "request_ip", ip, create=True
			):
				for _ in range(3):
					fail()
				self.assertFalse(allowed())
		finally:
			LoginAttemptTracker(ip).add_success_attempt()
			with patch.object(frappe.local, "request_ip", ip, create=True):
				ip_limits.on_login()

	def test_a_fault_never_fails_the_sign_in(self):
		ip = some_ip()
		settings = {"allow_consecutive_login_attempts": 2, "allow_login_after_fail": 60}
		with patch.object(frappe, "get_system_settings", side_effect=settings.get), patch.object(
			frappe.local, "request_ip", ip, create=True
		), patch.object(ip_limits, "entries", lambda: [(ipaddress.ip_network(ip + "/32"), 3)]), patch.object(
			ip_limits, "_take_frappe_count", side_effect=RuntimeError("Frappe changed")
		), patch.object(frappe, "log_error") as logged:
			ip_limits.before_login()
		self.assertTrue(logged.called)

	def test_a_fault_after_taking_frappes_count_gives_it_back(self):
		from frappe.auth import LoginAttemptTracker

		ip = some_ip()
		settings = {"allow_consecutive_login_attempts": 2, "allow_login_after_fail": 60}
		LoginAttemptTracker(ip, 2, 60).add_failure_attempt()
		try:
			with patch.object(frappe, "get_system_settings", side_effect=settings.get), patch.object(
				frappe.local, "request_ip", ip, create=True
			), patch.object(ip_limits, "entries", lambda: [(ipaddress.ip_network(ip + "/32"), 3)]), patch.object(
				frappe.cache, "eval", side_effect=RuntimeError("NOPERM")
			), patch.object(frappe, "log_error"):
				ip_limits.before_login()
			self.assertEqual(LoginAttemptTracker(ip, 2, 60).login_failed_count, 1)
		finally:
			LoginAttemptTracker(ip).add_success_attempt()

	def test_the_benchs_file_and_the_sites_file_count_together(self):
		bench = os.path.join(frappe.local.sites_path, ip_limits.CONFIG_FILE)
		self.assertFalse(os.path.exists(bench), "the test bench has no allow-list of its own")
		try:
			with open(bench, "w", encoding="utf-8") as handle:
				json.dump([{"cidr": "198.51.100.0/24", "multiplier": 4}, {"cidr": "203.0.113.0/24", "multiplier": 2}], handle)
			self.write([{"cidr": "203.0.113.0/24", "multiplier": 5}])
			self.assertEqual(ip_limits.multiplier("198.51.100.7"), 4)
			self.assertEqual(ip_limits.multiplier("203.0.113.7"), 5)
		finally:
			os.remove(bench)

	def test_frappes_count_is_taken_as_frappe_stores_it(self):
		"""_take_frappe_count reads Frappe's own hashes (their names and pickled values): a change
		in Frappe's LoginAttemptTracker shows here."""
		from frappe.auth import LoginAttemptTracker

		ip = some_ip()
		tracker = LoginAttemptTracker(ip, 5, 60)
		tracker.add_failure_attempt()
		tracker.add_failure_attempt()
		failed, since = ip_limits._parse_frappe_count(ip_limits._take_frappe_count(ip))
		self.assertEqual(failed, 2)
		self.assertIsNotNone(since)
		self.assertFalse(LoginAttemptTracker(ip, 5, 60).login_failed_count)
		self.assertEqual(ip_limits._take_frappe_count(ip), (None, None))

	def test_a_format_this_module_does_not_read_is_given_back_as_stored(self):
		import redis

		ip = some_ip()
		settings = {"allow_consecutive_login_attempts": 2, "allow_login_after_fail": 60}
		names = [frappe.cache.make_key(ip_limits._FRAPPE_COUNT), frappe.cache.make_key(ip_limits._FRAPPE_TIME)]
		for name in names:
			redis.Redis.hset(frappe.cache, name, ip, b"not a pickle")
		try:
			with patch.object(frappe, "get_system_settings", side_effect=settings.get), patch.object(
				frappe.local, "request_ip", ip, create=True
			), patch.object(ip_limits, "entries", lambda: [(ipaddress.ip_network(ip + "/32"), 3)]), patch.object(
				frappe, "log_error"
			) as logged:
				ip_limits.before_login()
			self.assertTrue(logged.called)
			self.assertEqual([redis.Redis.hget(frappe.cache, name, ip) for name in names], [b"not a pickle"] * 2)
		finally:
			for name in names:
				redis.Redis.hdel(frappe.cache, name, ip)

	def test_a_method_lms_no_longer_publishes_is_not_published_here(self):
		self.assertIsNone(ip_limits.limit_of(unpublished))
		self.assertIs(ip_limits.build(f"{__name__}.unpublished"), unpublished)


	def test_frappes_password_reset_and_sign_in_link_get_the_multiple(self):
		"""Frappe's own limits a class meets at its sign-in: the password reset (3 an hour per IP by
		default) and the e-mailed sign-in link -- overridden as LMS's are, on Frappe's counter."""
		method = "frappe.core.doctype.user.user.reset_password"
		self.assertEqual(frappe.override_whitelisted_method(method), ip_limits.overrides()[method])
		override = frappe.get_attr(ip_limits.overrides()[method])
		self.assertIn(override, frappe.guest_methods)
		self.assertEqual(set(frappe.allowed_http_methods_for_whitelisted_func[override]), {"POST"})
		limit = ip_limits.limit_of(override)
		self.assertTrue(callable(limit["limit"]))
		self.assertEqual(limit["counter"], ip_limits.limit_of(frappe.get_attr(method))["counter"])
		for name in ("frappe.www.login.send_login_link", "frappe.www.login.login_via_key"):
			self.assertEqual(frappe.override_whitelisted_method(name), ip_limits.overrides()[name])

	def test_an_allow_list_that_cannot_be_read_counts_as_empty(self):
		# Nested past Python's recursion limit: json raises RecursionError, not ValueError.
		with open(self.path, "w", encoding="utf-8") as handle:
			handle.write("[" * 200000 + "]" * 200000)
		self.assertEqual(ip_limits.multiplier("203.0.113.9"), 1)
		with open(self.path, "wb") as handle:
			handle.write(b"\xff\xfe")
		self.assertEqual(ip_limits.multiplier("203.0.113.9"), 1)
		# Any other fault: 1, logged once an hour, and neither a limited call nor the sign-in fails.
		with patch.object(ip_limits, "entries", side_effect=RuntimeError("broken")), patch.object(frappe, "log_error") as logged:
			self.assertEqual(ip_limits.multiplier("203.0.113.9"), 1)
			self.assertEqual(ip_limits.multiplier("203.0.113.9"), 1)
			with patch.object(frappe.local, "request_ip", "203.0.113.9", create=True):
				ip_limits.before_login()
		self.assertEqual(logged.call_count, 1)
		# For an hour: the key expires.
		ttl = frappe.cache.ttl(frappe.cache.make_key(ip_limits._LOGGED_KEY + "allow-list"))
		self.assertTrue(3500 < ttl <= 3600, ttl)
		# Redis out of reach: once per process, and a fault of the logging itself is swallowed.
		ip_limits._logged_here.clear()
		with patch.object(ip_limits, "entries", side_effect=RuntimeError("broken")), patch.object(
			frappe.cache, "set", side_effect=ConnectionError("no redis")
		), patch.object(frappe, "log_error") as logged:
			for _ in range(3):
				self.assertEqual(ip_limits.multiplier("203.0.113.9"), 1)
		self.assertEqual(logged.call_count, 1)
		with patch.object(ip_limits, "entries", side_effect=RuntimeError("broken")), patch.object(
			frappe, "get_traceback", side_effect=RuntimeError("no traceback")
		):
			self.forget_logged()
			self.assertEqual(ip_limits.multiplier("203.0.113.9"), 1)
		ip_limits._logged_here.clear()

	def test_an_allow_lists_invalid_entries_are_reported_by_the_check(self):
		self.write([{"cidr": "203.0.113.0/24", "multiplier": 3}, {"cidr": "not a network", "multiplier": 3}])
		problems = ip_limits.check()
		self.assertEqual(len(problems), 1, problems)
		self.assertIn(self.path, problems[0])

	def test_the_log_is_kept_when_the_request_is_rolled_back(self):
		"""The once-an-hour key is set before the log: the log is deferred (Frappe's queue), not
		written in the request's transaction, which a failed sign-in or a GET rolls back."""
		with patch.object(frappe, "log_error") as logged, patch.object(frappe, "logger") as file_log:
			ip_limits._log("title", "message")
		self.assertEqual(logged.call_args.kwargs.get("defer_insert"), True)
		# And in the app's log file, which a Redis out of reach does not lose.
		file_log.assert_called_with("sopho_lms")
		self.assertIn("title", file_log.return_value.error.call_args.args[0])

	def test_a_fault_never_fails_the_success_of_a_sign_in(self):
		with patch.object(frappe.local, "request_ip", some_ip(), create=True), patch.object(
			frappe.cache, "delete", side_effect=ConnectionError("no redis")
		), patch.object(frappe, "log_error") as logged:
			ip_limits.on_login()
		self.assertEqual(logged.call_count, 1)

	def test_a_redis_that_refuses_the_script_is_reported_and_logged_once(self):
		self.assertEqual(ip_limits.check(), [])
		import redis

		key = frappe.cache.make_key(ip_limits._LOGIN_KEY + "check")
		self.assertFalse(redis.Redis.exists(frappe.cache, key))
		# A script that stopped halfway (an ACL refusing a later command) leaves no key either.
		def halfway(*args):
			redis.Redis.hset(frappe.cache, key, "count", 0)
			raise RuntimeError("NOPERM")

		with patch.object(frappe.cache, "eval", side_effect=halfway):
			problems = ip_limits.check()
		self.assertEqual(len(problems), 1)
		self.assertIn("refuses EVAL", problems[0])
		self.assertFalse(redis.Redis.exists(frappe.cache, key))
		# Out of reach is said as such, not as a refusal.
		with patch.object(frappe.cache, "eval", side_effect=redis.exceptions.ConnectionError("no redis")):
			problems = ip_limits.check()
		self.assertEqual(len(problems), 1)
		self.assertIn("out of reach", problems[0])
		ip = some_ip()
		settings = {"allow_consecutive_login_attempts": 2, "allow_login_after_fail": 60}
		from frappe.auth import LoginAttemptTracker

		try:
			with patch.object(frappe, "get_system_settings", side_effect=settings.get), patch.object(
				frappe.local, "request_ip", ip, create=True
			), patch.object(ip_limits, "entries", lambda: [(ipaddress.ip_network(ip + "/32"), 3)]), patch.object(
				frappe.cache, "eval", side_effect=RuntimeError("NOPERM")
			), patch.object(frappe, "log_error") as logged:
				for _ in range(3):
					LoginAttemptTracker(ip, 2, 60).add_failure_attempt()
					ip_limits.before_login()
			self.assertEqual(logged.call_count, 1)
		finally:
			LoginAttemptTracker(ip).add_success_attempt()


@frappe.whitelist()
@rate_limit(key="job", limit=2, seconds=60)
def probe_with_key(job=None):
	return job


@rate_limit(limit=2, seconds=60)
def unpublished():
	return "not whitelisted"
