# SPDX-FileCopyrightText: 2026 Egor Surov
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The command of the site's operator: `bench --site <site> sopho-lms <function> [--input <file.json> |
--input -] [--output <file.json>]`, as the bench's user (never root). The functions are those of
factory.py and of site_operations.py. `sopho-factory` is the command's older name and works alike.

- The arguments are a JSON object (keyword -> value) in a file, or on stdin with `--input -`:
  JSON, not Python (bench execute evaluates its --kwargs with eval: `true` and `null` fail, and a
  markers file of a thousand lines does not fit one argument); apply_markers takes the markers
  file's own path ({"path": "/abs/markers.json"}).
- The answer is one line of JSON on stdout (or written into --output, a new file, mode 0600 --
  for an export that is to stay out of the logs; stdout then says where). Exit 0 with an answer,
  whatever its status; 2 for a call that is not one (an unknown function, arguments that are not
  a JSON object or do not fit the function, an --output file that exists or cannot be created);
  1 for a fault: the transaction is rolled back and the answer is {"status": "fault", "error":
  <the exception's class>} -- its message and trace go to stderr only, which may hold personal
  data (an e-mail in a failed query): it is not to be forwarded or kept. An erasure stopped by
  course exports it cannot check (privacy.UnverifiableArchive) also names their File rows
  ("files").
- The --output file is created before the function runs, so a path that cannot be used stops the
  call before anything is done. A call that is not one, and one that breaks off before its answer,
  leaves no file; a killed process may leave it empty or cut off. An answer that cannot be written
  afterwards (a full disk, the file removed or replaced meanwhile) is exit 1 with nothing on stdout
  -- never the answer itself, which may be a person's data -- and stderr says whether the function
  has finished, its result standing. Only the file the command made is ever removed.
- The writing functions (restrict_subject, erase_subject, apply_markers) run under READ COMMITTED:
  their scans across the database (an erasure's search of every text column) lock only the rows
  they change, not every row they read, so the site's users are not held up for the erasure's
  length; erase_subject first restricts the subject in a transaction of its own (committed), so
  the person's own activity (a sign-in, a launch, a result) is refused before the erasure reads
  their rows; then the site's Redis queues waiting to be written (the global search's, the
  deferred inserts) are written and committed, so the erasure finds what they held.
- An erased person's files are deleted after the commit, so only the command can say how it went:
  it puts the number of files left into the answers of erase_subject and apply_markers (filesLeft;
  null when it is not known).
- The command commits after the function; bench execute's second run of a failed function (its
  eval fallback) does not happen here."""

import contextlib
import errno
import json
import os
import sys
import traceback

import click
from frappe.commands import get_site, pass_context

FUNCTIONS = (
	"info",
	"subject_of",
	"restrict_subject",
	"erase_subject",
	"export_subject",
	"apply_markers",
	"sweep_orphan_files",
	"export_company",
	# The uploads' list again after a restore (factory.apply_uploads: owner_policy.apply_uploads).
	"apply_uploads",
	# The sign-in by an e-mailed link: read, or switched as the company asks (sign_in.py).
	"email_link_sign_in",
	# The operator's commands after a restore (restore_ops.py).
	"mark_lost",
	"mark_successor_lost",
	"dangling_placement_links",
	"record_manual_result",
)
# The operations on a whole site (site_operations.py).
SITE_OPERATIONS = (
	"clean_demo",
	"set_up_site",
	"stop_jobs",
	"list_jobs",
	"enable_scheduler",
	"quiesce",
	"resume",
	"after_restore",
	"after_update",
)
# Run under READ COMMITTED (the module's docstring).
WRITERS = ("restrict_subject", "erase_subject", "apply_markers")


@click.command("sopho-lms")
@click.argument("function")
@click.option("--input", "source", help="A file with the arguments as a JSON object; - for stdin.")
@click.option("--output", "target", help="A new file to write the answer into (mode 0600) instead of stdout.")
@pass_context
def sopho_lms(context, function, source=None, target=None):
	"""Run a function of the site's operator (JSON in, JSON out)."""
	if hasattr(os, "geteuid") and os.geteuid() == 0:
		_print({"status": "refused", "error": "run as the bench's user, not root"})
		sys.exit(2)
	try:
		arguments = _arguments(source)
	except ValueError as error:
		_print({"status": "invalidArguments", "error": str(error)})
		sys.exit(2)
	if function not in (*FUNCTIONS, *SITE_OPERATIONS):
		_print({"status": "invalidArguments", "error": "unknown function"})
		sys.exit(2)
	site = get_site(context)
	output = made = None
	# `is not None`: an empty path (an unset variable of a script) is refused, not stdout.
	if target is not None:
		# Before the function: found unusable after its commit, the work would be done and the
		# answer lost.
		try:
			output = _new_file(target)
			made = os.fstat(output.fileno())
		except OSError as error:
			_print({"status": "invalidArguments", "error": f"cannot create the output file: {error.strerror}"})
			sys.exit(2)
	written = False
	try:
		answer, code = _run(site, function, arguments)
		# A call that is not one (code 2: the arguments do not fit) writes no file.
		if output is None or code == 2:
			_print(answer)
		else:
			try:
				with output:
					# The function, or anything else, may have removed or moved it: sweep_orphan_files does, of
					# a file among the site's own. Looked at before the write (an export is not written into a
					# file that went elsewhere) and after it.
					_require_there(target, made)
					output.write(_json(answer) + "\n")
					output.flush()
					_require_there(target, made)
			except Exception as error:
				_not_written(function, code, target, error)
				sys.exit(1)
			written = True
			_print({"status": answer.get("status"), "output": target})
		sys.exit(code)
	finally:
		if output is not None and not written:
			_discard(output, target, made)


def _run(site: str, function: str, arguments: dict) -> tuple[dict, int]:
	"""The call on a connection of its own: (answer, exit code)."""
	import frappe

	from sopho_lms import site_address

	# stdout carries the answer alone: what Frappe and the functions print on the way (a queued
	# index rebuild, a migrate note) goes to stderr.
	with contextlib.redirect_stdout(sys.stderr):
		try:
			frappe.init(site)
			frappe.connect()
			# As before a request or a job: no hook runs for a command, and a save may send a letter.
			site_address.use_https()
			answer, code = call(function, arguments)
		except Exception as error:
			answer, code = _fault(function, error), 1
		finally:
			try:
				frappe.destroy()
			except Exception:
				# The answer stands (the transaction has ended); the cleanup's failure is stderr's.
				traceback.print_exc(file=sys.stderr)
	return answer, code


def call(function: str, arguments: dict, commit=None, rollback=None, isolate: bool = True) -> tuple[dict, int]:
	"""Run the function with the arguments in this connection: (answer, exit code). The
	writers under READ COMMITTED (isolate); commit after the function, rollback after a fault
	(commit, rollback and isolate: the command's own, replaced in the tests, whose connection
	stays as it is)."""
	import frappe

	from sopho_lms import factory, privacy, site_operations

	commit = commit or frappe.db.commit
	rollback = rollback or frappe.db.rollback
	if function not in (*FUNCTIONS, *SITE_OPERATIONS):
		return {"status": "invalidArguments", "error": f"unknown function {function}"}, 2
	method = getattr(site_operations if function in SITE_OPERATIONS else factory, function)
	import inspect

	try:
		inspect.signature(method).bind(**arguments)
	except TypeError:
		return {"status": "invalidArguments", "error": "the arguments do not fit the function"}, 2
	try:
		if function in WRITERS and isolate:
			_read_committed(commit)
		if function == "erase_subject" and _erasable_profile(arguments.get("profile", privacy.PROFILE_1)):
			# The restriction first, committed: the person is refused from here on, before the
			# erasure reads their rows (a new sign-in, launch or result of theirs is). Not for a call
			# erase_subject refuses anyway (an unknown profile): nothing is written then.
			restricted = privacy.restrict_subject(arguments.get("sub"), operation=arguments.get("operation"))
			if restricted.get("status") == "restricted":
				commit()
			# What waits in the site's Redis to be written (the global search's queue, deferred inserts:
			# an Error Log of the person's request) written now, committed, so the erasure finds it in
			# the database; what comes after is purged by the erasure itself (privacy.purge_site_queues).
			_flush_site_queues(commit, rollback)
		answer = method(**arguments)
	except Exception as error:
		_rollback(rollback)
		return _fault(function, error), 1
	try:
		commit()
	except Exception as error:
		# Failed before the commit: nothing of the function's is kept. (After it, the callbacks'
		# failures are logged by Frappe and never reach here.)
		_rollback(rollback)
		return _fault(function, error), 1
	if function in ("erase_subject", "apply_markers") and "filesLeft" in answer:
		answer["filesLeft"] = _files_left(arguments.get("sub") if function == "erase_subject" else None)
	return answer, 0


def _files_left(sub) -> int | None:
	"""After the commit and its callbacks, which deleted the files: how many are left, of the subject or of
	the site. The function's work stands whatever happens here."""
	from sopho_lms import erased_files, privacy

	try:
		return erased_files.left(privacy.canonical(sub))
	except Exception:
		traceback.print_exc(file=sys.stderr)
		return None


def _flush_site_queues(commit, rollback):
	"""Frappe's 15-minute jobs that write the site's queues into the database, run now (their own
	transaction). A failure is not the erasure's: it rolls back what it wrote and the erasure purges
	the person's queued entries anyway."""
	from sopho_lms import privacy

	try:
		privacy.flush_site_queues()
		commit()
	except Exception:
		traceback.print_exc(file=sys.stderr)
		_rollback(rollback)


def _erasable_profile(profile) -> bool:
	from sopho_lms import privacy

	return not isinstance(profile, bool) and isinstance(profile, int) and profile in privacy.PROFILES


def _rollback(rollback):
	try:
		rollback()
	except Exception:
		traceback.print_exc(file=sys.stderr)


def _read_committed(commit):
	"""This connection's next transactions under READ COMMITTED (the current one, which has only
	read so far, is ended first: the isolation of a transaction is set before it starts)."""
	import frappe

	frappe.db.sql("set session transaction isolation level read committed")
	commit()


def _fault(function: str, error: Exception) -> dict:
	from sopho_lms import privacy

	traceback.print_exception(error, file=sys.stderr)
	answer = {"format": privacy.REPORT_FORMAT, "action": function, "status": "fault", "error": type(error).__name__}
	if isinstance(error, privacy.UnverifiableArchive):
		# The File rows the operator deletes or re-exports before the erasure runs again (names
		# Frappe gives files: random hashes, no personal data).
		answer["files"] = error.files
	return answer


def _arguments(source) -> dict:
	"""The arguments: a JSON object read from the file (or stdin)."""
	if source is None:
		return {}
	try:
		if source == "-":
			value = json.load(sys.stdin)
		else:
			with open(source, encoding="utf-8") as data:
				value = json.load(data)
	except OSError as error:
		raise ValueError(f"cannot read the input: {error.strerror}") from None
	except ValueError:
		raise ValueError("the input is not JSON") from None
	if not isinstance(value, dict) or not all(isinstance(key, str) and key.isidentifier() for key in value):
		raise ValueError("the input is not a JSON object of arguments")
	return value


def _json(answer: dict) -> str:
	from frappe.utils.response import json_handler

	return json.dumps(answer, default=json_handler, ensure_ascii=False, sort_keys=True)


def _print(answer: dict):
	click.echo(_json(answer))


def _new_file(target: str):
	"""The --output file: a new one (never an existing file or a link), mode 0600."""
	flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
	return os.fdopen(os.open(target, flags, 0o600), "w", encoding="utf-8")


def _still_there(target: str, made: os.stat_result) -> bool:
	"""Whether the path still names the file the command made (another failure of the look raises)."""
	try:
		return os.path.samestat(os.lstat(target), made)
	except FileNotFoundError:
		return False


def _require_there(target: str, made: os.stat_result):
	if not _still_there(target, made):
		raise OSError(errno.ENOENT, "the file was removed or replaced while the function ran")


def _discard(output, target: str, made: os.stat_result):
	"""The file the command made and wrote no whole answer into: removed, empty or cut off."""
	with contextlib.suppress(OSError):
		output.close()
	try:
		if _still_there(target, made):
			os.unlink(target)
	except OSError as error:
		click.echo(f"sopho-lms: the unfinished output file {target} could not be removed: {error.strerror}", err=True)


def _not_written(function: str, code: int, target: str, error: Exception):
	"""The answer did not reach the file: stderr says whether the function's work stands. The answer
	itself is not printed: it may hold a person's data."""
	outcome = "has finished and its result stands" if code == 0 else "ended with a fault (above)"
	reason = error.strerror if isinstance(error, OSError) else type(error).__name__
	click.echo(f"sopho-lms: {function} {outcome}; only its answer could not be written to {target}: {reason}", err=True)


# The command's older name, kept for the tooling that calls it.
sopho_factory = click.Command(
	"sopho-factory", callback=sopho_lms.callback, params=sopho_lms.params, help="The older name of sopho-lms."
)

commands = [sopho_lms, sopho_factory]
