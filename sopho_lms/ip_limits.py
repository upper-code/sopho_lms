# SPDX-FileCopyrightText: 2026 Egor Surov
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Rate limits per IP and a school behind one NAT (docs/site-policy.md, "Rate limits and
shared networks").

LMS limits its busiest whitelisted methods per client IP (frappe.rate_limiter.rate_limit, e.g.
500 calls an hour), signed-in learners too, and Frappe closes the sign-in to an IP after a series
of failed attempts. A whole class behind one school NAT shares one IP: it would get 429 in a
lesson, and a few mistyped passwords would close the sign-in for everyone. The operator
writes an allow-list of networks, each with a multiplier of the limits (never "no limit"):

    [{"cidr": "203.0.113.0/24", "multiplier": 20, "note": "School 5, main building"}]

in `sopho_ip_limits.json` -- in the bench's `sites/` folder (every site of the bench) and/or in
the site's own folder (that site only); both are read and the largest multiplier of the networks
holding the client's IP applies. A file is read again when it changes (its size and mtime are
looked at on each limited call) -- no restart. An entry that is not valid is left out and logged
(an IPv4 network wider than /16 or an IPv6 one wider than /48 is not valid, nor is a multiplier
outside 1..MAX_MULTIPLIER); a file that is not valid JSON counts as empty and is logged. The
client's IP is Frappe's (frappe.local.request_ip). The framework 16.68 reads X-Forwarded-For from
the right and only from a proxy on the host or a private network (loopback, 10/8, 172.16/12,
192.168/16, link-local, fc00::/7: frappe.utils.ip_network.get_client_ip): the first address that is
not such a proxy is the client; a request from any other peer is that peer's. The framework 16.62
took the first element. Either way the edge proxy in front of the bench must overwrite the header
with the address it was connected from ($remote_addr) and reach the bench over loopback or a private
network -- a requirement to the host (docs/operations.md): with a public proxy to the right of the
client, every client would get that proxy's address (one counter, one multiplier); with the header
passed on as the client sent it, a client would name its own IP and its multiplier (16.62).

- Rate limits: every LMS method the limits apply to (lms_compat.RATE_LIMITED, checked against the
  installed LMS by lms_compat.check()), and Frappe's own a class meets at its sign-in -- the
  password reset, the e-mailed sign-in link (lms_compat.FRAPPE_RATE_LIMITED) -- is overridden (hooks.override_whitelisted_methods) by a
  method built here from LMS's own: the same whitelisting (guest, HTTP methods), the same rate
  limit -- its counter, its window, its methods -- with the limit multiplied for the client's IP,
  around the function LMS's rate limit wraps (not LMS's limited one, which would count again), or
  around this app's own in its place (lms_compat.ANSWERED_HERE: the password reset, sign_in.py).
  Nothing of LMS is patched. A method whose shape is not the expected one is served as LMS
  serves it (lms_compat.check() reports it), except a method of ANSWERED_HERE, which stays this
  app's own function under a limit of this module's (_own_limit).
- The sign-in lockout: Frappe counts a client IP's consecutive failed sign-ins (LoginAttemptTracker,
  System Settings allow_consecutive_login_attempts within allow_login_after_fail seconds; a
  success resets it). For an allow-listed IP the before_login trigger moves Frappe's count into a
  count of its own and lets Frappe lock that IP only once the own count passes the setting times
  the multiplier -- then until the end of the window from the first of those failures, with
  Frappe's own answer. A success from the IP resets it (on_login). The per-user lockout is not
  changed. The bench-wide file applies to every site of the bench: a school's network belongs in
  the file of its company's site.

A fault of this module (a file it cannot read, Redis refusing the script) never fails a limited
call or a sign-in: the client then counts as not allow-listed, and the fault is logged at most once
an hour per site and kind.
"""

import inspect
import ipaddress
import json
import os
from datetime import timedelta

import frappe
from frappe.utils import cint, flt, get_datetime

CONFIG_FILE = "sopho_ip_limits.json"
MAX_MULTIPLIER = 100
# The widest network an entry may name: an IPv4 /16, an IPv6 /48 (one site's allocation; a /32 is
# a whole provider's).
MIN_PREFIX = {4: 16, 6: 48}

# override name in this module -> the method it stands in for (lms_compat.rate_limited(): LMS's
# and Frappe's).
_PREFIX = "lms_"


def attribute_for(method: str) -> str:
	return _PREFIX + method.replace(".", "__")


def overrides() -> dict[str, str]:
	"""hooks.override_whitelisted_methods entries: the limited method's dotted name (LMS's or
	Frappe's; this module's names all start with "lms_", whichever app the original is in) -> this
	module's method, and
	each URL LMS's own hooks send to a limited method (lms_compat.RATE_LIMITED_URLS: Frappe resolves
	an override once) -> the same method of this module."""
	from sopho_lms.lms_compat import RATE_LIMITED_URLS, rate_limited

	found = {method: f"{__name__}.{attribute_for(method)}" for method in rate_limited()}
	found.update({url: found[method] for url, method in RATE_LIMITED_URLS.items()})
	return found


# --- The allow-list -----------------------------------------------------------------------

# path -> (size, mtime_ns, entries): a file is parsed again only when it changed.
_files: dict = {}


def config_paths() -> list[str]:
	paths = []
	sites_path = getattr(frappe.local, "sites_path", None)
	if sites_path:
		paths.append(os.path.join(sites_path, CONFIG_FILE))
	site_path = getattr(frappe.local, "site_path", None)
	if site_path:
		paths.append(os.path.join(site_path, CONFIG_FILE))
	return paths


def entries() -> list[tuple]:
	"""[(network, multiplier)] of every config file."""
	found = []
	for path in config_paths():
		found += _file_entries(path)
	return found


def _file_entries(path: str) -> list[tuple]:
	try:
		stat = os.stat(path)
	except OSError:
		_files.pop(path, None)
		return []
	key = (stat.st_size, stat.st_mtime_ns)
	cached = _files.get(path)
	if cached and cached[0] == key:
		return cached[1]
	parsed, problems = parse(_read(path))
	_files[path] = (key, parsed)
	if problems:
		_log(f"sopho_lms: {path} has entries that are not valid", "\n".join(problems))
	return parsed


def _read(path: str):
	try:
		with open(path, encoding="utf-8") as handle:
			return json.load(handle)
	except Exception as error:
		# Any fault (not JSON, not UTF-8, nested too deep: RecursionError) is an empty file, never a
		# failed request on every site of the bench.
		return error


def parse(data) -> tuple[list[tuple], list[str]]:
	"""(the valid entries as (network, multiplier), what is wrong with the others)."""
	if isinstance(data, Exception):
		return [], [f"not readable as JSON: {data!r}"[:300]]
	if not isinstance(data, list):
		return [], ["the file must hold a list of entries"]
	valid, problems = [], []
	for index, entry in enumerate(data):
		problem = None
		if not isinstance(entry, dict):
			problem = "not an object"
		else:
			network = _network(entry.get("cidr"))
			multiplier = entry.get("multiplier")
			if network is None:
				problem = f"cidr {entry.get('cidr')!r} is not a network of at least /{MIN_PREFIX[4]} (IPv4) or /{MIN_PREFIX[6]} (IPv6)"
			elif isinstance(multiplier, bool) or not isinstance(multiplier, int | float) or not 1 <= multiplier <= MAX_MULTIPLIER:
				problem = f"multiplier {multiplier!r} is not a number from 1 to {MAX_MULTIPLIER}"
			elif entry.get("note") is not None and not isinstance(entry.get("note"), str):
				problem = "note is not text"
			else:
				valid.append((network, flt(multiplier)))
		if problem:
			problems.append(f"entry {index}: {problem}")
	return valid, problems


def _network(cidr):
	if not isinstance(cidr, str):
		return None
	try:
		network = ipaddress.ip_network(cidr.strip(), strict=True)
	except ValueError:
		return None
	return network if network.prefixlen >= MIN_PREFIX[network.version] else None


def multiplier(ip: str | None = None) -> float:
	"""The largest multiplier of the allow-listed networks holding the IP; 1 for any other, and
	when the allow-list cannot be read (logged)."""
	try:
		return _multiplier(ip)
	except Exception:
		_log_once("allow-list", "sopho_lms: the allow-list of networks could not be read")
		return 1


def _multiplier(ip: str | None) -> float:
	if ip is None:
		ip = getattr(frappe.local, "request_ip", None)
	address = _address(ip)
	if address is None:
		return 1
	found = 1
	for network, value in entries():
		if address.version == network.version and address in network:
			found = max(found, value)
	return found


def _address(ip):
	if not isinstance(ip, str) or not ip:
		return None
	try:
		address = ipaddress.ip_address(ip.strip())
	except ValueError:
		return None
	mapped = getattr(address, "ipv4_mapped", None)
	return mapped or address


_LOGGED_KEY = "sopho_lms:ip_limits_logged:"


_LOG_EVERY = 60 * 60
# (site, kind) -> the time of the last record, for when Redis cannot say (this process only).
_logged_here: dict = {}


def _log_once(kind: str, title: str):
	"""Log the current fault with its traceback, at most once an hour per site and kind: a fault
	that comes back on every limited call or sign-in would fill the Error Log. Never raises (its
	callers promise not to fail a request): with Redis out of reach, once an hour per process."""
	import time

	try:
		try:
			first = bool(frappe.cache.set(frappe.cache.make_key(_LOGGED_KEY + kind), 1, ex=_LOG_EVERY, nx=True))
		except Exception:
			key, now = (getattr(frappe.local, "site", None), kind), time.monotonic()
			first = now - _logged_here.get(key, -_LOG_EVERY) >= _LOG_EVERY
			if first:
				_logged_here[key] = now
		if first:
			_log(title, frappe.get_traceback())
	except Exception:
		pass


def check() -> list[str]:
	"""What keeps this module from working on the site (after every migrate): an allow-list file's
	entries that are not valid (they are left out), and Redis refusing the script the sign-in
	lockout's count runs in (an ACL without EVAL or one of the script's commands) -- an allow-listed
	network then gets Frappe's own lockout -- or out of reach. The script itself runs, on a key of
	its own that it adds nothing to."""
	import redis

	problems = []
	for path in config_paths():
		if os.path.exists(path):
			problems += [f"{path}: {problem}"[:300] for problem in parse(_read(path))[1]]
	key = frappe.cache.make_key(_LOGIN_KEY + "check")
	try:
		frappe.cache.eval(_ADD_FAILURES, 1, key, 0, "check", 1)
	except (redis.exceptions.ConnectionError, redis.exceptions.TimeoutError) as error:
		problems.append(f"Redis is out of reach ({error!r}): the script of the sign-in lockout was not checked"[:300])
	except Exception as error:
		problems.append(f"Redis refuses EVAL ({error!r}): the sign-in lockout of allow-listed networks is not softened"[:300])
	_drop_check_key(key)
	return problems


def _drop_check_key(key: bytes):
	"""The check's own key, also after a script that stopped halfway (Redis keeps what it wrote)."""
	import redis

	try:
		redis.Redis.delete(frappe.cache, key)
	except Exception:
		pass


def _log(title: str, message: str):
	"""An Error Log outside the request's transaction (deferred: Frappe inserts it from the queue),
	which a failed sign-in or a GET rolls back -- the once-an-hour key is already set by then. Also
	in the app's log file first: with Redis out of reach Frappe's deferred insert loses the record
	without raising."""
	try:
		frappe.logger("sopho_lms").error(f"{title}: {message}")
	except Exception:
		pass
	try:
		frappe.log_error(title=title, message=message, defer_insert=True)
	except Exception:
		pass


# --- The overrides of LMS's limited methods ------------------------------------------------


def __getattr__(name: str):
	"""This module's override of a limited method, LMS's or Frappe's
	(hooks.override_whitelisted_methods): built on first use from the original, then kept as an
	attribute of the module."""
	from sopho_lms.lms_compat import rate_limited

	method = next((method for method in rate_limited() if attribute_for(method) == name), None)
	if method is None:
		raise AttributeError(name)
	built = build(method)
	globals()[name] = built
	return built


def limit_of(original) -> dict | None:
	"""The rate limit LMS put on a whitelisted method: {"function", "limit", "seconds", "methods",
	"counter"} -- the function it wraps and its arguments -- or None when the method is not shaped
	as expected: a whitelisted method, Frappe's whitelisting (validate_argument_types) around
	rate_limit's wrapper, the limit by IP, with no key and not per user."""
	from frappe import rate_limiter
	from frappe.utils import typing_validations

	if original not in frappe.whitelisted:
		# Never made public here when LMS stopped publishing it.
		return None
	layer = original
	if _code_of(layer, typing_validations.__file__) and hasattr(layer, "__wrapped__"):
		layer = layer.__wrapped__
	if not _code_of(layer, rate_limiter.__file__):
		return None
	try:
		values = inspect.getclosurevars(layer).nonlocals
	except (TypeError, ValueError):
		return None
	if (
		not callable(values.get("fn"))
		or values.get("ip_based") is not True
		or values.get("key")
		or values.get("user_based")
		or not values.get("counter")
	):
		return None
	return {
		"function": values["fn"],
		"limit": values.get("limit"),
		"seconds": values.get("seconds"),
		"methods": values.get("methods", "ALL"),
		"counter": values["counter"],
	}


def _code_of(function, filename: str) -> bool:
	code = getattr(function, "__code__", None)
	return code is not None and os.path.realpath(code.co_filename) == os.path.realpath(filename)


def _own_limit(original) -> dict:
	"""For the password reset (lms_compat.ANSWERED_HERE) when Frappe's limit cannot be read off its
	method: the site's password_reset_limit (3 without one, as Frappe's get_password_reset_limit) an
	hour per IP, on the method's own counter."""
	return {
		"limit": lambda: frappe.get_system_settings("password_reset_limit") or 3,
		"seconds": 60 * 60,
		"methods": "ALL",
		"counter": f"{original.__module__}.{original.__qualname__}",
	}


def build(method: str):
	"""The override of one LMS method: LMS's own when its shape is not the expected one -- a method
	this app answers itself (ANSWERED_HERE) then stays this app's, under _own_limit. A method
	that shows people to a guest (public_access.GUEST_VIEWS) keeps its guest view either way: around the
	function the rate limit wraps, or around LMS's own whitelisted method."""
	from frappe.rate_limiter import rate_limit

	from sopho_lms import public_access
	from sopho_lms.lms_compat import ANSWERED_HERE

	original = frappe.get_attr(method)
	limit = limit_of(original)
	if limit is None or not isinstance(limit["seconds"], int):
		# A method that is no longer public does not become public here.
		if method not in ANSWERED_HERE or original not in frappe.whitelisted:
			return public_access.guarded(method, original)
		limit = _own_limit(original)
	base = limit["limit"]

	def widened() -> int:
		value = base() if callable(base) else base
		return max(1, int(cint(value) * multiplier()))

	function = frappe.get_attr(ANSWERED_HERE[method]) if method in ANSWERED_HERE else limit["function"]
	limited = rate_limit(
		limit=widened, seconds=limit["seconds"], methods=limit["methods"], endpoint=limit["counter"]
	)(public_access.guest_view(method, function))
	return frappe.whitelist(
		allow_guest=original in frappe.guest_methods,
		xss_safe=original in frappe.xss_safe_methods,
		methods=frappe.allowed_http_methods_for_whitelisted_func.get(original),
	)(limited)


# --- The sign-in lockout --------------------------------------------------------------------

# This module's state for an allow-listed IP: one Redis hash ({count, first}: the failed sign-ins
# moved from Frappe and the time of the first of them), expiring at the end of the window.
_LOGIN_KEY = "sopho_lms:login_ip:"
# Frappe's own hashes (LoginAttemptTracker: the IP's consecutive failures and the first one's time).
_FRAPPE_COUNT = "login_failed_count"
_FRAPPE_TIME = "login_failed_time"
# Adds to the count, keeps the first failure's time, and gives a new hash its expiry -- one atomic
# step, so a reset (on_login) or an expiry in between cannot leave a hash without one.
_ADD_FAILURES = """
local count = redis.call('HINCRBY', KEYS[1], 'count', ARGV[1])
redis.call('HSETNX', KEYS[1], 'first', ARGV[2])
if redis.call('TTL', KEYS[1]) < 0 then redis.call('EXPIRE', KEYS[1], ARGV[3]) end
return {count, redis.call('HGET', KEYS[1], 'first')}
"""


def before_login(login_manager=None):
	"""before_login: for an allow-listed IP, Frappe's count of its failed sign-ins is moved into
	this module's own (module docstring). Frappe's count is read and deleted in one Redis
	transaction, and this module's state is updated in one Redis script. Under sign-ins of one IP
	at the same moment the count is approximate: Frappe's own tracker reads its count once per
	request (RedisWrapper keeps the request's copy) and writes it back plus one, so a value moved
	here by another request meanwhile can be written back and counted again -- the lock comes
	earlier, by an amount with no fixed bound inside a window -- and Frappe's read-modify-write can
	lose a failure, as without this module; the failures of other sign-ins between this hook and
	Frappe's check of the IP in the same request count towards Frappe's own threshold for that
	check. A fault here (a change of Frappe's tracker) is logged and the attempt goes on under
	Frappe's own lockout: the sign-in itself never fails because of this module (logged at most
	once an hour: a Redis that refuses the script would fail every sign-in of the network)."""
	try:
		ip = getattr(frappe.local, "request_ip", None)
		times = multiplier(ip)
		if times > 1:
			_soften(ip, times)
	except Exception:
		_log_once("sign-in-soften", "sopho_lms: the sign-in lockout of an allow-listed IP was not softened")


def _soften(ip: str, times: float):
	attempts = cint(frappe.get_system_settings("allow_consecutive_login_attempts"))
	window = cint(frappe.get_system_settings("allow_login_after_fail"))
	if attempts <= 0 or window <= 0:
		return
	cache = frappe.cache
	key = cache.make_key(_LOGIN_KEY + ip)
	threshold = attempts * times
	# Frappe locks once its count is above the setting (LoginAttemptTracker.is_user_allowed).
	count, first = cint(_raw_hget(key, "count")), None
	if count <= threshold:
		raw = _take_frappe_count(ip)
		try:
			failed, since = _parse_frappe_count(raw)
			now = get_datetime()
			if not (failed and since and get_datetime(since) + timedelta(seconds=window) > now):
				return
			remaining = max(1, int((get_datetime(since) + timedelta(seconds=window) - now).total_seconds()) + 1)
			count, first = cache.eval(_ADD_FAILURES, 1, key, failed, str(get_datetime(since)), remaining)
		except Exception:
			# Frappe's count goes back as it was stored: a fault here leaves the IP to Frappe's own
			# lockout, whatever the fault (a format this module does not read, Redis refusing the
			# script).
			_give_back_frappe_count(ip, raw)
			raise
		if cint(count) <= threshold:
			return
	first = first or _raw_hget(key, "first")
	if not first:
		return
	# Frappe refuses, with its own answer, until the window from the first failure ends.
	cache.hset(_FRAPPE_COUNT, ip, attempts + 1)
	cache.hset(_FRAPPE_TIME, ip, get_datetime(frappe.safe_decode(first)))


def _raw_hget(key: bytes, field: str):
	"""HGET of this module's own hash: plain Redis values (RedisWrapper.hget would add the site
	prefix again and unpickle)."""
	import redis

	return redis.Redis.hget(frappe.cache, key, field)


def on_login(login_manager=None):
	"""on_login: a success from the IP starts its count over, as Frappe's own -- also when the IP
	has just left the allow-list (deleting nothing costs nothing)."""
	try:
		ip = getattr(frappe.local, "request_ip", None)
		if ip:
			frappe.cache.delete(frappe.cache.make_key(_LOGIN_KEY + ip))
	except Exception:
		# The count is then left to its window; the sign-in goes on.
		_log_once("sign-in-reset", "sopho_lms: the sign-in lockout count of an IP was not reset")


def _take_frappe_count(ip: str) -> tuple:
	"""Frappe's count of the IP's failures and the first one's time as stored (raw bytes, or None),
	read and deleted in one Redis transaction."""
	cache = frappe.cache
	names = [cache.make_key(_FRAPPE_COUNT), cache.make_key(_FRAPPE_TIME)]
	pipeline = cache.pipeline()
	for name in names:
		pipeline.hget(name, ip)
	for name in names:
		pipeline.hdel(name, ip)
	count, since, *_ = pipeline.execute()
	# The request's own copy (RedisWrapper.hget keeps one per request).
	for name in names:
		(frappe.local.cache.get(name) or {}).pop(ip, None)
	return count, since


def _parse_frappe_count(raw: tuple) -> tuple[int, object]:
	"""(failures, the first one's time) from Frappe's stored values: pickled, as RedisWrapper.hset
	writes them."""
	import pickle

	count, since = raw
	return (cint(pickle.loads(count)) if count else 0), (pickle.loads(since) if since else None)


def _give_back_frappe_count(ip: str, raw: tuple):
	"""Frappe's values back into its hashes, byte for byte."""
	import redis

	cache = frappe.cache
	for name, value in zip((_FRAPPE_COUNT, _FRAPPE_TIME), raw, strict=False):
		if value is not None:
			redis.Redis.hset(cache, cache.make_key(name), ip, value)
