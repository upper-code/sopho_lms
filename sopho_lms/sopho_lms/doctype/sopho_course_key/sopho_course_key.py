# SPDX-FileCopyrightText: 2026 Egor Surov
# SPDX-License-Identifier: AGPL-3.0-or-later

from frappe.model.document import Document


class SophoCourseKey(Document):
	"""A course's context key (sopho_lms.course_key): written only there, never through a form."""
