# CLAUDE.md

Guidance for coding agents (also read as `AGENTS.md`). `sopho_lms` is an app for Frappe Framework 16 and Frappe LMS
16: results of external tools gate lessons and certificates; privacy operations; a strict site policy; operations for
the site's operator. Start with [README.md](README.md); each topic has a document in [docs/](docs/). This file and
`docs/` are reference: they say how things are, not how they came to be.

## Commands

| | |
|---|---|
| All tests, on a disposable site with `allow_tests` | `bench --site <site> run-tests --app sopho_lms` |
| One module | `... run-tests --app sopho_lms --module sopho_lms.tests.test_connector` |
| Without a bench (what CI runs, with a package build) | `python3 -m compileall -q sopho_lms`, `python3 -m unittest sopho_lms.tests.test_hook_paths`, `uvx ruff@0.17.8 check .` |

Before a commit: the full suite. Without a bench run the static checks and say so. Some tests commit and delete data
([development.md](docs/development.md#tests)). Restart a running bench after changing Python.

## Layout

Paths in `sopho_lms/`.

| File | What |
|---|---|
| `hooks.py`, `install.py`, `uninstall.py`, `patches/` | hooks; what runs at install, migrate and removal; data patches |
| `gate.py`, `completion.py`, `certificate.py`, `overrides.py` | which placements a lesson requires; completing it; the certificate's gate; LMS's completion endpoints |
| `results.py`, `rejudge.py` | recording a result; judging again after a lower pass mark |
| `placements.py`, `sopho_lms/doctype/` | who manages a placement, its controls, a course's rename and delete; the doctypes |
| `reissue.py`, `course_key.py`, `restore_ops.py` | reissue groups; a course's key; commands after a restore |
| `gradebook.py` | the gradebook and its CSV |
| `connector.py` | **the connector interface**; a connector uses nothing else |
| `privacy.py`, `privacy_requests.py`, `retention.py` | subjects, restriction, erasure, exports; a person's request; terms of logs |
| `erased_files.py` | erased files still to be deleted from the disk |
| `public_access.py`, `discussions.py`, `cross_site.py`, `ip_limits.py`, `owner_policy.py` | guests; the realtime server; requests from other sites; rate limits; what the owner may set |
| `profiles.py` | whose profile a signed-in person sees; certificates by the generic methods |
| `framework_methods.py` | which methods of the framework people without desk access call |
| `document_names.py` | a document asked for by filters: `frappe.client.get`; an object in the place of a name |
| `sign_in.py` | the password-reset letter in a background job; the switch of the sign-in by an e-mailed link |
| `site_address.py` | the site's name over https in letters, by the public scheme in the site's configuration |
| `egress.py`, `closed_features.py` | outgoing calls; Flow, MCP and trial feedback closed |
| `branding.py`, `source_page.py`, `page_style.py`, `www/sopho/`, `templates/`, `public/`, `translations/` | names; the source page; the look and the pages; texts |
| `commands.py`, `factory.py`, `site_operations.py` | the operator's command; `info()` and `privacy.v1`; `siteOps.v1` |
| `lms_compat.py` | every internal of LMS that is used |
| `tests/network.py` | the network guard of all tests |

## Rules

- **No patches of LMS or the framework, no changes to LMS's schema.** Reach LMS only through `lms_compat` (`USED`,
  `RATE_LIMITED`, `FRAPPE_RATE_LIMITED`); add what is new there. Two functions are replaced in memory
  (`egress.replace_country_lookup`, `egress.replace_trial_feedback`), no others
  ([design](docs/development.md#design)).
- **The connector boundary** ([connector-interface.md](docs/connector-interface.md)): nothing about LTI here.
  `connector.py` takes and returns JSON only; a refusal is an answer, a lost transaction is `{"status":
  "transaction_lost"}`; the functions do not commit; nothing of a connector is called. Roles, "passed" and completion
  are decided here, from LMS's data. A changed parameter, answer, hook or config key is a change of the interface:
  raise `INTERFACE_VERSION`, and change the spec block, both documents and the connectors together.
- **"Passed" is irreversible.** A result is history and never edited. A placement and its results belong to one
  course; a lesson held by an active current issue does not move to another
  ([development.md](docs/development.md#how-a-lesson-is-completed)).
- **Reissue groups:** only `reissue.py`'s operations write a group's fields. One current issue per group, and only it
  is required. Every reader of passes uses the group rule (`gate.passed_requirements`)
  ([reissue-and-restore.md](docs/reissue-and-restore.md#reissue)).
- **Concurrency** ([concurrency.md](docs/concurrency.md)): the learner's `User` row first, their subject next, and
  only locking reads after it. A new write path keeps the documented order and gets a test on MariaDB.
- **Personal data** ([privacy.md](docs/privacy.md)): new learner data goes into `user_data_fields` and is classified
  for the erase profile. **A released profile never changes**: a change of what is erased is a new entry of
  `PROFILES`, and the pinned digest in `TestProfileDefinition` is never updated. Reports carry no personal data. No
  user ids of external systems are stored.
- **Reviewed lists** ([site-policy.md](docs/site-policy.md)): a new guest method, realtime publication or event, SPA
  route, method of the framework that LMS's pages name, sidebar row, outgoing call, log doctype or unsanitized field
  fails a `check()` until its list says why it is there. A method that shows people to guests gets a guest view.
- **The owner policy:** a change of what it limits raises `POLICY_VERSION`.
- **Names that others rely on** stay: the command `sopho-lms` with its alias `sopho-factory`, the functions of
  `factory.py` and `site_operations.py`, the keys of `info()`, `privacy.v1`, `siteOps.v1`, `ownerPolicy.v1`,
  `sopho.lms-*.v1`, doctypes, config keys, `/sopho/*` routes.
- **Tests:** a new class takes `NoNetwork` first among its bases.
- **Certificate:** raise the print format's `modified` with every edit.
- **Licence:** a new source file begins with the two `SPDX-` lines (in a template, a Jinja comment). Code taken from
  elsewhere is named in its file and in `THIRD-PARTY-NOTICES.md`. `connector.py` and `hooks.py` also carry the line
  that points to the additional permission (`# Additional permission under AGPL section 7: docs/integrating-tools.md`).
- No module has the name of a folder beside it (`x.py`, `x/`).
- English in code, comments, commits and documents. A document changes with the code it describes. Stage files by
  explicit paths.
