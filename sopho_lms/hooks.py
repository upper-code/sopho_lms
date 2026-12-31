# SPDX-FileCopyrightText: 2026 Egor Surov
# SPDX-License-Identifier: AGPL-3.0-or-later
# Additional permission under AGPL section 7: docs/integrating-tools.md

app_name = "sopho_lms"
app_title = "Sopho LMS"
app_publisher = "Sopho"
app_description = "Sopho LMS: results of external tools gate lesson and certificate completion"
app_license = "AGPL-3.0-or-later"

required_apps = ["lms"]

after_install = "sopho_lms.install.after_install"
# A user another app makes on its own install (a connector's machine user) gets its subject too: the
# app's install may run before this process sees sopho_lms's User hooks.
after_app_install = "sopho_lms.install.after_app_install"
# Re-checks, on every migrate (and so on every LMS update), that LMS still offers what this app
# relies on -- above all that every URL of save_progress is overridden (lms_compat.check).
after_migrate = "sopho_lms.install.after_migrate"
# On install the scheduled jobs are made after after_install (Frappe's installer: sync_jobs, then
# after_sync): the daily clean-ups' run logs are turned on here (retention.log_daily_jobs).
after_sync = "sopho_lms.install.after_sync"
# LMS's certificate format back and the sidebar's links gone once the app is removed (uninstall.py).
before_uninstall = "sopho_lms.uninstall.before_uninstall"
after_uninstall = "sopho_lms.uninstall.after_uninstall"

# The module a connector (an app that declares lms_tool_interface) calls: the connector interface,
# docs/connector-interface.md. A value the connector reads; nothing of the connector is called here.
lms_tool_connector = "sopho_lms.connector"

# Every completion of a lesson is an LMS Course Progress row written through the ORM, and
# every certificate an LMS Certificate document: the gates sit on those two models, so they
# hold whichever endpoint, job or desk form writes the row. before_validate runs on insert
# and on save, and unlike validate it is not skipped by flags.ignore_validate.
doc_events = {
	"LMS Course Progress": {
		"before_validate": "sopho_lms.completion.guard_course_progress",
	},
	"LMS Certificate": {
		"before_validate": "sopho_lms.certificate.guard_certificate",
		# Printed for another person: names, not accounts (profiles.py).
		"before_print": "sopho_lms.profiles.print_names",
		# Given to another learner: no longer shared with the one before (profiles.py).
		"on_update": "sopho_lms.profiles.keep_one_member_s_share",
	},
	"Course Lesson": {
		"validate": [
			"sopho_lms.placements.refuse_scorm_lesson_with_placement",
			"sopho_lms.placements.refuse_moving_a_lesson_with_a_pinned_placement",
		],
		# Runs before delete_doc's link check, as LMS's own on_trash does.
		"on_trash": "sopho_lms.completion.unlink_deleted_lesson",
		# A merge rewrites the placements' links past their validate (placements.py).
		"before_rename": "sopho_lms.placements.refuse_merging_lessons_with_placements",
	},
	# A course's placements and results follow its rename and are put behind a label naming no
	# course on its delete: a new course of the old name sees none of them; no course is named as
	# such a label (placements.py).
	"LMS Course": {
		"validate": "sopho_lms.placements.refuse_deleted_course_names",
		# Two courses with Sopho material are never merged (one course would answer to two context
		# keys); a deleted course's key stays as a tombstone (course_key.py).
		"before_rename": "sopho_lms.course_key.refuse_merging_keyed_courses",
		"after_rename": "sopho_lms.placements.follow_renamed_course",
		"on_trash": ["sopho_lms.placements.detach_deleted_course", "sopho_lms.course_key.forget_deleted_course"],
	},
	"Course Chapter": {
		"validate": [
			"sopho_lms.placements.refuse_scorm_chapter_with_placement",
			"sopho_lms.placements.refuse_moving_a_chapter_with_a_pinned_placement",
		],
		"before_rename": "sopho_lms.placements.refuse_merging_chapters_with_placements",
	},
	# What a site's owner may set (owner_policy), checked on every save through the ORM, whichever
	# endpoint or form saves -- before_validate, which flags.ignore_validate does not skip.
	"LMS Settings": {
		"before_validate": "sopho_lms.owner_policy.check_lms_settings",
	},
	"LMS Badge": {
		"before_validate": "sopho_lms.owner_policy.check_badge",
	},
	"LMS Batch": {
		"before_validate": "sopho_lms.owner_policy.check_batch",
	},
	"Event": {
		"before_validate": "sopho_lms.owner_policy.check_event",
	},
	# The site's privacy subjects (privacy.py; User is Frappe core): every user gets their subject
	# with the user, a user whose subject is restricted stays disabled, a disabled user has every
	# session dropped at once (Frappe does it only inside a web request), a deleted user's subject
	# is retired, a merge of a user with a subject into another is refused.
	# Frappe's self-service personal data requests are never made here: a person's request goes to
	# the company (privacy_requests.py, the page /sopho/privacy).
	# An upload whose file an erasure deleted at the same moment (erased_files.py).
	"File": {
		"before_insert": "sopho_lms.erased_files.remember_uploaded_file",
		"on_update": "sopho_lms.erased_files.keep_uploaded_file",
	},
	"Personal Data Deletion Request": {
		"before_insert": "sopho_lms.privacy_requests.refuse_frappe_requests",
	},
	"Personal Data Download Request": {
		"before_insert": "sopho_lms.privacy_requests.refuse_frappe_requests",
	},
	"User": {
		"after_insert": "sopho_lms.privacy.make_subject_of_new_user",
		"before_validate": "sopho_lms.privacy.keep_restricted_users_disabled",
		"on_update": "sopho_lms.privacy.drop_sessions_of_disabled_users",
		"on_trash": "sopho_lms.privacy.retire_subject_of_deleted_user",
		"before_rename": "sopho_lms.privacy.merge_subjects",
		"after_rename": "sopho_lms.privacy.remember_former_name",
	},
}

# A session id in the query string or the body is refused (owner_policy.refuse_sid_in_query),
# and the answer to such a request sets no cookie, whoever answers it -- Frappe's CSRF check
# refuses a forged POST before any before_request hook runs (owner_policy.drop_session_id_cookies).
#
# A request another site makes the visitor's browser send (Sec-Fetch-Site cross-site or
# same-site) calls no method and writes nothing (cross_site.py): refused before anything runs (a
# link to a method the visitor followed gets a page to continue from instead), and its sign-in in
# the before_login trigger, which LoginManager runs inside HTTPRequest before it reads the
# credentials. Its answer sets no cookie either.
#
# LMS's IP lookup (ip-api.com) is replaced in memory before every request and job, and a request
# in Crowdin's pseudo-language is answered in the site's language (egress.py). First: the refusals
# after it answer with a page, which would load Crowdin's script in that language.
#
# On a site whose public scheme is https (Pilot's `route` in site_config.json), addresses built without a
# request's host are https ones: in a request, a job and a sign-in (site_address.py).
#
# A SCORM play token a proxy sends in a header goes back into the address (play_token.py): after the framework's
# own hooks, whose monitor and recorder have the address as it came, and before the hooks here that read the path.
before_request = [
	"sopho_lms.egress.before_request",
	"sopho_lms.security_log.install_filter",
	"sopho_lms.play_token.restore_address",
	"sopho_lms.site_address.use_https",
	"sopho_lms.owner_policy.refuse_sid_in_query",
	"sopho_lms.cross_site.refuse_cross_site_requests",
	# Flow, the framework's MCP server, LMS's return to the MCP gateway and the trial feedback to the
	# upstream vendor are closed for everyone (closed_features.py).
	"sopho_lms.closed_features.refuse_closed_methods",
	"sopho_lms.page_style.skip_page_cache",
]
before_job = ["sopho_lms.egress.before_job", "sopho_lms.site_address.use_https"]
# Every page rendered from a template -- an error page answered before the hooks above ran (Frappe's
# rate limit) too -- is out of Crowdin's pseudo-language (egress.py).
# The app's pages under /sopho/ (and Frappe's error pages answered there) get the app's stylesheet
# and LMS's theme, Frappe's /me pages the theme alone, none of them from Frappe's page cache
# (page_style.py: add_page_style here, skip_page_cache the last before_request hook).
# The sign-in pages forget the SPA's stored sidebar (public_access.add_sign_in_script): a guest's hides links.
# The footer's "Built on Frappe" says Sopho LMS (branding.py), and links the page about the source (source_page.py).
update_website_context = [
	"sopho_lms.egress.keep_crowdin_out_of_pages",
	"sopho_lms.page_style.add_page_style",
	"sopho_lms.public_access.add_sign_in_script",
	"sopho_lms.branding.add_footer",
	"sopho_lms.source_page.add_footer_link",
	# LMS's page of a profile the viewer does not see has the meta tags of a username nobody has (profiles.py).
	"sopho_lms.profiles.keep_page_meta",
]
# A request's PDF generator and print font are a System Manager's only (egress.py): an auth hook,
# which Frappe runs once the request's user is known -- an API key's or a token's too.
#
# A guest calls no method of a test module and is sent to the sign-in from a page closed to guests
# (a profile, a certificate, an SPA page outside the storefront: public_access.py) -- an auth hook
# too: after the cross-site refusals and after Frappe's API key and token sign-in (a request with a
# user's key is that user's, not a guest's).
#
# A person without desk access calls the framework's methods that LMS's pages and its own website pages use, no
# other (framework_methods.py), and names a document by its name (document_names.py).
auth_hooks = [
	"sopho_lms.egress.keep_pdf_requests_local",
	"sopho_lms.public_access.guard_guest_requests",
	"sopho_lms.framework_methods.guard_framework_methods",
	"sopho_lms.document_names.guard_structured_names",
]
after_request = [
	"sopho_lms.response_policy.protect",
	"sopho_lms.owner_policy.drop_session_id_cookies",
	"sopho_lms.cross_site.drop_refused_cookies",
]
# The sign-in: no sign-in from another site; an allow-listed network (a school's NAT) gets its
# multiple of Frappe's lockout per IP (ip_limits.py). Frappe signs in before the before_request hooks run,
# and may send a letter there: the password has expired (site_address.py).
before_login = [
	"sopho_lms.site_address.use_https",
	"sopho_lms.cross_site.refuse_cross_site_login",
	"sopho_lms.ip_limits.before_login",
]
# A restricted user does not sign in (privacy.py), also when enabled again past the User save's check.
on_login = ["sopho_lms.ip_limits.on_login", "sopho_lms.privacy.refuse_restricted_login"]

# Frappe's Discussion Reply published every reply -- its author, text and topic -- to every socket,
# a guest's too: the same events without anything in them (discussions.py).
override_doctype_class = {
	"Discussion Reply": "sopho_lms.discussions.DiscussionReply",
}

# A published certificate is not shown to a guest unless the site opens certificates (public_access.py):
# Frappe refuses a print or a page when any of the doctype's hooks refuses.
has_website_permission = {
	"LMS Certificate": "sopho_lms.public_access.certificate_website_permission",
}

# Frappe's pages of its self-service personal data requests -> the page of a request to the company
# (privacy_requests.py); Frappe's and LMS's sign-up pages -> the sign-in (sign-up is off:
# public_access.py).
from sopho_lms.privacy_requests import redirects as _privacy_redirects  # noqa: E402
from sopho_lms.public_access import redirects as _sign_up_redirects  # noqa: E402
from sopho_lms.closed_features import redirects as _closed_redirects  # noqa: E402

# Flow's /flow page -> the desk (closed_features.py).
website_redirects = _privacy_redirects() + _sign_up_redirects() + _closed_redirects()

# How long the site keeps Frappe's logs (retention.py): Log Settings' rows are set to these after
# install and every migrate; Frappe's daily clean-up adds a missing row with these values.
from sopho_lms.retention import RETENTION as _RETENTION  # noqa: E402

default_log_clearing_doctypes = dict(_RETENTION)

# A placement is managed by the authors of its course, not by every Course Creator. A certificate is read by
# its learner and the staff (profiles.py), beside LMS's own hooks: Frappe asks both.
has_permission = {
	"Sopho Placement": "sopho_lms.placements.placement_has_permission",
	"LMS Certificate": "sopho_lms.profiles.certificate_has_permission",
}
permission_query_conditions = {
	"Sopho Placement": "sopho_lms.placements.placement_query_conditions",
	"LMS Certificate": "sopho_lms.profiles.certificate_query_conditions",
}
# Flow's doctypes are refused to everyone the framework asks the hooks for, and no save switches Flow
# on (closed_features.py).
from sopho_lms.closed_features import doc_events as _closed_doc_events  # noqa: E402
from sopho_lms.closed_features import permission_hooks as _closed_permission_hooks  # noqa: E402

doc_events.update(_closed_doc_events())

has_permission.update(_closed_permission_hooks()[0])
permission_query_conditions.update(_closed_permission_hooks()[1])

# The two endpoints the SPA completes a lesson through, and the outline's lesson move, under
# every name that reaches LMS's original: Frappe looks the override up by the name in the URL,
# so a module that imports one of them is one more URL to it (lms_compat.endpoint_aliases; lms_compat.check() fails
# when one is missing). A test module's name is no URL here: a method of a test module is refused to
# everyone (public_access.guard_guest_requests). A lesson still waiting for its Sopho result is
# declined the way LMS declines one waiting for a quiz: no error, no row, the course progress returned unchanged.
_SAVE_PROGRESS = "sopho_lms.overrides.save_progress"
_MARK_LESSON_PROGRESS = "sopho_lms.overrides.mark_lesson_progress"
# The outline's lesson move: LMS writes the lesson's chapter and course with a raw set_value,
# past the Course Lesson validate hooks above; the override runs their checks after it.
_UPDATE_LESSON_INDEX = "sopho_lms.overrides.update_lesson_index"
override_whitelisted_methods = {
	"lms.lms.doctype.course_lesson.course_lesson.save_progress": _SAVE_PROGRESS,
	"lms.lms.api.save_progress": _SAVE_PROGRESS,
	"lms.lms.doctype.lms_quiz.lms_quiz.save_progress": _SAVE_PROGRESS,
	"lms.lms.api.mark_lesson_progress": _MARK_LESSON_PROGRESS,
	"lms.lms.api.update_lesson_index": _UPDATE_LESSON_INDEX,
}
# Endpoints that would call out by themselves (egress.py): a learner's code to Frappe's code runner
# while no runner is set, the owner's onboarding answers to school.frappe.io.
_EXERCISE_SUBMISSION = "sopho_lms.egress.create_programming_exercise_submission"
override_whitelisted_methods.update(
	{
		"lms.lms.api.create_programming_exercise_submission": _EXERCISE_SUBMISSION,
		"lms.lms.api.capture_user_persona": "sopho_lms.egress.capture_user_persona",
	}
)
# A profile, its badges, its certificates and its address's meta tags: for whom LMS's pages link to it (profiles.py).
override_whitelisted_methods.update(
	{
		"lms.lms.api.get_profile_details": "sopho_lms.profiles.get_profile_details",
		"lms.lms.api.get_badges": "sopho_lms.profiles.get_badges",
		"lms.lms.api.get_user_certificates": "sopho_lms.profiles.get_user_certificates",
		"lms.lms.api.get_meta_info": "sopho_lms.profiles.get_meta_info",
	}
)
# A document by filters: the first of those the framework lists for the person (document_names.py).
override_whitelisted_methods["frappe.client.get"] = "sopho_lms.document_names.get"
# The confirmation link of Frappe's self-service deletion (a request made before this app): the
# page of a request to the company instead (privacy_requests.py).
override_whitelisted_methods[
	"frappe.website.doctype.personal_data_deletion_request.personal_data_deletion_request.confirm_deletion"
] = "sopho_lms.privacy_requests.confirm_deletion"
# The realtime server's permission check before a socket joins a room: a guest is refused alike for
# a document that exists and one that does not, a doctype's room is a System User's (discussions.py).
override_whitelisted_methods["frappe.realtime.has_permission"] = "sopho_lms.discussions.realtime_has_permission"
# LMS's and Frappe's methods limited per client IP, with the limit multiplied for an allow-listed
# network (a school behind one NAT): ip_limits.py builds each from the original
# (lms_compat.RATE_LIMITED, FRAPPE_RATE_LIMITED).
from sopho_lms.ip_limits import overrides as _ip_limit_overrides  # noqa: E402

override_whitelisted_methods.update(_ip_limit_overrides())
# LMS's guest methods with a guest view that ip_limits does not rebuild (not rate limited): the
# statistics, the job board, the sidebar -- built from the original with the view (public_access.py).
from sopho_lms.public_access import overrides as _guest_view_overrides  # noqa: E402

override_whitelisted_methods.update(_guest_view_overrides())
# LMS's translations method (the SPA's messages, any user's language, a guest's too) with the replacements
# for the upstream project's name in a language this app has none for (branding.py).
from sopho_lms.branding import overrides as _branding_overrides  # noqa: E402

override_whitelisted_methods.update(_branding_overrides())

website_route_rules = [
	{"from_route": "/sopho/p/<placement>", "to_route": "sopho/placement"},
	{"from_route": "/sopho/course/<course>", "to_route": "sopho/course"},
	{"from_route": "/sopho/gradebook/<course>", "to_route": "sopho/gradebook"},
]

# Completion marks the after-commit run never got to, and re-judging runs that stopped
# (completion.sweep). Every five minutes: a lesson waits at most that long after a failure.
# Daily: archived payments of erased people past their term deleted (privacy.py, erase profile 1), and
# erased files that could not be deleted at once (erased_files.py).
scheduler_events = {
	"cron": {
		"*/5 * * * *": ["sopho_lms.completion.sweep"],
	},
	"daily": ["sopho_lms.privacy.expire_archived_payments", "sopho_lms.erased_files.delete_recorded"],
}

jinja = {
	"methods": ["sopho_lms.certificate.sopho_course_summary"],
}

# Personal data: every app's user_data_fields rows are the person's in privacy.py's export and
# erase profile 1 (Frappe's own self-service requests, which read this list too, are refused on
# this site: privacy_requests.py). Placements hold no learner data.
user_data_fields = [
	{
		"doctype": "Sopho External Result",
		"filter_by": "member",
		"redact_fields": ["comment", "payload", "timestamp_raw"],
	},
	{
		# Short-lived: a lesson to bring up to date for the member after a commit.
		"doctype": "Sopho Completion Mark",
		"filter_by": "member",
	},
	# The person's subject (privacy.py) is not listed: erase_subject retires it (the tombstone).
]
