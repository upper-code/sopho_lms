# Sopho LMS

Sopho LMS (`sopho_lms`) is an app for the open-source [Frappe Framework](https://github.com/frappe/frappe) (MIT) and
[Frappe LMS](https://github.com/frappe/lms) (AGPL-3.0-or-later), version 16. It is an independent project, not
affiliated with or endorsed by Frappe Technologies; Frappe is a trademark of its owner. Below, "the framework" and "LMS"
are these two.

It is for people who run LMS sites for schools and companies and need more than LMS checks by itself:

- **Results of external tools gate lessons and certificates.** An exam taken in another system is placed in a lesson;
  the lesson completes, and the certificate is issued, only after the learner passed it.
- **A gradebook** of a course's learners against these exams, with a CSV export.
- **Privacy and retention**: a pseudonymous id of every person, restriction, erasure and export of a person, an
  export of the whole site, terms for logs, a page where a person asks for their data.
- **A strict policy** for guests, for requests from other sites, for outgoing calls and for what a site's owner may set.
- **Operations** for whoever runs the site: a command that answers in JSON, checks after a restore or an update.

> **This app changes the whole site, not only the lessons that use it. Take a backup, and try it on a new site first.**

## What installing it changes

All of this happens on installation and again after every `bench migrate`. "No switch" means that only removing the app
opens it again.

| What changes | Reversed or opened by | Deletes data |
|---|---|---|
| Logs are kept 30, 14 or 7 days, deleted documents 30 days; a longer term in Log Settings is shortened ([terms](docs/site-policy.md#logs-and-deleted-documents)) | no switch; a shorter term you set stays | **yes: the daily clean-up deletes what is older**, OAuth tokens that expired more than 30 days ago included, with their refresh tokens |
| The framework's MCP server is off and refused; LMS's OAuth client for the vendor's MCP gateway is removed | no switch | **yes: that client, its tokens and codes** |
| The framework's AI assistant (Flow) is switched off, its methods refused, its jobs stopped | no switch | no |
| Guests no longer see instructors, reviews, certificates and the job board | `sopho_lms_public_surfaces` | no |
| Signed-in people who are not System Users call only the framework's methods that LMS's and the framework's own pages use; the desk's are refused to them ([details](docs/site-policy.md#methods-of-the-framework)) | `sopho_lms_framework_methods`, for single methods | no |
| Guests no longer see profiles, site statistics and LMS's pages outside the storefront | no switch | no |
| The sign-up pages lead to the sign-in, whatever the sign-up setting says ([limits](#known-limits)) | no switch | no |
| The password-reset letter is sent by a background job; it needs a running worker ([details](docs/site-policy.md#the-sign-ins-letters)) | no switch | no |
| The sign-in by an e-mailed link is off until the operator switches it on | the operator's command `email_link_sign_in`, or System Settings | no |
| Requests that another site makes the browser send are refused; so is a session id in a URL (`bench browse --user`) | `sopho_lms_cross_site_methods`, for single methods | no |
| The framework's own "download my data" and "delete my account" are refused and lead to `/sopho/privacy` | no switch | no |
| Merging two users is refused, and so is merging courses or lessons that hold external material | no switch | no |
| Certificates print with this app's format; LMS's is disabled and issued certificates are moved | uninstalling restores it; another format you choose as the default stays | no |
| Upload types are limited: HTML, SVG, JS and XML types are taken out, an empty list gets a default | System Settings, for all but those types | no |
| Telemetry, update notices and the pseudo-language `eo` are off; prints use a local PDF generator | no switch | no |
| Programming exercises are refused until a code runner of your own is set in LMS Settings | LMS Settings (a System Manager) | no |
| The site name "Frappe" becomes "Sopho LMS" where no other name is set; the footer and some texts follow ([list](docs/branding.md)) | your own name in Website Settings | no |
| LMS's sidebar gets the links "Sopho" and "Source code" (added once; a link you remove stays removed), the website footer a link to `/sopho/source` | LMS Settings, for the sidebar | no |
| A Moderator who is not a System Manager can no longer set some fields of badges, batches and LMS Settings | a System Manager sets them | no |

Two functions of the upstream apps are replaced in memory, for **every** site that a worker process serves: LMS's
lookup of a visitor's country at ip-api.com, and the framework's delivery of trial feedback to its vendor.
[What uninstalling restores](docs/operations.md#uninstalling) is less than what installing changes.

## Requirements

| What | Needed |
|---|---|
| Framework and LMS | version 16 of both. Tested with framework 16.62.2 with LMS 16.6.0, and 16.68.0 with 16.8.0 |
| Python | what the framework needs (16.68: Python 3.14) |
| Database | MariaDB with `innodb_snapshot_isolation` **off** (below). Erasing a person is written for MariaDB only |
| Redis | reachable, also during an erasure; Lua scripts (`EVAL`) allowed |
| PDF | a working `wkhtmltopdf`, and fonts for your languages (for Georgian: Noto Sans Georgian or DejaVu Sans) |
| Payments app | not needed by this app. LMS 16.8 itself requires and installs it; without it the related checks are skipped |
| Other apps | an app nobody reviewed here is listed by the checks; it is not blocked |
| Sites on one bench | the two replacements above also reach sites without this app: give such sites a bench of their own |

MariaDB switches the setting on by default since 11.6.2; saving results and erasing a person then fail with error 1020.
Put this under `[mysqld]` in the server's configuration and restart it:

```ini
innodb_snapshot_isolation = OFF
```

## Install

On a bench with the framework and LMS of version 16:

```sh
bench get-app https://github.com/upper-code/sopho_lms
bench --site <site> backup --with-files
bench --site <site> install-app sopho_lms
bench --site <site> enable-scheduler
```

Restart the bench's processes afterwards. The scheduler clears the logs and finishes lessons that waited.

### Reading the report

Installation and every migrate end with a report, `sopho_lms: compatibility problems`, also kept in the Error Log. **It
is a report, not a failure**: nothing was rolled back. It begins with the MariaDB setting where that is wrong. The rest
says what differs from a site that keeps every rule of this app. On an ordinary site expect lines about

- `allow_tests` or `developer_mode`, a scheduler that is off or paused, a daily clean-up that has not run yet;
- on the first installation, that the job `sopho_lms.privacy.expire_archived_payments` is not on the site: the framework
  makes it a moment later, and the next migrate no longer says so;
- other installed apps: they are listed because nobody reviewed their guest methods and outgoing calls here;
- LMS's demo course ([how to remove it](docs/operations.md#a-new-site)) and open sign-up;
- the source page, when the code is a changed copy ([what to set](docs/operations.md#the-source-page)).

A line that names a function, field or file of LMS or the framework as missing or changed means that the installed
version is newer than the tested ones: read it before the site is used.

## Configuration

Keys of the site's `site_config.json` unless noted. All are optional.

| Key | Value | What it does |
|---|---|---|
| `sopho_lms_public_surfaces` | list of `certificates`, `instructors`, `reviews`, `jobs` | what guests may see ([details](docs/site-policy.md#what-a-guest-sees)) |
| `sopho_lms_source_url` | an `https://` address | where the source of the running version is; set it when you changed the code |
| `sopho_lms_payment_retention_years` | a number `1`–`6`, or `"none"`; default 6 | how long payments of erased people are kept; only in the site's own file |
| `sopho_lms_cross_site_methods` | list of method names | methods another site may call through the browser |
| `sopho_lms_framework_methods` | list of method names | more of the framework's methods for signed-in people who are not System Users, for a page of your own ([details](docs/site-policy.md#methods-of-the-framework)) |
| `sopho_reissue` | `1`; default off | authors may reissue an exam |
| `sopho_connector_launch_url` | URL template with `{placement}` | opens a placement. A connector writes this and the next three |
| `sopho_connector_choose_material_url` | URL template with `{lesson}` | chooses material for a lesson |
| `sopho_connector_reissue_url` | URL template with `{placement}` | reissues an exam |
| `sopho_connector_cross_site_paths` | list of paths | paths an external tool posts to |
| `sopho_ip_limits.json` | a file in `sites/` or in the site's folder | networks with higher rate limits ([format](docs/site-policy.md#rate-limits-and-shared-networks)) |

Set lists and numbers with `bench --site <site> set-config --parse <key> '<value>'`; without `--parse` a list is stored
as text and ignored, and so is a number other than 0 or 1 (the retention term then stays the longest).

Keys of the framework that this app reads:

| Key | How it is read |
|---|---|
| `maintenance_mode`, `pause_scheduler`, `allow_reads_during_maintenance`, `disable_scheduler` | whether the operator closed the site ([suspending](docs/operations.md#suspending-a-site)) |
| `encryption_key` | reported when missing after a restore |
| `allow_tests`, `developer_mode`, `monitor` | reported when on; `allow_tests` also opens this app's test methods |
| `rq_results_ttl`, `rq_job_failure_ttl` | reported when longer than the framework's defaults |
| `route` (Pilot's) | with `public_scheme` `https`, letters name the site over https. Pilot writes it only when a domain provider returned a route policy; a site without it, with a certificate that Pilot obtained itself, needs `host_name` ([details](docs/site-policy.md#addresses-in-letters)) |
| `host_name`, `hostname` | the site's address where they are set, before `route` |
| `chromium_path` (common config) | whether `chrome` may stay the PDF generator |
| `pulse_api_key`, `pulse_force_enabled`, `fc_communication_secret`, `ai_keys`, `setup_wizard_exception_email`, `error_report_email`, `push_relay_server_url` | reported when set: each lets the site call out |
| `pilot_endpoint`, `pilot_auth_token` | reported when set, not counted by `info()` |

The environment variable `FRAPPE_SENTRY_DSN` is reported as well; `SOPHO_TEST_SOCKETIO` is for the
[tests](docs/development.md#tests) only.

## Connecting a tool

This app has no protocol of its own. A **connector**, a separate app on the same site (for example an LTI 1.3
platform), opens the external tool and hands its results over through a small documented interface. Without a connector
the app works, and the buttons "Open in Sopho" and "Choose Sopho material" are disabled; "Sopho" is the name the pages
give the external tool. Start with [docs/integrating-tools.md](docs/integrating-tools.md).

Authors work on `/sopho/course/<course>`: each lesson has its material there, with the rule that counts (passed at a
percentage, or attempted). "Passed" is irreversible: a later, lower score never takes it back.

## Security and privacy in brief

- What LMS shows guests about people is closed by default; a new guest method is reported until somebody reviewed it.
- A request that another site makes the browser send calls no method, signs nobody in and writes nothing.
- The site calls no other host by itself; what remains is listed with its reason.
- A site's owner needs no System Manager role; what the owner's roles may set is limited on the server.
- Every person has a pseudonymous id; by the interface's rules an external tool gets that id, not the e-mail address.
- A restricted or disabled person is refused at every door: sign-in, launch, result.
- Erasure removes a person from LMS, the framework, files, queues and search indexes, and is tested for leftovers.
- What an erasure removes is a numbered, frozen profile, so that a repeat after a restore removes the same.
- Paid payments are kept in a small blocked archive, without name or address, until their term ends.
- The app has not been audited by a third party.

## Known limits

- **Sign-up.** `/new-sign-up` and `/complete_signup` always lead to the sign-in, even if a System Manager opens
  sign-up. The last step of a social sign-up therefore cannot be reached.
- **The payment archive** keeps payments six years after the year they were made in, the longest term of the
  bookkeeping law it was written for. Only `1`–`6` and `"none"` are possible. Who must keep them longer exports the
  archive before the term ends (`export_company`).
- **Languages.** The pages are complete in English and Russian. Georgian covers only the texts that replace LMS's; its
  wording awaits a native speaker. Many error messages of the server exist in English only.
- **Outgoing calls of the browser.** Lesson videos and LMS's player load from their hosts, which see the visitor's
  address ([list](docs/site-policy.md#services-a-visitors-browser-loads)). Name them in your privacy notice.
- **Checks read source code**: they find most new guest methods and outgoing calls after an update, not all
  ([what they miss](docs/site-policy.md#what-the-check-does-not-see)).
- Further limits stand in the document of each topic.

## Documents

| Document | About |
|---|---|
| [operations.md](docs/operations.md) | the command, `info()`, suspending, new sites, restores, updates, uninstalling, the source page, the host |
| [privacy.md](docs/privacy.md) | the subject, restriction, erasure, exports, the payment archive |
| [site-policy.md](docs/site-policy.md) | guests, logs, requests from other sites, rate limits, the owner, outgoing calls |
| [gradebook.md](docs/gradebook.md) | rows, columns, filters, the CSV |
| [reissue-and-restore.md](docs/reissue-and-restore.md) | reissued exams, course keys, commands after a restore |
| [integrating-tools.md](docs/integrating-tools.md) | how to write a connector, and its licence terms |
| [connector-interface.md](docs/connector-interface.md) | the exact interface |
| [branding.md](docs/branding.md) | which names and texts are replaced |
| [concurrency.md](docs/concurrency.md) | lock orders of every write path |
| [development.md](docs/development.md) | design, tests, updating the framework and LMS |

Terms used in all of them: **the operator** runs the site and its bench, with **the operator's tooling**, whatever
scripts do it, and may keep **a system of record** of the sites and people outside them; **the company** is the
organisation the site is run for and which answers for its data; **the owner** is the company's person on the site, who
holds LMS's roles (Moderator, Course Creator, Batch Evaluator) and is no System Manager; a **company site** is such a
site. If you run a site for yourself, you are all of them.

## Tests and contributing

`bench --site <site> run-tests --app sopho_lms`, on a disposable site only: some tests commit and delete data.
[development.md](docs/development.md#tests) has the details, [CONTRIBUTING.md](CONTRIBUTING.md) the setup, the rules
and the terms of a contribution. Report a vulnerability privately, as [SECURITY.md](SECURITY.md) says.

## Versions

Version 0.1.0 is the first public one ([CHANGELOG.md](CHANGELOG.md)); until 1.0, a minor version may change behaviour.
Separately numbered, and kept stable: the connector interface (3), erase profile 1, and the capabilities `privacy.v1`
and `siteOps.v1`.

## Licence

Copyright (c) 2026 Egor Surov. The app's own code is licensed under the GNU Affero General Public License, version 3
or later (AGPL-3.0-or-later); the text is in [LICENSE](LICENSE). **An additional permission under its section 7** lets a
separately developed tool use the connector interface under terms of its own; the text and its limits are in
[integrating-tools.md](docs/integrating-tools.md#copyright-terms-for-a-tool). A few files are adapted from Frappe LMS
and Frappe Pilot: [THIRD-PARTY-NOTICES.md](THIRD-PARTY-NOTICES.md) names them (one test module is under version 3 only),
and what is needed but not included. The page
`/sopho/source` of every site names the version and its source; whoever runs a modified version
[points it at their own](docs/operations.md#the-source-page).
