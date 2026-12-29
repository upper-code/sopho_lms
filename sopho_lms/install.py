# SPDX-FileCopyrightText: 2026 Egor Surov
# SPDX-License-Identifier: AGPL-3.0-or-later

import frappe

RESULTS_ROUTE = "/sopho/results"
# The links this app puts into the LMS sidebar.
SIDEBAR_LINKS = (
	{"route": RESULTS_ROUTE, "title": "Sopho", "icon": "award"},
	# The page about the app's source (source_page.PAGE): the SPA prints no footer an app could fill.
	{"route": "/sopho/source", "title": "Source code", "icon": "code"},
)


def after_install():
	for link in SIDEBAR_LINKS:
		add_sidebar_link(link["route"])
	# The users the site had before this app (Frappe marks an app's patches done on install, without
	# running them: subjects_for_existing_users does not run here).
	from sopho_lms import privacy, sign_in

	privacy.ensure_subjects()
	# Once: what the operator decides later stays (patches/v1/email_link_sign_in for the sites from before).
	sign_in.switch_off_email_link()
	after_migrate()


def after_sync():
	"""After the installer has made the scheduled jobs (sync_jobs runs after after_install): the
	daily clean-ups log their runs (retention.check reads the last completed one) from the first
	day, not from the first migrate; the closed modules' jobs are stopped from the first day too."""
	from sopho_lms import closed_features, retention

	# Each under a savepoint, as after_migrate's steps: a failed step undone to it is logged (Error
	# Log) and the install goes on -- every migrate runs both again (retention.apply, closed_features.apply), and
	# closed_features.check() reports a closed module's job still running meanwhile.
	for name, step in (
		("retention.log_daily_jobs", retention.log_daily_jobs),
		# The closed modules' jobs, made by the same sync (closed_features: Flow's, the trial feedback's).
		("closed_features.stop_jobs", closed_features.stop_jobs),
	):
		try:
			frappe.db.savepoint("sopho_after_sync")
			step()
			frappe.db.release_savepoint("sopho_after_sync")
		except Exception as error:
			# Only a step undone to its savepoint lets the install go on: a rollback that fails (the
			# database lost the transaction -- a deadlock, a lock wait timeout with
			# innodb_rollback_on_timeout) fails the install with the step's error, as before.
			try:
				frappe.db.rollback(save_point="sopho_after_sync")
			except Exception as lost:
				raise error from lost
			frappe.log_error(title=f"sopho_lms: {name} failed after the install's sync of the jobs")


def after_app_install(app_name=None):
	from sopho_lms import privacy

	privacy.ensure_subjects()


def after_migrate():
	"""Say loudly when the LMS just installed no longer offers what sopho_lms relies on -- above
	all a new module that imports save_progress, i.e. a new URL to the un-gated original -- or
	when the installed connector was written for another connector interface. Not
	raised: a failed migrate would leave the site half-migrated; the review of an update
	(docs/development.md; bench run-tests --app sopho_lms) fails on the same check. The exception is the first step,
	reissue.ensure_group_index: it raises, as without the index every reissue group's read fails."""
	from sopho_lms import (
		branding,
		closed_features,
		connector,
		cross_site,
		egress,
		ip_limits,
		lms_compat,
		owner_policy,
		privacy,
		privacy_requests,
		reissue,
		retention,
		site_address,
		source_page,
	)

	# First, before the savepoints below: a rename or an add is DDL, which commits the transaction.
	# Raised, unlike the reports below: without the index every reissue group's read fails.
	reissue.ensure_group_index()
	# The connector's site config keys are not asked here: its own migrate, which may run after this
	# one, writes them (check_connectors, config); the readiness card asks.
	problems = lms_compat.check() + connector.check_connectors(config=False) + cross_site.check() + ip_limits.check()
	problems += source_page.check() + site_address.check()
	# The switches of what Frappe would send out by itself (egress.py): Frappe's install and an
	# update may turn them back on. Each step under a savepoint, as the owner policy's checks below:
	# a failed query (Postgres) must not spoil the migrate's transaction, and a failed step is
	# reported, never the migrate failed; check() reports what the switches did not set.
	for part, step, run in (
		("egress", "apply_switches", egress.apply_switches),
		("egress", "use_local_pdf_generator", egress.use_local_pdf_generator),
		# Which types may be uploaded (a new site's list is empty: any type, .html and .svg too).
		("owner policy", "apply_uploads", owner_policy.apply_uploads),
		("egress", "use_own_certificate", egress.use_own_certificate),
		# Flow switched off, MCP off, LMS's OAuth client of the MCP gateway (LMS's after_migrate, before
		# this one, makes it again) deleted (closed_features.py); egress.check() reports what is open.
		("closed features", "apply", closed_features.apply),
		("egress", "check", egress.check),
		# The site's privacy defaults (docs/site-policy.md, docs/privacy.md): how long Frappe's logs are
		# kept, Frappe's self-service requests switched off. privacy.check() reports what they did not set.
		("retention", "apply", retention.apply),
		("privacy requests", "apply", privacy_requests.apply),
		# The site's name while nobody has set one (branding.py).
		("branding", "apply", branding.apply),
	):
		try:
			frappe.db.savepoint("sopho_after_migrate_egress")
			problems += run() or []
			frappe.db.release_savepoint("sopho_after_migrate_egress")
		except Exception as error:
			try:
				frappe.db.rollback(save_point="sopho_after_migrate_egress")
			except Exception:
				pass
			problems.append(f"{part}: {step} failed: {error!r}"[:300])
	# What would show the upstream project's name to the site's people (branding.py), after its apply:
	# reported here and by the tests, never counted in the readiness card -- a branding regression
	# makes no site unready. Read-only, under a savepoint as the steps above (a failed query on Postgres must
	# not spoil the migrate's transaction); it reports its own failure.
	try:
		frappe.db.savepoint("sopho_after_migrate_branding")
		problems += branding.check()
		frappe.db.release_savepoint("sopho_after_migrate_branding")
	except Exception as error:
		try:
			frappe.db.rollback(save_point="sopho_after_migrate_branding")
		except Exception:
			pass
		problems.append(f"branding: check failed: {error!r}"[:300])
	# The owner policy's checks report their own failures; they never take the others' report away
	# or fail the migrate.
	# Each under a savepoint: a failed query (Postgres) must not spoil the migrate's transaction.
	# Every user's subject (privacy.ensure_subjects): one made past the hooks is made here.
	try:
		frappe.db.savepoint("sopho_after_migrate_subjects")
		privacy.ensure_subjects()
		frappe.db.release_savepoint("sopho_after_migrate_subjects")
	except Exception as error:
		try:
			frappe.db.rollback(save_point="sopho_after_migrate_subjects")
		except Exception:
			pass
		problems.append(f"privacy: ensure_subjects failed: {error!r}"[:300])
	# The daily clean-ups late (retention.late_jobs, the card's retentionLate) are reported too: not
	# a privacy problem, but the operator sees them here. One reading of the scheduler's state for
	# privacy.check and late_jobs (retention.one_scheduler_state), as the card's.
	with retention.one_scheduler_state():
		for owner_check in (owner_policy.check, owner_policy.stored_problems, privacy.check, retention.late_jobs):
			try:
				frappe.db.savepoint("sopho_after_migrate_check")
				problems += owner_check()
				frappe.db.release_savepoint("sopho_after_migrate_check")
			except Exception as error:
				try:
					frappe.db.rollback(save_point="sopho_after_migrate_check")
				except Exception:
					pass
				problems.append(f"{owner_check.__module__}.{owner_check.__name__} failed: {error!r}"[:300])
	# The one problem that makes writes fail, and that one line of the database server's configuration
	# ends: first, and apart from the rest.
	database = [problem for problem in problems if problem == privacy.SNAPSHOT_PROBLEM]
	if database:
		print(f"sopho_lms: the database server must be changed:\n{privacy.SNAPSHOT_REMEDY}")
		problems = [*database, *(problem for problem in problems if problem != privacy.SNAPSHOT_PROBLEM)]
	if problems:
		text = "\n".join(problems)
		if rest := problems[len(database) :]:
			print("sopho_lms: compatibility problems:", *rest, sep="\n")
		frappe.log_error(title="sopho_lms: compatibility problems", message=text)


def add_sidebar_link(route: str):
	"""One of SIDEBAR_LINKS in the LMS sidebar: LMS's own Route row (LMS Settings -> sidebar_items),
	so the SPA shows it without any change to the SPA."""
	link = next(link for link in SIDEBAR_LINKS if link["route"] == route)
	settings = frappe.get_single("LMS Settings")
	# Only a step undone to its savepoint lets the caller go on (after_sync).
	savepoint = "sopho_sidebar_link"

	def undo(error):
		try:
			frappe.db.rollback(save_point=savepoint)
		except Exception as lost:
			raise error from lost

	if any(row.item_type == "Route" and row.route == route for row in settings.sidebar_items):
		return
	row = settings.append(
		"sidebar_items",
		{"item_type": "Route", **link, "open_in_new_window": 0},
	)
	frappe.db.savepoint(savepoint)
	try:
		settings.save(ignore_permissions=True)
		return
	except Exception as error:
		undo(error)
	try:
		# A value stored in LMS Settings that LMS refuses today: the row alone.
		row.db_insert()
		frappe.clear_cache(doctype="LMS Settings")
	except Exception as error:
		# A navigation link is not worth failing the install for.
		undo(error)
		frappe.log_error(title="sopho_lms: could not add the sidebar link")
