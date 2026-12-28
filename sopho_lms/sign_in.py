# SPDX-FileCopyrightText: 2026 Egor Surov
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The letters of the sign-in (docs/site-policy.md, "The sign-in's letters").

- The password-reset letter is prepared and sent by a background job; the request only accepts the
  address. ip_limits builds its override of Frappe's method (RESET_PASSWORD) around accept_reset,
  with Frappe's rate limit, and Frappe's method runs in the job unchanged. A request over https gets a
  letter with https addresses of the site.
- The sign-in by an e-mailed link (System Settings.login_with_email_link) is the company's choice: off
  when this app is installed or updated for the first time (a patch) unless it is the only way in, on by
  the operator when the company asks (set_email_link). The setting itself holds the decision: it stays through every migrate
  and goes with the site's database."""

from contextlib import contextmanager

import frappe
from frappe import _
from frappe.utils import cint
from frappe.utils.password import get_decrypted_password

RESET_PASSWORD = "frappe.core.doctype.user.user.reset_password"
# What the job is given is the key of the address in the site's cache, not the address: a job's
# arguments are printed in the worker's log and stay with its record after it has ended.
_ADDRESS_KEY = "sopho_lms:password_reset:"
# A letter not sent within an hour (no worker, a closed site) is not sent later: ask again.
ADDRESS_TTL = 60 * 60
# Longer than any address (RFC 3696: 320 at most; User.email holds 140).
ADDRESS_LIMIT = 320
# In the app's log when the job's key is not in the cache: fixed, the same for every request.
_ADDRESS_GONE = "sopho_lms: a password-reset letter was not sent: its address is no longer in the cache"


class LetterNotQueued(frappe.ValidationError):
	"""The background queue does not take the job. 500: the status whose message the sign-in page
	shows. Frappe's own Error Log of a failed request holds its form; ours names the fault alone."""

	http_status_code = 500
	skip_error_log = True


def accept_reset(user: str) -> None:
	"""Frappe's reset_password as a request: Frappe's message, and a job for the letter (send_reset)."""
	ticket = frappe.generate_hash()
	key = _ADDRESS_KEY + ticket
	# A request in maintenance mode may only read: its job finds no address, even once the site is open again.
	address = "" if len(user) > ADDRESS_LIMIT or frappe.conf.maintenance_mode else user
	try:
		# Not set_value, which says nothing when Redis does not answer.
		frappe.cache.set(frappe.cache.make_key(key), address.encode("utf-8", "surrogatepass"), ex=ADDRESS_TTL)
		frappe.enqueue(
			send_reset, queue="short", ticket=ticket, lang=frappe.local.lang, https=_came_over_https()
		)
	except Exception as error:
		_not_queued(key, error)
	frappe.msgprint(
		msg=_(
			"If this email is registered with us, we have sent password reset instructions to it. Please check your inbox."
		),
		title=_("Password Reset"),
	)


def _came_over_https() -> bool:
	"""By X-Forwarded-Proto, as frappe.utils.get_host_name_from_request reads it, and without that header
	by the request's own scheme. False without a request."""
	request = getattr(frappe.local, "request", None)
	if not request:
		return False
	return (request.headers.get("X-Forwarded-Proto") or request.scheme) == "https"


def _not_queued(key: str, error: Exception):
	"""Say so to whoever asks, and log it by the error's class alone: the app's log file first (Redis,
	which holds the deferred Error Log, may be what failed), and an Error Log without the request's
	form, which frappe.log_error would add."""
	from sopho_lms import privacy

	title, code = "sopho_lms: a password-reset letter was not queued", privacy.error_code(error)
	for step in (
		lambda: frappe.cache.delete_value(key),
		lambda: frappe.logger("sopho_lms").error(f"{title}: {code}"),
		lambda: frappe.get_doc(doctype="Error Log", method=title, error=code).deferred_insert(),
	):
		try:
			step()
		except Exception:
			continue
	frappe.clear_messages()
	try:
		frappe.throw(_("The letter cannot be sent now. Please try again later."), LetterNotQueued)
	except LetterNotQueued as refusal:
		raise refusal from None


def send_reset(ticket: str, lang: str, https: bool = False) -> None:
	"""The job: Frappe's method for the address, in the language of the request and, for a request over
	https, with https addresses (_site_over_https). The address is taken out of the cache first, in one
	step, so a job runs for it once. A key that is not there leaves a line in the app's log. Redis that
	does not answer fails the job."""
	key = frappe.cache.make_key(_ADDRESS_KEY + ticket)
	with frappe.cache.pipeline() as redis:
		redis.get(key)
		redis.delete(key)
		stored = redis.execute()[0]
	if stored is None:
		# Expired or cleared.
		frappe.logger("sopho_lms").error(_ADDRESS_GONE)
		return
	address = stored.decode("utf-8", "surrogatepass")
	# As a request in maintenance mode, which may only read: no letter leaves a closed site.
	if not address or frappe.conf.maintenance_mode:
		return
	frappe.local.lang = lang
	# Not limited again: Frappe's rate limit counts requests only.
	with _site_over_https(https):
		frappe.get_attr(RESET_PASSWORD)(address)
	frappe.clear_messages()


@contextmanager
def _site_over_https(https: bool):
	"""frappe.utils.get_url builds a letter's addresses, and in a job it has no request to take the scheme
	from. For a request over https, on a site that configures no address of its own (host_name,
	hostname), the job's configuration names the site over https: the site's own name, never the
	request's Host. frappe.local.conf is this job's own dictionary (frappe.init reads it anew for each
	job), and it gets its former state back."""
	conf = frappe.local.conf
	if not https or conf.host_name or conf.hostname:
		yield
		return
	present, former = "host_name" in conf, conf.host_name
	conf.host_name = "https://" + frappe.local.site
	try:
		yield
	finally:
		if present:
			conf.host_name = former
		else:
			del conf["host_name"]


# --- The sign-in by an e-mailed link ---------------------------------------------------------------

EMAIL_LINK = "login_with_email_link"


def email_link_is_on(for_update: bool = False) -> bool:
	return _is_set("System Settings", EMAIL_LINK, for_update)


def _is_set(doctype: str, field: str, for_update: bool) -> bool:
	return bool(cint(frappe.db.get_single_value(doctype, field, cache=False, for_update=for_update)))


def switch_off_email_link():
	"""Once per site: install.after_install, and patches/v1/email_link_sign_in on a site that had this
	app before. Left on, with a word to the operator, where it is the only way in."""
	if not email_link_is_on(for_update=True):
		return
	if _is_the_only_way_in():
		print(
			"sopho_lms: the sign-in by an e-mailed link stays on: it is the only way into this site. No later "
			"migrate looks at it again: switch it off with email_link_sign_in once there is another way in."
		)
		return
	_write_email_link(0)


def set_email_link(on: bool | None = None) -> dict:
	"""factory.email_link_sign_in."""
	if on is not None and not isinstance(on, bool):
		return {"status": "refused", "reason": "invalidOn"}
	# Read with a lock to switch it: settings a System Manager saves meanwhile are decided on.
	before = email_link_is_on(for_update=on is not None)
	if on is None:
		return {"status": "ok", "on": before}
	if not on and before and _is_the_only_way_in():
		return {"status": "refused", "reason": "onlyWayIn", "on": True}
	if on != before:
		_write_email_link(int(on))
	return {"status": "applied", "on": on, "changed": on != before}


def _is_the_only_way_in() -> bool:
	"""Frappe's rule (SystemSettings.validate_user_pass_login): with the password sign-in off, a social
	login, LDAP or the e-mailed link must be on. Of the social logins those that the sign-in page shows."""
	return (
		_is_set("System Settings", "disable_user_pass_login", for_update=True)
		and not _is_set("LDAP Settings", "enabled", for_update=True)
		and not _a_social_login_is_shown()
	)


def _a_social_login_is_shown() -> bool:
	"""As frappe/www/login.py decides it: on, with an id, an address and a secret that can be read."""
	shown = {"enable_social_login": 1, "client_id": ("is", "set"), "base_url": ("is", "set")}
	return any(
		get_decrypted_password("Social Login Key", name, "client_secret", raise_exception=False)
		for name in frappe.db.get_values("Social Login Key", shown, "name", pluck=True, for_update=True)
	)


def _write_email_link(value: int):
	# Past System Settings' hooks, as owner_policy.apply_uploads: a save would check every other setting.
	frappe.db.set_single_value("System Settings", EMAIL_LINK, value)
	# The global default a save keeps beside the field (SystemSettings.set_defaults).
	frappe.db.set_default(EMAIL_LINK, value)
	_clear_settings()
	# Again once committed: another process may have cached the old value meanwhile.
	frappe.db.after_commit.add(_clear_settings)


def _clear_settings():
	from frappe.core.doctype.system_settings.system_settings import clear_system_settings_cache

	from sopho_lms import owner_policy

	clear_system_settings_cache()
	owner_policy._clear_global_defaults()
	frappe.clear_cache(doctype="System Settings")
