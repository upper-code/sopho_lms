# SPDX-FileCopyrightText: 2026 Egor Surov
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Sopho External Result.source: the label AGS, which named the protocol the connector receives
results by, became External -- sopho_lms knows no protocol (docs/connector-interface.md). Rows
stored with AGS (only on test sites: the interface had not been installed for use) are relabelled;
nothing else of a result changes. One UPDATE, not batches as score_state: safe while no site in use
has such rows (none can: AGS is no longer taken)."""

import frappe


def execute():
	frappe.db.sql(
		"update `tabSopho External Result` set `source` = 'External' where `source` = 'AGS'"
	)
