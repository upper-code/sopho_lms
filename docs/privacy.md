# Privacy: people, restriction, erasure, exports

Code: `sopho_lms/privacy.py`, `sopho_lms/erased_files.py`, `sopho_lms/privacy_requests.py`; the functions run through [the
command](operations.md#the-command) (capability `privacy.v1`). What guests see and how long logs are kept is in
[site-policy.md](site-policy.md); the terms "operator", "company", "owner" are defined in the
[README](../README.md#documents).

This document describes what the software does. Whether that satisfies the law that applies to a site is for the company
and its advisers to decide.

- [The subject](#the-subject)
- [Restricted and disabled people](#restricted-and-disabled-people)
- [Functions](#functions)
- [Erase profile 1](#erase-profile-1)
- [What an erasure leaves](#what-an-erasure-leaves)
- [The payment archive](#the-payment-archive)
- [Markers after a restore](#markers-after-a-restore)
- [Requests of a person](#requests-of-a-person)
- [Checks](#checks)
- [For developers](#for-developers)

## The subject

A **subject** (`Sopho Subject`) is the site's pseudonymous id of a person: a uuid4 in its canonical form (lower case,
hyphens). It is what the operator, a system of record outside the site and an external tool call the person by, instead
of the e-mail address. An LTI connector sends it as `sub`.

- It is made with the user, in the same transaction, so it exists for people who never opened an external tool, and
  every backup that holds the user holds it. Users from before the installation got theirs then.
- Administrator and Guest have none: `subject_for` answers `unknown_user`, a restriction or erasure `standardUser`.
- It never changes, also when the user is renamed, and is never given to anyone else.
- Only `privacy.py` writes it; the desk and the API cannot.
- After a deletion or an erasure the row stays as a **tombstone** without the user: the subject, its flags, the erase
  profile, two timestamps.
- A rename keeps the subject and remembers the former name (`former_names`) while the user lives. Erasure and export
  search for a former name only while no other user holds that address.
- **Merging two users is refused** when the merged one has a subject. A system of record would know the person by both
  subjects; an erasure would name one, and its replay on a backup from before the merge would miss the other. Erase the
  duplicate account instead. A merged user without a subject (inserted past the ORM) is merged, and its name and e-mail
  are remembered; a merge into a restricted user is refused.

The subject belongs to this app and not to a connector: the privacy functions work whether or not a connector is
installed.

## Restricted and disabled people

| | Restricted (`restrict_subject`) | Disabled (the user's `enabled` is off) |
|---|---|---|
| How it ends | not by itself, and not by enabling the user: a save that enables them is refused, and so is a sign-in after a plain write | by enabling the user |
| Sessions | dropped at once | dropped at once, also when no web request disabled them |
| API key, OAuth | key and secret cleared, tokens revoked, authorization codes invalidated | not usable, as the framework decides |
| At the [connector interface](connector-interface.md) | no role, no subject, no user; results refused: `restricted` | the same: `unknown_user` or `disabled` |
| On the gradebook | their name and "data restricted", nothing else; never in the CSV | marked "disabled" |

A restriction stops the person, not LMS's processing of their rows: mails LMS has scheduled (a reminder of a batch, a
live class or a payment) still go out, and completion marks already queued still run. An erasure ends both.

Nor does it hide the person from others. Whoever LMS shows as an instructor, an evaluator or the author of a review is
still shown, and so is [their profile](site-policy.md#who-sees-whose-profile); a published certificate still opens and
names its learner, though LMS's list of certified participants leaves them out. To hide them, take the person off the
course or batch, delete the review, unpublish the certificate.

## Functions

Arguments are the keys of the command's JSON object. A subject may be written in any spelling of its uuid. Every
answer has `format` (`sopho.lms-privacy-report.v1`), `action` and `status`, and holds no personal data. The one
exception is `export_subject`: its answer is the export, with a `format` of its own and no `action`. `operation` is
optional: your own task id, repeated in the report. The site is idempotent by the state of the subject; that one task
means one subject and one action is for your tooling to ensure.

`restrict_subject`, `erase_subject` and `apply_markers` run under READ COMMITTED: their searches through the whole
database lock only the rows they change, so the site's users are not held up for as long as an erasure takes.

### `subject_of(email)`

The subject of the user with this address (name or e-mail, any case): `subject`, `restricted`, `enabled`. The answer
does not repeat the address. Reads only. `found`, `unknownUser` (also Administrator and Guest), `ambiguousUser`,
`noSubject` (a user inserted past the ORM; the next migrate makes one), `invalidEmail`.

### `restrict_subject(sub, operation=null)`

Sets the restriction. `restricted` (with `sessionsDropped`), `alreadyRestricted`, `alreadyErased`, `userGone`,
`standardUser`, `unknownSubject`, `invalidSubject`.

### `erase_subject(sub, profile=1, operation=null)`

Erases the person under the [profile](#erase-profile-1). The command first restricts the person and commits, then writes
the site's waiting queues into the database and commits, then erases. So the person's own activity is refused before
their rows are read, and the erasure finds what the queues held.

| `status` | Meaning |
|---|---|
| `erased` | with `counts`, `jobRecordTerms`, `filesLeft` and, when a payment was archived, `archivedUntil` |
| `alreadyErased` | with the profile it was erased under, `jobRecordTerms` and `filesLeft`. The clean-up after the commit runs again, in case the first run stopped before it |
| `userGone` | somebody deleted the user around these functions. Their addresses went with the user, so nothing can be searched for and the subject is not marked erased. What that deletion left is the operator's to find |
| `standardUser`, `unknownSubject`, `invalidSubject`, `unknownProfile` | refused; with an unknown profile nothing is written, not even the restriction |

- `counts` says how much was done per doctype and step, among them `archivedPayments`, `queuedEntries`, `jobRecords`,
  `emailAccounts`, `addressLinksCleared`, `settingsCleared`.
- `jobRecordTerms` says how long the bench may keep records of background jobs: `finishedSeconds` (600 by default) and
  `failedSeconds` (604 800, seven days). Tell the person if you answer their request.
- `filesLeft` says how many of the person's files are [still on the disk](#files-on-disk) once the command is done. It is
  an outcome: 0 means that they are gone. Above 0, look at the folder's permissions and for [links](#files-on-disk) among
  the files, and run the erasure again, or leave it to the daily job. `null` means not known; run it again. A caller from Python always gets `null`, because the files
  go only after its commit.
- `archivedUntil` is the latest date an archived payment is kept to under the present term.

**A fault** rolls the erasure back; run it again. Expected faults: a deadlock; Redis out of reach; a former address of
the person that somebody else takes while the erasure runs; and **course exports that cannot be checked**
(`error` `UnverifiableArchive`, `files` names their File rows): delete or re-export these files, then run it again.

### `export_subject(sub)`

`sopho.lms-subject-export.v1`. `exported`, `noUser` (retired), `unknownSubject`, `invalidSubject`. Reads only.

| Part | Contents |
|---|---|
| `subject`, `exportedAtUtc`, `state` | the subject, the time, and whether it is restricted, retired or erased |
| `user`, `formerNames` | the user without keys; earlier names of the account |
| `data` | every row the erase profile deletes as the person's, with child rows. Live credentials read `"withheld"` |
| `mentions` | texts of others that mention the person's address: 80 characters on each side, at most five per field, not the row and not its attachments |
| `settings` | defaults and saved list and form settings |
| `references` | names of others' rows that link to the person or that they own or last changed; a count of `"withheld"` where the name is a credential |
| `files` | `fileUrl`, `fileName`, `size`, `private`, and `path` on the bench, inside the site's file folders only. Copying them is yours |
| `archivedPayments` | for an erased subject (`noUser`): what the [archive](#the-payment-archive) keeps |

Not in it: the person's sessions. Write the export with `--output` into a directory only root or the operator reads,
and delete it soon. When you copy the files, open them with `O_NOFOLLOW` and check that the opened file is still
inside the site's `public/files` or `private/files`: it may have been exchanged for a link since.

### `apply_markers(markers=null, path=null)`

Repeats restrictions and erasures [after a restore](#markers-after-a-restore). `applied` with `count`, a tally per
answer, and `filesLeft`: the files of erased people still on the disk, of the whole site; or `invalidFormat`.

### `sweep_orphan_files(dry_run=false)`

Deletes, or only counts, the files directly in the site's `public/files` and `private/files` that no File row names.
`swept` with `dryRun`, `orphans`, `deleted`, `bytes`. Not touched: folders below them (other features keep their own
files there), symbolic links, the database of a DuckDB Sync, and a file that a killed deletion had renamed. After it the site forgets the
[recorded files](#files-on-disk) that are gone.

**Deleted files cannot be brought back. Run it only while the site is [closed](operations.md#suspending-a-site)**: an
upload whose row is not committed yet looks like an orphan. Run it with `{"dry_run": true}` first. After a restore whose
database is older than the files, it deletes every file uploaded since; copy the folders first if you may need them.

### `export_company(directory)`

Writes the site's data into `directory` (an absolute path, new or empty, not a link, not inside the site's file folders;
made with mode 0700).

| `status` | Meaning |
|---|---|
| `exported` | with `doctypes` (rows per doctype), `files`, `bytes`, `skipped`, `complete` |
| `invalidDirectory` | refused; nothing is written |
| `filesFolderIsLink` | refused; nothing is written. The site's `public`, `private` or a `files` folder in them is a symbolic link, so the export would lack all files behind it. Put the folder itself in its place |

`skipped` counts, without names, what the export lacks of the file folders; `complete` is `false` when any of it but
`erased` is above 0. **Look at `complete` before you hand the export over.** The manifest says the same.

| In `skipped` | |
|---|---|
| `links` | symbolic links; never followed |
| `special` | sockets, pipes, devices |
| `vanished` | files the open site removed since the export began; also a `files` folder that the site does not have. Close the site to rule the first out |
| `missing` | files that a `File` row names in `file_url` and the disk does not have, for example beside a database restored without its files. A file that several rows name counts once. One behind a link is under `links`, one removed meanwhile under `vanished`; addresses of other sites and of the apps' own assets do not count. Also a row whose address an erasure rewrote while the file kept its name ([what an erasure leaves](#what-an-erasure-leaves)) |
| `changed` | files written to while they were copied. They are in the export, perhaps cut off |
| `unclear` | files under the address of an erased one, or moved aside for deletion, of which it is not certain whose they are ([files on disk](#files-on-disk)). `sweep_orphan_files` on the closed site settles it for those directly in a `files` folder; one in a folder below you delete by hand |
| `erased` | files of erased people that [wait for their deletion](#files-on-disk); left out on purpose, so they do not count against `complete` |

A file or folder that cannot be read, or a full disk, is a fault (exit code 1); what was written until then is no export.

| In the directory | Contents |
|---|---|
| `manifest.json` | `sopho.lms-company-export.v1`; with archived payments also `blocked`: those rows are for bookkeeping only, until their term |
| `data/<doctype>.json` | every doctype of LMS and this app, and the framework's Discussion Topic, Discussion Reply and File, with child rows, without Password fields |
| `data/User.json` | users and roles, no passwords or keys |
| `files/public`, `files/private` | the files with their folders |

Not in it: the framework's contacts and addresses, and the table of erased files. Encrypt the directory before you hand it over.

## Erase profile 1

`privacy.erase_profile_1`. **A released profile never changes.** Its lists are pinned by a digest
(`privacy.profile_digest`), and a change of what is erased is a new profile beside it. So a marker replayed after a
restore erases what the erasure removed the first time.

"The person's address" is their current e-mail or user name, and former ones that nobody else holds now. It is matched
as a whole address: `a@b.co` inside `aa@b.co` is another one.

### LMS

- **Deleted**, with child rows, attachments and their trail (versions, comments, communications, shares, assignments,
  follows, notifications, the global search): enrolments in courses and batches, progress, submissions of quizzes,
  assignments and programming exercises, violation logs of quizzes, certificates with requests and evaluations, badge
  assignments, batch feedback, course interest, lesson notes, attendance of live classes, watch durations, job
  applications, payments (a paid one is [archived](#the-payment-archive) first), their Zoom and Google Meet accounts,
  mentor mappings, their evaluator record, their rows as instructor of courses and batches and as author of quizzes,
  questions, assignments, exercises and programs, program memberships, course reviews (`LEARNING`, `DEPENDENT`).
- **Cleared** in other people's rows: links to the person, such as an evaluator or the host of a live class (`CLEARED`),
  and links to deleted rows (`LINKS_CLEARED`).
- **Payment requests** to the gateway (`Integration Request`): they hold the payer's name and e-mail.
- **LMS's course exports.** LMS keeps the ZIP of an exported course as a private file of whoever exported it. An export
  whose JSON names the person's address is deleted.

  | The unattached private ZIP | Is |
  |---|---|
  | lists `course.json` in its directory | a course export: checked |
  | has no `course.json` | somebody's upload: skipped |
  | has a directory that cannot be read (over 8 MiB, no archive) | skipped, unless its name is LMS's for an export (`<course>_<YYYYmmdd_HHMMSS>_<8 hex>.zip`): then a fault |
  | is a course export with more than 10 000 entries, a JSON member over 64 MiB, over 256 MiB of JSON, or a JSON member that cannot be read | a fault: the erasure never guesses |

  So any user can stop erasures with a broken ZIP of such a name, until the operator deletes it. That was preferred to
  keeping an export of the person unread.

### The framework

- **The `User` is deleted whole**, with roles, settings, sessions, defaults, the password row and Notification
  Settings. No Deleted Document is left. The `User.on_trash` of the framework and of every app runs. There is no
  stand-in user: a System Manager could enable one, and it would link the traces of one person.
- **Rows of every app's `user_data_fields`**: access and activity logs, comments, contacts, addresses, communications,
  mail queues, group memberships, versions, files attached to the user, and so on. A connector's rows are among them.
- **Personal tables** (`FRAPPE_PERSONAL`): route history, notifications, to-dos, shares, permissions, follows, filters,
  dashboards, OAuth codes and tokens, invitations, reminders, calendars, data requests and others.
- **Free-text rows that name the address** (`FRAPPE_TEXT`): error logs with their metadata, deleted documents, versions,
  comments, communications, mail queues, notifications, unhandled mails, job logs, integration requests, the global
  search.
- **Files** attached to them or to deleted rows, and their own unattached uploads that no kept row uses. A URL counts
  as used only as a whole. A file they attached to somebody else's row stays.
- **Communications** about their rows with the replies, and discussion topics and replies they wrote.

Then through the whole database, except the site's metadata (`METADATA_TABLES`):

| Found | Becomes |
|---|---|
| a field fetched from the person or from a deleted row (`fetch_from`) | `erased-subject`; a link, choice, date, image or file is cleared; a number stays |
| a Link to User or an e-mail field that equals the person | cleared |
| a setting that equals their address (a contact address, a sender) | cleared; the company sets it anew |
| `owner`, `modified_by` | `erased-subject` |
| a row named by their address, a mail account too (counted as `emailAccounts`: mail under that address stops) | deleted with child rows |
| the address in any text column, also URL-encoded | `erased-subject`; in a unique column with a random suffix |

A full name or user name is **not** searched for elsewhere: a name would hit namesakes, and other people's data.

### This app, a connector

- Results and completion marks are deleted. Placements the person made stay as the company's content, without their
  name.
- The subject becomes the tombstone: retired, restricted, `erased_profile` 1.
- A connector's rows go through its `user_data_fields` and its `User.on_trash`.

### Redis

What waits to be written would bring the person back, so it is purged before and after the commit
(`privacy.purge_site_queues`):

- the global search's queue and the framework's deferred inserts (error logs, access logs). In an entry that holds
  several people's records only the person's are taken out;
- rate-limit counters named by the address;
- requests that the framework's Recorder and Monitor hold about the person.

An address given for a [password reset](site-policy.md#the-sign-ins-letters) that no worker has taken yet is not looked for:
its entry is gone within an hour, and the job finds no user to write to.

### Background jobs

The records of the bench's jobs for this site are purged before and after the commit (`privacy.purge_job_records`):

| Job | What happens |
|---|---|
| queued in the person's session, waiting or ended | deleted with its result |
| ended, and naming the address in its arguments, description or error | deleted with its result |
| a mailing waiting to run, to the person and others | the person is taken out; the others get theirs. Without a recipient left it is deleted |
| somebody else's, waiting to run | left to run: deleting it would lose other people's work. Its arguments and description are not read |
| running now | left; its record expires at `jobRecordTerms` |
| finished, where only the return value might name the person | left; it expires after ten minutes. Reading it would mean unpickling other apps' objects |

A record deleted before the commit is not brought back by a rollback.

### After the commit

What reached the site's Redis queues and the bench's job records meanwhile is removed: only this run knows the person's
identifiers. The site's caches are cleared. LMS's SQLite search indexes are dropped and their rebuild is queued, under the lock of their
build; a build that holds the lock for more than two minutes leaves the index in place, and the clean-up is queued
again. The files are deleted [from the disk](#files-on-disk) last: that takes the longest, and a later run completes it.

### Files on disk

A file can only be deleted after the commit, and a process can die or fail there. So the transaction that deletes a
`File` row also records the file and its thumbnail in a table of this app, `Sopho Erased File`
(`sopho_lms/erased_files.py`); the payment archive's clean-up does the same. After the commit the file is deleted, then
the record. What is left is completed by the next of these:

- a repeat of the erasure, `apply_markers` (with an empty list too), `sweep_orphan_files`, any other erasure;
- the daily job `erased_files.delete_recorded`.

| What the run finds | What it does |
|---|---|
| no file | done: the record goes |
| a `File` row names the address again (`file_url`, `thumbnail_url`) | done: the file is somebody's |
| the file that was erased: the same size and time of change | deletes it |
| another file, which no `File` row names | leaves it and the record. It may be an upload in progress. Once its row is there the record goes; otherwise it is an orphan. `sweep_orphan_files` deletes one directly in a `files` folder; one in a folder below you delete by hand, and the next run drops the record |
| a symbolic link, at the address or on the way to it | leaves it and the record, and never looks behind it to delete |
| a file it cannot delete, a lock it does not get | leaves the record, notes the time of the first and the last failure, and writes an Error Log with the error's class and code only |

A file that the erasure cannot even look at (no permission on its folder) is a fault, and nothing is erased.

**Links.** An erased person's file that is a symbolic link, or lies behind one, is recorded and counted in `filesLeft` for
as long as the link is there. This app never touches a link nor looks behind it: what is there may belong to something
else, or be away for a while. Find the links with `find public/files private/files -type l` in the site's folder. Delete
the person's file behind the link first, then the link; the next run drops the record. In place of a linked folder with
other files put the folder itself, without the person's file. **If you put the file itself in the link's place, the
record goes too and the file stays**: an orphan for `sweep_orphan_files`, or for you in a folder below.

**Uploads.** The framework stores equal contents once, so an upload may take over the erased `File`'s address before its
own row is there. Both sides therefore look twice:

- the deletion renames the file to `.sopho-erased-<record>` in its folder, then reads the rows again, waiting for
  uncommitted ones. A file that was taken over gets its name back;
- the upload looks at the file it was given right after the framework has (`remember_uploaded_file`, the `before_insert` of
  `File`), and again after its insert (`keep_uploaded_file`, the `on_update`), when device, inode, size and time tell
  whether it is the same. If it has gone, the upload's content is written again; if the name is another upload's by then,
  under a new name. A copied attachment, which has no content, is refused.

The hooks take part in an insert only; an edit of a `File` is the framework's alone.

A copy made by the address alone, without a hash (LMS's contact form attaches a picture so), is told by the row the
address came from: it is refused when that row goes before the copy's own is there, and when no row names what has the
address. When another upload's row has the address by the time the copy is inserted, nothing tells the two apart: the
copy is attached to what the address names, as by the framework alone, which refuses another's private file to a user
who may not read it.

A new file is not read for this. Where the upload took over the address of an existing one, its content is compared once.
A different content alone proves nothing: the framework reads some texts and pictures otherwise than they lie on the disk.
Then the hook asks whether the `File` row the address came from is still there.

What is left are moments between the looks. An erased file deleted between `before_insert` and the framework's own check
(`File.validate`) makes the upload fail with the framework's message, which names the address; try again. A rollback of
an upload makes the framework delete the file at its address. The hooks prevent that while they judge the file and
where the upload was given another's; but if the erased file goes and a third upload takes its name after `before_insert`,
and this upload fails before `on_update`, the third upload's file is deleted.

No file is ever replaced under its name. The next run finds a renamed file if the process dies in between. When a third
upload took the name of a renamed file that a row may still need, both files and the record stay, and `filesLeft` counts
it: give the renamed file a name of its own and correct the row. The same is left, with an empty file under the name, by
a kill while a file is put back on a file system without hard links. An upload killed while it writes its content again
leaves no row, only orphans for `sweep_orphan_files`: `.sopho-upload-<random>`, and there also the empty file.

`filesLeft` 0 means that the duty is done: a file that somebody else uploaded with the same content stays, and is theirs.

**Copies of the site.** The record comes back with a database from before the deletion. Beside the files of that copy
the file is deleted; beside newer files, one uploaded under the same name since is another file and stays, and
`filesLeft` counts it until you run `sweep_orphan_files`. A copy tool must keep the files' times, at least in seconds
(the framework's backup does; where only the second is the same, the content is compared as well); without them the file
stays and is counted. A different file with the same size and the same time to the fraction of a second is taken for the
erased one.

**Privacy.** An address may name a person. It is kept in base64, because the steps above would rewrite it, and only
until the file is gone. No role reads the table; it is in no export, search or report. `info()` gives a number and an
age (`erasedFiles`). `check()` reports files whose deletion has failed more than once, over two days or longer, and files
two days old that the daily job does not try: it is stopped, missing or fails. A single failure, or a site that was closed
for long, is no problem. Logs and answers never name a file; the operator's command prints the traceback of a fault,
which may, to stderr.

A database from before this table, not migrated yet, has no records: the files are deleted once, and `filesLeft` is
`null`. What erasures of earlier versions left on the disk is known to `sweep_orphan_files` alone.

## What an erasure leaves

By design:

- content the person wrote for the company (courses, lessons, quizzes), without their name;
- other people's text that names them by anything but the e-mail address;
- the **contents of files**, except LMS's course exports: a CSV, a PDF, an attachment of somebody else's row;
- the name on disk of a kept file that contains their address. The URL in the database is rewritten; the file stays
  reachable under the old name, if public, until `sweep_orphan_files`. `export_company` copies it and counts its row
  under `missing`. To keep it, do this before the sweep, which takes it for an orphan. Its row's `file_url` now has a
  name with `erased-subject`. Give the file that name only when nothing in the folder has it and every `File` row that
  names it (`file_url`, `thumbnail_url`) is for this file (`content_hash` is the file's MD5). Otherwise, since names
  with different addresses may have become one, give the file a free name of its own and correct its rows and the links
  to it;
- `zeb@x.com` inside a longer valid address, such as `report-zeb@x.com` or `zeb@x.com.pdf`. An encoded address after
  an encoded delimiter (`mailto%3Azeb%40x.com`) goes;
- the tombstone, the archived payments, and an address other people's payments use, without the person;
- somebody else's waiting job, as above.

Other people lose something too: a group mail or a mail queue row that names the person is deleted for all its
recipients; replies to a topic they wrote stay without the topic; a course may be left without an instructor (LMS
needs one before publishing it).

Known windows, not closed:

- LMS's own writers (a quiz submitted, progress saved) do not take the person's `User` row first. A request that was
  already running when the restriction was committed may still write a row during the erasure. Erase people who are not
  signed in, or close the site, to rule it out.
- An entry the scheduler writes from Redis into a table the erasure has already read stays there. The window is as long
  as the erasure.
- The guarantee "no traces" is for what was committed before the erasure read it.
- Two erasures at once of people whose addresses share a title may deadlock. One is then a fault; run it again.
- The numbering counter of an address stays in two rare cases: one named in another language and retitled later, and a
  counter of another doctype whose name ends like an address type. A System Manager can delete it.

## The payment archive

Payments are kept for bookkeeping, without the person's name, in a doctype of this app: `Sopho Archived Payment`.
LMS's row is copied before it goes; its trail, which holds the old billing name, goes with it.

**What is archived** (`PAYMENT_ARCHIVED`): a payment with a total above zero that

- LMS marked as received (`payment_received`), or
- the gateway took although LMS did not mark it: a gateway request `Authorized` or `Completed`. It keeps
  `payment_received` 0 and `paid_by_gateway`, for the company to reconcile or refund.

An unpaid payment and a free one (a coupon for the whole price) go without a trace, and so does a paid one that is
already past the company's term. A paid payment without a subject to keep it under is a fault, never an erasure
without the archive.

The evidence for the second kind is the gateway's request on the site, kept 30 days at most. Once it is cleared, or
while it still says `Queued` or `Failed`, an unmarked payment looks like an abandoned checkout and goes. The gateway's
own records decide: **reconcile such payments, and mark them received, before you erase somebody.**

| Kept (`PAYMENT_KEPT`, `ARCHIVE_FIELDS`) | Not kept (`PAYMENT_ERASED`) |
|---|---|
| the payment's name and date; currency and amounts; what was bought, as text; the coupon's id; the gateway's `order_id` and `payment_id`; `payment_received`; the subject; `payment_date`, `payment_year`, `retain_until` | member, billing name, address, GSTIN, PAN, source, consent, the coupon's code (it may be a person's name) |

LMS stores no time of payment. The date is that of the earliest completed gateway request, or the earliest authorized
one; without any, the row's creation with the year of its last change. So a payment is never dated a year too early,
but a row edited later is kept longer.

Neither LMS nor the Payments app issues invoices, so no buyer's details are kept. Keep your invoices in your accounting.

**Addresses.** The person's `Address` rows go. An address that other people's payments use stays, without the person:
their e-mail, phone, fax and links. An address named after the person goes all the same, and the others lose the link.
"Named after" means: their address as a whole, or every word of their name as whole words in any order. An address
titled by a name they had earlier is not recognised; it stays without their e-mail, phone and fax.

### The term

Rows are kept until 31 December of the payment's year plus **six years**, the longest term of the bookkeeping law this
was written for. The daily job `privacy.expire_archived_payments` then deletes them.

- The company may shorten it: `sopho_lms_payment_retention_years` in the site's **own** `site_config.json`, a number
  from 1 to 6 (`bench set-config --parse`), or `"none"` to keep none.
- Any other value counts as six and is reported, `0` and `"3"` too; so is the key in the bench's common config, which
  is not read.
- `retain_until` always holds the six years, so a term that is lengthened again keeps the rows that are still there.
- A longer term is not possible. Who must keep payments longer exports them with `export_company` before the term ends.

### The term on a restored site

The job decides by the date and the present key alone. A backup from before the rows were deleted, restored after the
term was raised, brings them back. So record outside the site the shortest term that ever applied (`"none"` is the
shortest), and after a restore set it and run the job before the site opens. The app does not do this by itself.

### Who reads it

The role **`Sopho Payment Archive`**, for reading, reports, export and print; the company's Moderators and owner do
not see it. Nobody can change a row. Beyond the role: Administrator, and System Managers, who can give the role, use a
console or share a row. A shared row is reported, and `info()` counts the role's holders. Give the role only to whom
the company names.

## Markers after a restore

A backup brings back people who were erased or restricted since. So keep a list outside the site of every restriction
and erasure (subject, action, profile, time), and give it to `apply_markers` after a restore:

```json
{"path": "/absolute/path/markers.json"}
```

The file's format is `sopho.lms-site-privacy-markers.v1`:

```json
{
  "format": "sopho.lms-site-privacy-markers.v1",
  "count": 1,
  "markers": [
    {"subject": "<uuid>", "action": "erase", "profile": 1, "recordedAtUtc": "2026-01-31T10:00:00Z"}
  ]
}
```

- `action` is `restrict` or `erase`. The markers are applied from the oldest to the newest, whatever their order in
  the list.
- A `count` that is not the list's length is `invalidFormat`, as is a file that cannot be read.
- A subject the site does not know is skipped and counted (`unknownSubject`): the person is not in this backup, or the
  uuid in the list is wrong. An invalid marker (no uuid, an unknown action or profile) is counted (`invalid`) and never
  applied.
- A failed erasure is a fault, and nothing is committed. Everything may be run again.

Do it while the site is closed, before the scheduler and the workers start, and run `sweep_orphan_files` afterwards. When
it is done, `filesLeft` of a repeated `apply_markers` is 0.
**The site cannot check the list; you do.**

| When | Check |
|---|---|
| before | the list belongs to this site, is recent enough, and is undamaged: compare its checksum with the one you recorded |
| after | `status` is `applied` and `count` is the number in your records |
| | `invalid`, `userGone` and `standardUser` are 0 |
| | every `unknownSubject` is explained by a person who joined after the backup |

The command ends with exit code 0 also when markers were skipped, and `info()` does not know your list. When a number
does not add up, apply the doubtful markers one by one, and keep the site closed until all are explained.

## Requests of a person

The company answers for its site's data, so a request goes to the company, and the operator carries out what it decides.
The site exports or erases nobody by itself.

- **`/sopho/privacy`**: a signed-in person asks for a copy, a correction or the deletion of their data, or something
  else, with a message of up to 2000 characters. It is mailed to every enabled Moderator except the sender, with the
  person's name, address and subject, and `Reply-To` the person. Five a day per user, not per IP address.
- Without a Moderator, and for a guest, the page shows the company's contact from LMS Settings (`contact_us_email`,
  `contact_us_url`). A guest has to sign in, so nobody can ask in another person's name.
- **The framework's own self-service is closed.** Neither `Personal Data Download Request` nor `Personal Data Deletion
  Request` can be made by anyone. Their pages (`/request-data`, `/request-for-account-deletion`) lead to
  `/sopho/privacy`, their web forms are unpublished, `show_account_deletion_link` and `auto_account_deletion` are 0.
  The confirmation link of an older request confirms nothing.
- The forms are unpublished because a published one told guests whether an address has an account.

`check()` reports a switch that is on again, a published form, a missing hook, and an old request of the framework
that still waits: the company has to answer that one.

## Checks

`privacy.check()` runs after every migrate and for `info()` (`privacyProblems`). It reports:

- a Link to User, an e-mail field, or a link to a learning doctype, in LMS's or this app's doctypes, that profile 1
  does not classify. An LMS update that adds a doctype about learners is seen this way;
- a learning doctype that is gone, a field of `LMS Payment` that is neither kept nor erased;
- a user without a subject;
- a database other than MariaDB, and `innodb_snapshot_isolation` that is on: a locking read of a row committed after the
  transaction's snapshot then fails with error 1020;
- the payment archive: permissions beyond its role, a shared row, a term that is none, a missing clean-up job;
- [erased files](#files-on-disk) whose deletion has failed over two days or that the daily job does not try, and access to their table given to a role or by a
  share;
- job record terms longer than the framework's, the Monitor switched on, requests held by the Recorder;
- the findings about [guests](site-policy.md#what-the-check-sees), [logs](site-policy.md#logs-and-deleted-documents) and
  the framework's self-service.

Doctypes of the framework and of Payments are **not** classified one by one: the general steps clear every link and
e-mail field, and the row stays. Whether a new one is the person's own is decided by hand at an update
(`FRAPPE_PERSONAL`).

## For developers

- New data about learners goes into `user_data_fields` and is classified for the profile. No user ids of external
  systems are stored here.
- A change of what is erased is a new entry of `PROFILES` with a digest of its own. `TestProfileDefinition` pins
  profile 1 and is never re-pinned.
- The "no traces" test (`tests/test_privacy.py`) erases a learner with one of everything, runs the framework's queue
  jobs, and then searches every text column of every table, the Deleted Documents and the disk for the e-mail (plain and
  encoded), names and user name. `TestPaymentArchive` does the same with payments.
- After its locks an erasure reads with locking reads: the rows as committed now, not as its snapshot saw them. The
  lock order is in [concurrency.md](concurrency.md#restriction-and-erasure).
- A virtual field has no column and is left out; one that was made virtual later keeps its column and is cleared.
