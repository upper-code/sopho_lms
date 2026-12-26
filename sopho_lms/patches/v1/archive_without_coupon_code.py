# SPDX-FileCopyrightText: 2026 Egor Surov
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Sopho Archived Payment's coupon_code column dropped (erase profile 1: the coupon's code
is not kept -- it may be a person's name; the coupon stays by its id). Frappe keeps a column its
doctype lost, with its values: a site migrated from before keeps the codes otherwise."""

import frappe

ARCHIVE = "Sopho Archived Payment"


def execute():
	# Read from the schema itself, not Frappe's cache of a table's columns.
	if frappe.db.sql(
		"select 1 from information_schema.columns where table_schema = database() and table_name = %s and column_name = 'coupon_code'",
		(f"tab{ARCHIVE}",),
	):
		frappe.db.sql_ddl(f"alter table `tab{ARCHIVE}` drop column `coupon_code`")
