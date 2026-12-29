# SPDX-FileCopyrightText: 2026 Egor Surov
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Whose profile a signed-in person sees (docs/site-policy.md, "Who sees whose profile").

may_see_profile() decides, for everything that shows a profile: everybody sees their own, the staff
(STAFF_ROLES, Administrator) everyone's, any other person the profiles LMS's pages link to -- an instructor or evaluator of a course or
batch open to the viewer, the author of a review the viewer is shown, a certified participant.
A profile the viewer does not see is answered as a username nobody has:

- lms.lms.api.get_profile_details: LMS's "User ... not found";
- the page (`/<lms path>/user/<username>`, `?app_path=user/<username>`): LMS's page with the site's own
  meta tags (keep_page_meta, an update_website_context hook);
- lms.lms.api.get_badges, get_user_certificates: an empty list;
- lms.lms.api.get_meta_info for the address of the profile: an empty list, as for an address without tags.

Beside it, for the same people, an LMS Certificate is read through the generic methods and REST by its
learner, the staff and whom the staff shared it with (two permission hooks; Frappe reads its DocShare beside
them, which LMS makes for the learner -- keep_one_member_s_share, an on_update event); the certificates of a
profile come from get_user_certificates, a published certificate is still printed by its name (Frappe asks
has_website_permission for that), with names in place of the accounts where a print format shows the fields as
they are (print_names, a before_print event).

The framework's lookups of users are its desk's: framework_methods.py.

A guest sees no profile: public_access.py.
"""

import inspect

import frappe
from frappe import _
from frappe.permissions import has_user_permission
from frappe.utils import get_fullname

from sopho_lms import lms_compat

STAFF_ROLES = frozenset({"System Manager", "Moderator", "Course Creator", "Batch Evaluator"})
CERTIFICATE = "LMS Certificate"
# What lms.lms.api.get_profile_details answers with, for a viewer without an LMS role (LMS refuses them).
PROFILE_FIELDS = (
	"first_name", "last_name", "full_name", "name", "username", "user_image", "bio", "headline", "language",
	"cover_image", "open_to", "linkedin", "github", "twitter",
)
# A profile's certificate as lms.lms.api.get_user_certificates lists it.
CERTIFICATE_FIELDS = ("name", "course_title", "batch_title", "issue_date", "template")
# LMS's SPA page (lms/www/_lms.html), as Frappe names it in the page's context.
SPA_PAGE = "_lms"

# A course or batch (`shown`) whose people LMS shows the viewer: a published one, one they are enrolled
# in, one they teach or evaluate.
_COURSE_SHOWN = """(
	shown.published = 1
	or exists (select 1 from `tabLMS Enrollment` mine where mine.course = shown.name and mine.member = %(viewer)s)
	or exists (
		select 1 from `tabCourse Instructor` ours
		where ours.parent = shown.name and ours.parenttype = 'LMS Course' and ours.instructor = %(viewer)s
	)
)"""
_BATCH_SHOWN = """(
	shown.published = 1
	or exists (select 1 from `tabLMS Batch Enrollment` mine where mine.batch = shown.name and mine.member = %(viewer)s)
	or exists (
		select 1 from `tabCourse Instructor` ours
		where ours.parent = shown.name and ours.parenttype = 'LMS Batch' and ours.instructor = %(viewer)s
	)
	or exists (
		select 1 from `tabBatch Course` ours join `tabCourse Evaluator` me on me.name = ours.evaluator
		where ours.parent = shown.name and ours.parenttype = 'LMS Batch' and me.evaluator = %(viewer)s
	)
)"""
# The relations that show a person's profile. Each joins the course or batch itself: rows of a deleted
# one may stay behind.
_RELATIONS = (
	# An instructor of a course.
	f"""select 1 from `tabCourse Instructor` link join `tabLMS Course` shown on shown.name = link.parent
	where link.instructor = %(person)s and link.parenttype = 'LMS Course' and {_COURSE_SHOWN} limit 1""",
	# An instructor of a batch.
	f"""select 1 from `tabCourse Instructor` link join `tabLMS Batch` shown on shown.name = link.parent
	where link.instructor = %(person)s and link.parenttype = 'LMS Batch' and {_BATCH_SHOWN} limit 1""",
	# The evaluator of a course.
	f"""select 1 from `tabCourse Evaluator` link join `tabLMS Course` shown on shown.evaluator = link.name
	where link.evaluator = %(person)s and {_COURSE_SHOWN} limit 1""",
	# An evaluator in a batch.
	f"""select 1 from `tabCourse Evaluator` link join `tabBatch Course` held on held.evaluator = link.name
	join `tabLMS Batch` shown on shown.name = held.parent
	where link.evaluator = %(person)s and held.parenttype = 'LMS Batch' and {_BATCH_SHOWN} limit 1""",
	# A certified participant, as LMS lists them (get_certified_participants).
	"""select 1 from `tabLMS Certificate` held join `tabUser` participant on participant.name = held.member
	where held.member = %(person)s and held.published = 1 and participant.enabled = 1 limit 1""",
	# The author of a review (get_reviews). Their reviews first, then the courses: `owner` has no index, and
	# from the courses' side every review of each would be read.
	f"""select 1 from `tabLMS Course Review` review straight_join `tabLMS Course` shown on shown.name = review.course
	where review.owner = %(person)s and {_COURSE_SHOWN} limit 1""",
)


# --- The decision ---------------------------------------------------------------------------------


def is_staff(user: str | None = None) -> bool:
	"""Whether the user sees every profile."""
	user = user or frappe.session.user
	return user == "Administrator" or not STAFF_ROLES.isdisjoint(frappe.get_roles(user))


def may_see_profile(person: str, viewer: str | None = None) -> bool:
	"""Whether the viewer (the session's user by default) sees the profile of `person`, a User's name."""
	viewer = viewer or frappe.session.user
	if viewer == "Guest" or not person:
		return False
	if person == viewer or is_staff(viewer):
		return True
	values = {"person": person, "viewer": viewer}
	return any(frappe.db.sql(relation, values) for relation in _RELATIONS)


def _person(username: str) -> str | None:
	return frappe.db.get_value("User", {"username": username}, "name")


# --- LMS's methods of a profile (hooks.override_whitelisted_methods) ------------------------------


@frappe.whitelist()
def get_profile_details(username: str):
	if not isinstance(username, str) or not username.strip():
		return lms_compat.get("get_profile_details")(username)
	username = username.strip()
	person = _person(username)
	if not person or not may_see_profile(person):
		# One answer for a profile not shown and for no such person: LMS's for the latter.
		frappe.throw(_("User {0} not found").format(username), frappe.DoesNotExistError)
	if person == frappe.session.user or lms_compat.get("has_lms_role")():
		return lms_compat.get("get_profile_details")(username)
	# LMS answers nobody without one of its roles: the same answer from here.
	details = frappe.db.get_value("User", person, PROFILE_FIELDS, as_dict=True)
	details.roles = [role for role in frappe.get_roles(person) if role in lms_compat.get("LMS_ROLES")]
	del details["name"]
	return details


@frappe.whitelist()
def get_badges(member: str):
	# Without an LMS role LMS refuses alike, whoever is asked about.
	if isinstance(member, str) and lms_compat.get("has_lms_role")():
		# (The address as it is stored: LMS takes it in any case of letters.)
		person = frappe.db.get_value("User", lms_compat.get("resolve_user")(member), "name")
		if person and not may_see_profile(person):
			return []
	return lms_compat.get("get_badges")(member)


@frappe.whitelist()
def get_user_certificates(username: str) -> list:
	person = _person(username) if isinstance(username, str) else None
	own, has_role = person == frappe.session.user, lms_compat.get("has_lms_role")()
	if not person or is_staff() or (own and has_role):
		return lms_compat.get("get_user_certificates")(username)
	if not may_see_profile(person):
		return []
	asked = {"filters": {"member": person} if own else {"member": person, "published": 1}, "fields": list(CERTIFICATE_FIELDS)}
	if not has_role:
		# LMS gives such a person no permission to read certificates; the User Permissions set for them hold.
		return [row for row in frappe.get_all(CERTIFICATE, **asked) if own or has_user_permission(frappe.get_doc(CERTIFICATE, row.name))]
	# By the reader's own permissions, as LMS lists them, with this person's certificates in the place of
	# the reader's (certificate_query_conditions).
	frappe.local.profile_certificates_of = person
	try:
		return frappe.get_list(CERTIFICATE, **asked)
	finally:
		frappe.local.profile_certificates_of = None


@frappe.whitelist()
def get_meta_info(type: str, route: str):
	tags = lms_compat.get("get_meta_info")(type, route)
	if not tags or is_staff():
		return tags
	# Whose profile the address is, compared by the database as it compared the address of the tags.
	people = frappe.db.sql_list(
		"select name from `tabUser` where concat('user/', username) = substring_index(%s, '/', 2)", f"{type}/{route}"
	)
	return tags if all(may_see_profile(person) for person in people) else []


# --- The profile's page ---------------------------------------------------------------------------


def keep_page_meta(context):
	"""update_website_context: LMS's page writes the name, the photo and the bio of the person its
	`app_path` names into its meta tags. For a profile the viewer does not see: the tags LMS writes for
	a username nobody has, without those a site keeps for that very address (Website Meta Tag), which
	may describe the person. The person is looked up as LMS does (lms/www/_lms.py), after Frappe and LMS
	read the address, so every spelling of it is decided here alike."""
	if not isinstance(context, dict) or context.get("name") != SPA_PAGE:
		return
	form = frappe.local.form_dict
	app_path = form.get("app_path")
	if not isinstance(app_path, str) or not app_path.startswith("user/"):
		return
	person = _person(app_path.split("/")[1])
	if not person or may_see_profile(person):
		return
	form["app_path"] = None
	try:
		context["meta"] = lms_compat.get("spa_page_context")().meta
	finally:
		form["app_path"] = app_path


# --- Certificates by the generic methods ----------------------------------------------------------


def certificate_has_permission(doc, ptype="read", user=None) -> bool:
	"""has_permission of LMS Certificate, beside LMS's own (Frappe asks both): the staff, and the
	certificate's learner by the stored row. A document not stored yet is LMS's to decide."""
	if is_staff(user):
		return True
	stored = frappe.db.get_value(CERTIFICATE, doc.name, ["name", "member"], as_dict=True) if doc.name else None
	return stored is None or stored.member == (user or frappe.session.user)


def certificate_query_conditions(user=None) -> str:
	"""permission_query_conditions of LMS Certificate, beside LMS's own: the same people."""
	user = user or frappe.session.user
	if is_staff(user):
		return ""
	member = getattr(frappe.local, "profile_certificates_of", None) or user  # get_user_certificates
	return f"(`tab{CERTIFICATE}`.member = {frappe.db.escape(member)})"


def keep_one_member_s_share(doc, method=None):
	"""on_update of LMS Certificate, after LMS's own, which shares it with its learner (DocShare): given
	to another learner, it is no longer shared with the one before."""
	before = doc.get_doc_before_save()
	if not before or not before.member or before.member == doc.member:
		return
	share = {"share_doctype": CERTIFICATE, "share_name": doc.name, "user": before.member}
	if frappe.db.exists("DocShare", share):
		# Not by frappe.share.remove: whoever may change a certificate need not have the right to delete a
		# DocShare. The line in the document's history is the framework's.
		frappe.db.delete("DocShare", share)
		doc.add_comment("Unshared", _("{0} un-shared this document with {1}").format(get_fullname(), get_fullname(before.member)))


def print_names(doc, method=None, settings=None):
	"""before_print of LMS Certificate: the member and the evaluator, links to their accounts, are printed by
	their names for anyone but the staff and the certificate's learner. Frappe's standard format (LMS
	prints with it when a certificate has no template) prints a link's title where there is one; a format that
	asks for `doc.member` gets it as before."""
	if is_staff() or doc.member == frappe.session.user:
		return
	titles = dict(doc.get("__link_titles") or {})
	for field, name in (("member", doc.member_name), ("evaluator", doc.evaluator_name)):
		if doc.get(field):
			titles[f"{doc.meta.get_field(field).options}::{doc.get(field)}"] = name or ""
	setattr(doc, "__link_titles", titles)  # noqa: B010 -- the name must not be mangled


# --- Checks ---------------------------------------------------------------------------------------


def check() -> list[str]:
	"""What a profile's rule leans on that is gone (part of public_access.check; the overrides
	themselves: lms_compat.check)."""
	problems = []
	hooks = (
		("update_website_context", None, "keep_page_meta"),
		("has_permission", CERTIFICATE, "certificate_has_permission"),
		("permission_query_conditions", CERTIFICATE, "certificate_query_conditions"),
	)
	for hook, key, name in hooks:
		registered = frappe.get_hooks(hook) or ({} if key else [])
		if f"{__name__}.{name}" not in ((registered.get(key) or []) if key else registered):
			problems.append(f"profiles: the {hook} hook {__name__}.{name} is gone")
	events = (frappe.get_hooks("doc_events") or {}).get(CERTIFICATE) or {}
	for event, name in (("before_print", "print_names"), ("on_update", "keep_one_member_s_share")):
		if f"{__name__}.{name}" not in (events.get(event) or []):
			problems.append(f"profiles: the {event} event {__name__}.{name} of {CERTIFICATE} is gone")
	for helper, arguments in (("resolve_user", ("a name",)), ("has_lms_role", ())):
		try:
			inspect.signature(lms_compat.get(helper)).bind(*arguments)
		except Exception as error:
			problems.append(f"profiles: LMS's {helper} is no longer called so: {error!r}"[:300])
	try:
		if inspect.signature(lms_compat.get("spa_page_context")).parameters:
			problems.append("profiles: LMS's page (lms.www._lms.get_context) takes arguments now -- review profiles.keep_page_meta")
	except Exception as error:
		problems.append(f"profiles: LMS's page (lms.www._lms) cannot be read: {error!r}"[:300])
	return problems
