# Changelog

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/). Until 1.0 a minor version may change
behaviour. The connector interface, the erase profiles and the capabilities of the operator's command have
[numbers of their own](README.md#versions).

## [Unreleased]

- An erased person's files are recorded until they are deleted from the disk. A run that was killed or could not delete
  one is completed by a repeat of the erasure, by `apply_markers`, `sweep_orphan_files` or a new daily job; an upload that
  has taken the name since is never deleted, and one that shares the erased file's content keeps it. `erase_subject` and `apply_markers` answer `filesLeft`, `info()` has
  `erasedFiles`. Needs a migrate.
- `export_company` says what it did not copy and which files of its `File` rows are not on the disk (`skipped`,
  `complete`, in the manifest too) and refuses a site whose files
  folder is a symbolic link (`filesFolderIsLink`). A file removed while it runs no longer fails it.
- Erasing no longer deletes the target of a symbolic link inside the files folders; the file is counted in `filesLeft`
  until the operator has dealt with the link.
- The password-reset letter is prepared and sent by a background job; the request only accepts the address. A worker of the
  queue `short` must run. A request over https gets https addresses in the letter, on a site that configures no
  `host_name` too; a job that finds its address gone from the cache leaves a line in the app's log.
- The sign-in by an e-mailed link is the company's choice: off until the operator switches it on with the new function
  `email_link_sign_in`; `info()` has `emailLinkSignIn`. Needs a migrate.
- A failed part of `info()` is logged by the error's class, code and place in the code, without the traceback.

## [0.1.0] - 2026-12-27

The first public version, for Frappe Framework 16 and Frappe LMS 16. Connector interface 3, erase profile 1,
capabilities `privacy.v1` and `siteOps.v1`.

- Exams and other items of external tools, placed in lessons, gate the lesson's completion and the certificate. "Passed"
  is irreversible.
- A documented interface for connectors, the apps that open a tool and hand over its results.
- A gradebook of a course with a CSV export, and pages for learners and authors.
- Reissued exams, and commands that repair links and results after a restore (reissuing is off by default).
- A pseudonymous id for every person; restriction, erasure and export of a person; an export of the whole site; a page
  where a person asks for their data; terms for logs.
- A strict policy for guests, requests from other sites, outgoing calls, uploads and what the site's owner may set, with
  checks that report what an update opened. **It applies to the whole site**:
  [what installing changes](README.md#what-installing-it-changes).
- Rate limits that a school behind one address does not run into.
- A command for the operator that answers in JSON.
- Pages in English and Russian; the replaced texts of LMS in Georgian too.
- A public page that names the running version and its source.

[0.1.0]: https://github.com/upper-code/sopho_lms
