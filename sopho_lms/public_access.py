# SPDX-FileCopyrightText: 2026 Egor Surov
# SPDX-License-Identifier: AGPL-3.0-or-later

"""What a company site shows a visitor who is not signed in (docs/site-policy.md,
"What a guest sees"): closed by default, but for the course and batch storefront.

Frappe 16 and LMS 16.6 show a guest -- without any sign-in, to anyone and to search engines --
people of the site, not only its courses. Closed here, by the means an app has (hooks, overrides,
a permission hook; nothing of Frappe or LMS patched):

- a published certificate by its document's name: the certificate page
  (`/courses/<course>/<certificate>`, `/certificate?certificate_id=<certificate>`), its print and PDF (`/printview`, `/printpreview`,
  `frappe.utils.print_format.download_pdf`) -- the learner's name, the course, the date, the
  evaluator. Refused by a has_website_permission hook on LMS Certificate (Frappe refuses when any
  hook does: certificate_website_permission); a document share key (`key=`, a desk user's explicit
  share) still prints. A guest's link to it in the browser (the certificate mail's link opened
  while signed out) is sent to the sign-in and back (guard_guest_requests): the learner sees their
  own certificate after signing in -- LMS lets a learner read their own;
- a user's profile page (`/<lms path>/user/<username>`, and `/<lms path>?app_path=user/<username>`
  -- the SPA page takes app_path from the query or the body when its route gives none): LMS's page
  renders the person's full name, photo and bio into the page's meta tags for anyone, by any HTTP
  method Frappe renders a page for (GET, HEAD, POST) -- a guest's GET or HEAD is sent to the
  sign-in, any other method refused (the SPA's profile reads nothing for a guest anyway). guard_guest_requests is an auth
  hook: it runs once Frappe knows the request's user (a cookie's, an API key's or a token's --
  Frappe authenticates the keys after the before_request hooks);
- the instructors of a course, a batch or a lesson (their name, username, photo, bio) in LMS's
  storefront methods, and the course reviews (the text, the rating, the author's name and photo):
  for a guest the methods answer without them (GUEST_VIEWS: an empty list) -- the courses, batches,
  outlines and counts stay as LMS serves them; a batch's video call accounts (named by their
  account's name) never reach a guest (GUEST_HIDDEN); Built into the methods ip_limits builds from
  LMS's (guest_view): every URL to them is overridden there;
- a method of a test module (`lms.tests.*`, `*.test_*`; this app's own only on a test site,
  `allow_tests`, whose requests its tests send): Frappe imports any module of an installed app on
  demand, so a test module that imports a storefront method is one more URL to LMS's original,
  past the guest views -- a guest calls none (LMS's tests import them by the dozen; the original
  is never needed by a visitor). Nor does a signed-in user (TestModuleRefused): a test module that
  imports an endpoint this app overrides (LMS's save_progress, its programming exercise's
  submission) is one more URL to the original, past the override, and no one of the site's people
  needs one -- the overrides are not repeated for test modules (lms_compat.endpoint_aliases);
- whether a document exists (a user by their address): a document's method by Frappe's REST
  document routes (`/api/resource/<doctype>/<name>` by POST or `run_method`,
  `/api/v2/document/<doctype>/<name>/method/<method>`) reads the document before it asks for a
  permission -- "not whitelisted" for one that exists, "no permission" for one that does not. A
  guest gets the same 403 on every document route (Guest has no permission on any doctype:
  check()). Frappe's own answers elsewhere -- a read, an update, a delete, a print -- are alike for
  a guest: a "not found" becomes "not permitted" for a user without the doctype's permission
  (frappe.permissions.handle_does_not_exist_error, on every API and page error), so it rests on
  the same check;

- LMS's site statistics (the statistics page and its methods: the sign-ups, enrolments, completions
  and certificates of the whole site, per day over any range a guest picks): a site's counts are the
  company's business data, closed for a guest whatever the company opens -- the methods answer a
  guest empty (GUEST_EMPTY under the never-open name `statistics`, LMS's function not run), the page
  sends a guest to the sign-in. The storefront's own counts (a course's "N enrolled", a batch's free
  seats) stay, as a shop shows them (docs/site-policy.md, "Open on purpose");
- LMS's job board (`jobs`, closed unless the company opens it): the job methods answer a guest
  empty, its pages send a guest to the sign-in;
- the SPA's pages a guest has no use for (authoring, assessments, data import, settings, a
  quiz's or an assignment's title in the page's meta -- GUEST_SPA_ROUTES): only the storefront's
  routes are open to a guest (the course and batch lists and pages, a course's lessons, programs,
  `you`, the root), every other path under LMS's -- by the path or by the SPA page's app_path, one
  LMS adds included -- sends a guest to the sign-in (guard_guest_requests). A convenience: the
  SPA's own navigation never asks the server, and the data stays closed by the methods;
- the sidebar's links a guest cannot open (get_sidebar_settings' guest view, GUEST_SIDEBAR): LMS's
  statistics, the job board while it is closed, the built-in rows of closed pages, and a row of the
  site's own that leads to a page closed to guests (this app's `/sopho/*` pages but the privacy
  request page, a closed SPA route) -- hidden for a guest only, as LMS hides a row switched off
  (LMS Settings themselves never written);
- LMS's and Frappe's sign-up pages (`/new-sign-up`, `/complete_signup`; sign-up is off): sent to
  the sign-in (redirects), and LMS's sidebar text "Log in or sign up" says "Log in"
  (REPLACED_TEXTS: the app's own translations, en.csv, ru.csv and ka.csv).

A page's path is read as Frappe's resolver reads it (`_page_paths`: spaces and slashes around it,
`.html`): `/%20lms/user/<username>` is the profile page too.

A site's owner opens what the company wants public (docs/site-policy.md): the site config key
`sopho_lms_public_surfaces`, a list of SURFACES names -- `certificates` (a certificate's link for an employer),
`instructors`, `reviews`, `jobs` (the job board). The operator sets it on the owner's request (the owner is no
System Manager and has no desk). LMS Settings' allow_guest_access (the owner's: LMS's own switch) closes the whole
storefront to guests.

- the realtime server (discussions.py): Discussion Reply's events go to every socket -- a guest's
  too -- without anything in them, and a guest's room check is refused alike for any document.

check() reports what would open a surface again: a guest method (`allow_guest`) in Frappe's,
LMS's or Payments' sources that is not reviewed here (GUEST_METHODS) or one that is gone, and this
app's own (OWN_GUEST_METHODS), an installed app whose guest methods nobody reviewed, a role
permission given to Guest, the hooks gone, a guest view a URL to its method does not carry, the
certificate controller deciding by itself, a site config entry that names no surface, an override
of a guest view gone, a built-in sidebar row or an SPA route nobody reviewed for guests
(GUEST_SIDEBAR, GUEST_SPA_ROUTES), what the sidebar's cover leans on in LMS gone (the cache key its
SPA stores get_sidebar_settings under, a text of REPLACED_TEXTS) or the sign-in script's hook gone, a
statistics method no longer closed; Discussion
Reply's override or the realtime room check's gone, a publication into the realtime room every
socket joins (WEBSITE_PUBLICATIONS) or a realtime event open to guests (REALTIME_GUEST_EVENTS)
nobody reviewed; sign-up open, a test or developer site's config, an API Server Script for guests
(site_problems). It also reports what the rules for a signed-in person lean on (profiles.check,
framework_methods.check, document_names.check).

What check() does not see (reviewed by hand on every update of Frappe, LMS or Payments -- docs/site-policy.md):
a page's get_context (a www page, LMS's SPA page and the meta it renders for an app_path), a
publication into user:Guest (the room every guest shares) or into a room named by a variable, and a
guest method made by code the reading does not follow (a whitelist call whose arguments are built
at run time is named, its target is not).
"""

import ast
import functools
import hashlib
import importlib.util
import pathlib
import re
from urllib.parse import parse_qs, quote, unquote, urljoin, urlsplit

import frappe
from frappe import _
from frappe.utils import cint
from werkzeug.exceptions import HTTPException
from werkzeug.wrappers import Response

PUBLIC_CONFIG = "sopho_lms_public_surfaces"
# What a site's owner may open to guests (PUBLIC_CONFIG) -> what a guest then sees.
SURFACES = {
	"certificates": "a published certificate by its name: the certificate page, its print and PDF",
	"instructors": "the instructors' names, usernames, photos and bios in the course and batch storefront",
	"reviews": "the course reviews: their text, rating, and the author's name and photo",
	"jobs": "LMS's job board: the company's job posts (title, company, place, description) and each post's number of applicants",
}
# Never opened (not in SURFACES): LMS's statistics -- a site's counts are the company's business data.
STATISTICS = "statistics"
# LMS's statistics methods: each is closed for a guest whatever the lists below say (check()).
STATISTICS_METHODS = (
	"lms.lms.api.get_chart_details",
	"lms.lms.utils.get_chart_data",
	"lms.lms.utils.get_course_completion_data",
)
# The sidebar's guest view (get_sidebar_settings): never opened, it hides what a guest cannot open.
SIDEBAR = "sidebar"
CERTIFICATE = "LMS Certificate"
_PERMISSION_HOOK = "sopho_lms.public_access.certificate_website_permission"
_AUTH_HOOK = "sopho_lms.public_access.guard_guest_requests"

# LMS's guest methods whose answer to a guest is shaped here -> the surface they show (or a name
# never opened: STATISTICS, SIDEBAR). The rate-limited ones are overridden by ip_limits
# (lms_compat.RATE_LIMITED), which builds its override around guest_view; the others here
# (overrides(): GUEST_VIEWS outside lms_compat.rate_limited()).
GUEST_VIEWS = {
	"lms.lms.api.get_chart_details": STATISTICS,
	"lms.lms.utils.get_chart_data": STATISTICS,
	"lms.lms.utils.get_course_completion_data": STATISTICS,
	"lms.lms.api.get_job_opportunities": "jobs",
	"lms.lms.api.get_job_opportunities_count": "jobs",
	"lms.lms.api.get_job_details": "jobs",
	"lms.lms.api.get_sidebar_settings": SIDEBAR,
	"lms.lms.utils.get_reviews": "reviews",
	"lms.lms.utils.get_courses": "instructors",
	"lms.lms.utils.get_course_details": "instructors",
	"lms.lms.api.get_course_details": "instructors",
	"lms.lms.utils.get_lesson": "instructors",
	"lms.lms.utils.get_batch_details": "instructors",
	"lms.lms.api.get_batch_details": "instructors",
	"lms.lms.utils.get_batch_courses": "instructors",
	"lms.lms.utils.get_batches": "instructors",
	"lms.lms.utils.get_related_courses": "instructors",
}
# Fields of a guest view's answer a guest never gets, whatever the company opens: a batch's video
# call accounts (LMS Zoom / Google Meet Settings, named by their account's name -- often a person's).
GUEST_HIDDEN = {
	"lms.lms.utils.get_batch_details": ("zoom_account", "google_meet_account"),
	"lms.lms.api.get_batch_details": ("zoom_account", "google_meet_account"),
}
# What a guest gets from a method of a closed surface, LMS's function not run (nothing counted or
# read): the empty answer of the answer's type, as LMS answers with guest access off.
GUEST_EMPTY = {
	"lms.lms.api.get_chart_details": dict,
	"lms.lms.utils.get_chart_data": list,
	"lms.lms.utils.get_course_completion_data": list,
	"lms.lms.api.get_job_opportunities": list,
	"lms.lms.api.get_job_opportunities_count": int,
	"lms.lms.api.get_job_details": lambda: None,
}

# Every guest method (whitelisted with allow_guest) in the sources of Frappe, LMS and Payments ->
# why a guest may call it. A new one fails check() until it is reviewed here.
_SIGN_IN = "the sign-in, the sign-up and the account's own steps: no one else's data"
_SITE = "the site's own settings, branding, translations or metadata: no person"
_CATALOGUE = "the course and batch storefront, the company's content (LMS gates it: allow_guest_access, published)"
_VIEW = "the storefront with its people taken out for a guest (GUEST_VIEWS)"
_PRINT = "a document the guest may print: a certificate only with `certificates` open (certificate_website_permission), or by a share key"
_MAIL = "a link of the site's own mails (signed or keyed): unsubscribe, the read receipt, the invitation, a workflow action"
_REQUESTS = "Frappe's self-service personal data requests: no request is made on this site (privacy_requests)"
_FORMS = "web forms: a guest reaches only the published forms without a sign-in -- Frappe's two privacy forms, refused on insert (privacy_requests)"
# A site's counts are the company's business data: closed for a guest (never "counts, fine").
_STATISTICS = "LMS's site statistics: closed for a guest, an empty answer (GUEST_VIEWS, never opened)"
_JOBS = "LMS's job board: closed for a guest unless the company opens `jobs` (GUEST_VIEWS); the poster's address taken out by LMS"
_PAYMENTS = "a payment gateway's checkout or callback, by its token or signature (a site without payments has none set up)"
_OWN = "the guest's own chat, upload or message (by its token): no one else's data"
_SEARCH = "the index of public web pages (Web Page, Help Article, www pages): no LMS document and no person"
_FILES = "a file by its URL, as nginx serves public files; a private file needs read permission on it"
_REALTIME = "the realtime server's check of the caller's own session (by the realtime server's secret)"
_PAGES = "a desk or Studio page's definition (published, or the caller's roles): no person"
GUEST_METHODS = {
	"frappe.client.get_time_zone": _SITE,
	"frappe.core.api.file.get_max_file_size": _SITE,
	"frappe.core.api.user_invitation.accept_invitation": _MAIL,
	"frappe.core.doctype.communication.email.mark_email_as_seen": _MAIL,
	"frappe.core.doctype.user.user.reset_password": _SIGN_IN,
	"frappe.core.doctype.user.user.sign_up": _SIGN_IN,
	"frappe.core.doctype.user.user.test_password_strength": _SIGN_IN,
	"frappe.core.doctype.user.user.update_password": _SIGN_IN,
	"frappe.desk.desk_page.getpage": _PAGES,
	"frappe.email.queue.unsubscribe": _MAIL,
	"frappe.flow.api.guest.can_stream": _OWN,
	"frappe.flow.api.guest.entries": _OWN,
	"frappe.flow.api.guest.send": _OWN,
	"frappe.flow.api.guest.start": _OWN,
	"frappe.flow.daemon.callback.callback": "the Flow daemon's callback, signed by its secret",
	"frappe.geo.country_info.get_country_timezone_info": _SITE,
	"frappe.handler.download_file": _FILES,
	"frappe.handler.logout": _SIGN_IN,
	"frappe.handler.upload_file": _OWN + " (System Settings allow_guests_to_upload_files, off)",
	"frappe.handler.web_logout": _SIGN_IN,
	"frappe.integrations.doctype.connected_app.connected_app.callback": _SIGN_IN,
	"frappe.integrations.doctype.ldap_settings.ldap_settings.login": _SIGN_IN,
	"frappe.integrations.frappe_providers.email_oauth.callback": _SIGN_IN,
	"frappe.integrations.oauth2.authorize": _SIGN_IN,
	"frappe.integrations.oauth2.get_token": _SIGN_IN,
	"frappe.integrations.oauth2.introspect_token": _SIGN_IN,
	"frappe.integrations.oauth2.openid_profile": _SIGN_IN + " (the token holder's own profile)",
	"frappe.integrations.oauth2.register_client": _SIGN_IN,
	"frappe.integrations.oauth2.revoke_token": _SIGN_IN,
	"frappe.integrations.oauth2_logins.custom": _SIGN_IN,
	"frappe.integrations.oauth2_logins.login_via_facebook": _SIGN_IN,
	"frappe.integrations.oauth2_logins.login_via_fairlogin": _SIGN_IN,
	"frappe.integrations.oauth2_logins.login_via_frappe": _SIGN_IN,
	"frappe.integrations.oauth2_logins.login_via_github": _SIGN_IN,
	"frappe.integrations.oauth2_logins.login_via_google": _SIGN_IN,
	"frappe.integrations.oauth2_logins.login_via_keycloak": _SIGN_IN,
	"frappe.integrations.oauth2_logins.login_via_office365": _SIGN_IN,
	"frappe.integrations.oauth2_logins.login_via_salesforce": _SIGN_IN,
	"frappe.ping": _SITE,
	"frappe.push_notification.auth_webhook": "the push relay's callback (off: egress)",
	"frappe.realtime.get_user_info": _REALTIME,
	"frappe.realtime.has_permission": (
		"the realtime server's check before a socket joins a room: a guest refused alike, without a read "
		"(overridden: discussions.realtime_has_permission)"
	),
	"frappe.search.web_search": _SEARCH,
	"frappe.studio.api.get_app_files": _PAGES,
	"frappe.studio.doctype.studio_page.studio_page.get_page": _PAGES,
	"frappe.templates.includes.comments.comments.add_comment": _OWN + " (a comment on a published web page)",
	"frappe.translate.get_all_languages": _SITE,
	"frappe.utils.global_search.web_search": _SEARCH,
	"frappe.utils.print_format.download_pdf": _PRINT,
	"frappe.utils.telemetry.pulse.client.boot_config": _SITE + " (telemetry is off: egress)",
	"frappe.website.doctype.help_article.help_article.add_feedback": _OWN,
	"frappe.website.doctype.personal_data_deletion_request.personal_data_deletion_request.confirm_deletion": (
		_REQUESTS + "; an older mail's confirmation link answers the request page (overridden)"
	),
	"frappe.website.doctype.web_form.web_form.accept": _FORMS,
	"frappe.website.doctype.web_form.web_form.delete": _FORMS,
	"frappe.website.doctype.web_form.web_form.get_form_data": _FORMS,
	"frappe.website.doctype.web_form.web_form.get_web_form_filters": _FORMS,
	"frappe.website.doctype.web_form.web_form.get_web_form_list": _FORMS,
	"frappe.website.doctype.web_page_view.web_page_view.make_view_log": _OWN + " (a page view, when Website Settings tracks them)",
	"frappe.website.doctype.website_settings.website_settings.get_auto_account_deletion": _SITE,
	"frappe.workflow.doctype.workflow_action.workflow_action.apply_action": _MAIL,
	"frappe.www.contact.send_message": _OWN,
	"frappe.www.login.login_via_key": _SIGN_IN,
	"frappe.www.login.login_via_token": _SIGN_IN,
	"frappe.www.login.send_login_link": _SIGN_IN,
	"frappe.www.studio.get_context_for_dev": _PAGES,
	"lms.lms.api.get_branding": _SITE,
	"lms.lms.api.get_chart_details": _STATISTICS,
	"lms.lms.api.get_job_details": _JOBS,
	"lms.lms.api.get_job_opportunities": _JOBS,
	"lms.lms.api.get_job_opportunities_count": _JOBS,
	"lms.lms.api.get_lms_settings": _SITE,
	"lms.lms.api.get_own_assignment_submission": "the caller's own submission (a guest has none)",
	"lms.lms.api.get_pwa_manifest": _SITE,
	"lms.lms.api.get_sidebar_settings": _SITE + " (the rows a guest cannot open hidden: GUEST_VIEWS)",
	"lms.lms.api.get_translations": _SITE + " (overridden: branding.py, the replaced texts in every language)",
	"lms.lms.doctype.course_lesson.course_lesson.serve_resource": _CATALOGUE + " (a lesson's media, gated by LMS)",
	"lms.lms.user.sign_up": _SIGN_IN,
	"lms.lms.utils.get_batch_count": _CATALOGUE,
	"lms.lms.utils.get_batch_courses": _VIEW,
	"lms.lms.utils.get_batch_details": _VIEW,
	"lms.lms.utils.get_batches": _VIEW,
	"lms.lms.utils.get_chart_data": _STATISTICS,
	"lms.lms.utils.get_course_categories": _CATALOGUE,
	"lms.lms.utils.get_course_completion_data": _STATISTICS,
	"lms.lms.utils.get_course_count": _CATALOGUE,
	"lms.lms.utils.get_course_details": _VIEW,
	"lms.lms.utils.get_course_outline": _CATALOGUE,
	"lms.lms.utils.get_courses": _VIEW,
	"lms.lms.utils.get_lesson": _VIEW,
	"lms.lms.utils.get_related_courses": _VIEW,
	"lms.lms.utils.get_reviews": _VIEW,
	"payments.overrides.payment_webform.accept": _PAYMENTS,
	"payments.payment_gateways.doctype.gocardless_settings.webhooks": _PAYMENTS,
	"payments.payment_gateways.doctype.mpesa_settings.mpesa_settings.process_balance_info": _PAYMENTS,
	"payments.payment_gateways.doctype.mpesa_settings.mpesa_settings.verify_transaction": _PAYMENTS,
	"payments.payment_gateways.doctype.paymob_settings.paymob_settings.callback": _PAYMENTS,
	"payments.payment_gateways.doctype.paypal_settings.paypal_settings.confirm_payment": _PAYMENTS,
	"payments.payment_gateways.doctype.paypal_settings.paypal_settings.create_recurring_profile": _PAYMENTS,
	"payments.payment_gateways.doctype.paypal_settings.paypal_settings.get_express_checkout_details": _PAYMENTS,
	"payments.payment_gateways.doctype.paypal_settings.paypal_settings.ipn_handler": _PAYMENTS,
	"payments.payment_gateways.doctype.paytm_settings.paytm_settings.verify_transaction": _PAYMENTS,
	"payments.payment_gateways.doctype.razorpay_settings.razorpay_settings.get_api_key": _PAYMENTS,
	"payments.payment_gateways.doctype.razorpay_settings.razorpay_settings.get_order": _PAYMENTS,
	"payments.payment_gateways.doctype.razorpay_settings.razorpay_settings.order_payment_failure": _PAYMENTS,
	"payments.payment_gateways.doctype.razorpay_settings.razorpay_settings.order_payment_success": _PAYMENTS,
	"payments.payment_gateways.doctype.razorpay_settings.razorpay_settings.razorpay_subscription_callback": _PAYMENTS,
	"payments.templates.pages.braintree_checkout.make_payment": _PAYMENTS,
	"payments.templates.pages.gocardless_checkout.check_mandate": _PAYMENTS,
	"payments.templates.pages.gocardless_confirmation.confirm_payment": _PAYMENTS,
	"payments.templates.pages.razorpay_checkout.make_payment": _PAYMENTS,
	"payments.templates.pages.stripe_checkout.make_payment": _PAYMENTS,
	"payments.utils.utils.get_checkout_url": _PAYMENTS,
}
# The apps whose sources GUEST_METHODS reviews. A connector (connector.declares_interface) reviews its
# own in its repository.
REVIEWED_APPS = ("frappe", "lms", "payments")
OWN_APPS = ("sopho_lms",)
# This app's own guest methods (its tests' probes aside) -> why a guest may call it.
OWN_GUEST_METHODS = {
	"sopho_lms.privacy_requests.confirm_deletion": "an older mail's deletion confirmation link: answers the request page, confirms nothing",
	"sopho_lms.discussions.realtime_has_permission": "the realtime server's room check: a guest refused alike, without a read",
	# LMS's and Frappe's methods whitelisted again around their rate limit or guest view, as the
	# original is (a guest method only when the original is one: GUEST_METHODS reviews it).
	"sopho_lms.ip_limits.build.<whitelist call>": "an LMS or Frappe method rebuilt with its IP limit, whitelisted as the original",
	"sopho_lms.public_access.guarded.<whitelist call>": "an LMS method with its guest view, whitelisted as the original",
	"sopho_lms.branding.served.<whitelist call>": "LMS's translations method with the replacements of branding.BRANDED_TEXTS, whitelisted as the original (GUEST_METHODS reviews that one)",
}

# Every publication into the realtime room `website` (every socket joins it, a guest's too) in the
# sources of Frappe, LMS, Payments and this app -> why it may go there. Read as a call of
# publish_realtime / publish_to_room / emit_via_redis / a socket's emit with that room (`room=` or
# `to=`; also emit_via_redis without one: every socket), or of publish_to_website (under any name
# imported for it or for get_website_room); the key is the function it is made in -- in a Node
# handler's `realtime/*.js`, `.to("website")` / `.in(...)` or an emit to every socket (`io.emit`,
# `realtime.emit`, `nsp.emit`, `broadcast.emit`), the key is the file (`<app>/realtime/<file>`).
_DISCUSSION = "overridden for Discussion Reply (discussions.DiscussionReply): the event goes without its message"
WEBSITE_PUBLICATIONS = {
	"frappe.website.doctype.discussion_reply.discussion_reply.DiscussionReply.on_update": _DISCUSSION,
	"frappe.website.doctype.discussion_reply.discussion_reply.DiscussionReply.after_insert": _DISCUSSION,
	"frappe.website.doctype.discussion_reply.discussion_reply.DiscussionReply.after_delete": _DISCUSSION,
	"frappe.realtime.publish_to_website": "Frappe's helper: a call of it is read as a publication itself",
	"sopho_lms.discussions.signal": "Discussion Reply's events, with an empty message (LMS's SPA reloads on them)",
	"frappe/realtime/index.js": (
		"the relay of a message without a room to every socket of every site: only `bench watch`'s build_event "
		"(esbuild.js), never run on a company site's bench; Python's emit_via_redis without a room is read here "
		"as a publication itself (none in Frappe, LMS, Payments)"
	),
}
# Every realtime event a socket that is not signed in may send -> what it gets. Frappe's Python
# server (`@realtime.on(..., allow_guest=True)`, key `<module>:<event>`) and its Node server (every
# `socket.on` of an app's `realtime/*.js`, which knows no sign-in, key `<app>/realtime/<file>:<event>`).
_JOIN_OWN = "joins the socket's own rooms: user:<the user> (user:Guest, shared by guests) and website -- their publications reviewed (WEBSITE_PUBLICATIONS, docs/site-policy.md)"
_LEAVE = "leaves a room or forgets a document: nothing sent"
_ASKED = "joins a doctype's or a document's room after frappe.realtime.has_permission (a guest refused: discussions.realtime_has_permission)"
_TASK = "joins a background task's room by its id (a random hash its starter holds)"
_FLOW = "a Flow session's events: a guest's own chat by its token (frappe.flow.api.guest.can_stream), else read permission"
_PONG = "answers pong"
REALTIME_GUEST_EVENTS = {
	"frappe.realtime.handlers:connect": _JOIN_OWN,
	"frappe.realtime.handlers:ping": _PONG,
	"frappe.realtime.handlers:doctype_subscribe": _ASKED,
	"frappe.realtime.handlers:doctype_unsubscribe": _LEAVE,
	"frappe.realtime.handlers:task_subscribe": _TASK,
	"frappe.realtime.handlers:task_unsubscribe": _LEAVE,
	"frappe.realtime.handlers:progress_subscribe": _TASK,
	"frappe.realtime.handlers:doc_subscribe": _ASKED,
	"frappe.realtime.handlers:doc_unsubscribe": _LEAVE,
	"frappe.realtime.handlers:doc_open": _ASKED + "; the document's viewers are told the users in its room",
	"frappe.realtime.handlers:doc_close": _LEAVE,
	"frappe.realtime.handlers:disconnect": _LEAVE,
	"frappe.realtime.flow_handlers:flow:subscribe": _FLOW,
	"frappe.realtime.flow_handlers:flow:unsubscribe": _LEAVE,
	"frappe.realtime.flow_handlers:disconnect": _LEAVE,
	"frappe/realtime/handlers.js:ping": _PONG,
	"frappe/realtime/handlers.js:doctype_subscribe": _ASKED,
	"frappe/realtime/handlers.js:doctype_unsubscribe": _LEAVE,
	"frappe/realtime/handlers.js:task_subscribe": _TASK,
	"frappe/realtime/handlers.js:task_unsubscribe": _LEAVE,
	"frappe/realtime/handlers.js:progress_subscribe": _TASK,
	"frappe/realtime/handlers.js:doc_subscribe": _ASKED,
	"frappe/realtime/handlers.js:doc_unsubscribe": _LEAVE,
	"frappe/realtime/handlers.js:doc_open": _ASKED + "; the document's viewers are told the users in its room",
	"frappe/realtime/handlers.js:doc_close": _LEAVE,
	"frappe/realtime/handlers.js:disconnect": _LEAVE,
	"frappe/realtime/flow_handlers.js:flow:subscribe": _FLOW,
	"frappe/realtime/flow_handlers.js:flow:unsubscribe": _LEAVE,
	"frappe/realtime/flow_handlers.js:disconnect": _LEAVE,
	"frappe/realtime/index.js:open_in_editor": "esbuild's open-in-editor relay: read by `bench watch` only, never run on a company site's bench",
}

# LMS's built-in sidebar rows (its hook standard_sidebar_items, by name1) -> what a guest's sidebar
# does with them: SHOWN (LMS's own conditions still apply), HIDDEN, or a surface's name (shown
# while the company opens it). A new or renamed built-in fails check() until it is reviewed here.
SHOWN, HIDDEN = "shown", "hidden"
GUEST_SIDEBAR = {
	"home": SHOWN,  # LMS sends a guest from Home to the courses
	"search": SHOWN,  # the command palette: LMS shows it to a signed-in user only
	"notifications": SHOWN,  # LMS shows it to a signed-in user only
	"courses": SHOWN,
	"programs": SHOWN,
	"batches": SHOWN,
	"certifications": HIDDEN,  # the certified participants: a page closed to guests
	"jobs": "jobs",
	"statistics": HIDDEN,  # never open to a guest
	"contact_us": SHOWN,  # the company's own contact address
	"quizzes": HIDDEN,
	"assignments": HIDDEN,
	"programming_exercises": HIDDEN,
}
# This app's pages under /sopho/ a guest may open: a sidebar row to any other is hidden for a guest
# (each sends a guest to the sign-in by itself).
OPEN_SOPHO_PAGES = ("sopho/privacy", "sopho/source")

# Every route of LMS's SPA (<lms app>/frontend/src/routes.js, a child's path joined to its parent's)
# -> whether a guest may open it: OPEN, CLOSED (the page sends a guest to the sign-in), or a
# surface's name (open while the company opens it). A path is open only when a route open to guests
# matches it and no other route of LMS's does (vue-router prefers a static segment to a parameter:
# `courses/new` is the form, not a course) -- a route LMS adds is closed, and fails check(), until it
# is reviewed here; a path no route matches is closed (LMS's catch-all page included).
OPEN, CLOSED = "open", "closed"
GUEST_SPA_ROUTES = {
	"/": OPEN,  # LMS sends a guest to the courses
	"/courses": OPEN,
	"/courses/new": CLOSED,
	"/courses/import": CLOSED,
	"/courses/:courseName": OPEN,
	"/courses/:courseName/chapter/:chapterName": CLOSED,
	"/courses/:courseName/enrollment/new": CLOSED,
	"/courses/:courseName/learn/:chapterNumber-:lessonNumber": OPEN,  # LMS shows a guest the preview lessons
	"/courses/:courseName/certification": CLOSED,
	"/courses/:courseName/learn/:chapterName": OPEN,  # a SCORM chapter
	"/batches": OPEN,
	"/batches/new": CLOSED,
	"/batches/details/:batchName": OPEN,
	"/batches/:batchName": OPEN,
	"/batches/:batchName/certificates": CLOSED,
	"/batches/:batchName/live-class/new": CLOSED,
	"/batches/:batchName/announcement/new": CLOSED,
	"/batches/:batchName/course/new": CLOSED,
	"/batches/:batchName/assessment/new": CLOSED,
	"/batches/:batchName/student/new": CLOSED,
	"/batches/:batchName/email-template/new": CLOSED,
	"/billing/:type/:name": CLOSED,
	"/statistics": CLOSED,
	"/user/:username": CLOSED,
	"/user/:username/certificates": CLOSED,
	"/user/:username/roles": CLOSED,
	"/user/:username/slots": CLOSED,
	"/user/:username/schedule": CLOSED,
	"/user/:username/edit": CLOSED,
	"/job-openings": "jobs",
	"/job-openings/:job": "jobs",
	"/job-openings/:job/applications": CLOSED,
	"/job-opening/:jobName/edit": CLOSED,
	"/certified-participants": CLOSED,
	"/quizzes": CLOSED,
	"/quizzes/submissions": CLOSED,
	"/quizzes/questions": CLOSED,
	"/quizzes/new": CLOSED,
	"/quizzes/edit/:quizID": CLOSED,
	"/quiz/:quizID": CLOSED,
	"/quiz-submission/:submission": CLOSED,
	"/quizzes/:quizID": CLOSED,
	"/quizzes/:quizID/question/:questionName": CLOSED,
	"/quiz-submissions/:quizID": CLOSED,
	"/programs": OPEN,  # LMS sends a guest to the sign-in by itself
	"/programs/:programName/edit": CLOSED,
	"/programs/:programName/enroll": CLOSED,
	"/programs/:programName": OPEN,
	"/assignments": CLOSED,
	"/assignments/new": CLOSED,
	"/assignments/edit/:assignmentID": CLOSED,
	"/assignments/submissions": CLOSED,
	"/assignment-submission/:assignmentID/:submissionName": CLOSED,
	"/assignment-submissions": CLOSED,
	"/assignments/:assignmentID": CLOSED,
	"/setup": CLOSED,
	"/persona": CLOSED,
	"/programming-exercises": CLOSED,
	"/programming-exercises/new": CLOSED,
	"/programming-exercises/edit/:exerciseID": CLOSED,
	"/programming-exercises/submissions": CLOSED,
	"/programming-exercise-submission/:exerciseID/:submissionID": CLOSED,
	"/programming-exercises/:exerciseID/submission/:submissionID": CLOSED,
	"/data-import": CLOSED,
	"/data-import/doctype/:doctype?": CLOSED,
	"/data-import/:importName": CLOSED,
	"/you": OPEN,  # the phone's "You" tab: "Log in" for a guest
	"/settings/users/:memberID": CLOSED,
	"/:pathMatch(.*)*": CLOSED,  # LMS's catch-all: any path no route names
}

# Frappe's and LMS's sign-up pages (sign-up is off on a company site: site_problems): sent to the
# sign-in, for anyone (redirects()).
SIGN_UP_PAGES = ("new-sign-up", "complete_signup")
# LMS's texts this app's translations replace (translations/en.csv, ru.csv and ka.csv -- the languages
# its pages are complete in, and Georgian; docs/branding.md, "Languages": any other language shows LMS's own text):
# the guest's sidebar card offers no sign-up, which is off.
REPLACED_TEXTS = {
	"Log in or sign up to enroll and keep track of your progress.": "Log in to enroll and keep track of your progress.",
}


class GuestRefused(frappe.PermissionError):
	http_status_code = 403


class TestModuleRefused(frappe.PermissionError):
	http_status_code = 403


class ToSignIn(HTTPException):
	"""The sign-in page, answered in place of a page closed to guests (frappe.app.application
	answers an HTTPException with its own response and runs after_request)."""

	code = 302


# --- What the owner opened ------------------------------------------------------------------------


def opened() -> list[str]:
	"""The SURFACES the site's config opens to guests (unknown names left out: check())."""
	value = frappe.conf.get(PUBLIC_CONFIG) or []
	if not isinstance(value, list):
		return []
	return sorted({name for name in value if isinstance(name, str) and name in SURFACES})


def is_open(surface: str) -> bool:
	return surface in opened()


def is_guest(user=None) -> bool:
	return (user or frappe.session.user) == "Guest"


# --- Certificates ---------------------------------------------------------------------------------


def certificate_website_permission(doc=None, ptype=None, user=None, verbose=False):
	"""has_website_permission of LMS Certificate (Frappe refuses when any hook refuses; LMS's own
	lets anyone read and print a published one): a guest only with `certificates` open."""
	return not is_guest(user) or is_open("certificates")


# --- Guest requests -------------------------------------------------------------------------------

_PRINT_PAGES = ("printview", "printpreview")
_PRINT_METHOD = "frappe.utils.print_format.download_pdf"
# Frappe's REST document routes (frappe.api: /api/ and /api/v1/ -> v1's resource, /api/v2/ -> v2's
# document). A document's method by them (v1's POST and `run_method`, v2's `/method/<name>`) reads
# the document before it asks for a permission: "not whitelisted" for one that exists, "no
# permission" for one that does not -- whether an account has an address.
_DOCUMENT_API = re.compile(r"^/api/(?:v1/)?resource(?:/|$)|^/api/v2/document(?:/|$)")


def guard_guest_requests():
	"""auth_hooks (after every before_request hook -- cross_site's refusals -- and after Frappe's
	API key and token sign-in, so a request with a user's key is that user's): a guest calls no
	method of a test module and no REST document route (403 alike), and a guest's visit of a page
	closed to guests -- a profile, a certificate while `certificates` is closed, an SPA route
	GUEST_SPA_ROUTES does not open (by its path or the SPA page's app_path) -- goes to the
	sign-in, which brings the visitor back (GET, HEAD); any other method is refused. A method of a
	test module is refused to a signed-in user as well (TestModuleRefused)."""
	request = getattr(frappe.local, "request", None)
	if request is None or request.method == "OPTIONS":
		return
	from sopho_lms.cross_site import called_method

	form = frappe.local.form_dict or {}
	calls, method = called_method(request, form)
	method = method if calls and isinstance(method, str) else None
	guest = is_guest()
	if method and in_test_module(method):
		if guest:
			_refuse()
		frappe.flags.disable_traceback = True
		frappe.throw(_("This is not available on this site."), TestModuleRefused)
	if not guest:
		return
	path = getattr(request, "path", "") or ""
	if _DOCUMENT_API.match(path):
		_refuse()
	# The SPA's routes and the home page are pages: a method called through a page's path (`/?cmd=`,
	# the sign-in page's password reset) is Frappe's RPC, refused or not by its own rules.
	page = not calls
	if (
		is_profile_path(path)
		or profile_app_path(request, form)
		or (page and (closed_spa_path(path) or closed_home_page(path) or closed_app_path(request, form)))
		or (not is_open("certificates") and certificate_request(request, method))
	):
		_closed_page(request)


def _closed_page(request):
	"""A page closed to guests: a visit (GET, HEAD) goes to the sign-in, any other method is refused
	-- the framework's QUERY too (a request with a body, which a redirect would drop; the framework
	renders no page for it)."""
	if request.method in ("GET", "HEAD"):
		_to_sign_in(request)
	_refuse()


def _refuse():
	frappe.flags.disable_traceback = True
	frappe.throw(_("Sign in to see this."), GuestRefused)


def in_test_module(method: str) -> bool:
	"""Whether the dotted name lives in a test module (a `tests` package or a `test_*` module) --
	of this app only on a test site (allow_tests: its tests' probes are called as a guest)."""
	parts = method.split(".")
	if len(parts) < 2 or (parts[0] in OWN_APPS and frappe.conf.get("allow_tests")):
		return False
	return any(part in ("tests", "test") or part.startswith("test_") for part in parts[:-1])


def _page_paths(path) -> list[str]:
	"""Every form Frappe's website may read the path in, to the end: PathResolver strips spaces and
	slashes around it, resolve_path a `.html` (a dynamic route -- LMS's -- is matched here), a
	renderer strips the spaces and slashes again, and a template's file may be named with its
	`.html` -- each step until none is left. `/%20lms/user/x` and `/lms/user/x.html` are
	/lms/user/x; `/certificate.html.html`, `/certificate%20.html` and `/certificate//.html` are
	/certificate. A page closed to guests is closed when any form names it (a username `.html` in
	`/lms/user/.html.html` is gone from the last one)."""
	path = path if isinstance(path, str) else ""
	forms = []
	while True:
		stripped = path.strip("/ ")
		forms.append(stripped)
		page = stripped[:-5] if stripped.endswith(".html") else stripped
		forms.append(page)
		if page == path:
			return list(dict.fromkeys(forms))
		path = page


def is_profile_path(path: str) -> bool:
	"""LMS's profile page: /<lms path>/user/<username>[/...] (read as Frappe's resolver reads it)."""
	lms_paths = _lms_paths()
	return any(
		page.startswith(f"{lms}/user/") and len(page) > len(lms) + 6 for page in _page_paths(path) for lms in lms_paths
	)


def profile_app_path(request, form) -> bool:
	"""LMS's SPA page (`_lms`) renders the profile of `app_path` into its meta tags: on `/<lms
	path>` the route gives it no app_path, so the query or the body does (`/<lms
	path>?app_path=user/<username>`). A request of the SPA page itself (spa_page_request) whose
	app_path names a profile."""
	if not spa_page_request(request):
		return False
	value = (form or {}).get("app_path")
	return isinstance(value, str) and value.strip().lstrip("/").startswith("user/")


def closed_spa_path(path: str) -> bool:
	"""A path of LMS's SPA page (/<lms path>/<route>, read as Frappe's resolver reads it) whose route
	a guest may not open (guest_route_open): closed when any reading of it is."""
	lms_paths = _lms_paths()
	for page in _page_paths(path):
		for lms in lms_paths:
			if page.startswith(f"{lms}/") and not guest_route_open(page[len(lms) + 1 :]):
				return True
	return False


def _home_page() -> str | None:
	try:
		from frappe.website.utils import get_home_page

		home = get_home_page()
	except Exception:
		return None
	return home.strip("/ ") if isinstance(home, str) else None


def rendered_pages(path) -> set[str]:
	"""Every reading of the path (_page_paths) and, for the site's root (`/`, `/index`), the
	readings of the home page Frappe renders there (Website Settings' home_page, a hook; the sign-in
	for a guest by default)."""
	pages = set(_page_paths(path))
	if pages & {"", "index"}:
		home = _home_page()
		if home is not None:
			pages |= set(_page_paths(f"/{home}"))
	return pages


def closed_home_page(path: str) -> bool:
	"""The site's root, which Frappe renders as the site's home page: closed when the home page is
	an SPA route a guest may not open."""
	pages = set(_page_paths(path))
	if not pages & {"", "index"}:
		return False
	home = _home_page()
	return home is not None and closed_spa_path(f"/{home}")


def spa_page_request(request) -> bool:
	"""A request LMS's SPA page itself answers, reading its `app_path` from the query or the body:
	`/<lms path>`, `/_lms`, or the site's root when the home page is one of them. Another page's
	own `app_path` is its own; on `/<lms path>/<route>` Frappe sets app_path from the path
	(closed_spa_path reads it)."""
	path = getattr(request, "path", "") or ""
	if path.startswith("/api/"):
		return False
	return bool(rendered_pages(path) & {*_lms_paths(), "_lms"})


def closed_app_path(request, form) -> bool:
	"""A request of LMS's SPA page itself (spa_page_request) whose app_path -- the SPA page's route
	when its path gives none, read by LMS's page for its meta tags -- names a route a guest may not
	open, in any reading of it (as it is, without the spaces and slashes around it)."""
	if not spa_page_request(request):
		return False
	value = (form or {}).get("app_path")
	if value is None:
		return False
	if not isinstance(value, str):
		return True
	return any(not guest_route_open(route) for route in {value, value.strip(), value.strip("/ ")})


def guest_route_open(route: str) -> bool:
	"""Whether a guest may open the SPA's route (the path under LMS's, without the slashes around
	it): a route open to guests matches it and no other route does -- LMS's routes as its
	routes.js has them (one not in GUEST_SPA_ROUTES is closed; those found in a file that did not parse
	too), GUEST_SPA_ROUTES when it cannot be read. Compared in lower case, as vue-router matches; a path no route matches is closed."""
	route = route.strip("/").lower() if isinstance(route, str) else None
	if route is None:
		return False
	# LMS's routes and the reviewed ones: a route the reading of routes.js missed keeps its decision;
	# a file that did not parse gives the routes the reading found (a static one among them
	# closes a parametric route's match, as with a file that parsed).
	routes = (spa_routes() or set()) | set(GUEST_SPA_ROUTES)
	decisions = [decision for pattern, decision in _route_patterns(frozenset(routes)) if pattern.fullmatch(route)]
	return bool(decisions) and all(decision == OPEN or (decision in SURFACES and is_open(decision)) for decision in decisions)


@functools.lru_cache(maxsize=8)
def _route_patterns(routes: frozenset) -> tuple:
	"""The routes as (regular expression, decision -- GUEST_SPA_ROUTES', CLOSED for one not
	reviewed): a `:param` is one segment (an optional `:param?` may be empty), LMS's catch-all left
	out (a path nothing matches is closed anyway)."""
	patterns = []
	for path in sorted(routes):
		decision = GUEST_SPA_ROUTES.get(path, CLOSED)
		if "pathMatch" in path:
			continue
		segments = []
		for segment in path.strip("/").split("/"):
			if not segment:
				continue
			parts = re.split(r"(:\w+\??)", segment.lower())
			segments.append(
				"".join(("[^/]*" if part.endswith("?") else "[^/]+") if part.startswith(":") else re.escape(part) for part in parts)
			)
		patterns.append((re.compile("/".join(segments)), decision))
	return tuple(patterns)


def certificate_request(request, method: str | None) -> bool:
	"""A guest's visit of a certificate: LMS's certificate page (/courses/<course>/<certificate>,
	and its own route /certificate?certificate_id=<name>, which answers "not found" for a name that
	is not one), or a print of an LMS Certificate (Frappe's print pages, download_pdf) without a
	share key -- a page's path read as Frappe's resolver reads it."""
	pages = _page_paths(getattr(request, "path", ""))
	for page in pages:
		parts = page.split("/")
		if (len(parts) == 3 and parts[0] == "courses" and all(parts)) or parts == ["certificate"]:
			return True
	if not set(pages) & set(_PRINT_PAGES) and method != _PRINT_METHOD:
		return False
	form = frappe.local.form_dict or {}
	return form.get("doctype") == CERTIFICATE and not form.get("key")


def _to_sign_in(request):
	from sopho_lms.cross_site import same_url

	location = "/login?redirect-to=" + quote(same_url(request), safe="")
	response = Response("", status=302, headers={"Location": location, "Cache-Control": "no-store"})
	raise ToSignIn(response=response)


def _lms_path() -> str:
	"""The site's lms_path (LMS's get_lms_path: the site's config)."""
	try:
		from sopho_lms import lms_compat

		return lms_compat.get("get_lms_path")() or "lms"
	except Exception:
		return "lms"


def _lms_paths() -> set[str]:
	"""Every path LMS's SPA page may answer at: the site's lms_path and the one its routes were made
	with (LMS's hooks read lms_path once for the whole bench, at import: get_routed_lms_path)."""
	paths = {_lms_path()}
	try:
		from sopho_lms import lms_compat

		routed = lms_compat.get("get_routed_lms_path")()
		if routed:
			paths.add(routed)
	except Exception:
		pass
	return {path.strip("/ ") for path in paths if path and path.strip("/ ")}


# --- Guest views of LMS's methods -----------------------------------------------------------------


def _emptied(value, keys: dict):
	"""Every key of `keys` in the answer set to its empty value, at any depth (a batch's courses, a
	course's related ones) -- walked without recursion, so no depth is left out."""
	pending = [value]
	while pending:
		item = pending.pop()
		if isinstance(item, dict):
			for key in list(item):
				if key in keys:
					item[key] = keys[key]
				else:
					pending.append(item[key])
		elif isinstance(item, list | tuple):
			pending.extend(item)
	return value


def _without_instructors(value):
	return _emptied(value, {"instructors": []})


def guest_sidebar(answer):
	"""LMS's get_sidebar_settings for a guest: every row a guest cannot open (row_closed_to_guests)
	hidden as LMS hides a row switched off -- `hidden`, no target, icon or web page -- its legacy
	flag 0 and its web_pages entry gone. The SPA reads `hidden` on the desktop sidebar, the phone's
	tabs and the command palette. LMS Settings are not written: a learner's sidebar is LMS's."""
	if not isinstance(answer, dict):
		return answer
	closed = set()
	for row in answer.get("sidebar_rows") or []:
		if isinstance(row, dict) and not row.get("hidden") and row_closed_to_guests(row):
			row.update(hidden=1, to=None, icon=None, web_page=None)
			closed.add(row.get("name"))
	for name1, decision in GUEST_SIDEBAR.items():
		# The legacy flags (a site without built-in rows reads them).
		if name1 in answer and not _sidebar_decision_open(decision):
			answer[name1] = 0
	if closed and isinstance(answer.get("web_pages"), list):
		answer["web_pages"] = [page for page in answer["web_pages"] if not (isinstance(page, dict) and page.get("name") in closed)]
	return answer


def _sidebar_decision_open(decision) -> bool:
	return decision == SHOWN or (decision in SURFACES and is_open(decision))


def row_closed_to_guests(row: dict) -> bool:
	"""A sidebar row a guest's sidebar hides: a built-in one by GUEST_SIDEBAR (one not reviewed
	there too), any other by its target -- one of this app's pages a guest cannot open (/sopho/*
	but OPEN_SOPHO_PAGES), a closed SPA route (also by its app_path, or by an address a redirect of
	the site's hooks sends there: LMS's /statistics), a profile; a link to another site stays."""
	if row.get("item_type") == "Built-in":
		return not _sidebar_decision_open(GUEST_SIDEBAR.get(row.get("name1")))
	target = row.get("to")
	if not isinstance(target, str) or not target.strip():
		return False
	try:
		url = urlsplit(target.strip())
	except ValueError:
		return True
	if url.netloc and url.netloc.lower() != _host():
		return False
	if _closed_target(url):
		return True
	redirected = _redirected(url)
	return redirected is not None and _closed_target(redirected)


def _local_path(url) -> str:
	# A browser follows the link with its path decoded (`/%20sopho/...` is Frappe's /sopho/...).
	path = unquote(url.path)
	return path if path.startswith("/") else f"/{path}"


def _closed_target(url) -> bool:
	if url.netloc and url.netloc.lower() != _host():
		return False
	path = _local_path(url)
	pages = _page_paths(path)
	sopho = [page for page in pages if page == "sopho" or page.startswith("sopho/")]
	if sopho and not set(pages) & set(OPEN_SOPHO_PAGES):
		return True
	form = {key: values[-1] for key, values in parse_qs(url.query, keep_blank_values=True).items()}
	page = frappe._dict(path=path)
	return (
		closed_spa_path(path)
		or closed_home_page(path)
		or is_profile_path(path)
		or closed_app_path(page, form)
		or profile_app_path(page, form)
	)


def _redirect_rules() -> list:
	"""The rules Frappe's resolve_redirect applies, in its order: website_redirects of every app's
	hooks, then Website Settings' route_redirects (a table the company's desk users edit). A row it
	cannot read is left out."""
	rules = list(frappe.get_hooks("website_redirects") or [])
	try:
		rows = frappe.get_website_settings("route_redirects") or []
	except Exception:
		rows = []
	for row in rows:
		try:
			rules.append(
				{"source": row.get("source"), "target": row.get("target"), "forward_query_parameters": row.get("forward_query_parameters")}
			)
		except Exception:
			continue
	return rules


def _redirected(url):
	"""Where the site's redirects (website_redirects of every app's hooks: LMS's /statistics,
	/job-openings; Website Settings' route_redirects) send a local link, as Frappe's resolve_redirect
	reads them: the first rule that matches the path (or the path and its query,
	match_with_query_string), the target's query with the link's when the rule forwards it -- one
	step; a relative target is resolved against the link's path, as the browser resolves a Location.
	A rule that is no mapping, has no source or target that is a string, or whose pattern does not
	compile is skipped, as a rule that does not match. None when no rule matches."""
	if url.netloc and url.netloc.lower() != _host():
		return None
	stripped = _local_path(url).strip("/ ")
	for rule in _redirect_rules():
		try:
			source, template = rule["source"], rule["target"]
			if not isinstance(source, str) or not isinstance(template, str):
				continue
			subject = stripped + (f"?{url.query}" if url.query and rule.get("match_with_query_string") else "")
			pattern = source.strip("/ ") + "$"
			if not re.match(pattern, subject):
				continue
			target = re.sub(pattern, template, subject)
		except Exception:
			continue
		try:
			if url.query and rule.get("forward_query_parameters"):
				# Frappe appends the query to the location as it is, after a `#fragment` too.
				target += ("&" if "?" in target else "?") + url.query
			if not urlsplit(target).netloc:
				# The link as the browser has it (encoded, with its query): `#top` keeps the query.
				target = urljoin(f"/{url.path.lstrip('/')}" + (f"?{url.query}" if url.query else ""), target)
				target = target if target.startswith("/") else f"/{target}"
			return urlsplit(target)
		except Exception:
			return None
	return None


def _host() -> str:
	request = getattr(frappe.local, "request", None)
	return (getattr(request, "host", "") or "").lower()


_CLOSE = {
	"instructors": _without_instructors,
	"reviews": lambda value: [],
	SIDEBAR: guest_sidebar,
}


def guest_view(method: str, function):
	"""The function LMS's method wraps, with its answer to a guest shaped while its surface is
	closed (ip_limits.build wraps it; overrides() the others): a method of GUEST_EMPTY answers its
	empty value without LMS's function run, the others have the people GUEST_VIEWS names taken out
	(or the sidebar's rows a guest cannot open hidden). The function itself for any other method."""
	surface = GUEST_VIEWS.get(method)
	if surface is None:
		return function
	hidden = dict.fromkeys(GUEST_HIDDEN.get(method, ()))
	empty = GUEST_EMPTY.get(method)

	@functools.wraps(function)
	def view(*args, **kwargs):
		if not is_guest():
			return function(*args, **kwargs)
		if empty is not None and not is_open(surface):
			return empty()
		answer = function(*args, **kwargs)
		if hidden:
			answer = _emptied(answer, hidden)
		if not is_open(surface):
			return _CLOSE[surface](answer)
		return answer

	view.sopho_guest_view = surface
	return view


def guarded(method: str, original):
	"""LMS's whitelisted method as ip_limits serves it when it cannot rebuild it: with its guest
	view, whitelisted as LMS whitelists it. One LMS no longer whitelists stays unpublished."""
	if method not in GUEST_VIEWS or original not in frappe.whitelisted:
		return original
	return frappe.whitelist(
		allow_guest=original in frappe.guest_methods,
		xss_safe=original in frappe.xss_safe_methods,
		methods=frappe.allowed_http_methods_for_whitelisted_func.get(original),
	)(guest_view(method, original))


# override name in this module -> LMS's method it stands in for (overrides()).
_PREFIX = "lms_"


def attribute_for(method: str) -> str:
	return _PREFIX + method.replace(".", "__")


def overrides() -> dict[str, str]:
	"""hooks.override_whitelisted_methods entries for the methods of GUEST_VIEWS that ip_limits does
	not rebuild (not rate limited): the method's dotted name -> this module's method, built from
	LMS's on first use (__getattr__: guarded)."""
	from sopho_lms.lms_compat import rate_limited

	limited = rate_limited()
	return {method: f"{__name__}.{attribute_for(method)}" for method in sorted(GUEST_VIEWS) if method not in limited}


def __getattr__(name: str):
	"""This module's override of a method of overrides(): LMS's whitelisted method with its guest
	view, built on first use, then kept as an attribute of the module."""
	if not name.startswith(_PREFIX):
		raise AttributeError(name)
	from sopho_lms.lms_compat import rate_limited

	method = next((method for method in GUEST_VIEWS if method not in rate_limited() and attribute_for(method) == name), None)
	if method is None:
		raise AttributeError(name)
	built = guarded(method, frappe.get_attr(method))
	globals()[name] = built
	return built


# Frappe's pages a person signs in on (the sign-in, a first password from an invitation): the
# browser's copy of LMS's sidebar is forgotten there (forget_sidebar_script).
SIGN_IN_PAGES = ("login", "update-password")
FORGET_SIDEBAR_SCRIPT = "/assets/sopho_lms/js/sopho_forget_sidebar.js"


def add_sign_in_script(context):
	"""update_website_context: on the sign-in pages, a script that deletes the SPA's stored copy of
	get_sidebar_settings (frappe-ui keeps it in the browser's IndexedDB under one key for anyone,
	and LMS reads it there before it asks the server again): a guest's sidebar, which hides links,
	is not what the person sees once signed in. Never fails a page."""
	try:
		from sopho_lms import page_style

		request = getattr(frappe.local, "request", None)
		path = getattr(request, "path", None) if request is not None else None
		if not isinstance(context, dict) or not isinstance(path, str):
			return
		if not rendered_pages(path) & set(SIGN_IN_PAGES):
			return
		script = f'<script src="{page_style.versioned(FORGET_SIDEBAR_SCRIPT)}"></script>'
		head = str(context.get("head_html") or "")
		if script not in head:
			context["head_html"] = head + script
	except Exception:
		return


def redirects() -> list[dict]:
	"""hooks.website_redirects: Frappe's and LMS's sign-up pages -> the sign-in (302), any reading
	of the path Frappe renders the page for (`.html`, spaces and slashes before it)."""
	return [
		{"source": rf"{re.escape(page)}(?:[ /]*\.html)*", "target": "/login", "redirect_http_status": 302} for page in SIGN_UP_PAGES
	]


# --- Checks ---------------------------------------------------------------------------------------


def check() -> list[str]:
	"""What would open a surface to guests (after every migrate, and in the tests)."""
	problems = []
	value = frappe.conf.get(PUBLIC_CONFIG)
	if value is not None:
		if not isinstance(value, list):
			problems.append(f"public: site config {PUBLIC_CONFIG} is not a list (ignored)")
		else:
			problems += [
				f"public: site config {PUBLIC_CONFIG}: {entry!r} is not a surface (ignored)"
				for entry in value
				if not isinstance(entry, str) or entry not in SURFACES
			]
	if _PERMISSION_HOOK not in (frappe.get_hooks("has_website_permission") or {}).get(CERTIFICATE, []):
		problems.append(f"public: the has_website_permission hook of {CERTIFICATE} is gone -- a guest prints a published certificate")
	try:
		from frappe.model.base_document import get_controller

		controller = get_controller(CERTIFICATE)
		if hasattr(controller, "has_website_permission"):
			problems.append(f"public: {CERTIFICATE}'s controller decides has_website_permission itself -- the hooks are not asked")
	except Exception as error:
		problems.append(f"public: {CERTIFICATE}'s controller cannot be loaded: {error!r}"[:300])
	if _AUTH_HOOK not in (frappe.get_hooks("auth_hooks") or []):
		problems.append(f"public: the auth hook {_AUTH_HOOK} is gone -- profiles and certificates open to guests")
	problems += _guest_permission_problems()
	problems += _guest_view_problems()
	problems += _closed_view_problems()
	problems += _navigation_problems()
	problems += _guest_method_problems()
	problems += _realtime_problems()
	problems += site_problems()
	# What a signed-in person sees of the others.
	from sopho_lms import document_names, framework_methods, profiles

	problems += profiles.check()
	problems += framework_methods.check()
	problems += document_names.check()
	return problems


def site_problems() -> list[str]:
	"""What opens the site to anyone who is not signed in, besides its surfaces: sign-up (anyone makes
	an account and sees what a learner sees; Frappe's sign_up tells an address that has one), a
	test or developer site's config, an API Server Script for guests."""
	problems = []
	if not cint(frappe.db.get_single_value("Website Settings", "disable_signup")):
		problems.append("public: sign-up is open (Website Settings / LMS Settings disable_signup is off) -- anyone makes an account")
	for key in ("allow_tests", "developer_mode"):
		if frappe.conf.get(key):
			problems.append(f"public: site config {key} is on -- never on a company site")
	if frappe.db.exists("DocType", "Server Script"):
		scripts = frappe.get_all(
			"Server Script", filters={"script_type": "API", "allow_guest": 1, "disabled": 0}, pluck="api_method"
		)
		problems += [f"public: the API Server Script {name} is open to guests" for name in sorted(scripts)]
	return problems


def _realtime_problems() -> list[str]:
	"""Discussion Reply's override and the realtime room check in place; every publication into the
	website room and every realtime event a guest may send reviewed."""
	from frappe.model.base_document import get_controller

	from sopho_lms import discussions

	problems = []
	ours = "sopho_lms.discussions.realtime_has_permission"
	if frappe.override_whitelisted_method(discussions.FRAPPE_HAS_PERMISSION) != ours:
		problems.append(f"public: {discussions.FRAPPE_HAS_PERMISSION} is not overridden -- a guest learns whether a document exists, anyone joins a doctype's room")
	problems += discussions.check()
	try:
		controller = get_controller(discussions.DOCTYPE)
		if not issubclass(controller, discussions.DiscussionReply) or any(
			getattr(controller, method) is not getattr(discussions.DiscussionReply, method) for method in discussions.EVENTS
		):
			problems.append(f"public: {discussions.DOCTYPE}'s controller is not discussions.DiscussionReply -- its replies go to every socket")
	except Exception as error:
		problems.append(f"public: {discussions.DOCTYPE}'s controller cannot be loaded: {error!r}"[:300])
	published, events = set(), set()
	for app in (*REVIEWED_APPS, *OWN_APPS):
		found = _app_scan(app)
		published |= found["website"]
		events |= found["events"]
	for name in sorted(published - set(WEBSITE_PUBLICATIONS)):
		problems.append(f"public: {name} publishes into the realtime room every socket joins -- review it (public_access.WEBSITE_PUBLICATIONS)")
	for name in sorted(set(WEBSITE_PUBLICATIONS) - published):
		problems.append(f"public: {name} (public_access.WEBSITE_PUBLICATIONS) no longer publishes into the website room -- review the list")
	for name in sorted(events - set(REALTIME_GUEST_EVENTS)):
		problems.append(f"public: the realtime event {name} is open to guests and nobody reviewed it (public_access.REALTIME_GUEST_EVENTS)")
	for name in sorted(set(REALTIME_GUEST_EVENTS) - events):
		problems.append(f"public: the realtime event {name} (public_access.REALTIME_GUEST_EVENTS) is gone -- review the list")
	return problems


def _guest_permission_problems() -> list[str]:
	"""A role permission given to Guest (Frappe, LMS and Payments give none): /api/resource and the
	desk's list and form methods would read that doctype for anyone."""
	rows = frappe.db.sql(
		"select parent, 'DocPerm' from `tabDocPerm` where role = 'Guest' "
		"union all select parent, 'Custom DocPerm' from `tabCustom DocPerm` where role = 'Guest'"
	)
	return [f"public: {kind} gives Guest a permission on {doctype}" for doctype, kind in rows]


def _guest_view_problems() -> list[str]:
	"""Every URL to a method of GUEST_VIEWS outside a test module (LMS's modules that import it)
	runs a function with that view."""
	from sopho_lms import lms_compat

	problems = []
	sources = {tuple(method.rsplit(".", 1)): method for method in GUEST_VIEWS}
	urls = {method: {method} for method in GUEST_VIEWS}
	try:
		for (module, name), method in lms_compat._static_aliases(sources).items():
			urls[method].add(f"{module}.{name}")
	except Exception as error:
		problems.append(f"public: LMS's imports of its guest methods cannot be read: {error!r}"[:300])
	for method, names in sorted(urls.items()):
		for url in sorted(names):
			if in_test_module(url):
				continue
			try:
				served = frappe.get_attr(frappe.override_whitelisted_method(url))
			except Exception as error:
				problems.append(f"public: /api/method/{url} cannot be resolved: {error!r}"[:300])
				continue
			if served not in frappe.whitelisted:
				# LMS no longer publishes it (guarded keeps it so): no one is served; lms_compat says why.
				problems.append(f"public: /api/method/{url} is no longer a whitelisted method -- review its guest view")
			elif getattr(served, "sopho_guest_view", None) != GUEST_VIEWS[method] and not _wraps_view(served, method):
				problems.append(f"public: /api/method/{url} serves a guest without its guest view ({GUEST_VIEWS[method]})")
	return problems


def _closed_view_problems() -> list[str]:
	"""This module's overrides in the hooks; the statistics methods closed for a guest (a site's
	counts are business data: never a surface, never "counts, fine" in GUEST_METHODS); every guest
	view's closing known."""
	problems = []
	for url, target in overrides().items():
		if frappe.override_whitelisted_method(url) != target:
			problems.append(f"public: /api/method/{url} is not overridden by {target} -- a guest gets LMS's answer")
	if STATISTICS in SURFACES:
		problems.append(f"public: {STATISTICS} is a surface a company may open -- a site's counts are never shown to a guest")
	statistics = {method for method, reason in GUEST_METHODS.items() if reason == _STATISTICS}
	statistics |= {method for method, surface in GUEST_VIEWS.items() if surface == STATISTICS}
	for method in sorted(statistics | set(STATISTICS_METHODS)):
		if (
			method not in STATISTICS_METHODS
			or GUEST_VIEWS.get(method) != STATISTICS
			or method not in GUEST_EMPTY
			or GUEST_METHODS.get(method) != _STATISTICS
		):
			problems.append(f"public: the statistics method {method} is not closed for a guest (STATISTICS_METHODS, GUEST_VIEWS, GUEST_EMPTY, GUEST_METHODS)")
	for method, surface in sorted(GUEST_VIEWS.items()):
		if method not in GUEST_EMPTY and surface not in _CLOSE:
			problems.append(f"public: the guest view of {method} ({surface}) has no closing")
	return problems


def _navigation_problems() -> list[str]:
	"""Every built-in sidebar row of LMS (standard_sidebar_items) and every route of its
	SPA reviewed for guests (GUEST_SIDEBAR, GUEST_SPA_ROUTES), and the sidebar link this app adds
	hidden for a guest."""
	from sopho_lms import install

	problems = []
	built_in = {item.get("name1") for item in frappe.get_hooks("standard_sidebar_items") or [] if isinstance(item, dict)}
	for name in sorted(built_in - set(GUEST_SIDEBAR), key=str):
		problems.append(f"public: LMS's sidebar row {name} is not reviewed for guests (public_access.GUEST_SIDEBAR) -- hidden for a guest until it is")
	for name in sorted(set(GUEST_SIDEBAR) - built_in):
		problems.append(f"public: {name} (public_access.GUEST_SIDEBAR) is no longer a built-in sidebar row of LMS -- review the list")
	problems += _sidebar_text_problems()
	routes = spa_routes()
	if routes is None or not spa_routes_parsed():
		problems.append(
			"public: LMS's SPA routes (frontend/src/routes.js) cannot be read or parsed (an unmatched bracket, a spread of what is no array "
			"written there) -- GUEST_SPA_ROUTES is not checked; the routes found are used as they are, a route missed is decided by the patterns that remain (an open parametric route may match it)"
		)
	else:
		for path in sorted(routes - set(GUEST_SPA_ROUTES)):
			problems.append(f"public: LMS's SPA route {path} is not reviewed for guests (public_access.GUEST_SPA_ROUTES) -- closed to a guest until it is")
		for path in sorted(set(GUEST_SPA_ROUTES) - routes):
			problems.append(f"public: {path} (public_access.GUEST_SPA_ROUTES) is no longer a route of LMS's SPA -- review the list")
	if not row_closed_to_guests({"item_type": "Route", "name1": "sopho", "to": install.RESULTS_ROUTE}):
		problems.append(f"public: the sidebar link {install.RESULTS_ROUTE} is shown to a guest -- it leads to the sign-in")
	return problems


SIDEBAR_CACHE_KEY = "Sidebar Settings"
_SIDEBAR_STORE = ("frontend", "src", "stores", "settings.js")
_SIDEBAR_CARD = ("frontend", "src", "components", "Sidebar", "AppSidebar.vue")
_MAIN_POT = ("lms", "locale", "main.pot")
_SIDEBAR_URL = re.compile(r"""\burl\s*:\s*(['"`])lms\.lms\.api\.get_sidebar_settings\1""")
# The whole value of `cache`: frappe-ui keys the stored answer by JSON.stringify of it as an array,
# so a string and a one-element array are the same key and any longer array is another.
_RESOURCE_CACHE = re.compile(r"""\bcache\s*:\s*(?:\[\s*\0(\d+)\0\s*,?\s*\]|\0(\d+)\0)\s*(?:,|$)""")


def _lms_root() -> pathlib.Path:
	spec = importlib.util.find_spec("lms")
	return pathlib.Path(next(iter(spec.submodule_search_locations))).parent


def _lms_file(*parts: str) -> str | None:
	"""A text file of the LMS app (relative to its repository), None when it cannot be read."""
	try:
		return _lms_root().joinpath(*parts).read_text(encoding="utf-8")
	except Exception:
		return None


def _lms_sources_contain(text: str) -> bool | None:
	"""Whether a .vue, .js or .ts file of LMS's frontend/src (its tests apart) holds the text as a
	string; None when the folder cannot be walked or a file in it could not be read and none
	holds it."""
	try:
		base = _lms_root() / "frontend" / "src"
		if not base.is_dir():
			return None
		unread = False
		for path in base.rglob("*"):
			if path.suffix not in (".vue", ".js", ".ts") or {"node_modules", "tests", "__tests__"} & set(path.relative_to(base).parts):
				continue
			if ".test." in path.name or ".spec." in path.name:
				continue
			try:
				if path.is_file():
					source = path.read_text(encoding="utf-8", errors="replace")
					if text in source and _quoted_in(text, source, path.suffix != ".vue"):
						return True
			except OSError:
				unread = True
		# A text not found while a file could not be read is not a text that is gone.
		return None if unread else False
	except Exception:
		return None


def _resource_options(code: str, anchor: int) -> tuple[str, list[str]] | None:
	"""The options object of the `createResource({...})` call that holds the position: its own text
	-- an empty `{}` for each object nested in it, and each string in it as a number between two NULs
	(so a text inside a string is no key) -- and the strings; None when there is none."""
	start = code.rfind("createResource(", 0, anchor)
	brace = code.find("{", start) if start >= 0 else -1
	if brace < 0:
		return None
	depth, own, strings, i = 0, [], [], brace
	while i < len(code):
		char = code[i]
		if char in "\"'`":
			j = i + 1
			while j < len(code) and code[j] != char:
				j += 2 if code[j] == "\\" else 1
			if depth == 1:
				strings.append(code[i + 1 : j])
				own.append(f"\0{len(strings) - 1}\0")
			i = j + 1
			continue
		if char == "{":
			depth += 1
			if depth == 2:
				own.append("{")
		elif char == "}":
			if depth == 2:
				own.append("}")
			depth -= 1
			if depth == 0:
				return "".join(own), strings
		elif depth == 1:
			own.append(char)
		i += 1
	return None


def _sidebar_cache_key(store: str) -> str | None:
	"""The cache key frontend/src/stores/settings.js stores get_sidebar_settings under (comments
	left out; a string or a one-element array); None when it is none of these."""
	code = _js_without_comments(store)
	anchor = _SIDEBAR_URL.search(code)
	found = _resource_options(code, anchor.start()) if anchor else None
	if found is None:
		return None
	options, strings = found
	url = re.search(r"\burl\s*:\s*\0(\d+)\0", options)
	if url is None or strings[int(url.group(1))] != "lms.lms.api.get_sidebar_settings":
		return None
	cache = _RESOURCE_CACHE.search(options + ",")
	if cache is None:
		return None
	return strings[int(cache.group(1) or cache.group(2))]


_HTML_COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)
_VUE_STYLE = re.compile(r"<style\b[^>]*>.*?</style\s*>", re.DOTALL | re.IGNORECASE)
_VUE_SCRIPT = re.compile(r"(<script\b[^>]*>)(.*?)(</script\s*>)", re.DOTALL | re.IGNORECASE)


def _quoted_in(text: str, source: str, javascript: bool = False) -> bool:
	"""Whether the text stands between two quotes of one kind in the source, not as a part of a
	longer text and not in a comment. A .js or .ts file (javascript=True): JavaScript's comments, all
	of them, and HTML's. A .vue file: HTML's comments, and JavaScript's only inside its `<script>`
	blocks -- its template is no JavaScript: a `/*` there (`accept="image/*"`) or a `//` (an address)
	is no comment, and must not hide the text between it and a comment of the script."""
	if javascript:
		source = _js_without_comments(source)
	else:
		# A `<style>` block holds no text of the card, only (CSS) comments.
		source = _VUE_STYLE.sub("", _HTML_COMMENT.sub("", source))
		source = _VUE_SCRIPT.sub(lambda m: m.group(1) + _js_without_comments(m.group(2)) + m.group(3), source)
	source = _HTML_COMMENT.sub("", source)
	return re.search(r"""(['"`])""" + re.escape(text) + r"""\1""", source) is not None


def _sidebar_text_problems() -> list[str]:
	"""What the guest's sidebar leans on in LMS: the key its SPA stores get_sidebar_settings under
	(the sign-in pages' script deletes it, add_sign_in_script), the hook that puts the script on
	those pages, and the texts of REPLACED_TEXTS still being LMS's."""
	problems = []
	hook = "sopho_lms.public_access.add_sign_in_script"
	if hook not in (frappe.get_hooks("update_website_context") or []):
		problems.append(f"public: the update_website_context hook {hook} is gone -- the sign-in pages keep a guest's stored sidebar")
	store = _lms_file(*_SIDEBAR_STORE)
	if store is None:
		problems.append("public: LMS's SPA store (frontend/src/stores/settings.js) cannot be read -- the sidebar's cache key is not checked")
	else:
		if _sidebar_cache_key(store) != SIDEBAR_CACHE_KEY:
			problems.append(
				f"public: LMS's SPA no longer stores get_sidebar_settings under '{SIDEBAR_CACHE_KEY}' (frontend/src/stores/settings.js) "
				"-- the sign-in pages' script does not forget a guest's sidebar"
			)
	for text in REPLACED_TEXTS:
		# The SPA's source is what a guest sees; the .pot, which LMS regenerates now and then, only
		# stands in for sources that cannot be read.
		if _quoted_in(text, _lms_file(*_SIDEBAR_CARD) or ""):
			continue
		found = _lms_sources_contain(text)
		if found is None:
			if text in (_lms_file(*_MAIN_POT) or ""):
				continue
			problems.append("public: LMS's frontend sources cannot be read -- REPLACED_TEXTS is not checked")
			break
		if not found:
			problems.append(f"public: {text!r} (public_access.REPLACED_TEXTS) is no longer a text of LMS's SPA -- review the replacement")
	return problems


_ROUTE_PATH = re.compile(r"""(['"]?)path\1\s*:\s*(['"`])([^'"`]*)\2""")
# routes.js's (size, mtime) -> its routes: read again only when it changed (in this process).
_ROUTES: dict = {}


def _read_spa_routes() -> tuple[frozenset, bool] | None:
	"""(routes, whether the file parsed) of <lms app>/frontend/src/routes.js; None when it cannot be read."""
	try:
		path = _lms_root() / "frontend" / "src" / "routes.js"
		stat = path.stat()
		key = (str(path), stat.st_size, stat.st_mtime_ns)
		if key not in _ROUTES:
			_ROUTES.clear()
			_ROUTES[key] = parse_routes(path.read_text(encoding="utf-8"))
		return _ROUTES[key]
	except Exception:
		return None


def spa_routes() -> set[str] | None:
	"""The routes of LMS's SPA found in <lms app>/frontend/src/routes.js: a top-level `path:` (it starts
	with a slash) as it is, a child's joined to its parent's (`courses` + `new`: `/courses/new`; an
	empty one is its parent's). None when the file cannot be read. A file that does not parse
	(spa_routes_parsed() is False) gives the routes the reading found (the parser goes on past the failure), none of them invented:
	the decision on a path can then only close more, never open one (guest_route_open)."""
	read = _read_spa_routes()
	return None if read is None else set(read[0])


def spa_routes_parsed() -> bool:
	"""Whether routes.js was read and parsed whole (no unpaired bracket, no spread of what is no array)."""
	read = _read_spa_routes()
	return read is not None and read[1]


_CHILDREN_KEY = re.compile(r"""(?<![\w$.\-'"])(?:(['"])children\1|children)\s*:\s*$""")
_SPREAD = re.compile(r"""\.\.\.\s*$""")
_TABLE_NAME = re.compile(r"""(?<![\w$.\-])routes\s*=\s*$""")


def _is_table_name(before: str) -> bool:
	"""Whether the text before a top-level `[` ends in `routes =`, not `holder . routes =`."""
	match = _TABLE_NAME.search(before)
	return match is not None and not before[: match.start()].rstrip().endswith(".")


def route_tree(text: str) -> frozenset:
	"""The routes of a vue-router table's source: the `path:` (outside strings and comments; the key
	quoted or not, before or after its `children`) of an object that is an element of the table (the
	top-level array `routes = [...]`, or an array spread into it) or of the `children` array of a route,
	joined to the path of the nearest route it is nested in -- its parent route. A `path` of any
	other object (`meta`, `props`, what a function returns, a `redirect` target, a `children` of
	a `meta`) is no route. A source whose brackets do not pair up (a regular expression the reading
	took for code, say) or that spreads something else than an array into the table or a route (its
	routes are unknown) is not parsed: parse_routes' flag is False and the routes are the ones the reading
	found (the runtime keeps them, which only adds closed patterns; check() reports it). A source where
	no route was found is not parsed either (the table moved or is declared another way)."""
	return parse_routes(text)[0]


def parse_routes(text: str) -> tuple[frozenset, bool]:
	"""route_tree's routes and whether the source was parsed whole (see route_tree)."""
	code = _js_without_comments(text)
	objects: list[dict] = []
	# Every open bracket: ("{", object index or None), ("[", whether its elements are routes), ("(", None).
	stack: list[tuple] = []
	closing = {"}": "{", "]": "[", ")": "("}
	unpaired = False  # also: a spread of what cannot be read, which may hold routes
	i = 0

	def route_object():
		return stack[-1][1] if stack and stack[-1][0] == "{" else None

	def nearest_object():
		return next((entry[1] for entry in reversed(stack) if entry[0] == "{"), None)

	while i < len(code):
		c = code[i]
		if c in "\"'`":
			# A quoted key: `'path': ...`.
			match = _ROUTE_PATH.match(code, i)
			index = route_object()
			if match and index is not None and objects[index]["route"]:
				objects[index]["path"] = match.group(3)
				i = match.end()
				continue
			j = i + 1
			while j < len(code) and code[j] != c:
				j += 2 if code[j] == "\\" else 1
			i = j + 1
			continue
		if c == "{":
			redirect = bool(re.search(r"\bredirect['\"]?\s*:\s*$", code[max(0, i - 40) : i]))
			route = bool(stack) and stack[-1][0] == "[" and stack[-1][1]
			objects.append({"path": None, "parent": nearest_object(), "redirect": redirect, "route": route})
			stack.append(("{", len(objects) - 1))
		elif c == "[":
			before = code[max(0, i - 40) : i]
			index = route_object()
			spread = bool(stack) and stack[-1][0] == "[" and stack[-1][1] and bool(_SPREAD.search(before))
			routes = (
				(not stack and _is_table_name(before))
				or (index is not None and objects[index]["route"] and bool(_CHILDREN_KEY.search(before)))
				or spread
			)
			stack.append(("[", routes, spread))
		elif c == "(":
			stack.append(("(", None))
		elif c in closing:
			if stack and stack[-1][0] == closing[c]:
				entry = stack.pop()
				# `...[ ... ].concat(more)`: what follows a spread array makes more of it than is written.
				if len(entry) == 3 and entry[2] and not re.match(r"\s*[,\]]", code[i + 1 : i + 40]):
					unpaired = True
			else:
				unpaired = True
		elif c == "." and code.startswith("...", i) and stack and (
			(stack[-1][0] == "[" and stack[-1][1]) or (route_object() is not None and objects[route_object()]["route"])
		):
			# A spread in the table or in a route: only an array written there is read.
			i += 3
			unpaired = unpaired or not re.match(r"\s*\[", code[i:])
			continue
		elif stack and (i == 0 or not (code[i - 1].isalnum() or code[i - 1] in "_$.")):
			index = route_object()
			match = _ROUTE_PATH.match(code, i) if index is not None and objects[index]["route"] else None
			if match:
				objects[index]["path"] = match.group(3)
				i = match.end()
				continue
		i += 1

	def full(index):
		entry, parent = objects[index], objects[index]["parent"]
		while parent is not None and (objects[parent]["path"] is None or objects[parent]["redirect"]):
			parent = objects[parent]["parent"]
		value = entry["path"]
		if value.startswith("/") or parent is None:
			return value
		base = full(parent)
		return f"{base.rstrip('/')}/{value}" if value else base

	def in_redirect(index):
		while index is not None:
			if objects[index]["redirect"]:
				return True
			index = objects[index]["parent"]
		return False

	routes = frozenset(full(index) for index, entry in enumerate(objects) if entry["path"] is not None and not in_redirect(index))
	return routes, bool(routes) and not (unpaired or stack)


def _wraps_view(function, method: str) -> bool:
	"""Whether a guest view of the method is among the function's wrapped layers (ip_limits puts
	its rate limit and Frappe its whitelisting around it)."""
	seen = 0
	while function is not None and seen < 10:
		if getattr(function, "sopho_guest_view", None) == GUEST_VIEWS[method]:
			return True
		function = getattr(function, "__wrapped__", None)
		seen += 1
	return False


def _guest_method_problems() -> list[str]:
	"""A guest method of Frappe, LMS or Payments not in GUEST_METHODS (or listed and gone), and an
	installed app whose guest methods nobody reviewed."""
	from sopho_lms import connector

	problems = []
	for apps, reviewed, name in ((REVIEWED_APPS, GUEST_METHODS, "GUEST_METHODS"), (OWN_APPS, OWN_GUEST_METHODS, "OWN_GUEST_METHODS")):
		found = set()
		for app in apps:
			found |= guest_methods(app)
		for method in sorted(found - set(reviewed)):
			if method.endswith(_UNREADABLE):
				problems.append(f"public: {method[: -len(_UNREADABLE) - 1]} cannot be read for its guest methods")
			else:
				problems.append(f"public: {method} is a guest method nobody reviewed (public_access.{name})")
		# An app that is not on the bench (Payments is optional) has no methods to be gone.
		absent = tuple(f"{app}." for app in apps if importlib.util.find_spec(app) is None)
		for method in sorted(set(reviewed) - found):
			if method.startswith(absent):
				continue
			problems.append(f"public: {method} (public_access.{name}) is no longer a guest method -- review the list")

	is_connector = connector.declares_interface

	for app in frappe.get_installed_apps():
		if app not in REVIEWED_APPS and app not in OWN_APPS and not is_connector(app):
			problems.append(f"public: the installed app {app} is not reviewed for its guest methods (public_access.REVIEWED_APPS)")
	return problems


# path -> ((size, mtime), found): a file is read again only when it changed (in this process); an
# app's whole reading is kept in the cache by its files' sizes and times (factory.info runs in a new
# process each time).
_SCANNED: dict[str, tuple[tuple[int, int], dict]] = {}
_UNREADABLE = "<unreadable>"
_CACHE_KEY = "sopho_lms:public:scan"
_PUBLISHERS = {"publish_realtime": 2, "emit_via_redis": 2, "publish_to_room": 0, "emit": None}
_JS_EVENT = re.compile(r"""\bsocket\s*\.\s*on\s*\(\s*["'`]([^"'`]+)["'`]""")
# An event named by a constant: `socket.on(SUBSCRIBE, ...)` -- named `<NAME>` (to review by hand).
_JS_EVENT_NAME = re.compile(r"""\bsocket\s*\.\s*on\s*\(\s*([A-Za-z_$][\w$.]*)\s*,""")
# A Node handler's emit into the website room: `.to("website")` / `.in(WEBSITE_ROOM)` / `.to(["website"])`
# / `.to(WEBSITE)` (socket.io), whitespace and comments between the tokens allowed
# (_js_publishes_to_website); or to every socket, without a room: `io.emit`, `realtime.emit`,
# `nsp.emit` / `socket.nsp.emit`, `io.of(...).emit`, `socket.broadcast.emit`.
_JS_WEBSITE = re.compile(
	r"""\.\s*(?:to|in)\s*\(\s*(?:["'`]website["'`]|WEBSITE\w*)\s*[,)]"""
	r"""|\.\s*(?:to|in)\s*\(\s*\[[^)]*?(?<![\w$])(?:["'`]website["'`]|WEBSITE\w*)\s*[\],]"""
	r"""|(?<![\w$])(?:io|realtime|nsp)\s*\.\s*emit\s*\("""
	r"""|\.\s*(?:nsp|broadcast)\s*\.\s*emit\s*\("""
	r"""|\bio\s*\.\s*of\s*\([^()]*\)\s*\.\s*emit\s*\("""
)


def _js_without_comments(text: str) -> str:
	"""The JavaScript with its comments (`/* */`, `//`) replaced by a space, strings and template
	literals kept as they are (a `/*` inside a string is no comment). A regular expression literal
	is read as code: a `"` in one may hide what follows -- the text as it is is searched too. Not a
	parser: a regular expression with a quote or a `//`, or a template literal inside another's
	`${}`, may make it see a comment or a string that is none: a false finding (to review), or a
	publication missed when a comment it took for a string sits between the tokens (`/"/` before
	`io./* x */to("website")`) -- docs/site-policy.md, "What the check does not see"."""
	out, i, n = [], 0, len(text)
	while i < n:
		c = text[i]
		if c in "\"'`":
			j = i + 1
			while j < n and text[j] != c:
				j += 2 if text[j] == "\\" else 1
			out.append(text[i : j + 1])
			i = j + 1
		elif text.startswith("/*", i):
			end = text.find("*/", i + 2)
			i = n if end < 0 else end + 2
			out.append(" ")
		elif text.startswith("//", i):
			end = text.find("\n", i)
			i = n if end < 0 else end
			out.append(" ")
		else:
			out.append(c)
			i += 1
	return "".join(out)


def _js_publishes_to_website(text: str) -> bool:
	return bool(_JS_WEBSITE.search(text) or _JS_WEBSITE.search(_js_without_comments(text)))


def guest_methods(app: str) -> set[str]:
	"""The dotted names of the app's functions (and Class.method) whitelisted with allow_guest=True,
	outside its tests -- a reading of the sources: a decorator under any name bound to Frappe's
	whitelist, a def inside an if / try, and a whitelisting not used as a decorator (named
	`<module>.<scope><whitelist call>`: to review by hand)."""
	return set(_app_scan(app)["guests"])


def _app_scan(app: str) -> dict:
	"""{"guests", "website", "events"} of the app's sources outside its tests (sets): its guest
	methods, the functions publishing into the website room, the realtime events a guest may send
	(Python handlers, and the Node handlers of the app's `realtime/*.js`)."""
	spec = importlib.util.find_spec(app)
	if not spec or not spec.submodule_search_locations:
		return {"guests": set(), "website": set(), "events": set()}
	root = pathlib.Path(next(iter(spec.submodule_search_locations)))
	files = []
	for path in sorted(root.rglob("*.py")):
		parts = (app, *path.relative_to(root).with_suffix("").parts)
		if any(part in ("tests", "test") for part in parts) or parts[-1].startswith("test_"):
			continue
		files.append((path, ".".join(parts[:-1] if parts[-1] == "__init__" else parts)))
	scripts = sorted(path for path in (root.parent / "realtime").rglob("*.js") if "node_modules" not in path.parts)
	stats = []
	for path, _module in files:
		stats.append(_stat(path))
	for path in scripts:
		stats.append(_stat(path))
	# This module's own source too: a change of the reading reads every file again.
	digest = hashlib.sha256(
		repr((_reading(), str(root), [str(p) for p, _m in files], [str(p) for p in scripts], stats)).encode()
	).hexdigest()
	cached = _cached(app, digest)
	if cached is not None:
		return cached
	found = {"guests": set(), "website": set(), "events": set()}
	for path, module in files:
		read = _scan(path)
		found["guests"] |= {f"{module}.{name}" for name in read["guests"]}
		found["website"] |= {f"{module}.{name}" for name in read["website"]}
		found["events"] |= {f"{module}:{event}" for event in read["events"]}
	for path in scripts:
		label = f"{app}/realtime/{path.relative_to(root.parent / 'realtime').as_posix()}"
		try:
			text = path.read_text(encoding="utf-8")
			code = _js_without_comments(text)
			found["events"] |= {f"{label}:{event}" for event in _JS_EVENT.findall(text) + _JS_EVENT.findall(code)}
			found["events"] |= {f"{label}:<{name}>" for name in _JS_EVENT_NAME.findall(code)}
			if _js_publishes_to_website(text):
				found["website"].add(label)
		except (OSError, UnicodeDecodeError):
			found["guests"].add(f"{label}.{_UNREADABLE}")
	_cache(app, digest, found)
	return found


@functools.cache
def _reading() -> str:
	"""A hash of this module's source (the reading's code and its lists): the cached reading's version."""
	try:
		return hashlib.sha256(pathlib.Path(__file__).read_bytes()).hexdigest()
	except OSError:
		return frappe.generate_hash()


def _stat(path: pathlib.Path):
	try:
		stat = path.stat()
		return (stat.st_size, stat.st_mtime_ns)
	except OSError:
		return None


def _cached(app: str, digest: str):
	try:
		value = frappe.cache.hget(_CACHE_KEY, app)
	except Exception:
		return None
	if not isinstance(value, dict) or value.get("digest") != digest:
		return None
	return {key: set(value.get(key) or ()) for key in ("guests", "website", "events")}


def _cache(app: str, digest: str, found: dict):
	try:
		frappe.cache.hset(_CACHE_KEY, app, {"digest": digest, **{key: sorted(names) for key, names in found.items()}})
	except Exception:
		pass


def _scan(path: pathlib.Path) -> dict:
	try:
		stat = path.stat()
	except OSError:
		return {"guests": {_UNREADABLE}, "website": set(), "events": set()}
	key = (stat.st_size, stat.st_mtime_ns)
	cached = _SCANNED.get(str(path))
	if cached and cached[0] == key:
		return cached[1]
	found = {"guests": set(), "website": set(), "events": set()}
	try:
		text = path.read_text(encoding="utf-8")
		# Every spelling read names `whitelist`, a publisher or `realtime`.
		if any(word in text for word in ("whitelist", "publish", "emit", "realtime")):
			found = _read(ast.parse(text))
	except (SyntaxError, UnicodeDecodeError, OSError, RecursionError):
		found = {"guests": {_UNREADABLE}, "website": set(), "events": set()}
	_SCANNED[str(path)] = (key, found)
	return found


def _guest_defs(tree) -> set:
	"""The defs (and Class.method) whitelisted with allow_guest (_read)."""
	return _read(tree)["guests"]


def _read(tree) -> dict:
	"""A module's guest methods (decorated with Frappe's whitelist and allow_guest -- by keyword or
	as its first argument -- under any name the module binds it to, at any depth of if / try /
	with; a whitelisting with allow_guest that decorates no def is named by the function it is in), the
	functions in it publishing into the website room, and its realtime events open to guests."""
	aliases = {"whitelist"} | {
		alias.asname
		for node in ast.walk(tree)
		if isinstance(node, ast.ImportFrom) and node.module == "frappe"
		for alias in node.names
		if alias.name == "whitelist" and alias.asname
	}
	# Frappe's realtime helpers under the names the module binds them to.
	helpers = {"publish_to_website": {"publish_to_website"}, "get_website_room": {"get_website_room"}}
	for node in ast.walk(tree):
		if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("frappe"):
			for alias in node.names:
				if alias.name in helpers and alias.asname:
					helpers[alias.name].add(alias.asname)
	found = {"guests": set(), "website": set(), "events": set()}
	decorators = set()
	pending = [(tree, "")]
	while pending:
		node, scope = pending.pop()
		if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
			for decorator in node.decorator_list:
				if _allows_guests(decorator, aliases):
					found["guests"].add(scope + node.name)
					decorators.add(id(decorator))
				event = _guest_event(decorator)
				if event is not None:
					found["events"].add(event)
			pending.extend((child, scope) for child in node.decorator_list)
			pending.extend((child, f"{scope}{node.name}.") for child in node.body)
			continue
		if isinstance(node, ast.ClassDef):
			pending.extend((child, scope) for child in node.decorator_list)
			pending.extend((child, f"{scope}{node.name}.") for child in node.body)
			continue
		if isinstance(node, ast.Call):
			if id(node) not in decorators and _allows_guests(node, aliases):
				found["guests"].add(f"{scope}<whitelist call>")
			# A handler registered without the decorator syntax: `realtime.on("x", allow_guest=True)(fn)`.
			event = _guest_event(node)
			if event is not None:
				found["events"].add(event)
			if _publishes_to_website(node, helpers):
				found["website"].add(scope.rstrip(".") or "<module>")
		pending.extend((child, scope) for child in ast.iter_child_nodes(node))
	return found


def _allows_guests(node, aliases: set) -> bool:
	"""A call of Frappe's whitelist (under one of its names) with allow_guest that may be true."""
	if not isinstance(node, ast.Call):
		return False
	target = node.func
	name = target.attr if isinstance(target, ast.Attribute) else getattr(target, "id", None)
	if name not in aliases:
		return False
	values = [keyword.value for keyword in node.keywords if keyword.arg == "allow_guest"]
	values += node.args[:1]
	# A value that is not the literal False (a name, an expression) counts: it may be true.
	return any(not (isinstance(value, ast.Constant) and not value.value) for value in values)


def _guest_event(decorator) -> str | None:
	"""The event of `@<x>.on("<event>", allow_guest=<not False>)` (Frappe's realtime handlers)."""
	if not (isinstance(decorator, ast.Call) and isinstance(decorator.func, ast.Attribute) and decorator.func.attr == "on"):
		return None
	values = [keyword.value for keyword in decorator.keywords if keyword.arg == "allow_guest"]
	if not values or all(isinstance(value, ast.Constant) and not value.value for value in values):
		return None
	first = decorator.args[0] if decorator.args else None
	return first.value if isinstance(first, ast.Constant) and isinstance(first.value, str) else "<an event not named by a literal>"


def _publishes_to_website(call, helpers: dict | None = None) -> bool:
	helpers = helpers or {"publish_to_website": {"publish_to_website"}, "get_website_room": {"get_website_room"}}
	target = call.func
	name = target.attr if isinstance(target, ast.Attribute) else getattr(target, "id", None)
	if name in helpers["publish_to_website"]:
		return True
	if name not in _PUBLISHERS:
		return False
	room = next((keyword.value for keyword in call.keywords if keyword.arg in ("room", "to")), None)
	position = _PUBLISHERS[name]
	if room is None and position is not None and len(call.args) > position:
		room = call.args[position]
	# Frappe's emit_via_redis without a room (None, "": both relays test the room's truth): the
	# realtime server sends it to every socket.
	if name == "emit_via_redis" and isinstance(room, ast.Constant) and not room.value:
		return True
	return _is_website_room(room, helpers["get_website_room"])


def _is_website_room(node, room_helpers: set) -> bool:
	if isinstance(node, ast.Constant):
		return node.value == "website"
	if isinstance(node, ast.JoinedStr):
		# f"website": an f-string of literal parts only.
		parts = node.values
		return all(isinstance(part, ast.Constant) for part in parts) and "".join(str(part.value) for part in parts) == "website"
	if isinstance(node, ast.List | ast.Tuple | ast.Set):
		return any(_is_website_room(item, room_helpers) for item in node.elts)
	if isinstance(node, ast.Call):
		target = node.func
		return (target.attr if isinstance(target, ast.Attribute) else getattr(target, "id", None)) in room_helpers
	if isinstance(node, ast.Name | ast.Attribute):
		return (node.attr if isinstance(node, ast.Attribute) else node.id).startswith("WEBSITE")
	return False
