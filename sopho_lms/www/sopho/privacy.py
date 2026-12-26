# SPDX-FileCopyrightText: 2026 Egor Surov
# SPDX-License-Identifier: AGPL-3.0-or-later

from sopho_lms import page_style
from sopho_lms.privacy_requests import page_context

no_cache = 1


def get_context(context):
	"""/sopho/privacy: a person's request about their data, to the company (privacy_requests.py)."""
	return page_style.lms_links(page_context(context))
