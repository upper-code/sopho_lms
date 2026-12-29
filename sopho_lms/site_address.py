# SPDX-FileCopyrightText: 2026 Egor Surov
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The site's own name over https in the addresses that are built without a request's host
(docs/site-policy.md, "Addresses in letters").

frappe.utils.get_url gives "http://<site>" in a job, and in a request that asks it not to use the
request's host, unless the site's configuration has a certificate. The bench manager Pilot terminates TLS
elsewhere and says so with `route` in site_config.json: a `public_scheme` of "https" is taken as the certificate
get_url looks for, in this request's or job's configuration only. get_url still decides everything else: a
configured host_name or hostname first, then the request's own host where it is asked for."""

import frappe

ROUTE = "route"
_HOOK = "sopho_lms.site_address.use_https"
# Where it runs, and what has http addresses without it.
_HOOKS = {
	"before_request": "the e-mailed sign-in link's way back, a new user's letter",
	"before_job": "the letters prepared or sent by jobs",
	# Frappe signs in before the before_request hooks run.
	"before_login": "the letter to a person whose password has expired",
}


def use_https():
	"""before_request, before_job and before_login (hooks.py), and the operator's command (commands.py).
	frappe.local.conf is this request's or job's own dictionary: frappe.init reads or copies it anew
	for each, and nothing is written to site_config.json."""
	conf = frappe.local.conf
	if not conf.ssl_certificate and public_scheme_is_https(conf.get(ROUTE)):
		conf.ssl_certificate = True


def public_scheme_is_https(route) -> bool:
	return isinstance(route, dict) and route.get("public_scheme") == "https"


def check() -> list[str]:
	"""A hook that is gone (after every migrate, and in the tests)."""
	return [
		f"site address: the {hook} hook {_HOOK} is gone -- on a site whose route is https, http addresses in: {what}"
		for hook, what in _HOOKS.items()
		if _HOOK not in (frappe.get_hooks(hook) or [])
	]
