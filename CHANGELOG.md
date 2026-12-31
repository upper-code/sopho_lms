# Changelog

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/). Until 1.0 a minor version may change
behaviour. The connector interface, the erase profiles and the capabilities of the operator's command have
[numbers of their own](README.md#versions).

## [Unreleased]

- Restrict script origins, event attributes, framing, base URLs and objects on /lms and /sopho HTML.
  /lms also loads scripts from `https://www.youtube.com` and `https://player.vimeo.com`, which its video player needs,
  and from the site's own code runner. `livecode_url` empty: the script of the vendor's runner is blocked
  ([site-policy.md](docs/site-policy.md#browser-response-policy)).
  /lms allows `eval`, which LMS's tab of a person's roles calls; /sopho does not.
  Frappe bootstrap and page scripts still require inline execution.
  Frappe file responses are sandboxed: no script runs in a file opened by its own address, and audio and video still
  play there. HTML, XHTML, SVG and XML files download as attachments; the page that refuses a file or says it is
  missing is shown. Files a proxy delivers itself need the same headers there, the policy by the file's type
  ([site-policy.md](docs/site-policy.md#uploaded-files)).

- The LMS security log masks SCORM play tokens on access denial.

- SCORM completion retains suspend data. A package can update it after completion on reopening.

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
- Letters prepared or sent by background jobs, the e-mailed sign-in link, a new user's first link and the letter of an
  expired password name the site over https when `route.public_scheme` in `site_config.json`, as the bench manager
  Pilot writes it, is `https`. A configured `host_name` or `hostname` still comes first. Pilot writes `route` only when
  a domain provider returned a route policy: a site without it, with a certificate that Pilot obtained itself, needs
  `host_name`.
- The sign-in by an e-mailed link is the company's choice: off until the operator switches it on with the new function
  `email_link_sign_in`; `info()` has `emailLinkSignIn`. Needs a migrate.
- A learner sees their own profile and the profiles LMS's pages link to: instructors and evaluators of courses and
  batches open to them, authors of reviews, certified participants. Moderators, Course Creators, Batch Evaluators and
  System Managers see everyone's. Any other profile is answered as a user name nobody has. A certificate is read by the
  generic methods and REST by its learner and the staff
  ([site-policy.md](docs/site-policy.md#who-sees-whose-profile)).
- **People who are not System Users call a reviewed list of the framework's methods**: those LMS's pages, the framework's
  website pages and API clients use, and those open to guests. Any other is refused with 403. Methods of apps are not
  concerned. A page of the company's own that uses another method of the framework: site config
  `sopho_lms_framework_methods` ([site-policy.md](docs/site-policy.md#methods-of-the-framework)).
- For people who are not System Users: `frappe.client.get` by filters answers with a document they may read, or as for
  one that is not there; a request with an object or a list in the place of a document's name is refused; the realtime room of a
  whole doctype is closed; the meta tags of a profile they do not see are answered as none
  ([site-policy.md](docs/site-policy.md#documents-by-filters)).
- A failed part of `info()` is logged by the error's class, code and place in the code, without the traceback.

### Added

- A proxy may send a SCORM play token in the header `X-Sopho-Play-Token`, with `-` in its place in the address
  ([site-policy.md](docs/site-policy.md#scorm-play-token-in-a-header)).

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
