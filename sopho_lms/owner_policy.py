# SPDX-FileCopyrightText: 2026 Egor Surov
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Server-side limits on what a site's owner may set (docs/site-policy.md, "What the owner may set").

A company site's owner is a Website User with Moderator, Course Creator and Batch Evaluator --
never System Manager. Several LMS settings those roles may write reach further than the owner's
own pages: they run on the shared bench or in every learner's browser. LMS checks none of them
on the server (a Property Setter's read_only is a hint to the form, not a rule), so sopho_lms
does, in before_validate doc_events that run on every write through the ORM -- the SPA, REST,
the desk:

- LMS Settings.livecode_url: the code runner LMS posts every programming-exercise submission to
  from the server (lms/lms/code_runner.py: a blind SSRF into the bench's network) and whose
  livecode.js the SPA loads into every learner's page. Only a System Manager changes it, and
  only to an https URL (or empty, LMS's own default runner).
- LMS Settings.show_usd_equivalent: on, LMS fetches an exchange rate from api.frankfurter.app for
  every price it shows (egress.py). Only a System Manager turns it on.
- LMS Settings.disable_signup (LMS copies it to Website Settings): off, anyone makes an account and
  sees what a learner sees, and Frappe's sign_up tells whether an address has an account (public_access.py).
  Only a System Manager turns it off.
- LMS Badge: an event badge's condition runs through frappe.safe_eval on every change of any
  document of its reference doctype (lms_badge.process_badges, hooked on "*" on_change), and a
  manual badge's condition is the filter of a get_all on that doctype without a permission
  check (assign_badge). For anyone but a System Manager -- on a change of what the badge does,
  or when it is switched on: a reference doctype of the learner's own LMS activity
  (BADGE_DOCTYPES) given to its member; an event condition of comparisons of doc.<field> with
  literals that cannot fail to evaluate, joined by and / or / not (no calls, no arithmetic --
  9**9**9 would hold a worker every site of the bench shares), checked as the text safe_eval
  runs (NFKC-normalized: a condition normalization changes is refused); a manual condition of
  {field: literal} on fields of that doctype. Switching a badge off, or renaming it, is always
  allowed.
- Allowed content: owner-written text that reaches a page is HTML that Frappe's sanitizer
  cleans on save (Text Editor, HTML Editor, Small Text...), or lesson content that LMS itself
  sanitizes (Course Lesson.validate). LMS Batch's custom_script (Javascript) and
  custom_component (HTML), Code fields the sanitizer skips, stay empty but for a System
  Manager: LMS v16 does not render them, a later version could. check() reports any field an
  owner may write (by role and permlevel; a child table through its parent; in LMS's doctypes
  and in any other a Custom DocPerm opens to an owner's role) that the sanitizer would skip
  (Code, JSON, Attach, Barcode, e-mail fields, ignore_xss_filter) and this policy does not know
  of -- so an LMS update that adds one is seen after migrate and by the tests.
  stored_problems() reports values written before the policy (after migrate).
- E-mail fields Frappe skips when it sanitizes, in what LMS's install opens to an owner's
  roles (Event: sender, its participants' email): an address without a display name, but for a
  System Manager (check_event).
- sid in the request: Frappe takes the session id from the form (query string or body,
  frappe/sessions.py) before the cookie, so a link or a cross-site form carrying someone's sid
  logs the visitor into that session (session fixation; the cookie is set from it). Such a
  request is refused before anything runs under that session (before_request), and its answer
  sets no cookie, also when Frappe refuses it first (after_request). `bench browse --user`
  (/app?sid=...) does not work on such a site.

POLICY_VERSION names this set of limits; the site's readiness card reads it
(sopho_lms.factory.info()["ownerPolicy"]). Bump it when a limit is added or changed.
"""

import ast
import json
import unicodedata
from urllib.parse import urlsplit

import frappe
from frappe import _
from frappe.model import no_value_fields
from frappe.utils import cint

POLICY_VERSION = "ownerPolicy.v1"

# Who may set what the owner may not. Administrator is a System Manager.
POLICY_ROLES = ("System Manager",)
# The roles a site's owner holds -- and "All", which every user has.
OWNER_ROLES = ("Moderator", "Course Creator", "Batch Evaluator", "All")

# Reference doctype of an owner's badge -> the field naming the learner it is given to.
BADGE_DOCTYPES = {
	"LMS Enrollment": "member",
	"LMS Course Progress": "member",
	"LMS Certificate": "member",
	"LMS Quiz Submission": "member",
	"LMS Assignment Submission": "member",
	"LMS Batch Enrollment": "member",
	"LMS Programming Exercise Submission": "member",
}
BADGE_EVENTS = ("New", "Value Change", "Manual Assignment")
BADGE_CONDITION_LIMIT = 500
BADGE_CONDITION_NODES = 60
BADGE_LITERAL_LIMIT = 140
BADGE_NUMBER_LIMIT = 10**9
BADGE_SET_LIMIT = 20
BADGE_FIELDS = ("event", "condition", "reference_doctype", "user_field", "field_to_check")
# Standard fields every document has, usable in conditions and filters.
STANDARD_FIELDS = ("name", "owner", "creation", "modified", "docstatus")
# The numeric fieldtypes doc.as_dict() never gives None for (Frappe casts them to 0): an order
# comparison on them cannot fail. (Rating is not cast.)
NUMERIC_FIELDTYPES = ("Int", "Float", "Currency", "Percent", "Check")

# (doctype, field) -> what the policy does with it: the fields an owner may write that Frappe's
# sanitizer skips (UNSANITIZED_FIELDTYPES, e-mail fields, ignore_xss_filter). check() reports any
# other.
# Uploads are Frappe's File doctype: which types may be uploaded is System Settings' list, which
# this app sets (apply_uploads, upload_problems; docs/site-policy.md, "Uploads").
_FILE_URL = "a file URL (Attach) shown as an image or a download link; the file itself is Frappe's upload"
KNOWN_UNSANITIZED = {
	("LMS Badge", "condition"): "limited (check_badge)",
	("LMS Batch", "custom_script"): "kept empty (check_batch)",
	("LMS Batch", "custom_component"): "kept empty (check_batch)",
	("Course Lesson", "content"): "Editor.js JSON, sanitized by LMS (CourseLesson.validate)",
	("Course Lesson", "instructor_content"): "Editor.js JSON, sanitized by LMS (CourseLesson.validate)",
	# SCORM paths at permlevel 1, which an owner can write (LMS writes them on upload, but so can a
	# save of the chapter). What keeps them safe is how LMS 16.6 reads them (to be re-read on an LMS
	# update): the launch file plays only as a path under /scorm/ (scorm_player.get_play_url),
	# the package path is matched against the package's directory on disk (page_renderers), the
	# manifest path is not read back.
	("Course Chapter", "manifest_file"): "SCORM manifest path, not read back by LMS",
	("Course Chapter", "launch_file"): "SCORM launch path, played only under /scorm/ (scorm_player.get_play_url)",
	("Course Chapter", "scorm_package_path"): "SCORM package path, matched against the package on disk (page_renderers)",
	("Event", "sender"): "an e-mail address without markup (check_event)",
	("Event Participants", "email"): "an e-mail address without markup (check_event)",
	("LMS Programming Exercise", "starter_code"): "code text shown in the code editor, not rendered as HTML",
	("LMS Programming Exercise Submission", "code"): "a learner's code, run by the code runner, not rendered",
	**{
		(doctype, field): _FILE_URL
		for doctype, field in (
			("Course Evaluator", "user_image"),
			("LMS Assignment Submission", "assignment_attachment"),
			("LMS Badge", "image"),
			("LMS Badge Assignment", "badge_image"),
			("LMS Badge Assignment", "member_image"),
			("LMS Batch", "meta_image"),
			("LMS Batch", "video_link"),
			("LMS Batch Enrollment", "member_image"),
			("LMS Batch Feedback", "member_image"),
			("LMS Course", "image"),
			("LMS Enrollment", "member_image"),
			("LMS Google Meet Settings", "member_image"),
			("LMS Live Class Participant", "member_image"),
			("LMS Programming Exercise Submission", "member_image"),
			("LMS Settings", "meta_image"),
			("LMS Video Watch Duration", "member_image"),
			("LMS Zoom Settings", "member_image"),
		)
	},
}
# What Frappe's sanitizer skips (Document._sanitize_content): these fieldtypes, a field with
# ignore_xss_filter, and an e-mail field (Data, Small Text or Text with options Email).
UNSANITIZED_FIELDTYPES = ("Code", "JSON", "Attach", "Attach Image", "Barcode")
EMAIL_FIELDTYPES = ("Data", "Small Text", "Text")
TABLE_FIELDTYPES = ("Table", "Table MultiSelect")
BATCH_EMPTY_FIELDS = ("custom_script", "custom_component")
# Request keys that carry a session id Frappe would resume.
SESSION_KEY = "sid"


class OwnerPolicyError(frappe.ValidationError):
	"""A value the site's owner may not set (this module)."""


class SessionIdRefused(frappe.PermissionError):
	"""A request carrying a session id (refuse_sid_in_query): 403, Frappe's error page."""

	http_status_code = 403


def may_set_anything(user: str | None = None) -> bool:
	user = user or frappe.session.user
	return user == "Administrator" or bool(set(POLICY_ROLES) & set(frappe.get_roles(user)))


def _before(doc):
	return None if doc.is_new() else doc.get_doc_before_save()


def _text(doc, field: str, protected: bool = True) -> str:
	"""A text field's value; anything but text (or empty) is refused -- before_validate runs
	before Frappe's own type checks -- as a missing right for whoever may not set a protected field
	at all, as an invalid value otherwise."""
	value = doc.get(field)
	if value is None:
		return ""
	if not isinstance(value, str):
		if protected and not may_set_anything():
			frappe.throw(_("Only a System Manager can set {0}.").format(field), frappe.PermissionError)
		frappe.throw(_("{0} must be text.").format(field), OwnerPolicyError)
	return value


# --- LMS Settings.livecode_url -------------------------------------------------------------


def check_lms_settings(doc, method=None):
	"""LMS Settings before_validate: livecode_url is a System Manager's, and an https URL or
	empty; it is stored trimmed. Empty and unset are the same value. show_usd_equivalent is
	switched on only by a System Manager (an exchange rate from api.frankfurter.app on every price
	shown -- egress.SETTINGS_OFF), and disable_signup switched off only by one (sign-up open: anyone
	makes an account and sees what a learner sees -- public_access.site_problems)."""
	before = _before(doc)
	_check_switched_on_by_a_system_manager(doc, before, "show_usd_equivalent")
	_check_switched_off_by_a_system_manager(doc, before, "disable_signup")
	url = _text(doc, "livecode_url").strip()
	if before is not None:
		stored = before.get("livecode_url")
	else:
		# Not loaded by a save (a direct call): what the database holds.
		stored = frappe.db.get_single_value("LMS Settings", "livecode_url")
	stored = (stored or "").strip()
	if url == stored:
		# Unchanged (empty and unset included): the save is about other settings.
		doc.livecode_url = url
		return
	if not may_set_anything():
		frappe.throw(
			_("Only a System Manager can change the code runner URL (livecode_url)."), frappe.PermissionError
		)
	if url and not _https_url(url):
		frappe.throw(_("The code runner URL must be an https URL with a host."), OwnerPolicyError)
	doc.livecode_url = url


def _check_switched_on_by_a_system_manager(doc, before, field: str):
	"""A Check field only a System Manager turns on; anyone who may save the document turns it off."""
	if not cint(doc.get(field)) or may_set_anything():
		return
	if before is not None:
		stored = before.get(field)
	else:
		stored = frappe.db.get_single_value(doc.doctype, field)
	if not cint(stored):
		frappe.throw(_("Only a System Manager can turn on {0}.").format(field), frappe.PermissionError)


def _check_switched_off_by_a_system_manager(doc, before, field: str):
	"""A Check field only a System Manager turns off; anyone who may save the document turns it on."""
	if cint(doc.get(field)) or may_set_anything():
		return
	if before is not None:
		stored = before.get(field)
	else:
		stored = frappe.db.get_single_value(doc.doctype, field)
	if cint(stored):
		frappe.throw(_("Only a System Manager can turn off {0}.").format(field), frappe.PermissionError)


def _https_url(url: str) -> bool:
	if any(ord(c) < 33 or ord(c) == 127 for c in url) or "\\" in url:
		return False
	try:
		parts = urlsplit(url)
	except ValueError:
		return False
	return parts.scheme == "https" and bool(parts.hostname) and not parts.username and not parts.password


# --- LMS Badge -----------------------------------------------------------------------------


def check_badge(doc, method=None):
	"""LMS Badge before_validate: what makes a badge run code or read other doctypes, limited for
	anyone but a System Manager (the module's docstring) -- checked when it changes, and when the
	badge is switched on (a badge a System Manager wrote and left off is the System Manager's to
	switch on). A save that changes none of it and does not switch the badge on (switching it off,
	its title, image, description) is not checked."""
	if may_set_anything():
		return
	before = _before(doc)
	switched_on = cint(doc.get("enabled")) and (before is None or not cint(before.get("enabled")))
	changed = before is None or any(doc.get(field) != before.get(field) for field in BADGE_FIELDS)
	if not changed and not switched_on:
		return
	doc.condition = _check_badge_values(doc)


def _check_badge_values(doc) -> str:
	"""The badge's rules on the values it holds, whoever saves it (check_badge; stored_problems):
	raises OwnerPolicyError, or returns the condition as it is to be stored (trimmed)."""
	event, reference = doc.get("event"), doc.get("reference_doctype")
	if event not in BADGE_EVENTS:
		frappe.throw(_("Unknown badge event {0}.").format(event), OwnerPolicyError)
	member_field = BADGE_DOCTYPES.get(reference)
	if not member_field:
		frappe.throw(
			_("A badge can be given for {0} only.").format(", ".join(BADGE_DOCTYPES)), OwnerPolicyError
		)
	if doc.get("user_field") != member_field:
		frappe.throw(_("A badge for {0} is given to its {1}.").format(reference, member_field), OwnerPolicyError)
	meta = frappe.get_meta(reference)
	if event == "Value Change" and not _known(doc.get("field_to_check"), meta):
		frappe.throw(_("{0} is not a field of {1}.").format(doc.get("field_to_check"), reference), OwnerPolicyError)
	raw = _text(doc, "condition", protected=False)
	if len(raw) > BADGE_CONDITION_LIMIT:
		frappe.throw(_("A badge condition is at most {0} characters.").format(BADGE_CONDITION_LIMIT), OwnerPolicyError)
	condition = raw.strip()
	if not condition:
		frappe.throw(_("A badge needs a condition."), OwnerPolicyError)
	if event == "Manual Assignment":
		_check_filters(condition, meta)
	else:
		_check_expression(condition, meta)
	return condition


def _check_filters(condition: str, meta):
	"""A manual badge's condition: {field: literal} on fields of the reference doctype."""
	try:
		filters = json.loads(condition)
	except ValueError:
		filters = None
	if not isinstance(filters, dict):
		frappe.throw(_("The condition of a manual badge is a JSON object of field: value."), OwnerPolicyError)
	for field, value in filters.items():
		if not _known(field, meta):
			frappe.throw(_("{0} is not a field of {1}.").format(field, meta.name), OwnerPolicyError)
		if not _literal_value(value):
			frappe.throw(_("A badge condition compares a field with a plain value."), OwnerPolicyError)


def _literal_value(value) -> bool:
	if value is None or isinstance(value, bool):
		return True
	if isinstance(value, int | float):
		return abs(value) <= BADGE_NUMBER_LIMIT
	return isinstance(value, str) and len(value) <= BADGE_LITERAL_LIMIT


_EQUALITY = (ast.Eq, ast.NotEq)
_ORDER = (ast.Lt, ast.LtE, ast.Gt, ast.GtE)
_MEMBERSHIP = (ast.In, ast.NotIn)


def _check_expression(condition: str, meta):
	"""An event badge's condition: comparisons of doc.<field> (or doc.get("<field>")) with
	literals, joined by and / or / not, that cannot fail to evaluate: == and != with any plain
	value, < <= > >= of a numeric field with a number, in / not in of a field in a list of plain
	values. Nothing else parses: no calls but doc.get, no arithmetic, no names but doc.

	The text checked is the text frappe.safe_eval runs: it NFKC-normalizes the code before it
	parses it, so a condition that normalization would change is refused -- a fullwidth quote
	(U+FF02) inside a string literal here is a closing quote there: doc.name == "<U+FF02> or
	9**9**9 or <U+FF02>" would run 9**9**9 on a worker the whole bench shares."""
	if unicodedata.normalize("NFKC", condition) != condition:
		frappe.throw(
			_("The badge condition contains characters that change under Unicode normalization (NFKC)."),
			OwnerPolicyError,
		)
	try:
		tree = ast.parse(condition, mode="eval")
	except (SyntaxError, ValueError):
		frappe.throw(_("The badge condition is not a valid expression."), OwnerPolicyError)
	if len(list(ast.walk(tree))) > BADGE_CONDITION_NODES:
		frappe.throw(_("The badge condition is too long."), OwnerPolicyError)
	if not _allowed(tree.body, meta):
		frappe.throw(
			_(
				"A badge condition compares fields of doc with plain values (==, !=; <, >, <=, >= of a number "
				"field with a number; in a list), joined by and, or, not."
			),
			OwnerPolicyError,
		)


def _allowed(node, meta) -> bool:
	if isinstance(node, ast.BoolOp):
		return isinstance(node.op, ast.And | ast.Or) and all(_allowed(value, meta) for value in node.values)
	if isinstance(node, ast.UnaryOp):
		return isinstance(node.op, ast.Not) and _allowed(node.operand, meta)
	if isinstance(node, ast.Compare):
		# One comparison at a time: a chain (a < b < c) is two, and is written with and.
		return len(node.ops) == 1 and _comparison(node.left, node.ops[0], node.comparators[0], meta)
	return _field(node, meta) is not None


def _comparison(left, op, right, meta) -> bool:
	field = _field(left, meta)
	if field is None:
		# The literal on the left (100 == doc.progress) reads the same way round.
		field, left, right = _field(right, meta), right, left
		if field is None or isinstance(op, _MEMBERSHIP):
			return False
		op = _flipped(op)
	if isinstance(op, _EQUALITY):
		return _field(right, meta) is not None or _constant(right)
	if isinstance(op, _ORDER):
		return field in NUMERIC_FIELDTYPES and _number(right)
	if isinstance(op, _MEMBERSHIP):
		return isinstance(right, ast.Tuple | ast.List) and len(right.elts) <= BADGE_SET_LIMIT and all(
			_constant(item) for item in right.elts
		)
	return False


def _flipped(op):
	return {ast.Lt: ast.Gt(), ast.LtE: ast.GtE(), ast.Gt: ast.Lt(), ast.GtE: ast.LtE()}.get(type(op), op)


def _constant(node) -> bool:
	if not isinstance(node, ast.Constant):
		return _number(node)
	if isinstance(node.value, str) and not node.value.isprintable():
		# Printable text only: a control character in a literal has no use in a comparison.
		return False
	return _number(node) or _literal_value(node.value)


def _number(node) -> bool:
	"""A number literal, signed or not (-1 parses as a unary minus over 1)."""
	if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub | ast.UAdd):
		node = node.operand
	return (
		isinstance(node, ast.Constant)
		and isinstance(node.value, int | float)
		and not isinstance(node.value, bool)
		and abs(node.value) <= BADGE_NUMBER_LIMIT
	)


def _field(node, meta) -> str | None:
	"""doc.<field> or doc.get("<field>") of a field of the reference doctype: its fieldtype
	("Data" for a standard field), or None for anything else."""
	name = None
	if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "doc":
		name = node.attr
	elif (
		isinstance(node, ast.Call)
		and isinstance(node.func, ast.Attribute)
		and node.func.attr == "get"
		and isinstance(node.func.value, ast.Name)
		and node.func.value.id == "doc"
		and not node.keywords
		and len(node.args) == 1
		and isinstance(node.args[0], ast.Constant)
		and isinstance(node.args[0].value, str)
	):
		name = node.args[0].value
	if name is None or not _known(name, meta):
		return None
	if name == "docstatus":
		return "Int"
	df = meta.get_field(name)
	return df.fieldtype if df else "Data"


def _known(field, meta) -> bool:
	if not isinstance(field, str):
		return False
	if field in STANDARD_FIELDS:
		return True
	df = meta.get_field(field)
	# Fields with a column only: a layout field (Section Break, HTML, Button...) has none, and a
	# filter on it would fail the badge's assignment.
	return bool(df) and df.fieldtype not in ("Password", *TABLE_FIELDTYPES, *no_value_fields)


# --- Allowed content -----------------------------------------------------------------------


def check_batch(doc, method=None):
	"""LMS Batch before_validate: custom_script and custom_component stay empty but for a System
	Manager. Clearing them, and keeping a value a System Manager set, is allowed."""
	if may_set_anything():
		return
	before = _before(doc)
	for field in BATCH_EMPTY_FIELDS:
		value = _text(doc, field)
		if value.strip() and (before is None or value != (before.get(field) or "")):
			frappe.throw(
				_("Only a System Manager can set {0} of a batch.").format(doc.meta.get_label(field)), frappe.PermissionError
			)


# --- E-mail fields ---------------------------------------------------------------------------


def check_event(doc, method=None):
	"""Event before_validate (LMS's install lets Moderator and Batch Evaluator write events):
	its e-mail fields hold an address without markup but for a System Manager. Frappe validates
	them as addresses and skips them when it sanitizes -- and an address may carry a display name
	("<img ...>" <a@b.example>) that the desk's list formatter would show as HTML."""
	if may_set_anything():
		return
	# What the save changes only: a value a System Manager stored stays the owner's to keep (the
	# audit, _stored_events, reports it), as check_batch keeps a script.
	before = _before(doc)
	stored = {row.name: row.get("email") for row in (before.get("event_participants") or [])} if before else {}
	values = []
	if before is None or doc.get("sender") != before.get("sender"):
		values.append(("sender", doc.get("sender")))
	for row in doc.get("event_participants") or []:
		if row.get("name") not in stored or row.get("email") != stored[row.get("name")]:
			values.append(("email", row.get("email")))
	for field, value in values:
		if value is not None and not isinstance(value, str):
			frappe.throw(_("{0} must be text.").format(field), OwnerPolicyError)
		if value and _markup(value):
			frappe.throw(_("{0} must be an e-mail address without a display name.").format(field), OwnerPolicyError)


def _markup(value: str) -> bool:
	return "<" in value or ">" in value


# --- sid in the request --------------------------------------------------------------------


def refuse_sid_in_query():
	"""before_request: a request carrying a session id in its query string or form body is
	refused. Frappe has already resumed the session from it (HTTPRequest runs before this hook)
	and queued its cookie; the cookies are dropped, the request runs on as Guest only to answer
	403. A request that fails inside HTTPRequest -- a forged POST without the session's CSRF
	token (400) -- never reaches this hook, with the session's cookie already queued
	(LoginManager resumes the session before validate_csrf_token): drop_session_id_cookies, an
	after_request hook, drops it from every answer."""
	request = getattr(frappe.local, "request", None)
	if request is None:
		return
	if not _carries_session_id(request):
		return
	_drop_cookies()
	frappe.set_user("Guest")
	raise SessionIdRefused(_("A session id in the URL or the form is not accepted."))


def drop_session_id_cookies(response=None, request=None):
	"""after_request (frappe.app.application runs it in its finally, for every answer --
	before_request's 403, an error inside HTTPRequest such as the CSRF check's 400, and
	everything else -- before process_response writes the cookies): a request carrying a
	session id sets and deletes no cookie, so a cross-site form with someone's sid cannot
	plant that session in the visitor's browser (session fixation)."""
	request = request or getattr(frappe.local, "request", None)
	if request is not None and _carries_session_id(request):
		_drop_cookies()


def _drop_cookies():
	manager = getattr(frappe.local, "cookie_manager", None)
	if manager is not None:
		manager.cookies = {}
		manager.to_delete = []


# Where _carries_session_id keeps its answer for the request: the before_request and the
# after_request hook ask it for every request of every site, and a JSON body is parsed once.
_CARRIES_SID_KEY = "sopho_lms.carries_sid"


def _carries_session_id(request) -> bool:
	"""Whether the request carries sid where Frappe reads it from (frappe.app.make_form_dict):
	the query string, a form body, or a JSON object body. Worked out once per request."""
	environ = getattr(request, "environ", None)
	if isinstance(environ, dict) and _CARRIES_SID_KEY in environ:
		return environ[_CARRIES_SID_KEY]
	carries = _reads_session_id(request)
	if isinstance(environ, dict):
		environ[_CARRIES_SID_KEY] = carries
	return carries


def _reads_session_id(request) -> bool:
	try:
		if SESSION_KEY in (getattr(request, "args", None) or {}):
			return True
		if getattr(request, "is_json", False):
			# Read as Frappe reads it (make_form_dict: the body as text, orjson), so that a body one
			# parser takes and another refuses cannot hide the key.
			import orjson

			data = request.get_data(as_text=True)
			body = orjson.loads(data) if data else None
			return isinstance(body, dict) and SESSION_KEY in body
		return SESSION_KEY in (getattr(request, "form", None) or {})
	except Exception:
		# A body Frappe cannot read fails the request on its own (make_form_dict).
		return False


# --- The policy against the installed LMS --------------------------------------------------


def check() -> list[str]:
	"""Problems of this policy against the installed LMS: a doctype or field it relies on that is
	gone, and a field an owner may write that Frappe's sanitizer skips and the policy does not
	know of (KNOWN_UNSANITIZED) -- in LMS's doctypes, a custom field another app adds to one
	included, and in any other doctype a Custom DocPerm opens to an owner's role (LMS's install
	opens Event and Discussion Topic / Reply); the cookie queue of Frappe's the sid refusal
	empties; and the policy's precondition, no owner who is a System Manager. Run after every
	migrate (install.after_migrate) and by the tests."""
	problems = []
	relied_on = [
		("LMS Settings", "livecode_url"),
		("LMS Settings", "show_usd_equivalent"),
		("LMS Settings", "disable_signup"),
		*(("LMS Batch", name) for name in BATCH_EMPTY_FIELDS),
		*(("LMS Badge", name) for name in (*BADGE_FIELDS, "enabled")),
		*BADGE_DOCTYPES.items(),
	]
	for doctype, field in relied_on:
		if not frappe.db.exists("DocType", doctype) or not frappe.get_meta(doctype).has_field(field):
			problems.append(f"owner policy: {doctype}.{field} is gone (the doctype or the field); review the policy")
	return problems + _frappe_problems() + _unsanitized_problems() + _owner_precondition()


def readiness() -> dict:
	"""How many problems each check finds, for the readiness card
	(sopho_lms.factory.info): policy -- check() but the precondition; stored -- stored_problems();
	systemManagerOwners -- enabled users other than Administrator who hold System Manager with
	an owner's role; uploads -- upload_problems(). A site is ready for an owner when all are 0.
	A check that fails gives None (and an Error Log)."""
	precondition = _system_manager_owners
	parts = {
		"policy": lambda: len(check()) - bool(precondition()),
		"stored": lambda: len(stored_problems()),
		"systemManagerOwners": precondition,
		"uploads": lambda: len(upload_problems()),
	}
	answer = {}
	for key, count in parts.items():
		# Reads only; a savepoint keeps a failed read from spoiling the caller's transaction
		# (Postgres), as in stored_problems.
		try:
			frappe.db.savepoint("sopho_owner_policy_readiness")
			answer[key] = count()
			frappe.db.release_savepoint("sopho_owner_policy_readiness")
		except Exception:
			try:
				frappe.db.rollback(save_point="sopho_owner_policy_readiness")
			except Exception:
				pass
			frappe.log_error(title=f"sopho_lms: the owner policy's readiness check {key} failed")
			answer[key] = None
	return answer


def _unsanitized_problems() -> list[str]:
	lms = frappe.get_all("DocType", filters={"module": ("in", _lms_modules())}, fields=["name", "istable"])
	parents = [row.name for row in lms if not row.istable]
	parents += sorted(
		name for name in _opened_by_custom_perms() - {row.name for row in lms} if frappe.db.exists("DocType", name)
	)
	problems = []
	# Child table -> the permlevels an owner writes it at, through every parent that holds it.
	writable_tables = {}
	for name in parents:
		meta = frappe.get_meta(name)
		levels = _owner_levels(meta)
		if not levels:
			continue
		for df in meta.fields:
			if df.fieldtype in TABLE_FIELDTYPES and (df.permlevel or 0) in levels:
				writable_tables.setdefault(df.options, set()).update(levels)
		problems += _unknown_unsanitized(meta, levels)
	for table in sorted(writable_tables):
		if frappe.db.exists("DocType", table):
			problems += _unknown_unsanitized(frappe.get_meta(table), writable_tables[table])
	return problems


def _opened_by_custom_perms() -> set[str]:
	"""Doctypes a Custom DocPerm lets an owner's role (All aside: every doctype Frappe ships for
	All is Frappe's own business) write or create."""
	return set(
		frappe.get_all(
			"Custom DocPerm",
			filters={"role": ("in", OWNER_ROLES[:-1])},
			or_filters={"write": 1, "create": 1},
			pluck="parent",
			distinct=True,
		)
	)


def _frappe_problems() -> list[str]:
	"""What refuse_sid_in_query and drop_session_id_cookies rely on in Frappe: the cookie queue
	they empty."""
	try:
		from frappe.auth import CookieManager

		manager = CookieManager()
		if isinstance(manager.cookies, dict) and isinstance(manager.to_delete, list):
			return []
	except Exception:
		pass
	return [
		"owner policy: frappe.auth.CookieManager no longer queues cookies in cookies / to_delete; "
		"review refuse_sid_in_query and drop_session_id_cookies"
	]


def _owner_precondition() -> list[str]:
	"""The policy exempts System Managers and rests on a site's owner never being one:
	an enabled user other than Administrator who holds System Manager together with
	an owner's role is reported -- the site is not ready for an owner."""
	count = _system_manager_owners()
	return [f"owner policy: {count} enabled users hold System Manager together with an owner's role"] if count else []


def _system_manager_owners() -> int:
	holders = frappe.get_all("Has Role", filters={"role": "System Manager", "parenttype": "User"}, pluck="parent")
	owners = set(
		frappe.get_all(
			"Has Role", filters={"role": ("in", OWNER_ROLES[:-1]), "parenttype": "User", "parent": ("in", holders or [""])}, pluck="parent"
		)
	)
	enabled = set(frappe.get_all("User", filters={"name": ("in", sorted(owners) or [""]), "enabled": 1}, pluck="name"))
	return len(enabled - {"Administrator"})


# --- Uploads -------------------------------------------------------------------------------

# Upload types a browser runs script in when the file is opened directly from /files/: HTML, SVG
# (SVGZ: served as image/svg+xml with a gzip encoding), JS and the XML family a browser shows as a
# document -- an XML type (application/xml, text/xml, */*+xml: the bench's mime.types and nginx's
# give RSS, ATOM, KML, XSPF, RDF, MML, XUL, WSDL, SMIL ... one) runs script in an XHTML element. XSD
# has no type there (served as a download) but is application/xml in other maps: taken out too.
SCRIPTABLE_UPLOADS = (
	"HTM", "HTML", "SHTML", "XHT", "XHTM", "XHTML", "MHT", "MHTML", "SVG", "SVGZ", "XML", "XSL", "XSLT", "XSD",
	"RSS", "ATOM", "KML", "XSPF", "RDF", "MML", "XUL", "WSDL", "SMIL", "SMI", "SML", "JS", "MJS",
)


# The list a site gets when its own is empty or holds nothing but scriptable types (apply_uploads):
# what LMS's pages offer to upload (images, documents, spreadsheets, slides, video, audio, archives),
# and every type LMS itself writes into /files/ (a course import's assets, a quiz answer's inline
# image: lms.lms.course_import_export.ALLOWED_ASSET_EXTENSIONS, lms.lms.doctype.lms_quiz.lms_quiz.
# ALLOWED_DATAURL_IMAGE_EXTENSIONS -- a type missing here is dropped from an imported course unsaid).
# An LMS assignment of the type "Document" that asks for .xml is refused -- on purpose.
DEFAULT_UPLOADS = (
	"PNG", "JPG", "JPEG", "GIF", "WEBP", "AVIF", "BMP", "PDF", "DOC", "DOCX", "ODT", "XLS", "XLSX", "ODS", "CSV",
	"PPT", "PPTX", "ODP", "TXT", "MP4", "MOV", "WEBM", "OGG", "OGV", "MP3", "M4A", "OGA", "OPUS", "WEBA", "WAV",
	"ZIP",
)
# Defaults of earlier versions: a site's list exactly one of them (set by apply_uploads, not by a
# System Manager) gets the current default -- else a type added to it never reaches such a site.
EARLIER_DEFAULT_UPLOADS = (
	(
		"PNG", "JPG", "JPEG", "GIF", "WEBP", "PDF", "DOC", "DOCX", "ODT", "XLS", "XLSX", "ODS", "CSV", "PPT", "PPTX",
		"ODP", "TXT", "MP4", "MOV", "WEBM", "OGG", "OGV", "MP3", "M4A", "OGA", "OPUS", "WEBA", "WAV", "ZIP",
	),
)
UPLOADS_FIELD = "allowed_file_extensions"


def uploads_list(text: str | None) -> list[str]:
	"""The types a System Settings.allowed_file_extensions value allows, as Frappe compares them (an
	upload's extension, without its dot, upper case, against the field's lines): each word upper
	case, its leading dots dropped, in the order first given, no repeats; a word that still holds a
	dot (no extension Frappe sees: it takes the part after the last one) is dropped."""
	seen = []
	for word in (text or "").replace(",", " ").split():
		ext = word.lstrip(".").upper()
		if ext and "." not in ext and ext not in seen:
			seen.append(ext)
	return seen


def apply_uploads() -> list[str]:
	"""System Settings.allowed_file_extensions as the site's uploads need it (after install, after
	every migrate -- install.after_migrate -- and by the operator after a restore:
	`bench --site <site> sopho-lms apply_uploads`, factory.apply_uploads): normalized
	(uploads_list, one per line), without SCRIPTABLE_UPLOADS, and DEFAULT_UPLOADS when that leaves it
	empty -- an empty list lets any type in -- or when it is exactly an earlier version's default
	(EARLIER_DEFAULT_UPLOADS). Written past System Settings' hooks (as
	egress.apply_switches) and only when it differs; the settings' caches cleared every time (a
	cache that still holds a list from before a restore or a rolled-back write is not trusted). A
	System Manager's own list of other types is kept. Problems: none (upload_problems reports what
	is left)."""
	from frappe.core.doctype.system_settings.system_settings import (
		clear_system_settings_cache,
	)

	# Read with a lock: a System Manager's list saved meanwhile is decided on, not overwritten.
	current = frappe.db.get_single_value("System Settings", UPLOADS_FIELD, cache=False, for_update=True) or ""
	allowed = [ext for ext in uploads_list(current) if ext not in SCRIPTABLE_UPLOADS]
	if not allowed or tuple(allowed) in EARLIER_DEFAULT_UPLOADS:
		allowed = list(DEFAULT_UPLOADS)
	wanted = "\n".join(allowed)
	# The desk's uploader filters by the global default System Settings' save keeps beside the
	# field (SystemSettings.set_defaults; frappe.sys_defaults): kept the same, or it offers the old types.
	# Its rows read as they are, locked (get_default reads a cache and the first of several rows).
	table = frappe.qb.DocType("DefaultValue")
	defaults = (
		frappe.qb.from_(table)
		.where((table.parent == "__default") & (table.defkey == UPLOADS_FIELD))
		.select(table.defvalue)
		.for_update()
		.run(pluck=True)
	)
	if defaults != [wanted]:
		frappe.db.delete("DefaultValue", {"parent": "__default", "defkey": UPLOADS_FIELD})
		# Adds the one row and clears the defaults' cache.
		frappe.db.set_default(UPLOADS_FIELD, wanted)
		# Cleared again once committed: another process that read the defaults between this
		# clear and the commit cached the old rows (its snapshot), and would keep them.
		frappe.db.after_commit.add(_clear_global_defaults)
	# Cleared every time as well: a cache filled from a write later rolled back (or from before a
	# restore) holds a value the rows no longer have.
	_clear_global_defaults()
	if current != wanted:
		frappe.db.set_single_value("System Settings", UPLOADS_FIELD, wanted)
	clear_system_settings_cache()
	# Also this process's copy (frappe.local.system_settings), which get_system_settings reads first.
	frappe.clear_cache(doctype="System Settings")
	return []


def _clear_global_defaults():
	# frappe.defaults.get_defaults_for("__default") caches the global defaults under this key; the
	# desk's boot (frappe.sessions.get: sysdefaults among them) under "bootinfo", per user.
	frappe.client_cache.delete_value("defaults::__default")
	frappe.cache.delete_value("bootinfo")


def upload_problems(stored: str | None = None) -> list[str]:
	"""Whether anyone signed in -- an owner's Attach fields, a learner's assignment -- can upload a
	file a browser runs script in. Frappe checks the extension of an upload only against System
	Settings.allowed_file_extensions, and only when it is set; it does not sanitize SVG. This app
	sets the list (apply_uploads, after install and every migrate); not part of check(). stored:
	the field's value as just read from the database (factory.apply_uploads); by default, as
	Frappe reads it (get_system_settings)."""
	if stored is None:
		stored = frappe.get_system_settings(UPLOADS_FIELD) or ""
	allowed = set(uploads_list(stored))
	if not allowed:
		return ["uploads: System Settings.allowed_file_extensions is empty -- any file type can be uploaded"]
	scriptable = sorted(allowed & set(SCRIPTABLE_UPLOADS))
	if scriptable:
		return [f"uploads: System Settings.allowed_file_extensions allows {', '.join(scriptable)}"]
	if stored != "\n".join(uploads_list(stored)):
		# Frappe compares an upload's extension with the lines as they are: ".PNG" or "PNG JPG" lets
		# none of them in.
		return ["uploads: System Settings.allowed_file_extensions is not one upper-case type per line (apply_uploads)"]
	return []


def _unknown_unsanitized(meta, levels) -> list[str]:
	return [
		f"owner policy: {meta.name}.{df.fieldname} ({df.fieldtype}) is not sanitized and owners may write it; "
		"review the policy (owner_policy.KNOWN_UNSANITIZED)"
		for df in meta.fields
		if _unsanitized(df)
		and (df.permlevel or 0) in levels
		and (meta.name, df.fieldname) not in KNOWN_UNSANITIZED
	]


def _unsanitized(df) -> bool:
	return bool(
		df.ignore_xss_filter
		or df.fieldtype in UNSANITIZED_FIELDTYPES
		or (df.fieldtype in EMAIL_FIELDTYPES and df.options == "Email")
	)


def _lms_modules() -> list[str]:
	return frappe.get_all("Module Def", filters={"app_name": "lms"}, pluck="name")


def _owner_levels(meta) -> set[int]:
	"""The permlevels an owner's roles may write in the doctype: none unless they may create or
	write the document itself (permlevel 0)."""
	levels = {
		perm.get("permlevel") or 0
		for perm in meta.permissions
		if (perm.get("write") or perm.get("create")) and perm.get("role") in OWNER_ROLES
	}
	return levels if 0 in levels else set()


def stored_problems() -> list[str]:
	"""Values written before the policy that it would refuse an owner now: a code runner URL that
	is not https (or not trimmed), an enabled or a manual badge outside it, a batch with a script
	or a component. Reported after migrate (install.after_migrate); a System Manager fixes them --
	switching an event badge off is enough, a manual one is fixed or deleted (LMS assigns it
	switched off too). A part whose doctype or field is gone is skipped (check() reports it)."""
	problems = []
	for audit in (_stored_url, _stored_badges, _stored_batches, _stored_events):
		# Reads only; a savepoint keeps a failed read from spoiling the transaction (Postgres).
		try:
			frappe.db.savepoint("sopho_owner_policy_audit")
			problems += audit()
			frappe.db.release_savepoint("sopho_owner_policy_audit")
		except Exception as error:
			try:
				frappe.db.rollback(save_point="sopho_owner_policy_audit")
			except Exception:
				pass
			problems.append(f"owner policy: could not check the stored values ({audit.__name__}): {error!r}"[:300])
	return problems


def _has(doctype: str, *fields: str) -> bool:
	if not frappe.db.exists("DocType", doctype):
		return False
	meta = frappe.get_meta(doctype)
	return all(meta.has_field(field) for field in fields)


def _stored_url() -> list[str]:
	if not _has("LMS Settings", "livecode_url"):
		return []
	raw = frappe.db.get_single_value("LMS Settings", "livecode_url") or ""
	url = raw.strip()
	if url != raw or (url and not _https_url(url)):
		return ["owner policy: LMS Settings.livecode_url is not a trimmed https URL"]
	return []


def _stored_badges() -> list[str]:
	if not _has("LMS Badge", *BADGE_FIELDS, "enabled"):
		return []
	problems = []
	# Every enabled badge, and every manual one: LMS assigns a manual badge (assign_badge)
	# whether it is enabled or not.
	for badge in frappe.get_all(
		"LMS Badge", or_filters={"enabled": 1, "event": "Manual Assignment"}, pluck="name"
	):
		logged = len(getattr(frappe.local, "message_log", None) or [])
		try:
			_check_badge_values(frappe.get_doc("LMS Badge", badge))
		except OwnerPolicyError:
			problems.append(f"owner policy: the LMS Badge {badge} is outside the policy")
		finally:
			log = getattr(frappe.local, "message_log", None)
			if log is not None:
				del log[logged:]
	return problems


def _stored_batches() -> list[str]:
	problems = []
	for field in BATCH_EMPTY_FIELDS:
		if not _has("LMS Batch", field):
			continue
		values = frappe.get_all("LMS Batch", filters={field: ("is", "set")}, pluck=field)
		count = sum(1 for value in values if isinstance(value, str) and value.strip())
		if count:
			problems.append(f"owner policy: {count} LMS Batch rows have {field} set")
	return problems


def _stored_events() -> list[str]:
	problems = []
	for doctype, field in (("Event", "sender"), ("Event Participants", "email")):
		if not _has(doctype, field):
			continue
		count = len(
			frappe.get_all(doctype, or_filters=[[field, "like", "%<%"], [field, "like", "%>%"]], pluck="name")
		)
		if count:
			problems.append(f"owner policy: {count} {doctype} rows have markup in {field}")
	return problems
