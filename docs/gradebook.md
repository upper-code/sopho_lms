# The gradebook

`/sopho/gradebook/<course>` shows a course's learners against its external exams, and exports the same as CSV.
`/sopho/gradebook` lists the user's courses. Code: `sopho_lms/gradebook.py`. LMS's own dashboards know only quizzes,
assignments and programming exercises, and give an app no way in without a patch, so they are not extended.

**Who sees it:** the course's authors (a Course Instructor row), Moderators and site administrators
(`placements.can_manage_course`). Another course's author, a learner and a Batch Evaluator are refused (403); an
unknown course is 404.

## Rows

The course's students, and people who have results in this course but are not enrolled (marked "not enrolled"), while
they are still users of the site. Sorted by full name, then user name; 100 a page after the filters. The number of
database queries does not grow with the learners.

| Learner | On the page | In the CSV |
|---|---|---|
| restricted ([privacy.md](privacy.md#restricted-and-disabled-people)) | the name and "data restricted", nothing else. Only without a batch filter and without a status filter other than that one; found by name, not by address | never |
| disabled | marked | account "disabled" |
| not enrolled | marked | yes |
| erased | no row | no row |

## Columns

1. The active placements, in the order of the course's outline.
2. Earlier ones: every other placement with results scored in this course, of learners the page may show. It may be
   switched off, moved to another course, or its lesson deleted.
3. LMS's progress of the enrolment, and whether the learner has a certificate of the course.

All issues of a [reissued exam](reissue-and-restore.md) are one column: the passes of any, the best of all, the latest
result, the results added up.

## A cell

It holds two independent things:

- **the pass**: irreversible, it stays when a later score is under the mark;
- **the score received**: the current one, the best one, how many were received (not attempts: which scores to send is
  the tool's choice) and when the last one came.

| Text | Meaning |
|---|---|
| "no score received" | no result at all. It does not say that the learner never started |
| "no score" | the last result carried none |
| "0 or no score" | an old row whose state is not known |
| "awaiting grading", "grading failed" | the state the tool sent |

A banner shows that a placement is being judged again after its pass mark was lowered. It gives no counts, because
those include restricted people.

## Filters

A batch of this course (another course's is refused), a status (enrolled, not enrolled, disabled, data restricted,
passed or not passed every current exam), and a search in names and addresses.

A searched name is personal data, so it never gets into an address or a log: filters and pages are POST forms with the
session's CSRF token, a search in a URL is not taken (in the export's URL it is refused), and it is dropped from the
request's `form_dict`, which the framework writes into its Error Log. A filter of another type or an unknown status is
refused (417) and never ignored, since that would widen an export.

## The CSV

`gradebook.export_csv`, a POST from the page's button: the same query without pages. For each learner: name, e-mail,
enrolment, account; for each exam: current %, best %, the state, passed, scores received, time of the last result
(UTC); then progress and certificate. Never the person's subject.

- **Limits:** refused (413) above 1 000 000 cells, counted before anything is read, or 32 MiB. It is built in memory;
  no file is left on the site.
- **Formulas:** a cell that a spreadsheet would run (`=`, `+`, `-`, `@`, a tab, CR, LF, also fullwidth, also after
  spaces or invisible characters) gets a leading `'`; exam titles too.
- **Audit:** a row of the framework's Access Log ("Sopho gradebook"): who, when, the course, the batch and status,
  whether a search narrowed it, how many rows and exam columns. Never the content, the search text or the learners. It
  is kept 30 days and goes with the exporter's own erasure. It names the course as text, so after a rename it names
  the old one.
- **Refusals** (409, 413, 417) are a page with the reason and the way back, or JSON for a script.
- Page and CSV are answered with `Cache-Control: no-store`.

## Read again before it leaves

Both read one snapshot. Before the answer is sent, every learner shown is read again with locks. If one was erased or
restricted meanwhile, or an earlier column has no learner left who may be shown, the answer is refused: 409, "load it
again". The same happens when the locks take more than two seconds in all (`LOCK_WAIT_SECONDS`), or on a deadlock; the
CSV is then not audited. The locks and the budget are described in
[concurrency.md](concurrency.md#the-gradebooks-re-read).

## A renamed or deleted course

Placements and results store the course by name.

- **Renamed:** they take the new name (`placements.follow_renamed_course`). History, gradebook and earlier passes stay.
- **Deleted:** they get a label that names no course, `#deleted <its creation> <name>`
  (`placements.detach_deleted_course`). LMS makes names from titles, so a new course could get the old name and would
  otherwise show the old one's learners. The learner's own page then says "a deleted course"; export and erasure still
  find the results.
- **No course may have a name that reads as such a label** (`refuse_deleted_course_names`). The comparison is the
  database's, without regard to case or width.
- **Rows without a course**, from before this rule: once a course takes their name they get the label `#deleted
  unknown-<salt> <name>` (`placements.detach_orphaned_rows`). The patch `stale_course_names` only reports rows whose
  name a later course already holds: which course they belonged to is not known any more.
- **Restored** from the framework's Deleted Documents, a course is a new one to this app: its old results stay under
  their label.
