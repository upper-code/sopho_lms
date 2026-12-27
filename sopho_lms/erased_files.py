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
  hash for a copy that cut the time short. An upload under the freed name is another file;
- no File row names it (file_url, thumbnail_url).

The framework stores equal contents once: an upload may take over the erased File's address, having looked
at the disk before its insert. No lock covers that, so both sides look twice. The deletion moves the file
aside and reads the rows again, waiting for uncommitted ones: a file that was taken over goes back. The
upload looks at the disk again after its insert (remember_uploaded_file, keep_uploaded_file: the hooks of
File): when the file it was given is not there any more, its content is written again. Whichever comes first,
one of the two sees the other. No step replaces a file that has a name, and none deletes one it cannot tell: it stays
recorded.

A file with another mark that no row names may be an upload in progress or an orphan: it stays, and
so does the row, until a File row names it or sweep_orphan_files deletes it.

A link among the files is never touched nor followed. An address that is one, or leads through one, is
recorded all the same (the mark LINK, which no file fits): counted until the operator has settled it.

The address may name a person. It is in base64, because the erasure's steps through every text column
would otherwise rewrite it; no role reads the doctype, `privacy.export_company` leaves it out, and
no log of the site, report or answer holds an address: an error is logged by its class and code
(privacy.error_code), without its text. The operator's command prints its traceback, with the path, to stderr."""

import base64
import contextlib
import errno
import hashlib
import os
import posixpath
import re
import stat

import frappe
from frappe import _
from frappe.utils import add_days, add_to_date, now_datetime

ERASED_FILE = "Sopho Erased File"
DAILY_JOB = "sopho_lms.erased_files.delete_recorded"
# The name a file has between being moved aside and deleted, in its own folder: with the row's name,
# so that the next run finds it after a kill.
ASIDE = ".sopho-erased-"
# The name of an upload's file while it is written again.
DRAFT = ".sopho-upload-"
# The mark of an address that is a link or leads through one.
LINK = "link"
# How often a run tries to give a file its name back.
PUT_BACK_TRIES = 3
# A run gives up after so many files whose rows it could not read (each may have waited for a lock).
FAULTS = 3
# A file whose deletion has failed over so many days is a problem of privacy.check().
OVERDUE_DAYS = 2
# The daily job is taken to be done after so many hours; until then check() does not judge its last run.
RUN_HOURS = 6


def record(url, subject: str | None = None):
	"""In the transaction that deletes the File row: the file at this address is to be deleted after the
	commit. Its mark is read from the disk, the MD5 too: the File row's hash may be of another reading of it.
	A link, or an address through one, is recorded as such, whatever is behind it. Nothing for a file that is not there, for what is
	neither a file nor a link, and outside the site's file folders. One that cannot be looked at is a fault:
	the erasure would promise what nobody can keep. Without the table (a database from before it, not
	migrated yet) the duty lives in this process alone, as long as it does."""
	url = _canonical(url)
	if not url:
		return
	path = _address(url)
	mark = LINK if _is_linked(path) else _mark(path)
	if not mark:
		return
	entry = frappe._dict(name=frappe.generate_hash(length=20), url=url, mark=mark)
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
	"""Once per transaction, however many files and subjects, and after every callback there is by now: what
	they do cannot be repeated (privacy._erase_profile_1), this can. Nothing when it is rolled back."""
	run_last(delete_recorded)


def run_last(callback):
	"""After the commit, once, behind every callback there is by now."""
	callbacks = frappe.db.after_commit
	with contextlib.suppress(ValueError):
		callbacks._functions.remove(callback)
	callbacks.add(callback)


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
		# Those that failed come last, the latest failure at the end: they hold up nobody.
		for name in frappe.db.sql_list(f"select `name` from `tab{ERASED_FILE}` order by `last_failure`, `creation`, `name`"):
			try:
				# Two runs at once: the second waits here, and finds the row gone.
				rows = frappe.db.sql(
					f"select `name`, `file`, `mark` from `tab{ERASED_FILE}` where `name` = %s for update", (name,), as_dict=True
				)
				if rows and _complete(frappe._dict(rows[0], url=_decoded(rows[0].file))):
					frappe.db.sql(f"delete from `tab{ERASED_FILE}` where `name` = %s", (name,))
				elif rows:
					_note_failure(name)
			except Exception as error:
				failure = error
				_end_transaction("rollback")
				_note_failure(name)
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


def _note_failure(name: str):
	now = now_datetime()
	frappe.db.sql(
		f"update `tab{ERASED_FILE}` set `first_failure` = ifnull(`first_failure`, %s), `last_failure` = %s where `name` = %s",
		(now, now, name),
	)


def remember_uploaded_file(doc, method=None):
	"""File, before_insert: after the framework has written the row's file, or found one of equal content
	(or of the attachment that is copied), which file that is. When an erased file was found and is deleted by
	now (_complete), or its name another upload's, the content is written again here: the framework would
	refuse the row, naming the address, or, rolled back, delete the other upload's file. A row without content
	(a copied attachment) is refused, as the framework refuses one whose file is not there. The errors name
	no address: the framework logs them."""
	with _nameless():
		path = _path(doc.file_url) if not doc.is_folder else None
		if not path:
			return
		armed = _disarm_rollback(doc)
		# Before it is judged: a file exchanged meanwhile is then another one for keep_uploaded_file.
		seen = _identity(path)
		if seen and _is_given(doc, path):
			doc.flags.update(armed)
		else:
			seen = _write_again(doc, path, doc.update)
		doc.flags.uploaded_file_seen = seen


def _disarm_rollback(doc) -> dict:
	"""Rolled back, the framework deletes what is at a new row's address, or writes into it (File.on_rollback).
	Not while that may be another upload's file. What was set, to set it again."""
	armed = {flag: doc.flags.get(flag) for flag in ("new_file", "original_content")}
	doc.flags.update({"new_file": False, "original_content": None})
	return armed


def _is_given(doc, path: str) -> bool:
	"""Whether the file at the path is the one the framework gave this row. Its own new file is: no row has
	the address yet. One it found is told by the content; that differs in good order too (a text or a picture
	that the framework reads otherwise than it lies on the disk), so then by the row it was found with being
	there still. By the rows' names: a locking read of the address would wait for other uploads that take it
	over too. A copied attachment without a hash (LMS attaches an editor's picture by its address alone) has
	nothing to compare: that row decides."""
	copied = doc.flags.copy_from_existing_file

	def sources(where, value, lock=""):
		rows = frappe.db.sql(f"select `name`, `file_url`, `content_hash` from `tabFile` where {where}{lock}", (value,))
		same = not copied or not doc.content_hash
		return [name for name, url, digest in rows if url == doc.file_url and (same or digest == doc.content_hash)]

	names = sources("`file_url` = %s", doc.file_url)
	if not names and not copied:
		return True
	digest = _digest(path)
	if not digest:
		return False
	if digest == doc.content_hash:
		return True
	return bool(names) and bool(sources("`name` in %s", names, " lock in share mode"))


def keep_uploaded_file(doc, method=None):
	"""File, on_update of an insert: the file may also be deleted between remember_uploaded_file and the row. If it
	is not the one remembered any more, the content is written again. An edit is left to the framework: a committed
	row keeps its file from the deletion, and File.validate refuses one whose file is not there."""
	if not doc.flags.in_insert:
		return
	with _nameless():
		path = _path(doc.file_url) if not doc.is_folder else None
		if not path:
			return
		thumbnail = _path(doc.thumbnail_url)
		if thumbnail and not _exists(thumbnail):
			doc.db_set("thumbnail_url", None, update_modified=False)
		seen = doc.flags.pop("uploaded_file_seen", None)
		if not seen or _identity(path) != seen:
			_write_again(doc, path, lambda values: doc.db_set(values, update_modified=False))


def _write_again(doc, path: str, set_values) -> tuple | None:
	"""The upload's content under its address; under a name of its own when that is another upload's by now.
	Which file it is (_identity)."""
	_disarm_rollback(doc)
	content = getattr(doc, "_content", None)
	if content is None:
		if not doc.flags.ignore_validate:
			_refuse()
		return None
	content = content.encode() if isinstance(content, str) else content
	there = _identity(path)
	if there and _digest(path) == hashlib.md5(content, usedforsecurity=False).hexdigest():
		# Of equal content, but not made by this upload: not its to delete when it is rolled back.
		return there
	url = doc.file_url
	made = _write(content, path)
	if not made:
		folder, _slash, name = url.rpartition("/")
		stem, extension = os.path.splitext(name)
		url = f"{folder}/{stem[:60]}{frappe.generate_hash(length=10)}{extension}"
		made = _write(content, _path(url))
		if not made:
			raise FileExistsError(errno.EEXIST, "no free name for the upload")
	# The thumbnail went with the file; what has its name now is another's.
	set_values({"file_url": url, "thumbnail_url": None})
	doc.flags.new_file = True
	return made


def _refuse():
	frappe.throw(_("The attached file no longer exists. Attach it again."), OSError)


@contextlib.contextmanager
def _nameless():
	"""An OSError of the block without the file's path."""
	try:
		yield
	except OSError as error:
		if error.filename is None:
			raise
		code, text = error.errno, error.strerror
	else:
		return
	raise OSError(code, text) from None


def _identity(path: str) -> tuple | None:
	"""Which file is at the path: moving it aside and back changes none of this. None when it cannot be told."""
	try:
		found = os.lstat(path)
	except OSError:
		return None
	return found.st_dev, found.st_ino, found.st_size, found.st_mtime_ns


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
	only not forgotten yet, and so is one of a link that is no link any more; two File rows of one file are
	one file.)"""
	where, values = (" where `subject` = %s", (subject,)) if subject else ("", ())
	found = {}
	for row in frappe.db.sql(
		f"select `name`, `file`, `mark`, `creation`, `first_failure`, `last_failure` from `tab{ERASED_FILE}`{where} order by `creation`", values, as_dict=True
	):
		url = _decoded(row.file)
		path = _address(url)
		if path and not _is_linked(path) and (row.mark == LINK or not _is_on_disk(path, row.name)):
			continue
		found.setdefault(url, row)
	return found


def _days(since) -> int:
	return max((now_datetime() - since).days, 0)


def check() -> list[str]:
	"""Files whose deletion has failed over OVERDUE_DAYS, a daily job that does not try to, and access to the
	addresses given to a role or a user. Neither one failure nor age alone is a problem, only counted in the
	card: after a long suspension the next run deletes the file, no reason to keep the site closed."""
	if not _has_table():
		return []
	problems = []
	waiting = list(_waiting().values())
	failing = [(row.last_failure - row.first_failure).days for row in waiting if row.first_failure]
	stuck = [days for days in failing if days >= OVERDUE_DAYS]
	if stuck:
		problems.append(
			f"privacy: {len(stuck)} erased file(s) could not be deleted from the disk, for up to "
			f"{max(stuck)} days (docs/privacy.md, Files on disk)"
		)
	late = [row for row in waiting if _days(row.creation) >= OVERDUE_DAYS]
	if late:
		job = frappe.db.get_value("Scheduled Job Type", {"method": DAILY_JOB}, ["stopped", "last_execution"], as_dict=True)
		if not job or job.stopped:
			problems.append(f"privacy: {len(late)} erased file(s) wait for the scheduled job {DAILY_JOB}, which is stopped or missing")
		elif not stuck and _ran_in_vain(job.last_execution, late):
			problems.append(f"privacy: {len(late)} erased file(s) wait although the scheduled job {DAILY_JOB} runs; see its log")
	# The doctype names Administrator alone: without any row the framework would let System Managers in.
	roles = {row.role for row in frappe.get_meta(ERASED_FILE).permissions}
	if roles != {"Administrator"} or frappe.db.exists("DocShare", {"share_doctype": ERASED_FILE}):
		problems.append(f"privacy: {ERASED_FILE} is open to a role or a user; its addresses may name erased people")
	return problems


def _ran_in_vain(ran, late: list) -> bool:
	"""Whether the daily job's last run came when a file was late already, is over (the framework notes its
	start), and left no trace: neither deleted the files nor noted a failure."""
	if not ran or not add_days(late[0].creation, OVERDUE_DAYS) < ran < add_to_date(now_datetime(), hours=-RUN_HOURS):
		return False
	return not any(row.last_failure and row.last_failure > add_days(ran, -1) for row in late)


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


def missing(urls) -> set[str]:
	"""Of these addresses, those inside the site's file folders without a file on the disk: also one that is a
	link or leads through one, which is not looked behind. Not one whose file is moved aside."""
	records = {}
	if _has_table():
		for name, file in frappe.db.sql(f"select `name`, `file` from `tab{ERASED_FILE}`"):
			records.setdefault(_decoded(file), []).append(name)

	def there(url):
		path = _address(url)
		found = _look(path)
		if found and stat.S_ISDIR(found.st_mode):
			return False
		return bool(found) or any(_is_on_disk(path, name) for name in records.get(url, ()))

	inside = {_canonical(url) for url in urls} - {None}
	return {url for url in inside if _is_linked(_address(url)) or not there(url)}


def is_aside(name: str) -> bool:
	"""Whether a file's name is one that this module gives, for a while."""
	return bool(re.fullmatch(f"(?:{re.escape(ASIDE)}|{re.escape(DRAFT)})[0-9a-f]{{20}}", name))


def _complete(entry) -> bool:
	"""Delete the entry's file. True: done, the file is gone or a File row names the address again."""
	path = _address(entry.url)
	if not path:
		return False
	if _is_linked(path):
		# Not touched, and not forgotten while the link is there.
		return False
	if entry.mark == LINK:
		# The link is gone. What is there now is another file, whatever it holds.
		return True
	moved = _aside(path, entry.name)
	aside = _look(moved)
	if aside and not stat.S_ISREG(aside.st_mode):
		# Not what this module put there.
		return False
	if aside and _exists(path) and os.path.samestat(os.lstat(path), aside):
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
	if mine and not back and _are_all_for(entry.url, path):
		# The name is another upload's, and so is every row.
		os.unlink(moved)
		return True
	return mine and back


def _is_on_disk(path: str, name: str) -> bool:
	"""Whether the recorded file is there, or aside. The first look again at the end: it may be put back
	between the two."""
	return _exists(path) or _exists(_aside(path, name)) or _exists(path)


def _aside_url(url: str, name: str) -> str:
	return f"{url.rpartition('/')[0]}/{ASIDE}{name}"


def _aside(path: str, name: str) -> str:
	return os.path.join(os.path.dirname(path), ASIDE + name)


def _put_back(moved: str, path: str) -> bool:
	"""The file under its name again. False when another file has the name: both stay as they are."""
	for _try in range(PUT_BACK_TRIES):
		if _publish(moved, path):
			return True
		there = _digest(path)
		if there and there == _digest(moved):
			os.unlink(moved)
			return True
		if there or _exists(path):
			return False
		# It went meanwhile, and the name is free again.
	return False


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


def _write(content: bytes, path: str) -> tuple | None:
	"""A new file, there only once it is whole: which one it is (_identity), None when the name is taken."""
	draft = os.path.join(os.path.dirname(path), DRAFT + frappe.generate_hash(length=20))
	try:
		with open(draft, "xb") as out:
			out.write(content)
			out.flush()
			os.fsync(out.fileno())
		made = _identity(draft)
		return made if _publish(draft, path) else None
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


def _are_all_for(url: str, path: str) -> bool:
	"""Whether every File row that names the address is for the file that is at its path now. Not when a row
	cannot tell: a thumbnail's, one without the hash, or with that of another reading of its file."""
	digest = _digest(path)
	if not digest or url in frappe.db.sql_list(
		"select `thumbnail_url` from `tabFile` where `thumbnail_url` = %s lock in share mode", (url,)
	):
		return False
	rows = frappe.db.sql("select `file_url`, `content_hash` from `tabFile` where `file_url` = %s lock in share mode", (url,))
	return all(content_hash == digest for file_url, content_hash in rows if file_url == url)


def _canonical(url) -> str | None:
	"""The address as the framework writes it (File.normalize_file_url); None outside the site's file folders
	and with a "..", which may mean another file behind a link."""
	if not isinstance(url, str) or ".." in url.split("/"):
		return None
	for prefix in ("/private/files/", "/files/"):
		if url.startswith(prefix):
			name = posixpath.normpath("/" + url[len(prefix) :].lstrip("/")).lstrip("/")
			return prefix + name if name else None
	return None


def _files_folder(url: str) -> str:
	"""Of a _canonical address. A files folder that is a link itself is the site's folder: the framework
	writes the uploads there."""
	return os.path.realpath(frappe.get_site_path("private" if url.startswith("/private/") else "public", "files"))


def _address(url) -> str | None:
	"""The path as the address says it, links not resolved; None outside the site's file folders."""
	url = _canonical(url)
	return os.path.join(_files_folder(url), url.partition("/files/")[2]) if url else None


def _is_linked(path: str) -> bool:
	"""Whether an _address is a link or leads through one: looked at from the files folder down, never past
	a link."""
	for kind in ("public", "private"):
		folder = os.path.realpath(frappe.get_site_path(kind, "files"))
		if path.startswith(folder + os.sep):
			names = path[len(folder) + 1 :].split(os.sep)
			return any(os.path.islink(os.path.join(folder, *names[: depth + 1])) for depth in range(len(names)))
	return False


def _path(url) -> str | None:
	"""The _address, but None also where a link is on the way."""
	path = _address(url)
	return path if path and not _is_linked(path) else None


def _mark(path: str) -> str | None:
	"""What tells the regular file at the path from another; None without one. Without the hash when the file
	cannot be read."""
	found = _look(path)
	if not found or not stat.S_ISREG(found.st_mode):
		return None
	digest = None
	with contextlib.suppress(OSError):
		digest = _digest(path)
	return f"{found.st_size}:{found.st_mtime_ns}:{digest or ''}"


def _look(path: str) -> os.stat_result | None:
	"""What is at the path, a link not followed; None when nothing is. A folder that cannot be looked into is
	an error, not "gone"."""
	try:
		return os.lstat(path)
	except (FileNotFoundError, NotADirectoryError):
		return None
	except OSError as error:
		if error.errno == errno.ENAMETOOLONG:
			return None
		raise


def _exists(path: str) -> bool:
	return _look(path) is not None


def _is_marked(path: str, mark: str) -> bool:
	"""Whether the regular file at the path is the one marked: by size and time of change. Within the same
	second, or without a fraction of it, by the content too: a copy or a coarse file system cuts the time
	short. No file fits a mark without size and time (LINK)."""
	found = _look(path)
	size, _colon, rest = mark.partition(":")
	changed, _colon, digest = rest.partition(":")
	if not (size.isdigit() and changed.lstrip("-").isdigit()):
		return False
	second = 10**9
	if not found or not stat.S_ISREG(found.st_mode) or found.st_size != int(size):
		return False
	if found.st_mtime_ns == int(changed) and found.st_mtime_ns % second:
		return True
	return found.st_mtime_ns // second == int(changed) // second and bool(digest) and _digest(path) == digest


def _digest(path: str) -> str | None:
	"""As the framework's File.content_hash; None when there is no regular file. No link is followed, and no
	pipe waited for."""
	try:
		opened = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
	except FileNotFoundError:
		return None
	except OSError as error:
		if error.errno in (errno.ELOOP, errno.ENXIO):  # A link; a socket.
			return None
		raise
	if not stat.S_ISREG(os.fstat(opened).st_mode):
		os.close(opened)
		return None
	with os.fdopen(opened, "rb") as data:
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
