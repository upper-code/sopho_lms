# SPDX-FileCopyrightText: 2026 Egor Surov
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Every piece of LMS (and of Frappe internals) that sopho_lms calls or relies on and that is not
a Frappe hook.

LMS ships weekly and none of this is a published API, so it is gathered here and checked by
check() (run by the app's tests and after every migrate).

Imported lazily, at call time: a moved or removed LMS function fails only the call that needs
it -- and every such call serves a lesson with a Sopho placement, but the course page's links to
the lessons in LMS (get_lms_route), which it then leaves out -- never the import of sopho_lms,
whose LMS Course Progress hook runs for every lesson of the site. A test that patches LMS sees
the patch.
"""

import ast
import importlib
import importlib.util
import inspect
import pathlib
import re
import sys
import textwrap

import frappe

# name -> (module, attribute)
USED = {
	"scorm_initial_values": ("lms.lms.scorm_player", "_initial_values"),
	"get_scorm_lesson": ("lms.lms.doctype.course_chapter.course_chapter", "get_scorm_lesson"),
	"scorm_play_url": ("lms.lms.scorm_player", "get_play_url"),
	# The path LMS plays a package from, the token its first part (play_token.py).
	"scorm_play_prefix": ("lms.lms.scorm_player", "PLAY_PREFIX"),
	"get_locked_lessons": ("lms.lms.permissions", "get_locked_lessons"),
	"save_progress": ("lms.lms.doctype.course_lesson.course_lesson", "save_progress"),
	"get_lesson_course": ("lms.lms.doctype.course_lesson.course_lesson", "get_lesson_course"),
	"is_lesson_locked_for": ("lms.lms.doctype.course_lesson.course_lesson", "is_lesson_locked_for"),
	"video_holds_completion": ("lms.lms.doctype.course_lesson.course_lesson", "video_holds_completion"),
	"lesson_requirements_met": ("lms.lms.doctype.course_lesson.course_lesson", "lesson_requirements_met"),
	"get_completion_rules": ("lms.lms.doctype.course_lesson.course_lesson", "get_completion_rules"),
	"get_next_lesson": ("lms.lms.doctype.course_lesson.course_lesson", "get_next_lesson"),
	"mark_lesson_progress": ("lms.lms.api", "mark_lesson_progress"),
	"update_lesson_index": ("lms.lms.api", "update_lesson_index"),
	"update_enrollment": ("lms.lms.doctype.lms_enrollment.lms_enrollment", "update_enrollment"),
	"batched_enrollment_updates": ("lms.lms.doctype.lms_enrollment.lms_enrollment", "batched_enrollment_updates"),
	"get_course_progress": ("lms.lms.utils", "get_course_progress"),
	"can_access_lesson": ("lms.lms.permissions", "can_access_lesson"),
	"can_author_course": ("lms.lms.permissions", "can_author_course"),
	# The SPA's address of a lesson, under the site's lms_path (www/sopho/course.py).
	"get_lms_route": ("lms.lms.utils", "get_lms_route"),
	# The SPA's path, for its profile pages closed to guests (public_access.is_profile_path).
	"get_lms_path": ("lms.lms.utils", "get_lms_path"),
	# The path LMS's routes were made with (bench-wide, read at import), for the same pages.
	"get_routed_lms_path": ("lms.lms.utils", "get_routed_lms_path"),
	# Replaced in memory so that the site does not call out by itself (egress.replace_country_lookup;
	# after the replacement this names the replacement).
	"get_country_code": ("lms.lms.utils", "get_country_code"),
	# Overridden so that the site does not call out by itself (egress.py).
	"create_programming_exercise_submission": ("lms.lms.api", "create_programming_exercise_submission"),
	"capture_user_persona": ("lms.lms.api", "capture_user_persona"),
	# LMS's own cleaner of its demo content, and the batch it made (site_operations.clean_demo).
	"clear_demo_data": ("lms.lms.api", "clear_demo_data"),
	"demo_batch": ("lms.lms.telemetry", "demo_batch"),
	# A profile, its badges and its certificates, and what LMS decides them by (profiles.py).
	"get_profile_details": ("lms.lms.api", "get_profile_details"),
	"get_badges": ("lms.lms.api", "get_badges"),
	"get_user_certificates": ("lms.lms.api", "get_user_certificates"),
	"get_meta_info": ("lms.lms.api", "get_meta_info"),
	"resolve_user": ("lms.lms.utils", "resolve_user"),
	"has_lms_role": ("lms.lms.utils", "has_lms_role"),
	"LMS_ROLES": ("lms.lms.utils", "LMS_ROLES"),
	# The SPA's page, for its meta tags without a person (profiles.keep_page_meta).
	"spa_page_context": ("lms.www._lms", "get_context"),
}

# The whitelisted LMS endpoints sopho_lms overrides -> its override. Frappe finds an override
# by the dotted name the request spells (frappe.override_whitelisted_method), but checks the
# whitelist on the function object it then imports (frappe.handler.execute_cmd). Every module
# that binds the original function at its top level is therefore one more URL that runs the
# original: each such name must be in hooks.override_whitelisted_methods. check() finds them.
OVERRIDDEN = {
	"save_progress": "sopho_lms.overrides.save_progress",
	"mark_lesson_progress": "sopho_lms.overrides.mark_lesson_progress",
	"update_lesson_index": "sopho_lms.overrides.update_lesson_index",
	"create_programming_exercise_submission": "sopho_lms.egress.create_programming_exercise_submission",
	"capture_user_persona": "sopho_lms.egress.capture_user_persona",
	"get_profile_details": "sopho_lms.profiles.get_profile_details",
	"get_badges": "sopho_lms.profiles.get_badges",
	"get_user_certificates": "sopho_lms.profiles.get_user_certificates",
	"get_meta_info": "sopho_lms.profiles.get_meta_info",
}

# LMS's methods limited per client IP whose limit an allow-listed network multiplies (ip_limits:
# a school behind one NAT) -> (limit, seconds) as LMS sets them; (None, seconds) for a limit LMS computes (a callable).
# Each is overridden by ip_limits (hooks.override_whitelisted_methods). check() compares them with
# the installed LMS, and finds a limited method that is in neither list.
_HOURLY_500 = (500, 60 * 60)
RATE_LIMITED = {
	"lms.lms.utils.get_reviews": _HOURLY_500,
	"lms.lms.utils.get_chart_data": _HOURLY_500,
	"lms.lms.utils.get_course_completion_data": _HOURLY_500,
	"lms.lms.utils.get_courses": _HOURLY_500,
	"lms.lms.utils.get_course_count": _HOURLY_500,
	"lms.lms.utils.get_course_categories": _HOURLY_500,
	"lms.lms.utils.get_course_details": _HOURLY_500,
	"lms.lms.utils.get_lesson": _HOURLY_500,
	"lms.lms.utils.get_batch_details": _HOURLY_500,
	"lms.lms.utils.get_batch_courses": _HOURLY_500,
	"lms.lms.utils.get_batches": _HOURLY_500,
	"lms.lms.utils.get_batch_count": _HOURLY_500,
	"lms.lms.utils.get_related_courses": _HOURLY_500,
	# lms/lms/api.py imports these two: more URLs to the same functions and counters.
	"lms.lms.api.get_batch_details": _HOURLY_500,
	"lms.lms.api.get_course_details": _HOURLY_500,
	# Lesson and quiz media: one call per embedded file and per video range.
	"lms.lms.doctype.course_lesson.course_lesson.serve_resource": (20000, 60 * 60),
	"lms.lms.doctype.lms_question.lms_question.serve_question_resource": (20000, 60 * 60),
	# A class setting its first passwords together.
	"lms.lms.onboarding.set_first_password": (5, 60),
	# A discussion's images (LMS 16.8): one call per image a class opens, as the lesson media above.
	"lms.lms.utils.serve_discussion_resource": (20000, 60 * 60),
}
# What only the newest LMS this app supports has -> the LMS version that brought it: an older LMS
# (16.6, which is supported too) lacks it, and check() does not
# report it missing there. Drop a name once every supported LMS has it.
NOT_IN_OLDER_LMS = {
	"lms.lms.utils.serve_discussion_resource": "16.8.0",
	"lms.lms.telemetry.demo_batch": "16.6.0",
}
# Frappe's own methods limited per client IP that a class meets at its sign-in -> (limit, seconds)
# as Frappe sets them ((None, seconds): a limit Frappe computes). Overridden by ip_limits the same
# way. Frappe's other limited methods are kept as Frappe has them (docs/site-policy.md).
FRAPPE_RATE_LIMITED = {
	# "Forgot password": System Settings password_reset_limit an hour per IP (3 by default).
	"frappe.core.doctype.user.user.reset_password": (None, 60 * 60),
	# The sign-in by an e-mailed link, when a site turns it on: rate_limit_email_link_login an
	# hour per IP (5 by default), asking for the link and following it on separate counters.
	"frappe.www.login.send_login_link": (None, 60 * 60),
	"frappe.www.login.login_via_key": (None, 60 * 60),
}
# Limited methods this app answers itself, under the same limit -> its function (ip_limits.build).
ANSWERED_HERE = {
	"frappe.core.doctype.user.user.reset_password": "sopho_lms.sign_in.accept_reset",
}


def rate_limited() -> dict:
	"""Every method ip_limits overrides: LMS's (RATE_LIMITED) and Frappe's (FRAPPE_RATE_LIMITED)."""
	return {**RATE_LIMITED, **FRAPPE_RATE_LIMITED}


# URLs LMS's hooks send to a limited method (override_whitelisted_methods): Frappe resolves an
# override once, so ip_limits overrides the URL itself (Frappe's own first-password step calls it).
RATE_LIMITED_URLS = {
	"frappe.core.doctype.user.user.set_first_password": "lms.lms.onboarding.set_first_password",
}
# Limited methods left as LMS limits them, and why.
RATE_LIMITED_KEPT = {
	# Website Settings' sign-ups per minute (500 by default), counted per client IP -- a school
	# behind one NAT shares it, and no class runs into it.
	"lms.lms.user.sign_up": "a site-wide sign-up limit per minute, high by default",
	# A job poster's mails and the reports of a job: not a class's traffic.
	"lms.lms.api.send_job_application_email": "a job poster's own mails",
	"lms.job.doctype.job_opportunity.job_opportunity.report": "keyed on the job, not a class's traffic",
	# LMS 16.8's uploads: counted per user (user_based), not per IP -- a class behind one NAT does not
	# share them.
	"lms.lms.api.upload_zip": "counted per user, not per IP",
	"lms.lms.uploads.upload_file": "counted per user, not per IP",
	# LMS 16.8: a System Manager's mail to the upstream vendor's support, 5 an hour per IP -- refused on
	# these sites anyway (closed_features.CLOSED_MODULES).
	"lms.lms.trial_feedback.email_support": "a System Manager's action, refused on these sites (closed_features)",
}

# The completion paths that must swallow a declined progress row instead of failing the
# request around them (a quiz submit, a grade): sopho_lms declines with a subclass of
# frappe.UniqueValidationError, which they already catch for a concurrent duplicate.
# function -> how many LMS Course Progress writes (frappe.get_doc(...).save/insert) it holds;
# each one must sit in a try whose handlers catch frappe.UniqueValidationError.
SWALLOWS_UNIQUE_VALIDATION_ERROR = {
	("lms.lms.doctype.course_lesson.course_lesson", "_save_progress"): 2,
	("lms.lms.doctype.course_lesson.course_lesson", "_record_graded_completion"): 1,
}

# Frappe internals: CallbackManager._functions -- results.complete_safely drops the after-commit
# work of a completion it rolled back to a savepoint (missing, that clean-up is a no-op), and
# erased_files.run_last puts its callbacks behind all others (missing, every erasure is a fault);
# TemplatePage.add_csrf_token -- the course page's controls (missing, every save is refused). (completion.run_marks
# commits from inside an after-commit callback; that the queue then runs each remaining callback
# once is tested in test_results.TestCompat.)
FRAPPE_INTERNALS = (
	("frappe.utils", "CallbackManager", "_functions"),
	# The course page's controls send the session's CSRF token from frappe.csrf_token, which Frappe's
	# page renderer writes into the page (www/sopho/course.html).
	("frappe.website.page_renderers.template_page", "TemplatePage", "add_csrf_token"),
)


# LMS's doctypes and fields read with plain queries by the course's gradebook (gradebook.py) and the
# rule of the profiles (profiles.py), and Frappe's Access Log the gradebook's CSV export is audited in
# -> the fields read or written. check() reports a missing one (reviewed against LMS 16.6 / version-16).
FIELDS_READ = {
	"LMS Course Progress": ("lesson", "member", "status", "scorm_content"),
	"LMS Enrollment": ("member", "course", "member_type", "progress"),
	"LMS Batch Enrollment": ("member", "batch"),
	"LMS Batch": ("title", "courses", "published"),
	"Batch Course": ("course", "evaluator"),
	"LMS Certificate": (
		"member", "member_name", "evaluator", "evaluator_name", "course", "published", "course_title", "batch_title",
		"issue_date", "template",
	),
	# (profiles.PROFILE_FIELDS)
	"User": (
		"first_name", "last_name", "full_name", "username", "user_image", "bio", "headline", "language", "cover_image",
		"open_to", "linkedin", "github", "twitter", "enabled", "user_type",
	),
	"LMS Course": ("title", "chapters", "published", "evaluator"),
	"LMS Course Review": ("course",),
	"Course Instructor": ("instructor",),
	"Course Evaluator": ("evaluator",),
	"Course Chapter": ("lessons", "course"),
	# The text fields also for restore_ops.dangling_placement_links.
	"Course Lesson": ("course", "chapter", "content", "body", "instructor_content", "instructor_notes"),
	"Chapter Reference": ("chapter",),
	"Lesson Reference": ("lesson",),
	"Access Log": (
		"user",
		"export_from",
		"reference_document",
		"file_type",
		"report_name",
		"method",
		"filters",
		"timestamp",
	),
}
# The child tables the gradebook reads by their parent: (parent doctype, table field) -> child doctype.
TABLES_READ = {
	("LMS Batch", "courses"): "Batch Course",
	("LMS Course", "chapters"): "Chapter Reference",
	("Course Chapter", "lessons"): "Lesson Reference",
}
# The gradebook's learners: LMS Enrollment rows of this member type.
STUDENT_MEMBER_TYPE = "Student"


def older_than(app: str, version: str) -> bool:
	"""Whether the installed app's version (its package's __version__, "16.8.0") is before the one
	given; False when it cannot be read: the newer version's rules apply, which are the stricter side --
	on an older one they report more (its call sites unknown to egress.check(), counted; its kept
	texts and methods gone), never less -- and check() reports the unreadable version."""
	try:
		return _older(installed_version(app), version)
	except Exception:
		return False


# The apps whose versions older_than reads (check() reports one it cannot read).
VERSIONED_APPS = ("frappe", "lms")


def installed_version(app: str) -> str:
	return str(importlib.import_module(app).__version__)


def _older(installed: str, version: str) -> bool:
	"""installed < version, the shorter padded with zeros ("16.8" is "16.8.0")."""
	left, right = _version(installed), _version(version)
	width = max(len(left), len(right))
	return left + (0,) * (width - len(left)) < right + (0,) * (width - len(right))


def _version(text: str) -> tuple[int, ...]:
	"""The leading numbers of a version ("16.8.0-dev" -> (16, 8, 0))."""
	match = re.match(r"\d+(?:\.\d+)*", str(text).strip())
	if not match:
		raise ValueError(f"not a version: {text!r}")
	return tuple(int(part) for part in match.group(0).split("."))


def get(name: str):
	module, attribute = USED[name]
	return getattr(importlib.import_module(module), attribute)


def has(name: str) -> bool:
	"""False where the installed LMS is older than what brought it (NOT_IN_OLDER_LMS)."""
	brought_by = NOT_IN_OLDER_LMS.get(".".join(USED[name]))
	return not (brought_by and older_than("lms", brought_by))


def check() -> list[str]:
	"""The problems found, empty when this LMS still offers what sopho_lms relies on."""
	problems = []
	for app in VERSIONED_APPS:
		try:
			_version(installed_version(app))
		except Exception as e:
			problems.append(f"{app}'s version cannot be read ({e!r}): the newer version's lists apply (lms_compat.older_than)")
	for name, (module, attribute) in USED.items():
		if not has(name):
			continue
		try:
			if not hasattr(importlib.import_module(module), attribute):
				problems.append(f"{module}.{attribute} is missing")
		except Exception as e:
			problems.append(f"{module} cannot be imported: {e!r}")

	for (module, function), writes in SWALLOWS_UNIQUE_VALIDATION_ERROR.items():
		problems += _check_swallows(module, function, writes)

	problems += _check_overrides()
	problems += _check_rate_limits()
	problems += _check_fields_read()

	for module, cls, attribute in FRAPPE_INTERNALS:
		owner = getattr(importlib.import_module(module), cls, None)
		if owner is None or attribute not in getattr(owner, "__slots__", ()) and not hasattr(owner, attribute):
			problems.append(f"{module}.{cls}.{attribute} is missing (FRAPPE_INTERNALS says what degrades)")
	return problems


def _check_fields_read() -> list[str]:
	"""FIELDS_READ, TABLES_READ and STUDENT_MEMBER_TYPE against this LMS's and Frappe's doctypes."""
	problems = []
	for doctype, fields in FIELDS_READ.items():
		try:
			meta = frappe.get_meta(doctype)
		except Exception as e:
			problems.append(f"{doctype} cannot be read: {e!r}")
			continue
		for field in fields:
			if not meta.has_field(field):
				problems.append(f"{doctype}.{field} is missing (the gradebook or the profiles' rule reads it)")
	for (parent, field), child in TABLES_READ.items():
		try:
			found = frappe.get_meta(parent).get_field(field)
		except Exception:
			found = None
		if not found or found.fieldtype != "Table" or found.options != child:
			problems.append(f"{parent}.{field} is no longer a table of {child} (the gradebook reads it)")
	try:
		options = (frappe.get_meta("LMS Enrollment").get_field("member_type").options or "").split("\n")
	except Exception:
		options = []
	if STUDENT_MEMBER_TYPE not in options:
		problems.append(f"LMS Enrollment.member_type no longer offers {STUDENT_MEMBER_TYPE} (the gradebook's learners)")
	return problems


def _check_swallows(module: str, function: str, expected_writes: int) -> list[str]:
	"""Each progress-row write of the function is guarded by `except frappe.UniqueValidationError`
	on its own try -- not just mentioned somewhere in the file."""
	where = f"{module}.{function}"
	try:
		source = textwrap.dedent(inspect.getsource(getattr(importlib.import_module(module), function)))
	except Exception as e:
		return [f"{where} cannot be read: {e!r}"]
	writes, unguarded = _guarded_writes(ast.parse(source))
	problems = []
	if writes != expected_writes:
		problems.append(f"{where} writes {writes} progress rows through get_doc(), {expected_writes} expected")
	if unguarded:
		problems.append(f"{where}: {unguarded} progress write(s) no longer inside `except frappe.UniqueValidationError`")
	return problems


def _guarded_writes(tree) -> tuple[int, int]:
	"""(writes, writes not inside a try that catches UniqueValidationError) in a parsed function."""
	writes, unguarded = 0, 0

	def visit(node, guarded: bool):
		nonlocal writes, unguarded
		if isinstance(node, ast.Try):
			catches = any(_catches_unique_validation_error(handler.type) for handler in node.handlers)
			for child in node.body:
				visit(child, guarded or catches)
			for child in node.handlers + node.orelse + node.finalbody:
				visit(child, guarded)
			return
		if _is_progress_write(node):
			writes += 1
			unguarded += not guarded
		for child in ast.iter_child_nodes(node):
			visit(child, guarded)

	visit(tree, False)
	return writes, unguarded


def _is_progress_write(node) -> bool:
	"""frappe.get_doc({...}).save(...) or .insert(...)"""
	return (
		isinstance(node, ast.Call)
		and isinstance(node.func, ast.Attribute)
		and node.func.attr in ("save", "insert")
		and isinstance(node.func.value, ast.Call)
		and isinstance(node.func.value.func, ast.Attribute)
		and node.func.value.func.attr == "get_doc"
	)


def _catches_unique_validation_error(handler_type) -> bool:
	if handler_type is None:  # a bare except
		return True
	types = handler_type.elts if isinstance(handler_type, ast.Tuple) else [handler_type]
	for node in types:
		name = node.attr if isinstance(node, ast.Attribute) else getattr(node, "id", None)
		if name in ("UniqueValidationError", "ValidationError", "Exception"):
			return True
	return False


def _check_overrides(keys=None) -> list[str]:
	"""Every URL to an overridden original runs the override, and the signatures match; for the keys
	of OVERRIDDEN given (all by default)."""
	problems = []
	hooks = frappe.get_hooks("override_whitelisted_methods") or {}
	for key, aliases in endpoint_aliases().items():
		if keys is not None and key not in keys:
			continue
		override = OVERRIDDEN[key]
		for alias in sorted(aliases):
			chosen = (hooks.get(alias) or [None])[-1]
			if chosen != override:
				problems.append(
					f"/api/method/{alias} runs LMS's own {key} (override: {chosen}); "
					f"add it to override_whitelisted_methods -> {override}"
				)
	for key, override in OVERRIDDEN.items():
		if keys is not None and key not in keys:
			continue
		try:
			original = inspect.signature(get(key))
			mine = inspect.signature(frappe.get_attr(override))
		except Exception as e:
			problems.append(f"signature of {key} cannot be read: {e!r}")
			continue
		if _shape(original) != _shape(mine):
			problems.append(f"{override}{mine} no longer matches LMS's {key}{original}")
	return problems


def _check_rate_limits() -> list[str]:
	"""Every method of RATE_LIMITED and FRAPPE_RATE_LIMITED is limited as listed and overridden by
	ip_limits; every @rate_limit in LMS's sources (tests aside) is in RATE_LIMITED or
	RATE_LIMITED_KEPT."""
	from sopho_lms import ip_limits

	problems = []
	hooks = frappe.get_hooks("override_whitelisted_methods") or {}
	limited_methods = rate_limited()
	for method, (limit, seconds) in limited_methods.items():
		try:
			found = ip_limits.limit_of(frappe.get_attr(method))
		except Exception as e:
			if not (method in NOT_IN_OLDER_LMS and older_than("lms", NOT_IN_OLDER_LMS[method])):
				problems.append(f"{method} cannot be imported: {e!r}")
			continue
		if found is None:
			served = (
				f"ip_limits still answers with {ANSWERED_HERE[method]} if it is public, under its own limit"
				if method in ANSWERED_HERE
				else "ip_limits serves the original"
			)
			problems.append(f"{method} is no longer a whitelisted method limited per IP ({served})")
			continue
		actual = None if callable(found["limit"]) else found["limit"]
		# ip_limits.build takes a window of whole seconds only, and 3600.0 equals 3600.
		if (actual, found["seconds"]) != (limit, seconds) or not isinstance(found["seconds"], int):
			problems.append(
				f"{method} is limited to {found['limit']!r} in {found['seconds']!r}s, ({limit}, {seconds}) expected"
			)
		if method in ANSWERED_HERE:
			theirs, ours = (inspect.signature(function) for function in (found["function"], frappe.get_attr(ANSWERED_HERE[method])))
			if _shape(theirs) != _shape(ours):
				problems.append(f"{ANSWERED_HERE[method]}{ours} no longer matches Frappe's {method}{theirs}")
		chosen = (hooks.get(method) or [None])[-1]
		if chosen != ip_limits.overrides()[method]:
			problems.append(f"/api/method/{method} is not overridden by ip_limits (override: {chosen})")
	for method in sorted(_rate_limited_in_sources() - set(RATE_LIMITED) - set(RATE_LIMITED_KEPT)):
		problems.append(f"{method} is rate limited by LMS and in neither lms_compat.RATE_LIMITED nor RATE_LIMITED_KEPT")
	# A URL an app's override sends to a limited method: Frappe follows one override only.
	for url, targets in sorted(hooks.items()):
		if url in limited_methods:
			continue
		limited = [target for target in targets if target in limited_methods]
		if limited and RATE_LIMITED_URLS.get(url) != limited[-1]:
			problems.append(f"/api/method/{url} is overridden to LMS's limited {limited[-1]}: add it to lms_compat.RATE_LIMITED_URLS")
		elif limited and (targets or [None])[-1] != ip_limits.overrides()[url]:
			problems.append(f"/api/method/{url} is not overridden by ip_limits (override: {targets[-1]})")
	for url, method in RATE_LIMITED_URLS.items():
		if method not in (hooks.get(url) or []):
			problems.append(f"no app sends /api/method/{url} to {method} any more: drop it from lms_compat.RATE_LIMITED_URLS")
	# Another module that imports a limited method is one more URL to LMS's original, on the same
	# counter with LMS's own limit: listed too, so that it gets the multiplied one.
	# (LMS's modules only: an alias inside the frappe package is not looked for.)
	sources = {tuple(method.rsplit(".", 1)): method for method in rate_limited()}
	for (module, name), method in sorted(_static_aliases(sources).items()):
		alias = f"{module}.{name}"
		if alias not in limited_methods and not (module.startswith("lms.tests") or ".test_" in f".{module}"):
			problems.append(f"/api/method/{alias} runs LMS's limited {method}: add it to lms_compat.RATE_LIMITED")
	return problems


def _rate_limited_in_sources() -> set[str]:
	"""Dotted names of the functions LMS decorates with rate_limit, outside its tests."""
	spec = importlib.util.find_spec("lms")
	if not spec or not spec.submodule_search_locations:
		return set()
	root = pathlib.Path(next(iter(spec.submodule_search_locations)))
	found = set()
	for path in root.rglob("*.py"):
		parts = ("lms", *path.relative_to(root).with_suffix("").parts)
		if "tests" in parts or parts[-1].startswith("test_"):
			continue
		try:
			tree = ast.parse(path.read_text(encoding="utf-8"))
		except (SyntaxError, UnicodeDecodeError, OSError):
			continue
		module = ".".join(parts[:-1] if parts[-1] == "__init__" else parts)
		for node in tree.body:
			if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and any(
				_is_rate_limit(decorator) for decorator in node.decorator_list
			):
				found.add(f"{module}.{node.name}")
	return found


def _is_rate_limit(decorator) -> bool:
	target = decorator.func if isinstance(decorator, ast.Call) else decorator
	name = target.attr if isinstance(target, ast.Attribute) else getattr(target, "id", None)
	return name == "rate_limit"


def _shape(signature: inspect.Signature):
	return [(p.name, p.kind, p.default) for p in signature.parameters.values()]


def endpoint_aliases() -> dict[str, set[str]]:
	"""key of OVERRIDDEN -> every dotted name under which Frappe would run LMS's original.

	Two sources, because frappe.get_attr imports any module of an installed app on demand:
	- the source of every module of the lms package: a top-level `from ... import <name>`
	  (directly or through another module that re-exports it, relative imports and `*`);
	- the modules already loaded: any attribute that *is* the original function object.
	A name in a test module (`lms.tests.*`, `*.test_*`) is none: a method of a test module is
	refused to everyone (public_access.guard_guest_requests, an auth hook public_access.check()
	reports gone).
	"""
	from sopho_lms.public_access import in_test_module

	originals = {}
	for key in OVERRIDDEN:
		try:
			originals[key] = get(key)
		except Exception:  # Gone: check() names it, and goes on with the others.
			continue
	aliases = {key: {".".join(USED[key])} for key in OVERRIDDEN}
	for (module, name), key in _static_aliases().items():
		aliases[key].add(f"{module}.{name}")
	for key, original in originals.items():
		aliases[key] |= loaded_names(original, ("lms",))
	return {key: {name for name in names if not in_test_module(name)} for key, names in aliases.items()}


def loaded_names(function, apps) -> set[str]:
	"""The dotted names that are the function itself in the apps' modules loaded so far."""
	found = set()
	for module_name, module in list(sys.modules.items()):
		if module is not None and module_name.split(".")[0] in apps:
			found |= {f"{module_name}.{attribute}" for attribute, value in list(vars(module).items()) if value is function}
	return found


def _static_aliases(sources: dict | None = None) -> dict[tuple[str, str], str]:
	"""(module, name) -> key of `sources` ((module, name) -> key; OVERRIDDEN's by default) for every
	top-level import in LMS's sources that binds one of them, directly or through another module."""
	spec = importlib.util.find_spec("lms")
	if not spec or not spec.submodule_search_locations:
		return {}
	root = pathlib.Path(next(iter(spec.submodule_search_locations)))
	modules = {}
	for path in root.rglob("*.py"):
		parts = ("lms", *path.relative_to(root).with_suffix("").parts)
		is_package = parts[-1] == "__init__"
		name = ".".join(parts[:-1] if is_package else parts)
		try:
			modules[name] = _top_level_imports(path, name if is_package else name.rpartition(".")[0])
		except (SyntaxError, UnicodeDecodeError, OSError):
			continue

	sources = dict(sources) if sources is not None else {tuple(USED[key]): key for key in OVERRIDDEN}
	changed = True
	while changed:
		changed = False
		for name, imports in modules.items():
			for source, aliases in imports:
				for imported, asname in aliases:
					if imported == "*":
						found = [(sn, key) for (sm, sn), key in sources.items() if sm == source]
					else:
						key = sources.get((source, imported))
						found = [(asname or imported, key)] if key else []
					for bound, key in found:
						if (name, bound) not in sources:
							sources[(name, bound)] = key
							changed = True
	return sources


# path -> ((size, mtime), its top-level `from ... import`s): what _static_aliases reads of a file,
# kept per process (check() asks twice, and egress.check() once more), not its syntax tree.
_IMPORTS: dict[str, tuple[tuple[int, int], list]] = {}


def _top_level_imports(path: pathlib.Path, package: str) -> list[tuple[str, list[tuple[str, str | None]]]]:
	"""(source module, [(name, asname)]) of every top-level `from ... import` of the file."""
	stat = path.stat()
	key = (stat.st_size, stat.st_mtime_ns)
	cached = _IMPORTS.get(str(path))
	if cached and cached[0] == key:
		return cached[1]
	tree = ast.parse(path.read_text(encoding="utf-8"))
	imports = [
		(_resolve(package, node), [(alias.name, alias.asname) for alias in node.names])
		for node in _top_level(tree.body)
		if isinstance(node, ast.ImportFrom)
	]
	_IMPORTS[str(path)] = (key, imports)
	return imports


def _top_level(body):
	"""Statements that run at import: module level, also inside if / try / with -- not in a def."""
	for node in body:
		if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
			continue
		yield node
		for field in ("body", "orelse", "finalbody", "handlers"):
			inner = getattr(node, field, None)
			if isinstance(inner, list):
				yield from _top_level(inner)


def _resolve(package: str, node: ast.ImportFrom) -> str:
	if not node.level:
		return node.module or ""
	parts = package.split(".")
	base = parts[: len(parts) - (node.level - 1)]
	return ".".join(base + ([node.module] if node.module else []))
