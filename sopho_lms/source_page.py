# SPDX-FileCopyrightText: 2026 Egor Surov
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The page "About and source code" (/sopho/source), open to everybody: what the site runs, under
which licence, and where the source of exactly that version is -- this app's pages, its site operations
and its command included --, with the framework and LMS it is built on.

The revision of the deployed code comes from
- `revision.txt`, into which `git archive` writes the commit (.gitattributes, export-subst): a site
  installed from an archive has no .git folder;
- else the git checkout the app runs from, read without running git;
- else it is not known.
The page links the repository at the revision only where the revision is known and, for a checkout's,
the checkout was cloned from the repository: another one's commit need not be there. Else it links the
repository itself, as the project's and not as the source of this version.

Whoever runs a modified version points SOURCE_URL_CONFIG at the source of theirs. A value that is no
plain https address is reported (check) and the page then claims no address for this version: the
default one would be false.

The exact versions of the framework and LMS are for signed-in users: a guest reads their names, holders,
licences and repositories."""

import functools
import pathlib
import re
from urllib.parse import urlsplit

import frappe

REPOSITORY_URL = "https://github.com/upper-code/sopho_lms"
SOURCE_URL_CONFIG = "sopho_lms_source_url"
PAGE = "/sopho/source"
LABEL = "About and source code"
# The file of the source that names what is adapted from other projects.
NOTICES = "THIRD-PARTY-NOTICES.md"

LICENCES = {
	"AGPL-3.0-or-later": "https://www.gnu.org/licenses/agpl-3.0.html",
	"MIT": "https://opensource.org/license/mit",
}
# The apps this one is built on: package -> (name, holder, licence, repository). Attribution, so by their own names.
UPSTREAM = {
	"frappe": ("Frappe Framework", "Frappe Technologies Pvt. Ltd.", "MIT", "https://github.com/frappe/frappe"),
	"lms": ("Frappe LMS", "Frappe Technologies Pvt. Ltd.", "AGPL-3.0-or-later", "https://github.com/frappe/lms"),
}

# What the framework's script of the website pages reads.
_BOOT = {"lang", "sysdefaults", "time_zone", "assets_json"}
_COMMIT = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
_RELEASE = re.compile(r"\d+\.\d+\.\d+")
_PACKAGE = pathlib.Path(__file__).resolve().parent


@functools.cache
def revision() -> str | None:
	"""The commit of the running code, None when it is not known (read once per process: new code
	comes with a restart)."""
	return _archive_revision() or checkout_revision(_PACKAGE.parent)


def _archive_revision() -> str | None:
	"""The commit `git archive` wrote into revision.txt, None in a checkout."""
	try:
		written = (_PACKAGE / "revision.txt").read_text(encoding="utf-8").strip()
	except (OSError, ValueError):
		return None
	return written if _COMMIT.fullmatch(written) else None


@functools.cache
def is_foreign_checkout() -> bool:
	"""Whether the running code is that of a git checkout which was not cloned from REPOSITORY_URL (or
	whose config does not say). An archive's own revision counts whatever .git lies around it: an
	unpacked release may be kept in a repository of one's own. Read once per process, as revision()."""
	return _archive_revision() is None and is_checkout_of_the_repository(_PACKAGE.parent) is False


def linked_revision() -> str | None:
	"""The commit the repository is linked at: the running one, where the repository can be taken to have it."""
	return None if is_foreign_checkout() else revision()


def checkout_revision(root: pathlib.Path) -> str | None:
	"""HEAD's commit of the git checkout whose top folder is root (also a linked worktree); None when
	root is none, or its files are not read as expected."""
	try:
		git, common = _git_folders(root)
		head = (git / "HEAD").read_text(encoding="utf-8").strip()
		if not head.startswith("ref:"):
			return head if _COMMIT.fullmatch(head) else None
		ref = head.removeprefix("ref:").strip()
		if not ref.startswith("refs/") or ".." in ref:
			return None
		if (common / ref).is_file():
			commit = (common / ref).read_text(encoding="utf-8").strip()
			return commit if _COMMIT.fullmatch(commit) else None
		for line in (common / "packed-refs").read_text(encoding="utf-8").splitlines():
			commit, _space, name = line.partition(" ")
			if name == ref and _COMMIT.fullmatch(commit):
				return commit
	except (OSError, ValueError):
		pass
	return None


def _git_folders(root: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path]:
	"""(the checkout's own git folder, the one its worktrees share)."""
	git = root / ".git"
	if git.is_file():
		git = root / git.read_text(encoding="utf-8").strip().removeprefix("gitdir:").strip()
	if (git / "commondir").is_file():
		return git, git / (git / "commondir").read_text(encoding="utf-8").strip()
	return git, git


_REMOTE = re.compile(r'\[\s*remote\s+"(.*)"\s*\]', re.IGNORECASE)
# https://host/path, ssh://user@host:22/path; user@host:path -- without a scheme and a colon it is a folder.
_REPOSITORY = re.compile(r"(?:(?:https?|ssh|git)://(?:[^@/]*@)?([^/:@]+)(?::\d+)?/|(?:[^@/:]*@)?([^/:@]+):)(.+)")


def is_checkout_of_the_repository(root: pathlib.Path) -> bool | None:
	"""Whether the git checkout whose top folder is root was cloned from REPOSITORY_URL, by its config
	read as a file: the remote "origin", or without one "upstream" (bench get-app's name for it). None:
	root is no checkout. A config that cannot be read, or names no such remote, is False. The address itself is never given
	away: it may hold a password."""
	if not (root / ".git").exists():
		return None
	remotes, section = {}, None
	try:
		for line in (_git_folders(root)[1] / "config").read_text(encoding="utf-8").splitlines():
			line = line.strip()
			if line.startswith("["):
				named = _REMOTE.match(line)
				section = named and named.group(1)
				continue
			key, equals, value = line.partition("=")
			if section and equals and key.strip().lower() == "url":
				remotes.setdefault(section, value.strip().strip('"'))
	except (OSError, ValueError):
		return False
	return _repository(remotes.get("origin") or remotes.get("upstream") or "") == _repository(REPOSITORY_URL)


def _repository(url: str) -> tuple | None:
	"""(host, path) of a repository's address in any of git's forms, without a user, a port, ".git" and a
	slash at the end; None when it is none (a folder)."""
	parts = _REPOSITORY.fullmatch(url.strip().lower())
	return (parts.group(1) or parts.group(2), parts.group(3).strip("/").removesuffix(".git").strip("/")) if parts else None


def is_source_url(value) -> bool:
	"""An https address a page can link: a host, no name or password in it, no space, control
	character, quote or bracket of markup."""
	if not isinstance(value, str) or not 0 < len(value) <= 2000:
		return False
	if any(ord(char) <= 32 or ord(char) == 127 or char in "<>\"'`\\" for char in value):
		return False
	try:
		parts = urlsplit(value)
		_port = parts.port
	except ValueError:
		return False
	return parts.scheme == "https" and bool(parts.hostname) and "@" not in parts.netloc


def source_url() -> str | None:
	"""Where the source of this version is: the site's (or the bench's) config, else the repository at
	the running revision, or the repository itself where that revision is not to be linked
	(linked_revision); None for a config value that is no address."""
	configured = frappe.conf.get(SOURCE_URL_CONFIG)
	if configured is not None:
		return configured if is_source_url(configured) else None
	commit = linked_revision()
	return f"{REPOSITORY_URL}/tree/{commit}" if commit else REPOSITORY_URL


def check() -> list[str]:
	"""What is wrong with the address the page gives, said after every migrate (never a failure): a
	configured one that cannot be shown; without a configured one, a revision that is not known, and a
	checkout that was not cloned from REPOSITORY_URL (not an unpacked archive inside one). Not seen:
	uncommitted changes, and commits on top that were never published (that takes git, which is not run)
	-- whoever changes the code sets SOURCE_URL_CONFIG."""
	if source_url() is None:
		return [
			f"source page: site config {SOURCE_URL_CONFIG} is not a plain https address -- {PAGE} shows no source for this version"
		]
	if frappe.conf.get(SOURCE_URL_CONFIG) is not None:
		return []
	problems = []
	if revision() is None:
		problems.append(
			f"source page: the revision of the installed code is not known -- {PAGE} links the project's repository, "
			f"not this version; site config {SOURCE_URL_CONFIG} names the source of this one"
		)
	if is_foreign_checkout():
		problems.append(
			f"source page: the app's checkout was not cloned from {REPOSITORY_URL} (its remote is another one, or cannot be read) -- "
			f"{PAGE} links the project's repository, not this version; if the code differs, site config "
			f"{SOURCE_URL_CONFIG} must name its source"
		)
	return problems


def upstream(versions: bool = True) -> list[dict]:
	"""The framework and LMS as installed, linked at their release where the version names one; without
	versions, their names and repositories."""
	from sopho_lms import lms_compat

	apps = []
	for package, (name, holder, licence, repository) in UPSTREAM.items():
		try:
			version = lms_compat.installed_version(package) if versions else ""
		except Exception:
			version = ""
		apps.append(
			{
				"name": name,
				"holder": holder,
				"licence": licence,
				"licence_url": LICENCES[licence],
				"version": version,
				"url": f"{repository}/tree/v{version}" if _RELEASE.fullmatch(version) else repository,
			}
		)
	return apps


def page_context(context):
	"""www/sopho/source.py."""
	from frappe import _

	from sopho_lms import __version__, branding

	context.no_cache = 1
	context.title = _("About and source code")
	# The framework writes `boot` into every page: this one needs none of the site's name or its apps.
	context.boot = {key: value for key, value in (context.get("boot") or {}).items() if key in _BOOT}
	linked = linked_revision()
	configured = frappe.conf.get(SOURCE_URL_CONFIG)
	context.app = {
		"name": branding.BRAND,
		"version": __version__,
		"revision": revision(),
		"licence": "AGPL-3.0-or-later",
		"licence_url": LICENCES["AGPL-3.0-or-later"],
		"source": source_url(),
		# Else the address is the project's, and no claim about this version.
		"exact": linked is not None or configured is not None,
		# Beside the revision's own address: a checkout may run a commit that was never published.
		"repository": REPOSITORY_URL if linked and configured is None else None,
		"notices": NOTICES,
		# Where the file is in a source of someone's own is not known here.
		"notices_url": f"{REPOSITORY_URL}/blob/{linked or 'HEAD'}/{NOTICES}" if configured is None else None,
	}
	context.upstream = upstream(versions=frappe.session.user != "Guest")
	return context


def add_footer_link(context):
	"""update_website_context: the page in the footer of the framework's website pages, beside the
	company's own links and whatever its footer says. Never fails a page."""
	try:
		if not isinstance(context, dict):
			return
		items = list(context.get("footer_items") or [])
		if any(isinstance(item, dict) and item.get("url") == PAGE for item in items):
			return
		# A new list: the one in the context may be shared between requests. The template translates the label.
		context["footer_items"] = [*items, frappe._dict(label=LABEL, url=PAGE, right=1, child_items=[])]
	except Exception:
		return
