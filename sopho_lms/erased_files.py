# SPDX-FileCopyrightText: 2026 Egor Surov
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The files an erasure (or the payment archive's clean-up) has to delete from the disk (docs/privacy.md,
"Files on disk").

A file cannot be deleted before the commit (the transaction may be rolled back) nor in it, so the
duty is a row: `record` writes a Sopho Erased File in the transaction that deletes the File row, and
`delete_recorded` deletes the file and the row after the commit. A run that is killed or fails leaves
the row, and the next run completes it: after a repeat of the erasure, after the markers, after
sweep_orphan_files, and daily.

A row must never delete a file that is someone's again. Before the deletion:
- the file on disk is the one that was erased: its size and time of change are the row's mark. An
  upload under the freed name is another file;
- no File row names it (file_url, thumbnail_url). The locking read waits for an upload whose row is
  not committed yet. The framework stores equal contents once: an upload may take over the erased
  File's address, having looked at the disk just before its insert. So the file is first moved
  aside, the rows are read again after a pause, and a file that was taken over goes back.

A file with another mark that no row names may be an upload in progress or an orphan: it stays, and
so does the row, until a File row names it or sweep_orphan_files deletes it.

The address may name a person. It is in base64, because the erasure's steps through every text column
would otherwise rewrite it; no role reads the doctype, `privacy.export_company` leaves it out, and
no log, report or error holds an address."""

import base64
import contextlib
import os
import stat
import time

import frappe
from frappe.utils import cint, now_datetime

ERASED_FILE = "Sopho Erased File"
# The name a file has between being moved aside and deleted, in its own folder: with the row's name,
# so that the next run finds it after a kill.
ASIDE = ".sopho-erased-"
# Seconds between moving files aside and reading the File rows again: an upload that saw the file
# has inserted its row by then.
SETTLE = 1
CHUNK = 500
# A file that could not be deleted for so many days is a problem of privacy.check().
OVERDUE_DAYS = 2


def record(url, subject: str | None = None):
	"""In the transaction that deletes the File row: the file at this address is to be deleted after the
	commit. Nothing for a file that is not there, and for what is no regular file of the site's file
	folders (a link, a path out of them). Without the table (a database from before it, not migrated
	yet) the duty lives in this process alone, as long as it does."""
	path = _path(url)
	if not path:
		return
	try:
		found = os.lstat(path)
		if not stat.S_ISREG(found.st_mode):
			return
		mark = _mark(found)
	except FileNotFoundError:
		return
	except OSError:
		# There, perhaps, and not to be looked at: never deleted by its mark, and never forgotten.
		mark = ""
	entry = frappe._dict(name=frappe.generate_hash(length=20), url=url, mark=mark)
	if _has_table():
		now = now_datetime()
		frappe.db.sql(
			f"insert into `tab{ERASED_FILE}` (`name`, `creation`, `modified`, `owner`, `modified_by`, `subject`, `file`, `mark`) "
			"values (%s, %s, %s, 'Administrator', 'Administrator', %s, %s, %s)",
			(entry.name, now, now, subject, _encoded(url), mark),
		)
	else:
		_unrecorded().append(entry)
	delete_after_commit()


def delete_after_commit():
	"""Once per transaction, however many files and subjects; nothing when it is rolled back."""
	if delete_recorded not in frappe.db.after_commit._functions:
		frappe.db.after_commit.add(delete_recorded)


def delete_recorded():
	"""Delete every recorded file that may be deleted, and forget those that are done. In transactions of
	its own: called after a commit and by the daily job (scheduler_events), never within a transaction
	that has written something. Never raises: what is left is counted (left, card)."""
	from sopho_lms import privacy

	unrecorded = _unrecorded()
	entries, unrecorded[:] = list(unrecorded), []
	isolation = None
	try:
		if entries:
			_delete(entries)
		if not _has_table():
			return
		# READ COMMITTED: each look at the File rows is of now, and locks no gaps an insert would wait for.
		isolation = frappe.db.sql("select @@session.tx_isolation")[0][0].replace("-", " ")
		frappe.db.sql("set session transaction isolation level read committed")
		_end_transaction()
		names = frappe.db.sql_list(f"select `name` from `tab{ERASED_FILE}` order by `name`")
		for start in range(0, len(names), CHUNK):
			# Two runs at once: the second waits here, and finds the rows gone.
			rows = frappe.db.sql(
				f"select `name`, `file`, `mark` from `tab{ERASED_FILE}` where `name` in %s order by `name` for update",
				(tuple(names[start : start + CHUNK]),),
				as_dict=True,
			)
			for row in rows:
				row.url = _decoded(row.file)
			done, failed = _delete(rows)
			if done:
				frappe.db.sql(f"delete from `tab{ERASED_FILE}` where `name` in %s", (tuple(done),))
			if failed:
				frappe.db.sql(f"update `tab{ERASED_FILE}` set `attempts` = `attempts` + 1 where `name` in %s", (tuple(failed),))
			_end_transaction()
	except Exception as error:
		# A lock not granted, a connection lost. The rows stay for the next run. Not frappe.db.rollback():
		# it would drop the erasure's other callbacks after the commit.
		with contextlib.suppress(Exception):
			_end_transaction("rollback")
		privacy._log_after_commit("sopho_lms: the erased files were not deleted", error)
	finally:
		if isolation:
			with contextlib.suppress(Exception):
				frappe.db.sql(f"set session transaction isolation level {isolation}")


def left(subject: str | None = None) -> int | None:
	"""How many files are still to be deleted, of the subject or of the site. None: not known (no table)."""
	if not _has_table():
		return None
	where, values = (" where `subject` = %s", (subject,)) if subject else ("", ())
	# Two File rows of one file are one file.
	return len(set(frappe.db.sql_list(f"select `file` from `tab{ERASED_FILE}`{where}", values)))


def card() -> dict | None:
	"""For info(): {"left": files still to be deleted, "oldestDays": the age of the oldest in whole days,
	None without any}; None when it cannot be told."""
	count = left()
	if count is None:
		return None
	oldest = frappe.db.sql(f"select min(`creation`) from `tab{ERASED_FILE}`")[0][0]
	return {"left": count, "oldestDays": max((now_datetime() - oldest).days, 0) if oldest else None}


def check() -> list[str]:
	"""Files that could not be deleted for OVERDUE_DAYS, and access to their addresses given to a role or
	a user. One that no run has tried yet is only counted in the card: after a long suspension the next
	run deletes it, no reason to keep the site closed."""
	if not _has_table():
		return []
	problems = []
	overdue, oldest = frappe.db.sql(
		f"select count(distinct `file`), min(`creation`) from `tab{ERASED_FILE}` where `attempts` > 0 and `creation` < %s",
		(frappe.utils.add_days(now_datetime(), -OVERDUE_DAYS),),
	)[0]
	if overdue:
		problems.append(
			f"privacy: {cint(overdue)} erased file(s) could not be deleted from the disk, the oldest for "
			f"{(now_datetime() - oldest).days} days (docs/privacy.md, Files on disk)"
		)
	# The doctype names Administrator alone: without any row the framework would let System Managers in.
	roles = {row.role for row in frappe.get_meta(ERASED_FILE).permissions}
	if roles - {"Administrator"} or frappe.db.exists("DocShare", {"share_doctype": ERASED_FILE}):
		problems.append(f"privacy: {ERASED_FILE} is open to a role or a user; its addresses may name erased people")
	return problems


def awaiting() -> set[str]:
	"""The addresses of recorded files that no File row names again: erased, not the company's any more
	(privacy.export_company leaves them out)."""
	if not _has_table():
		return set()
	rows = frappe.db.sql(f"select `file`, `mark` from `tab{ERASED_FILE}`", as_dict=True)
	found = set()
	for row in rows:
		url = _decoded(row.file)
		path = _path(url)
		if path and _is_marked(path, row.mark) and not _named(url):
			found.add(url)
	return found


def _delete(entries) -> tuple[list, list]:
	"""(the names of the entries that are done, of those that are not). Done: the file is gone, or a File
	row names the address again."""
	from sopho_lms import privacy

	done, failed, aside = [], [], []
	error = None
	for entry in entries:
		path = _path(entry.url)
		if not path:
			# The folder became a link, or the like: not touched, not forgotten.
			failed.append(entry.name)
			continue
		moved = os.path.join(os.path.dirname(path), ASIDE + entry.name)
		try:
			if os.path.lexists(moved):
				# A run was killed between the move and the deletion.
				aside.append((entry, path, moved))
			elif _named(entry.url) or not _exists(path):
				done.append(entry.name)
			elif not _is_marked(path, entry.mark):
				failed.append(entry.name)
			else:
				os.rename(path, moved)
				aside.append((entry, path, moved))
		except OSError as problem:
			error = problem
			failed.append(entry.name)
	if aside:
		time.sleep(SETTLE)
	while aside:
		entry, path, moved = aside[0]
		try:
			if _named(entry.url):
				# Taken over by an upload that saw it. (A name that is taken now is that upload's file.)
				if not _put_back(moved, path):
					os.unlink(moved)
			elif _is_marked(moved, entry.mark) or not _exists(moved):
				os.unlink(moved)
			else:
				# Exchanged for another file just before the move.
				_put_back(moved, path)
				failed.append(entry.name)
				aside.pop(0)
				continue
			done.append(entry.name)
		except FileNotFoundError:
			done.append(entry.name)
		except OSError as problem:
			error = problem
			failed.append(entry.name)
		except Exception:
			# The File rows could not be read (a lock not granted): whose the files are is not known.
			for _entry, path, moved in aside:
				with contextlib.suppress(OSError):
					_put_back(moved, path)
			raise
		aside.pop(0)
	if error:
		privacy._log_after_commit("sopho_lms: an erased file could not be removed", error)
	return done, failed


def _put_back(moved: str, path: str) -> bool:
	"""The file under its name again; False when another file has the name now, which is never replaced."""
	try:
		os.link(moved, path)
	except FileExistsError:
		return False
	except OSError:
		# A file system without hard links.
		if os.path.lexists(path):
			return False
		os.rename(moved, path)
		return True
	os.unlink(moved)
	return True


def _named(url: str) -> bool:
	"""Whether a File row names the address. The first read is a locking one, by the index of file_url: it
	waits for an insert that is not committed. thumbnail_url has no index and is read plainly: a new
	thumbnail is a new file, and a copied one stands in a row whose file_url was waited for. The database
	compares without regard to case; the disk does not."""
	for field, lock in (("file_url", " lock in share mode"), ("thumbnail_url", "")):
		if url in frappe.db.sql_list(f"select `{field}` from `tabFile` where `{field}` = %s{lock}", (url,)):
			return True
	return False


def _path(url) -> str | None:
	"""The file's path as the address says it; None outside the site's file folders and where a link is on
	the way inside them."""
	from sopho_lms import privacy

	resolved = privacy._file_path(url)
	if not resolved:
		return None
	folder, rest = (("private", "files"), url[len("/private/files/") :]) if url.startswith("/private/") else (("public", "files"), url[len("/files/") :])
	path = os.path.normpath(os.path.join(os.path.realpath(frappe.get_site_path(*folder)), rest))
	if path == resolved:
		return path
	return None


def _exists(path: str) -> bool:
	try:
		os.lstat(path)
	except FileNotFoundError:
		return False
	return True


def _mark(found: os.stat_result) -> str:
	return f"{found.st_size}:{found.st_mtime_ns}"


def _is_marked(path: str, mark: str | None) -> bool:
	"""Whether the regular file at the path is the one marked. A copy of the files keeps the time of
	change, some only its whole seconds."""
	try:
		found = os.lstat(path)
	except FileNotFoundError:
		return False
	if not mark or not stat.S_ISREG(found.st_mode):
		return False
	if _mark(found) == mark:
		return True
	size, changed = (int(part) for part in mark.split(":"))
	second = 10**9
	return found.st_size == size and found.st_mtime_ns % second == 0 and found.st_mtime_ns // second == changed // second


def _encoded(url: str) -> str:
	return base64.b64encode(url.encode("utf-8", "surrogatepass")).decode()


def _decoded(text: str) -> str:
	return base64.b64decode(text).decode("utf-8", "surrogatepass")


def _unrecorded() -> list:
	if not hasattr(frappe.local, "unrecorded_erased_files"):
		frappe.local.unrecorded_erased_files = []
	return frappe.local.unrecorded_erased_files


def _has_table() -> bool:
	from sopho_lms import privacy

	return privacy._has_table(ERASED_FILE)


def _end_transaction(how: str = "commit"):
	"""Without frappe.db's callbacks: this runs among those after the caller's commit."""
	frappe.db.sql(how)
	frappe.db.begin()
