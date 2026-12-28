# SPDX-FileCopyrightText: 2026 Egor Surov
# SPDX-License-Identifier: AGPL-3.0-or-later

def execute():
	"""The first value of the sign-in by an e-mailed link on an existing site. A patch, not a step of every
	migrate: a site whose operator switches it on keeps it on."""
	from sopho_lms import sign_in

	sign_in.switch_off_email_link()
