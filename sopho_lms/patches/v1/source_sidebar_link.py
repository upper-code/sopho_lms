# SPDX-FileCopyrightText: 2026 Egor Surov
# SPDX-License-Identifier: AGPL-3.0-or-later

def execute():
	"""The sidebar's link to the page about the app's source, on sites installed before it. A patch, not
	a step of every migrate: a site that takes the link off keeps it off."""
	from sopho_lms import install, source_page

	install.add_sidebar_link(source_page.PAGE)
