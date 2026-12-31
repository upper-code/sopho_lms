# Operating a site

For whoever runs the site and its bench ("the operator"; terms: [README](../README.md#documents)). Privacy functions are
described in [privacy.md](privacy.md), the commands for reissued exams in
[reissue-and-restore.md](reissue-and-restore.md).

- [The command](#the-command)
- [`info()`: the readiness card](#info-the-readiness-card)
- [Functions of `siteOps.v1`](#functions-of-siteopsv1)
- [A new site](#a-new-site)
- [Suspending a site](#suspending-a-site)
- [After a restore](#after-a-restore)
- [After an update](#after-an-update)
- [Uninstalling](#uninstalling)
- [The source page](#the-source-page)
- [Requirements to the host and its operator](#requirements-to-the-host-and-its-operator)

## The command

```sh
bench --site <site> sopho-lms <function> --input <args.json>
echo '{"dry_run": true}' | bench --site <site> sopho-lms clean_demo --input -
bench --site <site> sopho-lms export_subject --input args.json --output export.json
```

(`sopho-factory` is the command's older name; it stays and does the same.)

- Run it as the bench's user. It refuses to run as root.
- **Arguments** are one JSON object, keyword to value, in a file or on stdin. A function without arguments needs no
  `--input`. Do not use `bench execute` instead: it evaluates its arguments as Python and runs a failed function a
  second time.
- **The answer** is one line of JSON on stdout. With `--output` it goes into a new file with mode 0600, and stdout only
  says where: `{"status", "output"}`. The file is made **before the function runs**: if it exists already (it is never
  overwritten) or cannot be created (its folder must exist), the function does not run and the exit code is 2. A call
  that is not one leaves no file. A process that was killed may leave it empty or cut off: treat it as holding personal
  data, and not as a sign that the function finished.
- The command commits after the function and rolls back a fault. Everything else that is printed goes to stderr.
- **Never forward or keep stderr**: the trace of a fault may hold an e-mail address. Log the exit code and stdout.
- **`export_subject` is the exception**: its answer is the person's data. Always give it `--output`, with a file name
  that names nobody, and never log its stdout. `operation`, which the privacy reports repeat, is an opaque id of up to
  128 characters, never an address.

| Exit code | Meaning | Answer |
|---|---|---|
| 0 | the function answered, **whatever its `status`** — a refusal too | the function's answer |
| 1 | a fault; the transaction was rolled back | `{"format", "action", "status": "fault", "error": <class of the exception>}`; an erasure stopped by course exports it cannot check adds `files` |
| 2 | not a call: unknown function, arguments that are no JSON object or do not fit, an `--output` file that cannot be created | `{"status": "invalidArguments", "error"}`; as root `{"status": "refused", "error"}`; always on stdout |

**Exit code 1 without a JSON answer on stdout** is not the fault of the table. With `--output`, stderr may say that only
the answer could not be written (a full disk, the file removed meanwhile), and then whether the function finished, its
result standing, or ended with a fault. Otherwise the outcome is not known: the function may have run. Running it again
is safe, but the answer tells of what is left to do; what only the first answer held (the counts of an erasure, the
`purgedMethods` of `quiesce`) is not repeated.

`erase_subject` commits a restriction and flushes the site's queues in transactions of their own before it runs, so a
fault of the erasure leaves the person restricted ([privacy.md](privacy.md#functions)).

| Functions | Described in |
|---|---|
| `info`, `apply_uploads`, `email_link_sign_in` | here |
| `clean_demo`, `set_up_site`, `stop_jobs`, `list_jobs`, `enable_scheduler`, `quiesce`, `resume`, `after_restore`, `after_update` | [here](#functions-of-siteopsv1) |
| `subject_of`, `restrict_subject`, `erase_subject`, `export_subject`, `apply_markers`, `sweep_orphan_files`, `export_company` | [privacy.md](privacy.md#functions) |
| `mark_lost`, `mark_successor_lost`, `dangling_placement_links`, `record_manual_result` | [reissue-and-restore.md](reissue-and-restore.md#after-a-restore) |

`apply_uploads()` sets the list of allowed upload types again, as every migrate does:
`{"status": "applied", "changed", "allowedFileExtensions", "uploads"}`; `uploads` counts the problems left, 0.

`email_link_sign_in(on=null)` reads or switches the [sign-in by an e-mailed link](site-policy.md#the-sign-ins-letters).
Without an argument it answers, for example, `{"status": "ok", "on": false}`; with `true` or `false`, for example,
`{"status": "applied", "on": true, "changed": true}`. `on` is the state after the call, `changed` whether the call changed
it. Or `refused` with `reason` `invalidOn`, or `onlyWayIn` (it is the only way in and stays on).

## `info()`: the readiness card

`info()` changes nothing. It runs the checks over the sources and stored data, so ask for it at a deployment, not every
minute.

| Key | Meaning | On a ready site |
|---|---|---|
| `version` | this app's version | |
| `capabilities` | `privacy.v1`, `siteOps.v1` | both |
| `ownerPolicy` | version of the limits on what the owner may set | the version your tooling expects |
| `ownerPolicyProblems` | `policy`, `stored`, `systemManagerOwners`, `uploads`: four counts | each 0 |
| `egressProblems` | what would let the site call out by itself | 0 |
| `privacyProfiles` | the erase profiles this version runs | `[1]` |
| `privacyProblems` | what the privacy, guest and retention checks find | 0 |
| `privacyOpen` | what `privacy.v1` still lacks in this version | `[]` |
| `erasedFiles` | `left`: files of erased people [still on the disk](privacy.md#files-on-disk); `oldestDays`: for how many days the oldest, `null` without any | `left` 0 |
| `retentionLate` | daily clean-ups that are late while the scheduler is in order | 0 |
| `publicSurfaces` | what is open to guests | what the company asked for |
| `emailLinkSignIn` | whether the [sign-in by an e-mailed link](site-policy.md#the-sign-ins-letters) is on | `false`; `true` where the company asked for it, or where it was the only way in at the installation or the first update. `null`: it could not be read |
| `paymentRetentionYears` | term of the payment archive; 0 when none is kept | the company's term |
| `paymentArchiveReaders` | enabled users with the role `Sopho Payment Archive` | the number the company decided |
| `connector` | `interface` (3), `problems`, `connectors` (the installed ones) | `problems` 0 |

**`null` in place of a count means that the check itself failed. Treat it as "not ready", never as "no problems".** The
lines behind the counts are in the report of the last migrate (Error Log, `sopho_lms: compatibility problems`).

The app only reports; it does not stop a site that has problems. Let real people in only when the four
`ownerPolicyProblems`, `egressProblems`, `privacyProblems` and `connector.problems` are the number 0 and `privacyOpen`
is an empty list. Look again after every update: a new version may find something new on a site that is already in use.

`erasedFiles.left` above 0 is no reason to keep a site closed: the daily job completes it, also after a long suspension.
When the deletion has failed over two days, or the job is stopped or does nothing, it counts in `privacyProblems` as well:
mend the folder's permissions, [the link among the files](privacy.md#files-on-disk) or the job, then run `apply_markers` with an empty list, or repeat the erasure.

`retentionLate` is different. After a long suspension or a restore of an old copy the daily jobs are late until their
next run. Give them a day or two; raise an alarm if the number stays. When something else is wrong with the scheduler,
a late job is counted in `privacyProblems` instead.

`allow_tests` and `developer_mode`, a scheduler that is off, and open sign-up are counted in `privacyProblems`. A site
closed on purpose is not a problem when it is closed [with all three keys](#suspending-a-site).

## Functions of `siteOps.v1`

Every function can be run again: a repeat finds what is done and says so. A refusal is decided before anything is
written. No answer names a person. From Python they do not commit, and each needs a transaction of its own.

### `clean_demo(dry_run=false)`

Removes the demo course, batch, quiz and people that LMS's setup makes, with LMS's own cleaner. That cleaner goes by
titles and addresses alone, so this function first makes sure that nothing of it is real. Any doubt is a refusal.

| `status` | Meaning |
|---|---|
| `absent` | none of LMS's demo people are here |
| `wouldClean`, `cleaned` | `counts` (what goes): `users`, `courses`, `batches`, `quizzes`, `questions`, `contacts`, `mails`; `left` (what stays): `questions`, `contacts`, `mails` |
| `refused` | `reason`: `invalidDryRun`, or `notDemoOnly` with `problems` |

| In `problems` | Found |
|---|---|
| `peopleAtDemoAddresses` | a user at a demo address who is not LMS's |
| `demoUsersSignedIn` | somebody signed in as a demo user |
| `incompleteDemo` | neither the demo course nor all of its people are here |
| `coursesOfTheTitle`, `quizzesOfTheTitle`, `batches` | more than one, or one that is not as the demo's is |
| `editedSinceTheSetup` | a demo course, chapter, lesson, quiz or batch was changed |
| `files` | attachments of those or of the demo people |
| `linksToDemoPeople` | documents that name a demo person and would stop the deletion |
| `rowsSinceTheSetup` | an enrolment, lesson, placement, result or payment made later or by somebody else; any comment or task about the content or the people |

What it leaves, counted in `left`:

- questions and contacts that were changed or that something else refers to. Questions of a demo quiz somebody deleted
  earlier stay and are not counted;
- mails to anybody but the demo's people. Waiting mails to Administrator go only while the queue is provably the
  setup's; one more user on the site, such as a connector's machine user, is enough to keep them. `left.mails` is what
  the site will send once it may.

Run it while the site is closed and [quiet](#suspending-a-site).

### `set_up_site(...)`

Runs the framework's setup wizard without a person at the screen, sets LMS's default currency and the site's name.

| Argument | Value |
|---|---|
| `language` | a code (`"en"`). A language that is switched off is switched on; one the site lacks needs `language_name` |
| `country` | a Country of the framework |
| `timezone` | an IANA name (`"Europe/Berlin"`) |
| `currency` | a code (`"EUR"`); one the site lacks needs `currency_details` |
| `company_name` | optional: the site's name, one line without markup |
| `language_name` | optional, see `language` |
| `currency_details` | optional: `symbol` (required), `symbol_on_right`, `fraction`, `fraction_units`, `smallest_currency_fraction_value`, `number_format` |

The answer is `{"status": "applied", ...}` with

- `language`, `currency`: `present`, `enabled` or `created`; `wizard`: `completed` or `alreadyComplete`;
- `differs`: which of `language`, `country`, `timezone` an already complete site has otherwise. They are left as they
  are;
- `defaultCurrency`, `companyName`: `set` or `unchanged`, and `notGiven` without a name;
- `systemManagers` (a count) and `onlyAdministratorIsSystemManager`: for you to judge; `schedulerEnabled`.

Reasons of a refusal: `invalidLanguage`, `unknownLanguage`, `ambiguousLanguageName`, `unknownCountry`,
`unknownTimezone`, `invalidCurrency`, `unknownCurrency`, `invalidCurrencyDetails`, `invalidCompanyName` (also a name
that this app would [replace](branding.md)), `noCurrencyField` (an LMS without the setting), `currencyMismatch` (the
site was set up with another currency; adds `siteCurrency`, `globalCurrency`).

The wizard makes no user here. It does make LMS's demo content, and it switches the scheduler on: from the commit on,
jobs run and queued mail may leave. Users, passwords and invitations stay yours to make.

### Jobs and the scheduler

| Function | Answer |
|---|---|
| `stop_jobs(jobs)` — a list of method names; the app proposes none | `stopped`, with `jobsStopped`, `jobsAbsent` (the site has no such job), `changed` (how many were running); or `refused`, `invalidJobs` |
| `list_jobs()` — reads only | `ok`, with `running`, `stopped` (method names), `schedulerEnabled` |
| `enable_scheduler()` | `enabled` or `disabledByConfig` (the config has `disable_scheduler`: remove it), with `changed` |

### `quiesce(wait_seconds=0)`

Drops the site's queued jobs, waits for the running ones, and drops what is queued meanwhile. `wait_seconds` is at most
3600; the readings themselves may take some 30 seconds more.

| `status` | Meaning |
|---|---|
| `quiet` | three readings in a row, a second apart, found no job waiting, starting or running |
| `running` | jobs were still running or kept coming when the time was up, or a key went off meanwhile (`closed` is then `false`) |
| `refused` | `invalidWait` (with `maximum`), or `notClosed`: `maintenance_mode` and `pause_scheduler` are not both on; nothing was dropped |

The first two carry `purged` (how many jobs were dropped), `purgedMethods` (method to count; `unknown` when it cannot be
read), `running` and `closed`.

**A dropped job is lost.** Scheduled jobs come again; a course import, the follow-up of a rename, a mailing started by
hand or a re-judging of results does not. `purgedMethods` says what to do again.

### `resume()`

Switches the scheduler on after a suspension. `resumed`, or `closed` while `maintenance_mode` or `pause_scheduler` is
still on; with `schedulerEnabled` (`false` when the config has `disable_scheduler`) and `suspensionKeys`, those of the
three keys the config still names, whatever their value.

### `after_restore(files_copied_unix=0)`

Checks a restored site and applies the upload list again. `files_copied_unix` is when the files were copied (UTC,
seconds); 0 skips that comparison.

| Key of the answer (`status`: `checked`) | Meaning |
|---|---|
| `encryptionKey` | `present`, or `missing`: the site's config has none. No secret is read then, because the framework would write a new key and the old secrets would stay lost behind it |
| `passwordsStored`, `passwordsChecked`, `passwordsUnreadable` | counts of the site's secrets |
| `passwordsReadable` | whether all can be read; `null` when the site stores none |
| `filesAfterCopy` | attachments the database names that are newer than the copy of the files; `null` when not asked |
| `uploads` | the answer of `apply_uploads`, or `{"status": "failed", "error"}` |
| `patchesPending`, `patchesPendingByApp` | patches that have not run. More than 0: the database is older than the code, migrate. `null`: cannot be told |
| `info` | the card, or `{"error"}` |

Refused with `invalidFilesCopied` when the argument is no such number.

### `after_update(jobs=null)`

After new code and a migrate: clears the site's cache, stops the jobs you name again, and says what the site is now.
`{"status": "checked"}` with `cacheCleared`, `jobsStopped`, `jobsAbsent`, `jobsRunning` (look for a new one you have not
judged), `apps`, `patchesPending`, `patchesPendingByApp` and `info`; or refused with `invalidJobs`.

## A new site

A refusal also ends with exit code 0, so read the `status` of every answer and go on only with the one named here.

1. Create the site with LMS and this app; close it ([the keys](#suspending-a-site)), so that no mail leaves yet.
2. `set_up_site`: `applied`.
3. `quiesce`: `quiet`. Then `clean_demo` with `{"dry_run": true}`: `wouldClean`, or `absent` when there is nothing to
   do; then without it: `cleaned`. On `refused` stop and look at `problems`: the demo's people and mails are still
   there. Decide about the mails counted in `left.mails` before the site may send.
4. `stop_jobs` for the jobs you do not want.
5. Set the mail account, the code runner (LMS Settings, `livecode_url`) if programming exercises are wanted, and the
   connector's settings. Make the owner's user with Moderator, Course Creator and Batch Evaluator, never System Manager.
6. Read `info` while the site is still closed. When it is [ready](#info-the-readiness-card), take the keys out,
   `resume`, and read `info` again.

## Suspending a site

1. Set the keys in the site's config:

   ```sh
   bench --site <site> set-maintenance-mode on
   bench --site <site> scheduler pause
   bench --site <site> set-config --parse allow_reads_during_maintenance 0
   ```

   The first two are what `quiesce` asks for. Without the third the framework still serves pages for reading. With all
   three the paused scheduler of the site is no problem in `info()`; with fewer it is one.
2. **Wait a minute.** Web processes keep the site config in memory for up to 60 seconds, so some still serve and queue.
   A request that takes minutes may queue a job when it ends: let it end, or stop the web workers.
3. Let the queue drain while the workers run, until `bench --site <site> show-pending-jobs` lists nothing.
4. `quiesce` with a `wait_seconds` that fits your longest job. Repeat it until the answer is `quiet`.

To open the site again: `set-maintenance-mode off`, `scheduler resume`,
`bench --site <site> set-config allow_reads_during_maintenance None` (the value `None` takes the key out), then the
function `resume` and `info`. The daily clean-ups may be [late](#info-the-readiness-card) for a day.

## After a restore

While the site is closed, and before its scheduler and workers start:

1. Restore the database, the files and the `encryption_key` of the site's config.
2. `after_restore`, with `files_copied_unix` when the files were copied apart from the database. Go on only when all of
   this holds:
   - `encryptionKey` is `present` and `passwordsUnreadable` is 0; where `passwordsStored` is above 0,
     `passwordsReadable` is `true`. Otherwise the key belongs to another copy of the site: put the right one back and
     run it again;
   - `patchesPending` is 0. Above 0, migrate and run it again; `null` means it cannot be told: find out why;
   - `filesAfterCopy` is 0 or explained: those attachments may be missing.
3. `apply_markers` with your list of people who were restricted or erased since the backup. A backup brings erased
   people back; only your list knows them. **`applied` alone does not say that everybody was found**: [check the list
   before and the answer after](privacy.md#markers-after-a-restore), and keep the site closed until it adds up. Then
   `sweep_orphan_files`, first with `{"dry_run": true}`: where the database is older than the files, it deletes every
   file uploaded since the backup ([before running it](privacy.md#sweep_orphan_filesdry_runfalse)).
4. Bring the payment archive to the shortest term that ever applied on this site: set the key, then
   `bench --site <site> execute sopho_lms.privacy.expire_archived_payments`
   ([why](privacy.md#the-term-on-a-restored-site)).
5. The connector's own command: its keys and registration are not this app's.
6. If the external tool or this site lost placements, the
   [commands for reissued exams](reissue-and-restore.md#after-a-restore).
7. `info` once more, then open the site.

## After an update

1. Before: read what changed in the framework and LMS ([development.md](development.md#updating-the-framework-and-lms)).
2. New code, `bench --site <site> migrate`, restart of all processes. Read the report.
3. `after_update` with your list of stopped jobs. `patchesPending` must be 0. Compare `info` with the card from before.

**Back to the version before:** `bench --site <site> clear-cache` on every site right after the code is replaced and the
processes are restarted. The framework keeps the list of hooks in its cache: while it names an auth hook that the older
version does not have, every request that reaches the sign-in check fails.

After an update of the app that you changed yourself, set [the source address](#the-source-page).

## Uninstalling

`bench --site <site> uninstall-app sopho_lms` makes a backup of the database first, unless told not to. **It deletes all
of this app's data**: placements, results, course keys, the subjects of all people with the marks of erased ones, and
the archived payments. Export what you must keep. Files of erased people that are still to be deleted (`erasedFiles` of
`info()`) would stay on the disk: delete them first.

| | |
|---|---|
| Restored | LMS's certificate format: enabled, the default again where this app's was, and on the certificates that used this app's |
| Removed | the sidebar's links to `/sopho/results` and `/sopho/source`, also ones you added |
| Open again at once | everything that was refused by code: guests see what LMS shows them, requests from other sites are answered, lessons and certificates complete without the external exam; people who were restricted are only disabled users now, and can be enabled again |
| Stays as it was set | log terms, upload types, telemetry, update notices, MCP and the switches of Flow off, stopped jobs, the PDF generator, the disabled language `eo`, the unpublished forms for data requests, the sign-in by an e-mailed link, the site's name |
| Stays | the keys in the site config; a connector removes its own when it is uninstalled |

The switches that stay are the site's own settings now; loosening them is the operator's decision. LMS makes its OAuth
client for the MCP gateway again at the next migrate. Remove a connector before this app.

After a new installation everybody has a new subject; your list of restrictions and erasures no longer matches. Carry
out pending erasures first.

## The source page

`/sopho/source` is open to everybody and linked from the sidebar and the website footer. It names the app, its version
and licence, the file with the third-party notices, and the framework and LMS with their authors and licences; their exact versions only for signed-in
people.

This app is licensed under the AGPL. **Who runs a modified version must offer its source to the people who use it over
the network (section 13).** Set `sopho_lms_source_url` to an `https://` address where they can get exactly that source.
A company that has its own footer keeps it; the link stands beside it.

| State | The page says |
|---|---|
| `sopho_lms_source_url` is set | "Source code of this version", linking that address |
| The key is set, but is no plain `https://` address (a password in it, spaces, another scheme) | no address; the visitor is told to ask the operator |
| No key; the code comes from an archive of the repository, or a checkout cloned from it | "Source code of this version", linking the repository at that revision |
| No key; the revision is unknown, or the checkout was cloned from elsewhere | "The project's repository", with a note that it may not hold this source |

Each migrate reports the second and the last state. **Changes that were not committed, and commits that were never
published, cannot be detected**: the page would then name a source that is not the running one. Only you know, so set
the key whenever you changed the code. The revision is read once per process; restart after new code.

## Requirements to the host and its operator

**The visitor's address.** Rate limits, the sign-in lockout and logs use the address the framework takes from
`X-Forwarded-For`. The outermost proxy overwrites that header with the address it was connected from
(`proxy_set_header X-Forwarded-For $remote_addr`, never `$proxy_add_x_forwarded_for`), and reaches the bench over
loopback or a private network; the bench's nginx takes it from that proxy only. Otherwise visitors can choose their
address (framework 16.62), or all of them share the proxy's (16.68).

**Fetch metadata.** Proxies pass `Sec-Fetch-Site`, `Sec-Fetch-Mode`, `Sec-Fetch-Dest` and `Sec-Fetch-User` on unchanged.
A request without `Sec-Fetch-Site` counts as a machine client's and passes.

**Uploaded files.** nginx serves `/files/` and `/protected/` with the `Content-Security-Policy` by the file's type
([uploaded files](site-policy.md#uploaded-files); the [proxy's set-up](site-policy.md#acceptance-through-the-proxy)) and
`X-Content-Type-Options: nosniff`, and HTML, SVG, JS and XML files stored from before as attachments. This matters most
where sites share a parent domain: a script from one site's `/files/` could plant a session cookie for its neighbours.

**Redis** is up during an erasure and may run Lua scripts. Without `EVAL` a network of the
[allow-list](site-policy.md#rate-limits-and-shared-networks) gets the framework's ordinary sign-in lockout.

**Environment.** No `FRAPPE_SENTRY_DSN` for web workers, job workers or the scheduler. The check sees only the process
it runs in, so keep it out of the service files yourself. Do not run a `flow_server` process: Flow is closed.

**Configuration.** None of the keys that the [README](../README.md#configuration) lists as reported. `monitor` is off in
the effective config: any true value counts, also the strings `"0"` and `"false"`; a site can set `monitor: 0` over the
bench's `true`. Leave `rq_results_ttl` and `rq_job_failure_ttl` at the framework's defaults. Empty the framework's
Recorder after use.

**Outgoing calls of the host.** An allow-list needs the mail server, the connector's peers, and what the owner turns on
(Zoom, Google, Unsplash). The bench must also reach **its own sites by their public names**, over https where that is
the [public scheme](site-policy.md#addresses-in-letters), or the logo and styles of a print fail. [All known calls](site-policy.md#outgoing-calls).

**Printing.** `wkhtmltopdf` works and has fonts for your languages. `chrome` stays the PDF generator only on a bench
that has Chromium; `PlutoPrint` becomes `wkhtmltopdf`, because it loads Google Fonts.

**Realtime.** The framework's own realtime server with its own handlers: its events for guests are the reviewed ones.

**Mail.** The site can send mail, and at least one enabled user holds Moderator: people's
[requests about their data](privacy.md#requests-of-a-person) go there.

**The company's decisions**, to be recorded before you act on them: which surfaces are open to guests, the
[sign-in by an e-mailed link](site-policy.md#the-sign-ins-letters), who gets the role
`Sopho Payment Archive`, a shorter term of the payment archive.
