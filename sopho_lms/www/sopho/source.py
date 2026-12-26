# SPDX-FileCopyrightText: 2026 Egor Surov
# SPDX-License-Identifier: AGPL-3.0-or-later

from sopho_lms import page_style, source_page

no_cache = 1


def get_context(context):
	"""/sopho/source: what the site runs and where its source is (source_page.py)."""
	return page_style.lms_links(source_page.page_context(context))
