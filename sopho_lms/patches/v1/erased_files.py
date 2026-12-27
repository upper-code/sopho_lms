# SPDX-FileCopyrightText: 2026 Egor Surov
# SPDX-License-Identifier: AGPL-3.0-or-later


def execute():
	"""Nothing to bring up to date: the table of the files still to delete (erased_files.py) is made by the
	migrate itself, and what earlier erasures left on the disk is known to sweep_orphan_files alone. The
	entry is here so that a database without the table counts as older than the code (after_restore's
	patchesPending)."""
