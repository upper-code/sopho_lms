# SPDX-FileCopyrightText: 2026 Egor Surov
# SPDX-License-Identifier: AGPL-3.0-or-later

"""What the site's operator and their tooling call on a site: info(), the readiness card; the privacy
functions (capability privacy.v1: privacy.py); apply_uploads (the uploads' list again after a restore); email_link_sign_in (sign_in.py);
the commands after a restore (restore_ops.py). The operations on a whole site (capability siteOps.v1)
are in site_operations.py. The module's name and its functions' are a contract with that tooling.

They are run through this app's command (commands.py), as the bench's user (never root): `bench --site
<site> sopho-lms <function> --input <file.json>` -- the arguments are a JSON object in a file (or on
stdin), never Python on a command line; the command runs the privacy writes under READ COMMITTED,
commits after the function (rolls back a fault) and prints its JSON answer on stdout. (bench execute
evaluates --kwargs as Python, runs a failed function a second time and takes everything as one argument:
not for these.) Every answer is JSON; the privacy reports carry no personal data -- but
export_subject's, which is the export."""

import traceback

import frappe


def info() -> dict:
	"""{"version", "capabilities", "ownerPolicy", "ownerPolicyProblems", "egressProblems",
	"privacyProfiles", "privacyProblems", "erasedFiles", "retentionLate", "privacyOpen", "publicSurfaces", "emailLinkSignIn",
	"paymentRetentionYears", "paymentArchiveReaders", "connector"}: the app's version, the
	capabilities offered to the operator's tooling (privacy.v1, siteOps.v1), the version of the
	server-side limits on what the site's owner may set (owner_policy.POLICY_VERSION) -- a site
	whose limits are older than the operator requires is not ready for an owner -- and how many
	problems the policy's checks find on this site ({"policy", "stored", "systemManagerOwners",
	"uploads"}: always these four, counts, None for a check that failed; owner_policy.readiness) -- a
	site with any is not ready for an owner either -- and how many problems egress.check() finds
	(egressProblems: what would let the site call out by itself -- Flow, MCP and the MCP gateway's
	client open again too (closed_features) -- but the keys of egress.REPORTED_CONFIG; 0 on a ready
	site), the erase profiles this site runs (privacyProfiles: every released one) and how many problems
	privacy.check() finds (privacyProblems: a link to a user erase profile 1 does not classify, a
	database it was not written for, innodb_snapshot_isolation ON, a surface open to guests, a log
	kept longer than retention.RETENTION, a scheduler that does not run the daily clean-ups --
	the operator's own pause of a closed site is not one --, Frappe's self-service requests back, the
	payment archive's fields, permissions, clean-up or RQ terms, an erased file that could not be deleted
	for days; 0 on a ready site), the erased people's files still on the disk (erasedFiles:
	{"left": how many, "oldestDays": since when, None without any}; None when it cannot be told), how many daily
	clean-ups are late while the scheduler and their jobs are otherwise in order (retentionLate:
	retention.late_jobs: any integer >= 0 is a lateness, not a damaged card -- two clean-ups today,
	so 0-2 in practice; a late one is a privacy problem when anything else of the scheduler is not.
	A site just made, resumed or restored is late until its scheduler had the time to run: worth an alarm after a
	day or two, no reason to keep it closed), what privacy.v1 still lacks on this version (privacyOpen: privacy.OPEN
	-- empty now; a site with any takes no real data, docs/operations.md), the surfaces the company opened to guests
	(publicSurfaces: public_access.opened(), names of public_access.SURFACES), whether the sign-in by an e-mailed
	link is on (emailLinkSignIn: None when it cannot be read), the term of the payment archive in
	years (paymentRetentionYears: 6, or the company's shorter one, 0 when it keeps none) and how many enabled users
	hold its role (paymentArchiveReaders: a count, no names), and the connector interface (connector: {"interface":
	the version this sopho_lms offers, "problems": what connector.check_connectors finds on this site -- None when
	the check fails, "connectors": the installed apps that declare an interface}; a site whose connector's version
	differs has problems). The readiness card shows them. The counts run the policy's checks (metadata of LMS's
	doctypes, scans of stored badges, batches and events): a call for the card, not for frequent polling."""
	from sopho_lms import (
		__version__,
		connector,
		owner_policy,
		privacy,
		public_access,
		retention,
		sign_in,
		site_operations,
	)

	# privacyProblems and retentionLate split one reading of the scheduler's state, never two.
	with retention.one_scheduler_state():
		return {
			"version": __version__,
			"capabilities": [privacy.CAPABILITY, site_operations.CAPABILITY],
			"ownerPolicy": owner_policy.POLICY_VERSION,
			"ownerPolicyProblems": owner_policy.readiness(),
			"egressProblems": _count_problems("egress", "sopho_lms.egress.card_problems"),
			"privacyProfiles": list(privacy.PROFILES),
			"privacyProblems": _count_problems("privacy", "sopho_lms.privacy.check"),
			"erasedFiles": _erased_files(),
			"retentionLate": _count_problems("retention", "sopho_lms.retention.late_jobs"),
			"privacyOpen": list(privacy.OPEN),
			"publicSurfaces": public_access.opened(),
			"emailLinkSignIn": _read("email_link", sign_in.email_link_is_on),
			"paymentRetentionYears": privacy.payment_retention_years(),
			"paymentArchiveReaders": privacy.payment_archive_readers(),
			"connector": connector.status_card(),
		}


# --- privacy.v1 (privacy.py) ------------------------------------------------------------------


def export_subject(sub: str) -> dict:
	"""Everything the site holds about the subject's person (the export itself: personal data)."""
	from sopho_lms import privacy

	return privacy.export_subject(sub)


def restrict_subject(sub: str, operation: str | None = None) -> dict:
	"""Restrict the subject (sticky): the user disabled, sessions dropped, no launch or result in
	their name. operation -- an id of the caller's own (a task, a case), echoed in the report."""
	from sopho_lms import privacy

	return privacy.restrict_subject(sub, operation=operation)


def erase_subject(sub: str, profile: int = 1, operation: str | None = None) -> dict:
	"""Erase the subject under the erase profile (every released one is kept: privacyProfiles)."""
	from sopho_lms import privacy

	return privacy.erase_subject(sub, profile=profile, operation=operation)


def apply_markers(markers=None, path: str | None = None) -> dict:
	"""The markers file of the operator's system of record (sopho.lms-site-privacy-markers.v1, or its list of markers;
	path: the file's absolute path) applied after a restore: idempotent, an unknown subject
	skipped."""
	from sopho_lms import privacy

	return privacy.apply_markers(markers, path=path)


def subject_of(email: str) -> dict:
	"""The subject of the site's user with this address (read-only; the report holds the subject
	and its flags, not the address) -- how the operator finds the sub of a person whose
	request names them by address."""
	from sopho_lms import privacy

	return privacy.subject_of(email)


def sweep_orphan_files(dry_run: bool = False) -> dict:
	"""Delete (or count) the files on disk that no File row names."""
	from sopho_lms import privacy

	return privacy.sweep_orphan_files(dry_run=dry_run)


def export_company(directory: str) -> dict:
	"""Write the company's data into directory (absolute, new or empty)."""
	from sopho_lms import privacy

	return privacy.export_company(directory)


# --- The site's profile (owner_policy.py) ------------------------------------------------------


def apply_uploads() -> dict:
	"""System Settings.allowed_file_extensions set as after every migrate (owner_policy.apply_uploads:
	normalized, no scriptable type, the default list for an empty one) -- for the operator after a
	restore of a database from before, through `bench --site <site> sopho-lms apply_uploads`
	(commands.py: committed after it). {"status": "applied", "changed": whether the list was
	rewritten, "allowedFileExtensions": the list now, "uploads": owner_policy.upload_problems'
	count of the list read after the write, 0}."""
	from sopho_lms import owner_policy

	# The lock apply_uploads takes, taken first: nothing saved between this read and its write.
	before = frappe.db.get_single_value("System Settings", owner_policy.UPLOADS_FIELD, cache=False, for_update=True) or ""
	owner_policy.apply_uploads()
	after = frappe.db.get_single_value("System Settings", owner_policy.UPLOADS_FIELD, cache=False, for_update=True) or ""
	return {
		"status": "applied",
		"changed": before != after,
		"allowedFileExtensions": after.splitlines(),
		# The value as written, not a cache's: the count is of this list.
		"uploads": len(owner_policy.upload_problems(after)),
	}


def email_link_sign_in(on: bool | None = None) -> dict:
	"""The sign-in by an e-mailed link: whether it is on ({"status": "ok", "on"}), or switched
	({"status": "applied", "on", "changed"}). Refused: invalidOn; onlyWayIn, switching it off while the
	password sign-in is off and no other way in is on."""
	from sopho_lms import sign_in

	return sign_in.set_email_link(on)


# --- The operator's commands after a restore (restore_ops.py) --------------------------------


def mark_lost(placement: str, restore: str | None = None) -> dict:
	"""The placement is lost at the tool (its database rolled back past it): it launches no one and
	its author places the exam anew as its next issue."""
	from sopho_lms import restore_ops

	return restore_ops.mark_lost(placement, restore=restore)


def mark_successor_lost(placement: str, restore: str | None = None) -> dict:
	"""The tool replaced the placement with an issue this site lost in a restore."""
	from sopho_lms import restore_ops

	return restore_ops.mark_successor_lost(placement, restore=restore)


def dangling_placement_links(course: str) -> dict:
	"""Links in the course's lessons to placements this site does not have."""
	from sopho_lms import restore_ops

	return restore_ops.dangling_placement_links(course)


def record_manual_result(
	placement: str,
	member: str,
	timestamp: str,
	score_given: float | None = None,
	score_maximum: float | None = None,
	comment: str | None = None,
) -> dict:
	"""A result written by the operator with the source Manual at a historical time (a pass a
	restore lost)."""
	from sopho_lms import restore_ops

	return restore_ops.record_manual_result(
		placement, member, timestamp, score_given=score_given, score_maximum=score_maximum, comment=comment
	)


def _count_problems(name: str, check: str) -> int | None:
	"""How many problems a check finds (egress.check: what would let the site call out by itself --
	a switch turned back, a key in the config, a call site nobody reviewed; privacy.check: what
	erase profile 1 does not classify); None when the check fails."""
	return _read(name, lambda: len(frappe.get_attr(check)()))


def _erased_files() -> dict | None:
	from sopho_lms import erased_files

	return _read("erased_files", erased_files.card)


def _read(name: str, read):
	"""What the reading of the card's part returns, None when it fails."""
	# Reads only; a savepoint keeps a failed read from spoiling the caller's transaction (Postgres),
	# as in owner_policy.readiness.
	savepoint = f"sopho_{name}_readiness"
	try:
		frappe.db.savepoint(savepoint)
		value = read()
		frappe.db.release_savepoint(savepoint)
		return value
	except Exception as error:
		from sopho_lms import privacy

		try:
			frappe.db.rollback(save_point=savepoint)
		except Exception:
			pass
		# Not the traceback, Frappe's default: its text and locals may hold the path of an erased person's
		# file. Where it failed is code alone.
		frames = traceback.extract_tb(error.__traceback__)
		where = "\n".join(f"{frame.filename}:{frame.lineno}, {frame.name}" for frame in frames)
		frappe.log_error(title=f"sopho_lms: the {name} check of the readiness card failed", message=f"{privacy.error_code(error)}\n{where}")
		return None
