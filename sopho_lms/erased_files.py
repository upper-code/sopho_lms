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
- the file on disk is the one that was erased: its size and time of change are the row's mark, with a
  hash for a copy that kept whole seconds only. An upload under the freed name is another file;
- no File row names it (file_url, thumbnail_url).

The framework stores equal contents once: an upload may take over the erased File's address, having looked
at the disk before its insert. No lock covers that, so both sides look twice. The deletion moves the file
aside and reads the rows again, waiting for uncommitted ones: a file that was taken over goes back. The
upload looks at the disk again after its insert (keep_uploaded_file, the hook of File): when the file is gone,
or the name already another upload's, its content is written again. Whichever comes first, one of the two
sees the other. No step replaces a file that has a name, and none deletes one it cannot tell: it stays
recorded.

A file with another mark that no row names may be an upload in progress or an orphan: it stays, and
so does the row, until a File row names it or sweep_orphan_files deletes it.

The address may name a person. It is in base64, because the erasure's steps through every text column
would otherwise rewrite it; no role reads the doctype, `privacy.export_company` leaves it out, and
no log, report or error holds an address."""

import base64
import contextlib
import errno
import hashlib
import os
import re
import stat

import frappe
from frappe import _
from frappe.utils import add_days, now_datetime

ERASED_FILE = "Sopho Erased File"
DAILY_JOB = "sopho_lms.erased_files.delete_recorded"
# The name a file has between being moved aside and deleted, in its own folder: with the row's name,
# so that the next run finds it after a kill.
ASIDE = ".sopho-erased-"
# The name of an upload's file while it is written again.
DRAFT = ".sopho-upload-"
# A run gives up after so many files whose rows it could not read (each may have waited for a lock).
FAULTS = 3
# A file that could not be deleted for so many days is a problem of privacy.check().
OVERDUE_DAYS = 2


def record(url, subject: str | None = None, digest: str | None = None):
	"""In the transaction that deletes the File row: the file at this address is to be deleted after the
	commit. digest: the content's MD5, the framework's content_hash, when it is known. Nothing for a file
	that is not there, and for what is no regular file of the site's file folders (a link, a path out of
	them). One that cannot be looked at is a fault: the erasure would promise what nobody can keep. Without
	the table (a database from before it, not migrated yet) the duty lives in this process alone, as long
	as it does."""
	path = _path(url)
	if not path:
		return
	try:
		found = os.lstat(path)
	except (FileNotFoundError, NotADirectoryError):
		return
	except OSError as error:
		if error.errno == errno.ENAMETOOLONG:
			return
		raise
	if not stat.S_ISREG(found.st_mode):
		return
	if not digest:
		# A thumbnail, or a File row without the hash.
		with contextlib.suppress(OSError):
			digest = _digest(path)
	entry = frappe._dict(name=frappe.generate_hash(length=20), url=url, mark=f"{found.st_size}:{found.st_mtime_ns}:{digest or ''}")
	if _has_table():
		now = now_datetime()
		frappe.db.sql(
			f"insert into `tab{ERASED_FILE}` (`name`, `creation`, `modified`, `owner`, `modified_by`, `subject`, `file`, `mark`) "
			"values (%s, %s, %s, 'Administrator', 'Administrator', %s, %s, %s)",
			(entry.name, now, now, subject, _encoded(url), entry.mark),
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
	its own, one per file: called after a commit and by the daily job (scheduler_events), never within a
	transaction that has written something. Never raises: what is left is counted (left, card)."""
	from sopho_lms import privacy

	unrecorded = _unrecorded()
	entries, unrecorded[:] = list(unrecorded), []
	isolation = failure = None
	try:
		for entry in entries:
			try:
				_complete(entry)
			except Exception as error:
				failure = error
		if not _has_table():
			return
		# READ COMMITTED: each look at the File rows is of now, and locks no gaps an insert would wait for.
		isolation = frappe.db.sql("select @@session.tx_isolation")[0][0].replace("-", " ")
		frappe.db.sql("set session transaction isolation level read committed")
		_end_transaction()
		faults = 0
		# Those that failed before come last: they hold up nobody.
		for name in frappe.db.sql_list(f"select `name` from `tab{ERASED_FILE}` order by `attempts`, `creation`, `name`"):
			try:
				# Two runs at once: the second waits here, and finds the row gone.
				rows = frappe.db.sql(
					f"select `name`, `file`, `mark` from `tab{ERASED_FILE}` where `name` = %s for update", (name,), as_dict=True
				)
				if rows and _complete(frappe._dict(rows[0], url=_decoded(rows[0].file))):
					frappe.db.sql(f"delete from `tab{ERASED_FILE}` where `name` = %s", (name,))
				elif rows:
					_count_attempt(name)
			except Exception as error:
				failure = error
				_end_transaction("rollback")
				_count_attempt(name)
				# Not the file but its rows: a lock that is held may hold the next ones up as well.
				faults += not isinstance(error, OSError)
			_end_transaction()
			if faults >= FAULTS:
				break
	except Exception as error:
		# The connection lost. The rows stay for the next run. Not frappe.db.rollback(): it would drop the
		# erasure's other callbacks after the commit.
		failure = error
		with contextlib.suppress(Exception):
			_end_transaction("rollback")
	finally:
		if isolation:
			# Before the next transaction begins: a level is that of the transactions after it.
			with contextlib.suppress(Exception):
				frappe.db.sql(f"set session transaction isolation level {isolation}")
				_end_transaction()
		if failure:
			privacy._log_after_commit("sopho_lms: an erased file could not be removed", failure)


def _count_attempt(name: str):
	frappe.db.sql(f"update `tab{ERASED_FILE}` set `attempts` = `attempts` + 1 where `name` = %s", (name,))


def keep_uploaded_file(doc, method=None):
	"""File, on_update: the address this row was given had the file when the framework looked, before the
	row was written. If the file was deleted in between (_complete), the upload's content is written again;
	if another upload has the name since, under a name of its own. A row without content (a copied
	attachment) is refused, as the framework refuses one whose file is not there."""
	path = _path(doc.file_url) if not doc.is_folder else None
	if not path:
		return
	new = doc.flags.in_insert
	thumbnail = _path(doc.thumbnail_url)
	if new and thumbnail and not _exists(thumbnail):
		doc.db_set("thumbnail_url", None, update_modified=False)
	content = getattr(doc, "_content", None) if new else None
	if content:
		content = content.encode() if isinstance(content, str) else content
		digest = hashlib.md5(content, usedforsecurity=False).hexdigest()
		if _digest(path) == digest:
			return
		url = doc.file_url
		if not _write(content, path):
			folder, _slash, name = url.rpartition("/")
			stem, extension = os.path.splitext(name)
			url = f"{folder}/{stem[:60]}{frappe.generate_hash(length=10)}{extension}"
			if not _write(content, _path(url)):
				raise FileExistsError(errno.EEXIST, "no free name for the upload")
		# The thumbnail went with the file; what has its name now is another's.
		doc.db_set({"file_url": url, "thumbnail_url": None}, update_modified=False)
	elif not doc.flags.ignore_validate and (not _exists(path) or (new and _is_anothers(doc, path))):
		frappe.throw(_("File {0} does not exist").format(doc.file_url), OSError)


def _is_anothers(doc, path: str) -> bool:
	"""Whether the copied row's file went, and another upload has the name since: another content than the
	row says, and the row it was copied from is gone."""
	if not doc.content_hash or _digest(path) == doc.content_hash:
		return False
	others = frappe.db.sql_list(
		"select `file_url` from `tabFile` where `file_url` = %s and `content_hash` = %s and `name` != %s lock in share mode",
		(doc.file_url, doc.content_hash, doc.name),
	)
	return doc.file_url not in others


def left(subject: str | None = None) -> int | None:
	"""How many files are still to be deleted, of the subject or of the site. None: not known (no table)."""
	return len(_waiting(subject)) if _has_table() else None


def card() -> dict | None:
	"""For info(): {"left": files still to be deleted, "oldestDays": the age of the oldest in whole days,
	None without any}; None when it cannot be told."""
	if not _has_table():
		return None
	waiting = _waiting()
	oldest = min((row.creation for row in waiting.values()), default=None)
	return {"left": len(waiting), "oldestDays": _days(oldest) if oldest else None}


def _waiting(subject: str | None = None) -> dict:
	"""Address -> its oldest row, of the recorded files that are on the disk. (A row whose file is gone is
	only not forgotten yet; two File rows of one file are one file.)"""
	where, values = (" where `subject` = %s", (subject,)) if subject else ("", ())
	found = {}
	for row in frappe.db.sql(
		f"select `name`, `file`, `creation`, `attempts` from `tab{ERASED_FILE}`{where} order by `creation`", values, as_dict=True
	):
		url = _decoded(row.file)
		path = _path(url)
		if path and not _exists(path) and not _exists(_aside(path, row.name)):
			continue
		found.setdefault(url, row)
	return found


def _days(since) -> int:
	return max((now_datetime() - since).days, 0)


def check() -> list[str]:
	"""Files that could not be deleted for OVERDUE_DAYS, a daily job that does not try to, and access to the
	addresses given to a role or a user. A file that no run has tried yet is otherwise only counted in the
	card: after a long suspension the next run deletes it, no reason to keep the site closed."""
	if not _has_table():
		return []
	problems = []
	late = [row for row in _waiting().values() if _days(row.creation) >= OVERDUE_DAYS]
	overdue = [row for row in late if row.attempts]
	if overdue:
		problems.append(
			f"privacy: {len(overdue)} erased file(s) could not be deleted from the disk, the oldest for "
			f"{_days(overdue[0].creation)} days (docs/privacy.md, Files on disk)"
		)
	if late:
		job = frappe.db.get_value("Scheduled Job Type", {"method": DAILY_JOB}, ["stopped", "last_execution"], as_dict=True)
		if not job or job.stopped:
			problems.append(f"privacy: {len(late)} erased file(s) wait for the scheduled job {DAILY_JOB}, which is stopped or missing")
		elif not overdue and job.last_execution and job.last_execution > add_days(late[0].creation, OVERDUE_DAYS):
			problems.append(f"privacy: {len(late)} erased file(s) wait although the scheduled job {DAILY_JOB} runs; see its log")
	# The doctype names Administrator alone: without any row the framework would let System Managers in.
	roles = {row.role for row in frappe.get_meta(ERASED_FILE).permissions}
	if roles != {"Administrator"} or frappe.db.exists("DocShare", {"share_doctype": ERASED_FILE}):
		problems.append(f"privacy: {ERASED_FILE} is open to a role or a user; its addresses may name erased people")
	return problems


def awaiting() -> dict[str, str]:
	"""Address -> "erased" or "unclear", of what a company's export leaves out (privacy.export_company): a
	recorded file that no File row names, erased when it is the one that was erased and unclear when that
	cannot be told; and one that is moved aside, unclear when a File row names it again. Plain reads: the
	export's transaction lasts as long as the copy."""
	found = {}
	if not _has_table():
		return found
	for row in frappe.db.sql(f"select `name`, `file`, `mark` from `tab{ERASED_FILE}`", as_dict=True):
		url = _decoded(row.file)
		named = _named(url, lock="")
		for address in (url, _aside_url(url, row.name)):
			path = _path(address)
			if not named:
				found[address] = "erased" if path and _is_marked(path, row.mark) else "unclear"
			elif address != url:
				found[address] = "unclear"
	return found


def aside_paths() -> set[str]:
	"""Where recorded files are while they are moved aside: no orphans (privacy.sweep_orphan_files)."""
	if not _has_table():
		return set()
	rows = frappe.db.sql(f"select `name`, `file` from `tab{ERASED_FILE}`")
	# By their own addresses: what has the file's name now, a link perhaps, does not matter.
	return {path for path in (_path(_aside_url(_decoded(file), name)) for name, file in rows) if path}


def is_aside(name: str) -> bool:
	"""Whether a file's name is one that this module gives, for a while."""
	return bool(re.fullmatch(f"(?:{re.escape(ASIDE)}|{re.escape(DRAFT)})[0-9a-f]{{20}}", name))


def _complete(entry) -> bool:
	"""Delete the entry's file. True: done, the file is gone or a File row names the address again."""
	path = _path(entry.url)
	if not path:
		# The address leads through a link now: not touched, not forgotten.
		return False
	moved = _aside(path, entry.name)
	if _exists(moved) and _exists(path) and os.path.samefile(path, moved):
		# A run was killed while it put the file back: one file with two names.
		os.unlink(moved)
	if not _exists(moved):
		if not _exists(path) or _named(entry.url):
			return True
		if not _is_marked(path, entry.mark):
			return False
		os.rename(path, moved)
	# Aside, by this run or by one that was killed since.
	try:
		mine = _is_marked(moved, entry.mark)
		if mine and not _named(entry.url):
			os.unlink(moved)
			return True
	except BaseException:
		# Whose the file is could not be read.
		_put_back(moved, path)
		raise
	# Taken over by an upload that had seen it; or exchanged for another file just before the move.
	back = _put_back(moved, path)
	if mine and not back and _is_for_others(entry.url, _digest(moved)):
		# The name is another upload's, and so is every row.
		os.unlink(moved)
		return True
	return mine and back


def _aside_url(url: str, name: str) -> str:
	return f"{url.rpartition('/')[0]}/{ASIDE}{name}"


def _aside(path: str, name: str) -> str:
	return os.path.join(os.path.dirname(path), ASIDE + name)


def _put_back(moved: str, path: str) -> bool:
	"""The file under its name again. False when another file has the name: both stay as they are."""
	while not _publish(moved, path):
		there = _digest(path)
		if there == _digest(moved):
			os.unlink(moved)
			return True
		if there:
			return False
		# It went meanwhile: the name is free again.
	return True


def _publish(source: str, path: str) -> bool:
	"""Give the whole file another name, at once; False when the name is taken: never replaced."""
	try:
		os.link(source, path)
	except FileExistsError:
		return False
	except OSError:
		# A file system without hard links: the name is taken by an empty file, which the file then replaces.
		# Not at once: a kill between the two leaves the empty one, and the source where it was.
		try:
			open(path, "xb").close()
		except FileExistsError:
			return False
		try:
			os.replace(source, path)
		except BaseException:
			os.unlink(path)
			raise
		return True
	os.unlink(source)
	return True


def _write(content: bytes, path: str) -> bool:
	"""A new file, there only once it is whole; False when the name is taken."""
	draft = os.path.join(os.path.dirname(path), DRAFT + frappe.generate_hash(length=20))
	try:
		with open(draft, "xb") as out:
			out.write(content)
			out.flush()
			os.fsync(out.fileno())
		return _publish(draft, path)
	finally:
		with contextlib.suppress(FileNotFoundError):
			os.unlink(draft)


def _named(url: str, lock: str = " lock in share mode") -> bool:
	"""Whether a File row names the address. A locking read: it waits for an insert that is not committed.
	(thumbnail_url has no index: every row of the table is looked at.) The database compares without
	regard to case; the disk does not."""
	return any(
		url in frappe.db.sql_list(f"select `{field}` from `tabFile` where `{field}` = %s{lock}", (url,))
		for field in ("file_url", "thumbnail_url")
	)


def _is_for_others(url: str, digest: str) -> bool:
	"""Whether every File row that names the address is for another content. Not when a row cannot tell: a
	thumbnail's, or one without the hash."""
	if url in frappe.db.sql_list("select `thumbnail_url` from `tabFile` where `thumbnail_url` = %s lock in share mode", (url,)):
		return False
	rows = frappe.db.sql("select `file_url`, `content_hash` from `tabFile` where `file_url` = %s lock in share mode", (url,))
	return all(content_hash and content_hash != digest for file_url, content_hash in rows if file_url == url)


def _path(url) -> str | None:
	"""The file's path as the address says it; None outside the site's file folders and where a link is on
	the way inside them."""
	from sopho_lms import privacy

	resolved = privacy._file_path(url)
	if not resolved:
		return None
	folder, rest = (("private", "files"), url[len("/private/files/") :]) if url.startswith("/private/") else (("public", "files"), url[len("/files/") :])
	# A files folder that is a link itself is the site's folder: the framework writes the uploads there.
	path = os.path.normpath(os.path.join(os.path.realpath(frappe.get_site_path(*folder)), rest))
	return path if path == resolved else None


def _exists(path: str) -> bool:
	"""Not os.path.lexists: a folder that cannot be looked into is an error, not "gone"."""
	try:
		os.lstat(path)
	except (FileNotFoundError, NotADirectoryError):
		return False
	return True


def _is_marked(path: str, mark: str) -> bool:
	"""Whether the regular file at the path is the one marked: by size and time of change. Without a
	fraction of a second the time is a copy's, or of a coarse file system: then by the content too."""
	try:
		found = os.lstat(path)
	except FileNotFoundError:
		return False
	size, changed, digest = mark.split(":")
	second = 10**9
	if not stat.S_ISREG(found.st_mode) or found.st_size != int(size):
		return False
	if found.st_mtime_ns % second:
		return found.st_mtime_ns == int(changed)
	return found.st_mtime_ns // second == int(changed) // second and bool(digest) and _digest(path) == digest


def _digest(path: str) -> str | None:
	"""As the framework's File.content_hash; None when the file is not there."""
	try:
		data = open(path, "rb")
	except FileNotFoundError:
		return None
	with data:
		return hashlib.file_digest(data, lambda: hashlib.md5(usedforsecurity=False)).hexdigest()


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
