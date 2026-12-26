# SPDX-FileCopyrightText: 2026 Egor Surov
# SPDX-License-Identifier: AGPL-3.0-or-later

"""How long a company site keeps Frappe's logs (docs/site-policy.md, "Logs and deleted
documents").

Frappe clears a log doctype that offers `clear_old_logs` once a day (Log Settings: a row per
doctype with its days; the scheduler's daily_maintenance job run_log_clean_up), with its own
defaults (default_log_clearing_doctypes: Activity Log, Route History, API Request Log 90 days,
Integration Request 90...) and some log doctypes in no row at all (Access Log, Deleted Document,
Notification Log, View Log, Web Page View: kept for ever). Each of them holds people -- an
address, an IP, a page visited, a document's data.

RETENTION is the longest a site keeps each, in days: set after install and after every migrate
(apply: a missing row is added, a longer or empty one shortened; a shorter one, a System Manager's
choice, is kept) and in the hook default_log_clearing_doctypes (Frappe's own daily job then adds a
missing row with these values). The terms are this app's policy
(docs/site-policy.md), by one measure: no log of people longer than 30 days, a log of mails and errors 14.

Deleted Document: 30 days -- the desk's restore of a document deleted by mistake stays possible
for a month; an erasure deletes at once the deleted documents that name the person (erase profile
1, FRAPPE_TEXT), and its own deletions make none.

check() reports a log doctype Frappe can clear that RETENTION does not name (a Frappe or LMS update
adding one) and one of RETENTION it can no longer clear, a row missing or longer than RETENTION,
the daily job's hook and this app's default terms gone, and the scheduler not running the daily
job (off or paused -- a new site's scheduler is off; the operator's own pause of a closed site is not
a problem -- the job stopped or logging no runs: scheduler_problems). A job with no completed run for
CLEAN_UP_LATE days (apply() turns the job's Scheduled Job Log on, as its last_execution is set when a
run starts) is a problem with any of those, and otherwise counted apart (late_jobs: the readiness
card's retentionLate; worth an alarm when it stays, no reason to keep a site closed).

Frappe's log doctypes without clear_old_logs are not cleared by a term (Log Settings cannot clear
them): Permission Log (a System Manager's permission changes), SMS Log (SMS is not set up on a
company site), Console Log (a System Manager's console), Data Import Log (a desk import's messages),
Patch Log (no person). An erasure's generic steps clear the person's links and addresses in them
(privacy.py); docs/site-policy.md, "Logs and deleted documents".
"""

import contextlib

import frappe
from frappe.utils import add_days, cint, get_datetime, now_datetime

# doctype -> the longest it is kept, in days.
RETENTION = {
	# What a privacy notice names one by one.
	"Activity Log": 30,
	"Access Log": 30,
	"Route History": 30,
	"Email Queue": 14,
	"Error Log": 14,
	"Deleted Document": 30,
	# The others, by the same measure (docs/site-policy.md).
	"API Request Log": 30,
	"Integration Request": 30,
	"Notification Log": 30,
	"View Log": 30,
	"Web Page View": 30,
	"Unhandled Email": 14,
	"Webhook Request Log": 30,
	"OAuth Bearer Token": 30,
	"Reminder": 30,
	"Flow Session": 30,
	"Attachment Queue": 30,
	"Automation Run": 30,
	"Scheduled Job Log": 7,
	"Submission Queue": 7,
	"Prepared Report": 14,
	"DuckDB Sync": 30,
}
SETTINGS = "Log Settings"
_CLEAN_UP = "frappe.core.doctype.log_settings.log_settings.run_log_clean_up"
# The daily clean-up of erase profile 1's archived payments past their term (privacy.py): checked
# as Frappe's own.
_ARCHIVE_CLEAN_UP = "sopho_lms.privacy.expire_archived_payments"
DAILY_JOBS = {_CLEAN_UP: "Frappe's daily log clean-up", _ARCHIVE_CLEAN_UP: "the daily clean-up of archived payments"}
# The daily clean-up has not run for longer than this (days; it runs once a day): the scheduler
# does not run it.
CLEAN_UP_LATE = 2


def supports_clearing(doctype: str) -> bool:
	"""Frappe's own test of a doctype Log Settings can clear (a controller with clear_old_logs)."""
	from frappe.core.doctype.log_settings.log_settings import LogType
	from frappe.model.base_document import get_controller

	try:
		return issubclass(get_controller(doctype), LogType)
	except Exception:
		return False


def apply() -> list[str]:
	"""Log Settings' rows at most RETENTION (after install and every migrate): a missing row added,
	a longer or empty one shortened. Problems: a doctype of RETENTION Frappe cannot clear."""
	problems = []
	settings = frappe.get_single(SETTINGS)
	rows = {row.ref_doctype: row for row in settings.logs_to_clear}
	changed = False
	for doctype, days in RETENTION.items():
		if not frappe.db.exists("DocType", doctype) or not supports_clearing(doctype):
			problems.append(f"retention: {doctype} cannot be cleared by Log Settings")
			continue
		row = rows.get(doctype)
		if row is None:
			settings.append("logs_to_clear", {"ref_doctype": doctype, "days": days})
			changed = True
		elif cint(row.days) < 1 or cint(row.days) > days:
			row.days = days
			changed = True
	if changed:
		settings.flags.ignore_permissions = True
		settings.save()
	log_daily_jobs()
	return problems


def log_daily_jobs():
	"""The daily clean-ups' runs logged (Scheduled Job Log, kept 7 days): check() reads whether the
	last one completed -- the job's last_execution is set when a run starts, failed or not. After
	every migrate (apply) and after install's sync of the jobs (install.after_sync)."""
	for method in DAILY_JOBS:
		frappe.db.set_value("Scheduled Job Type", {"method": method}, "create_log", 1, update_modified=False)


def check() -> list[str]:
	problems = []
	rows = {
		row.ref_doctype: cint(row.days)
		for row in frappe.get_all("Logs To Clear", filters={"parent": SETTINGS}, fields=["ref_doctype", "days"])
	}
	for doctype, days in RETENTION.items():
		kept = rows.get(doctype)
		if not frappe.db.exists("DocType", doctype) or not supports_clearing(doctype):
			problems.append(f"retention: {doctype} cannot be cleared by Log Settings -- look for its term anew")
		elif kept is None:
			problems.append(f"retention: Log Settings does not clear {doctype} (at most {days} days)")
		elif kept < 1 or kept > days:
			problems.append(f"retention: Log Settings keeps {doctype} {kept} days (at most {days})")
	for doctype in sorted(_log_doctypes() - set(RETENTION)):
		problems.append(f"retention: {doctype} is a log Frappe can clear that retention.RETENTION does not name")
	daily = (frappe.get_hooks("scheduler_events") or {}).get("daily_maintenance") or []
	if _CLEAN_UP not in daily:
		problems.append(f"retention: Frappe's daily {_CLEAN_UP} is gone -- no log is cleared")
	problems += scheduler_problems()
	# The terms Frappe's daily job gives a missing row (the last app's value of the hook).
	defaults = frappe.get_hooks("default_log_clearing_doctypes") or {}
	for doctype, days in RETENTION.items():
		values = defaults.get(doctype) or []
		if not values or cint(values[-1]) != days:
			problems.append(f"retention: the hook default_log_clearing_doctypes does not give {doctype} {days} days")
	return problems


# The keys the site's operator closes a site with (a suspension or a restore), in the site's effective
# config: key -> the value it takes.
CLOSED_SITE_KEYS = {"maintenance_mode": 1, "pause_scheduler": 1, "allow_reads_during_maintenance": 0}


def closed_by_operator() -> bool:
	"""The site is closed by its operator's keys (CLOSED_SITE_KEYS) and nothing else pauses
	its scheduler: maintenance_mode and pause_scheduler are 1 (or true), allow_reads_during_maintenance
	is set and 0 (or false), disable_scheduler is not set. The effective config (frappe.conf: the
	site's over the bench's common one). System Settings.enable_scheduler and the jobs are checked
	apart (scheduler_problems)."""
	conf = frappe.local.conf
	for key, value in CLOSED_SITE_KEYS.items():
		if key not in conf or not _is_flag(conf.get(key), value):
			return False
	return not conf.get("disable_scheduler")


def _is_flag(value, wanted: int) -> bool:
	"""A config flag set to exactly wanted: 1 or true, 0 or false (not a text, not another number)."""
	return type(value) in (bool, int) and int(value) == wanted


def scheduler_problems() -> list[str]:
	"""The logs are cleared by Frappe's scheduler (off on a new site: `bench enable-scheduler`): it is
	off or paused -- but for the operator's own pause of a closed site (closed_by_operator: a suspension, a
	restore; System Settings.enable_scheduler still on) --, or a daily clean-up (Frappe's and erase
	profile 1's archived payments', DAILY_JOBS) is not on the site, stopped, logging no runs or
	failing (a Failed run within CLEAN_UP_LATE days and none completed after it); and then also a daily clean-up that has not completed for CLEAN_UP_LATE days. While the scheduler
	runs (or is under the operator's pause) and the jobs are there, running and logged, a late one is
	not a problem here but counted apart (late_jobs; the card's retentionLate): after a long
	suspension or a restore from an old copy the jobs are late until their next daily run; the
	operator's monitoring gives them a grace period of its own. The same scheduler runs completion.sweep."""
	return _scheduler_state()[0]


def late_jobs() -> list[str]:
	"""The daily clean-ups not completed for CLEAN_UP_LATE days on a site whose scheduler runs (or is
	under the operator's pause) and whose jobs are there, running and logged (scheduler_problems
	reports them itself otherwise): the readiness card's retentionLate counts them."""
	return _scheduler_state()[1]


@contextlib.contextmanager
def one_scheduler_state():
	"""Within it, scheduler_problems and late_jobs read the scheduler's state once (the readiness
	card: privacyProblems and retentionLate split one reading -- two could each miss a late job, a
	job stopped between them)."""
	frappe.local.sopho_scheduler_state = None
	try:
		yield
	finally:
		frappe.local.sopho_scheduler_state = None
		del frappe.local.sopho_scheduler_state


def _scheduler_state() -> tuple[list[str], list[str]]:
	"""(problems, late): what scheduler_problems and late_jobs report (once within one_scheduler_state)."""
	if getattr(frappe.local, "sopho_scheduler_state", False) is None:
		frappe.local.sopho_scheduler_state = _read_scheduler_state()
	state = getattr(frappe.local, "sopho_scheduler_state", None)
	return state if state is not None else _read_scheduler_state()


def _read_scheduler_state() -> tuple[list[str], list[str]]:
	from frappe.utils.scheduler import is_scheduler_disabled, is_scheduler_inactive

	problems = []
	if is_scheduler_inactive(verbose=False) and (not closed_by_operator() or is_scheduler_disabled(verbose=False)):
		problems.append("retention: the scheduler does not run on this site (bench enable-scheduler) -- no log is cleared")
	late = []
	for method, what in DAILY_JOBS.items():
		job_problems, job_late = _job_problems(method, what)
		problems += job_problems
		late += job_late
	if problems:
		# Not a delay that the next daily run ends: the late ones are problems as well.
		return problems + late, []
	return [], late


def _job_problems(method: str, what: str) -> tuple[list[str], list[str]]:
	"""(problems, late) of a daily job: not on the site, stopped, logging no runs, failed within
	CLEAN_UP_LATE days without a completed run after it; late -- not completed for CLEAN_UP_LATE
	days (its last Complete Scheduled Job Log; counted from the job's row's creation while it never
	completed)."""
	problems = []
	job = frappe.db.get_value(
		"Scheduled Job Type", {"method": method}, ["name", "creation", "stopped", "create_log"], as_dict=True
	)
	if not job:
		problems.append(f"retention: the scheduled job {method} is not on this site -- {what} does not run")
		return problems, []
	if cint(job.stopped):
		problems.append(f"retention: the scheduled job {method} is stopped -- {what} does not run")
	if not cint(job.create_log):
		problems.append(f"retention: the scheduled job {method} logs no runs -- whether it completes is not known (apply sets it)")
		return problems, []
	# The last completed run (a run that failed leaves a Failed log; one that started, Start).
	completed = frappe.db.get_value(
		"Scheduled Job Log", {"scheduled_job_type": job.name, "status": "Complete"}, "creation", order_by="creation desc"
	)
	# A run that failed within the term with none completed after it: the job runs and fails -- not
	# a delay the next daily run ends. A Failed log older than the term (a copy restored from long
	# ago) is not one: lateness alone counts then.
	failed = frappe.db.get_value(
		"Scheduled Job Log",
		{"scheduled_job_type": job.name, "status": "Failed", "creation": (">=", add_days(now_datetime(), -CLEAN_UP_LATE))},
		"creation",
		order_by="creation desc",
	)
	if failed and (not completed or get_datetime(completed) < get_datetime(failed)):
		problems.append(f"retention: {what} failed at {failed} and has not completed since -- see its Scheduled Job Log")
	since = completed or job.creation
	if since and get_datetime(since) < add_days(now_datetime(), -CLEAN_UP_LATE):
		when = f"last completed {completed}" if completed else "never completed"
		return problems, [f"retention: {what} {when} -- not done at its terms"]
	return problems, []


def _log_doctypes() -> set[str]:
	"""Every doctype of the site Log Settings can clear (not a child, not a single)."""
	names = frappe.get_all("DocType", filters={"istable": 0, "issingle": 0, "is_virtual": 0}, pluck="name")
	return {name for name in names if supports_clearing(name)}
