# SPDX-FileCopyrightText: 2026 Egor Surov
# SPDX-License-Identifier: AGPL-3.0-or-later

"""A person's requests about their data on a company site (docs/privacy.md, "Requests of a
person").

The company is the controller of its site's data; the operator runs the site on its behalf. A person's
request (a copy of their data, its correction, its deletion) goes to the company, which instructs
the operator: the export and the erasure are run by the operator's command,
`privacy.v1` (export_subject, restrict_subject, erase_subject), never by the site by itself.
Frappe's own self-service -- the Personal Data Download Request (an export mailed to the
requester) and the Personal Data Deletion Request (the account deleted after a mailed
confirmation, or by itself after Website Settings' auto_account_deletion hours) -- is replaced:

- the page `/sopho/privacy`: a signed-in person writes to the company -- the request is mailed to
  the site's Moderators (the owner holds Moderator) with the person's name, address and subject;
  nothing is exported or deleted. A guest is asked to sign in (no mail is sent for someone who has
  not signed in: a request in another person's name); a guest, and a person when the site has no
  Moderator, is shown the company's contact of LMS Settings (contact_us_email, contact_us_url).
  Every Moderator gets the mail, not only the owner: a Moderator already sees every learner's
  name, address and progress in LMS, the mail adds the request only;
- Frappe's pages of the two forms (`/request-data`, `/request-for-account-deletion`, `/new` or
  not) are sent there (hooks.website_redirects, 302), and the account menu's deletion link is off
  (Website Settings show_account_deletion_link; auto_account_deletion 0: no request is acted on by
  itself);
- neither request is made on the site at all: their insert is refused, whoever makes it (the web
  forms' `accept`, REST, the desk) -- refuse_frappe_requests; the confirmation link of an older
  deletion request's mail (made before this app) answers the page's text instead of confirming
  (confirm_deletion, an override).

- the web forms of the two requests (Frappe's `request-data` and `request-to-delete-data`, or any
  other of these doctypes) are unpublished after install and every migrate: published, a guest's
  `accept` of the download form told an address with an account (refused on insert, 417) from one
  without (Frappe makes no document for an unknown user, 200). Unpublished, every call is refused
  alike before anything is made.

check() reports the switches on or gone, a request of Frappe's still waiting (made before this
app), a published web form of either doctype, and the hooks and the override gone.
"""

import html

import frappe
from frappe import _
from frappe.rate_limiter import rate_limit
from frappe.utils import cint, escape_html

PAGE = "/sopho/privacy"
FRAPPE_REQUESTS = ("Personal Data Deletion Request", "Personal Data Download Request")
# Frappe's web form routes of the two requests (its standard web forms), sent to PAGE.
REDIRECTED_ROUTES = ("request-for-account-deletion", "request-data")
WEBSITE_SETTINGS = {"show_account_deletion_link": 0, "auto_account_deletion": 0}
# What a request is about -> its label on the page and in the mail.
KINDS = {
	"copy": "a copy of my data",
	"correction": "a correction of my data",
	"deletion": "the deletion of my account and data",
	"other": "something else about my data",
}
MESSAGE_LIMIT = 2000
RECIPIENT_ROLE = "Moderator"
_REFUSE_HOOK = "sopho_lms.privacy_requests.refuse_frappe_requests"
FRAPPE_CONFIRM = "frappe.website.doctype.personal_data_deletion_request.personal_data_deletion_request.confirm_deletion"
_CONFIRM = "sopho_lms.privacy_requests.confirm_deletion"


class RequestRefused(frappe.ValidationError):
	pass


def redirects() -> list[dict]:
	"""hooks.website_redirects: Frappe's pages of the two forms -> PAGE (302: not cached for good)."""
	return [
		{"source": rf"{route}(/.*)?", "target": PAGE, "redirect_http_status": 302} for route in REDIRECTED_ROUTES
	]


def refuse_frappe_requests(doc, method=None):
	"""before_insert of Frappe's two requests: never made on this site."""
	frappe.throw(
		_("Requests about your personal data go to the company that runs this site: {0}").format(PAGE),
		RequestRefused,
	)


@frappe.whitelist(allow_guest=True)
def confirm_deletion(**kwargs):
	"""Frappe's confirmation link of a self-service deletion (hooks.override_whitelisted_methods):
	nothing confirmed or deleted -- the request goes to the company."""
	frappe.respond_as_web_page(
		_("Requests go to the company"),
		"<p>{0}</p>".format(escape_html(_("Requests about your personal data go to the company that runs this site."))),
		indicator_color="orange",
		http_status_code=410,
		primary_action=PAGE,
		primary_label=_("Send a request to the company"),
	)


def recipients(requester: str | None = None) -> list[str]:
	"""The addresses of the site's enabled Moderators (the owner among them), but the requester's."""
	holders = frappe.get_all(
		"Has Role", filters={"role": RECIPIENT_ROLE, "parenttype": "User"}, pluck="parent", distinct=True
	)
	if not holders:
		return []
	users = frappe.get_all(
		"User",
		filters={"name": ("in", holders), "enabled": 1},
		fields=["name", "email"],
	)
	return sorted(
		{
			user.email
			for user in users
			if user.email and user.name not in frappe.STANDARD_USERS and user.name != requester
		}
	)


@frappe.whitelist(methods=["POST"])
@rate_limit(limit=5, seconds=24 * 60 * 60, ip_based=False, user_based=True)
def send(kind: str, message: str | None = None) -> dict:
	"""The signed-in person's request to the company: mailed to its Moderators. {"status": "sent"}
	or {"status": "noRecipient"} (nobody to send it to: the page says to contact the company)."""
	user = frappe.session.user
	if user == "Guest":
		raise frappe.PermissionError(_("Sign in to send a request."))
	if kind not in KINDS:
		frappe.throw(_("Choose what the request is about."))
	message = (message or "").strip() if isinstance(message, str) else ""
	if len(message) > MESSAGE_LIMIT:
		frappe.throw(_("The message is longer than {0} characters.").format(MESSAGE_LIMIT))
	to = recipients(user)
	if not to:
		return {"status": "noRecipient"}
	from sopho_lms import privacy

	person = frappe.db.get_value("User", user, ["full_name", "email"], as_dict=True) or frappe._dict()
	subject = privacy.ensure_subject(user)
	site = frappe.local.site
	lines = [
		_("A person asks the company about their personal data on {0}.").format(site),
		_("Request: {0}").format(_(KINDS[kind])),
		_("Name: {0}").format(person.full_name or ""),
		_("Address: {0}").format(person.email or user),
		_("Subject (this site's pseudonymous id of the person): {0}").format(subject or ""),
		_("Message: {0}").format(message or "-"),
		_(
			"Nothing has been exported or deleted. A copy or a deletion is done by the site's operator at the company's "
			"instruction (the subject above names the person)."
		),
	]
	frappe.sendmail(
		recipients=to,
		subject=_("A personal data request on {0}").format(site),
		message="".join(f"<p>{escape_html(line)}</p>" for line in lines),
		reply_to=person.email or None,
		now=False,
	)
	return {"status": "sent"}


def apply() -> list[str]:
	"""Website Settings' switches off and the web forms of Frappe's two requests unpublished (after
	install and every migrate)."""
	meta = frappe.get_meta("Website Settings")
	problems = []
	for field, value in WEBSITE_SETTINGS.items():
		if not meta.has_field(field):
			problems.append(f"privacy requests: Website Settings.{field} is gone -- look for the switch anew")
		elif cint(frappe.db.get_single_value("Website Settings", field)) != value:
			frappe.db.set_single_value("Website Settings", field, value)
	for name in published_forms():
		frappe.db.set_value("Web Form", name, "published", 0)
	return problems


def published_forms() -> list[str]:
	"""The published web forms of Frappe's two requests. Published, a form's `accept` answers a guest
	for an address with an account (the request refused on insert: 417) otherwise than for one
	without (Frappe's download request makes no document for an unknown user: 200) -- whether an
	address has an account here. Unpublished, every call is refused alike before the request is made."""
	return frappe.get_all("Web Form", filters={"doc_type": ("in", FRAPPE_REQUESTS), "published": 1}, pluck="name", order_by="name")


def check() -> list[str]:
	problems = []
	meta = frappe.get_meta("Website Settings")
	for field, value in WEBSITE_SETTINGS.items():
		if not meta.has_field(field):
			problems.append(f"privacy requests: Website Settings.{field} is gone -- look for the switch anew")
		elif cint(frappe.db.get_single_value("Website Settings", field)) != value:
			problems.append(f"privacy requests: Website Settings.{field} is not {value}")
	if frappe.override_whitelisted_method(FRAPPE_CONFIRM) != _CONFIRM:
		problems.append("privacy requests: Frappe's deletion confirmation link is no longer overridden")
	events = frappe.get_hooks("doc_events") or {}
	for doctype in FRAPPE_REQUESTS:
		if _REFUSE_HOOK not in ((events.get(doctype) or {}).get("before_insert") or []):
			problems.append(f"privacy requests: {doctype} is no longer refused on insert")
	# A deletion request made before this app waits for a System Manager (auto_account_deletion is
	# off): the company's to handle through privacy.v1.
	waiting = frappe.db.count(FRAPPE_REQUESTS[0], {"status": ("!=", "Deleted")})
	if waiting:
		problems.append(f"privacy requests: {waiting} {FRAPPE_REQUESTS[0]}(s) of Frappe's self-service still waiting -- the company's")
	for name in published_forms():
		problems.append(f"privacy requests: the web form {name} of Frappe's requests is published -- a guest learns whether an address has an account")
	hooked = {rule.get("source") for rule in frappe.get_hooks("website_redirects") or [] if isinstance(rule, dict)}
	for rule in redirects():
		if rule["source"] not in hooked:
			problems.append(f"privacy requests: the redirect of /{rule['source']} to {PAGE} is gone")
	return problems


def page_context(context):
	"""www/sopho/privacy.py."""
	context.no_cache = 1
	context.title = _("Your personal data")
	context.signed_in = frappe.session.user != "Guest"
	context.sign_in = "/login?redirect-to=" + html.escape(PAGE)
	context.kinds = [(key, _(label)) for key, label in KINDS.items()]
	context.message_limit = MESSAGE_LIMIT
	context.has_recipient = bool(recipients(frappe.session.user)) if context.signed_in else True
	context.contact = company_contact()
	return context


def company_contact() -> dict:
	"""How to reach the company without signing in or without a Moderator: LMS Settings' "contact
	us" address and page (the owner's), an e-mail address and an http(s) URL only."""
	from urllib.parse import urlsplit

	from frappe.utils import validate_email_address

	settings = frappe.db.get_value("LMS Settings", None, ["contact_us_email", "contact_us_url"], as_dict=True) or {}
	email = (settings.get("contact_us_email") or "").strip()
	url = (settings.get("contact_us_url") or "").strip()
	try:
		parts = urlsplit(url)
		url_ok = parts.scheme in ("http", "https") and bool(parts.hostname) and not any(ord(c) < 33 for c in url)
	except ValueError:
		url_ok = False
	return {
		"email": email if email and validate_email_address(email) == email else "",
		"url": url if url_ok else "",
	}
