# SPDX-FileCopyrightText: 2026 Egor Surov
# SPDX-License-Identifier: AGPL-3.0-or-later

"""After the app is removed from a site: what of LMS's would no longer work without it is put back --
the certificates' print format, and the sidebar's links to this app's pages. The site's settings this app
tightened (log terms, upload types, the switches of outgoing calls and closed features) stay as they
are: they are the site's, and loosening them is its operator's decision."""

import frappe


def before_uninstall():
	"""Only notes that the app is here: `uninstall-app --force` runs the hooks also on a site without it."""
	frappe.flags.sopho_lms_was_installed = "sopho_lms" in frappe.get_installed_apps()


def after_uninstall():
	"""Not before the removal: the framework's dry run (`uninstall-app --dry-run`) runs an app's hooks
	too, and commits what they write. After it, a dry run is told by the app still being installed. The
	removal has committed by now, so this commits itself."""
	if not frappe.flags.sopho_lms_was_installed or "sopho_lms" in frappe.get_installed_apps():
		return
	restore_certificate()
	remove_sidebar_links()
	frappe.db.commit()


def restore_certificate():
	"""LMS's certificate format enabled again, and in the place of this app's, which goes with the app:
	as LMS Certificate's default and on the issued certificates. Another default that a System Manager
	chose stays. Written past the documents' hooks, as egress.use_own_certificate wrote them."""
	from sopho_lms.egress import CERTIFICATE_DOCTYPE, CERTIFICATE_FORMAT, LMS_CERTIFICATE_FORMAT

	if not frappe.db.exists("Print Format", LMS_CERTIFICATE_FORMAT):
		return
	frappe.db.set_value("Print Format", LMS_CERTIFICATE_FORMAT, "disabled", 0)
	default = {"doc_type": CERTIFICATE_DOCTYPE, "property": "default_print_format", "value": CERTIFICATE_FORMAT}
	if frappe.db.exists("Property Setter", default):
		frappe.db.set_value("Property Setter", default, "value", LMS_CERTIFICATE_FORMAT)
	if frappe.db.exists(CERTIFICATE_DOCTYPE, {"template": CERTIFICATE_FORMAT}):
		frappe.db.set_value(
			CERTIFICATE_DOCTYPE, {"template": CERTIFICATE_FORMAT}, "template", LMS_CERTIFICATE_FORMAT, update_modified=False
		)
	frappe.clear_cache(doctype="Print Format")
	frappe.clear_cache(doctype=CERTIFICATE_DOCTYPE)


def remove_sidebar_links():
	"""Every link to this app's pages, also one the site made itself: the pages are gone with the app.
	Deleted as rows, not by saving LMS Settings: a value stored there that LMS or a policy refuses
	today must not stop the removal."""
	from sopho_lms.install import SIDEBAR_LINKS

	frappe.db.delete(
		"LMS Sidebar Item",
		{"parenttype": "LMS Settings", "item_type": "Route", "route": ("in", [link["route"] for link in SIDEBAR_LINKS])},
	)
	frappe.clear_cache(doctype="LMS Settings")
