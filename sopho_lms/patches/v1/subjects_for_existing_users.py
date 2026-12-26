# SPDX-FileCopyrightText: 2026 Egor Surov
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Every user gets their subject (privacy.py): from this version on a subject is made with the
user (User.after_insert), not on the person's first launch -- the operator's system of record may address a
person by it before any launch, and a backup taken before their first launch holds it. The users from
before get theirs here (but Administrator and Guest); a user with one keeps it. Safe to run again
(privacy.ensure_subjects)."""


def execute():
	from sopho_lms import privacy

	privacy.ensure_subjects()
