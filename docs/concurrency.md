# Lock orders

For whoever changes a write path. MariaDB runs these transactions under REPEATABLE READ (erasures through the command:
READ COMMITTED). "Shared" and "exclusive" are the locks of `lock in share mode` and `for update`.

- [Rules](#rules)
- [SCORM requests](#scorm-requests)
- [Results and completion](#results-and-completion)
- [Placements](#placements)
- [Lessons, chapters and courses](#lessons-chapters-and-courses)
- [Reissue groups](#reissue-groups)
- [Course keys](#course-keys)
- [Restriction and erasure](#restriction-and-erasure)
- [The gradebook's re-read](#the-gradebooks-re-read)
- [Known cycles](#known-cycles)
- [Known windows](#known-windows)

## Rules

1. **A learner's `User` row comes first.** Every writer of a learner's results or completion marks takes it
   exclusively, so the learner's writes queue up.
2. **Every read after that lock is a locking read.** A plain read would answer from the snapshot, taken before the
   wait. This needs `innodb_snapshot_isolation` off: otherwise a locking read of a row committed after the snapshot
   fails with error 1020.
3. **The learner's `Sopho Subject` row comes after their `User` row.**
4. **Never a locking read of a row that may not exist** where two transactions might both create it: both would hold a
   gap lock and deadlock on their inserts.
5. **A lost transaction is said.** After a deadlock MariaDB has rolled everything back. The caller learns it
   (`results.TransactionLost`; at the connector interface the answer `transaction_lost`) and repeats the whole request.
6. A new write path keeps these orders and gets a test on MariaDB (`tests/test_concurrency.py`).

## SCORM requests

Both endpoints discard the request snapshot only on a clean connection with transaction control
and empty callback queues. The preliminary lookup only selects the path. Lock User, subject,
lesson and chapter, then enrollment before the first consistent read. Only this member can
create the missing progress row through these endpoints. LMS plain reads now see the previous
writer. Lock progress before changing it and verify completion under lock. Frappe commits the
request and publishes LMS events after commit. A failed verification raises through the request
boundary so Frappe rolls back enrollment, progress and pending events together.

## Results and completion

| Step | Recording a result (`results.apply_score`) | Lock |
|---|---|---|
| 1 | the learner's `User` row | exclusive |
| 2 | their subject: restricted or disabled is decided again here (`results.MemberRefused`) | locking read |
| 3 | the placement | shared |
| 4 | the learner's result rows of it; then the new row | exclusive |
| 5 | for a pass that counts, under a savepoint: the exam's current issue, if it was reissued (`reissue.locked_holder`) | shared |
| 6 | if the current issue is active: the lesson's row, its chapter's (`placements.locked_lesson_course`). A lesson that moved answers "moved" and is completed in neither course | shared |
| 7 | completing the lesson (next table) | |
| 8 | the completion mark, if something is left to do | |

A deadlock under the savepoint is `TransactionLost`. A timeout leaves the completion to a mark, unless the rollback to
the savepoint fails because the whole transaction is gone (`innodb_rollback_on_timeout`): `TransactionLost` again.

| Step | Completing a lesson (`completion.complete_lesson_for`), after the `User` row | Lock |
|---|---|---|
| 1 | the lesson's row, its chapter's. If the course is now another than in the snapshot, the completion is left to a mark in a fresh transaction (`failed`) | shared |
| 2 | `LMS Enrollment` | exclusive |
| 3 | the lesson's required placements, their groups and the issues that count (`gate.required_placements`, `gate.passed_requirements`) | shared |
| 4 | the learner's passed results | locking read |
| 5 | `LMS Course Progress` | written |

| Step | Running a completion mark | Lock |
|---|---|---|
| 1 | the learner's `User` row, then the mark | exclusive |
| 2 | the lesson's row, its chapter's | shared |
| 3 | all placements of the lesson | shared |
| 4 | the learner's passed results of the lesson (`completion._nothing_to_complete`). Without a pass in the lesson's present course the mark goes (`moved`), and so it does when the exam's current issue is off (`inactive`) | exclusive |
| 5 | completing the lesson | |

Putting a mark off takes the mark after the `User` row.

| Step | Judging a learner's results again (`rejudge.py`) | Lock |
|---|---|---|
| 1 | the learner's `User` row | exclusive |
| 2 | the placement | shared |
| 3 | their result rows | exclusive |
| 4 | the current issue, if the exam was reissued; a deadlock repeats the chunk | shared |
| 5 | the lesson's row, its chapter's: only if a pass would complete the lesson and the snapshot's course is not the placement's | shared |
| 6 | the mark | |

The run's cursor takes the placement alone, in a transaction of its own.

An operator's manual result (`restore_ops.record_manual_result`) takes the writer's order: `User`, subject, placement
(shared), results.

## Placements

| Step | Saving a placement | Lock |
|---|---|---|
| 1 | its own row; the group's fields are read again from it (`keep_group_fields`) | exclusive |
| 2 | its result rows | locking read |
| 3 | the lesson's row, its chapter's: when it is pinned to its lesson (shared), when it is switched on, newly required or pointed at another lesson (exclusive, `SophoPlacement.locked_lesson_course`) | shared or exclusive |
| 4 | when it starts being required: the unfinished progress rows of the lesson (`completion.drop_stray_progress`); LMS then takes `LMS Enrollment` | exclusive |

A new placement reads the lesson's course before its insert; there is no row of its own yet.

| Step | `connector.create_placement` | Lock |
|---|---|---|
| 1 | the author's `User` row, their subject | shared |
| 2 | with `replaces`: the group's rows ([below](#reissue-groups)) | exclusive |
| 3 | the lesson's row, its chapter's | shared |
| 4 | the author's Course Instructor rows | shared |
| 5 | the course's row and its key | shared |
| 6 | the insert; with `replaces` the group's root is marked, and for a next issue the replaced one is written | rows already held |

## Lessons, chapters and courses

| Write | Order |
|---|---|
| Move of a lesson or chapter to another course (`placements.refuse_moving_held_lessons`), also in the outline (`overrides.update_lesson_index`, after LMS's write, undone to a savepoint when refused) | the lesson's or chapter's row, then the lesson's placements (exclusive) |
| Delete of a lesson (`completion.unlink_deleted_lesson`) | placements, results, marks |
| Merge of lessons or chapters, refused when they hold placements | both rows (exclusive, in name order), the chapters' lessons, the placements (locking reads). A placement being made holds the lesson's row shared, so it is waited for and seen |
| Rename of a course (`placements.follow_renamed_course`) | LMS's rows that the framework rewrites, then the placements (exclusive, by the index on `course`), then the results |
| Delete of a course (`placements.detach_deleted_course`) | LMS's own rows, the lessons' deletes, a course name equal to the label (shared), the placements, the results; the key's `course` is emptied |
| A course takes a name (`placements.detach_orphaned_rows`) | the stored labels (shared, `names_a_deleted_course`); then, if rows without a course have that name: the placements, the results (exclusive). For a course being inserted its name is read with a locking read, so that an existing one keeps its rows |
| Merge of two courses (`course_key.refuse_merging_keyed_courses`) | both `LMS Course` rows (exclusive, in name order), then their keys and placements (locking reads) |

`tabCourse Lesson` has no index on `chapter`, and this app does not change LMS's schema: a merge of chapters locks
every lesson row until it ends, as the framework's own rewrite in the same rename does.

The target chapter's course and a chapter's lessons are read plainly on a move. Locking them would meet the
framework's own lock of the saved document in the other order.

## Reissue groups

Every write of a group — a reissue, a confirmation, a cancel, a lost mark — does this (`reissue.members(lock=True)`):

1. the root's row, exclusive;
2. the other members, exclusive, in name order, by the index `reissue_group`. It is forced by its name
   `reissue_group_index`, which `reissue.ensure_group_index` gives it at install and every migrate;
3. it decides on what it reads then.

- Two writers of one group meet on the root's row.
- A root that is not in a group yet has no other members, and its empty range is not read with a lock (rule 4).
- A member that the snapshot does not show yet is first read with a shared lock. That is the one place where the root
  is not first.
- Deleting a placement reads its group with a locking read, after the framework locked the row. A first reissue
  committed since the snapshot is seen.

## Course keys

`course_key.ensure_course_key`, for the insert of a placement and for `connector.reserve_context_key`:

1. the lesson's row and its chapter's, shared;
2. the `LMS Course` row, shared: a rename or delete in progress is waited for;
3. the key, found by a plain read, then read again by its primary key, shared (rule 4);
4. if there is none, an insert under a savepoint. Two creators meet on the unique index: the second waits, fails as a
   duplicate, and reads the first's key with a **shared** lock. With an exclusive one, two losers could deadlock.

`create_placement`'s check of a pinned key reads a missing one with a shared locking read, and writes none.

## Restriction and erasure

Both take the person's `User` row, then the subject (`privacy._locked_subject`): the order of a result's writer.

After its locks an erasure reads the person's rows, files and references with locking reads, and deletes File rows
itself, each before the insert of its record in `Sopho Erased File`; files on disk go after the commit. If the framework's delete of the User, which reads the snapshot, left the
row, the erasure fails and nothing is committed. A merge of two users takes both `User` rows in name order, then the
subjects.

A record's mark has the file's MD5, so each file is read whole inside that transaction, with its locks held: the
person's `User` row, the subject, the `File` rows deleted so far. Large videos make an erasure last that much longer.
The daily `expire_archived_payments` runs under REPEATABLE READ, where the read by `thumbnail_url` (no index) keeps
every `File` row share-locked until the commit: uploads on the site wait while an attachment of an archived payment is
read, and one that waits longer than `innodb_lock_wait_timeout` fails. Such attachments are few and small.

Deleting the recorded files (`erased_files.delete_recorded`) runs under READ COMMITTED, one transaction per file:

1. the record, exclusive. The names of the records are read plainly before, so those of an erasure in progress are not
   waited for; a second run waits here and finds the record gone;
2. the `File` rows of the address, shared: by the index of `file_url`, then through the table, because `thumbnail_url`
   has no index. An upload that has inserted its row is waited for;
3. the file is renamed; the `File` rows again; the file is deleted or gets its name back;
4. the record is deleted.

An erasure takes `File` rows, then only inserts new records, so the two make no cycle. An upload takes no record: it
inserts its row, then looks at the file on the disk again (`keep_uploaded_file`), which may go at that very moment. The deletion takes the file away, then looks at the rows.
Whichever is first, one of them sees the other; no lock covers the framework's own look at the disk before the insert.

An upload takes no lock for this unless it was given the address of an existing file with another content than its row
says, or is a copy made by the address alone, which carries no hash to compare (`remember_uploaded_file`). Then it reads,
before its insert, the `File` rows its address came from: shared, by primary key, so that uploads which take over one
address do not wait for each other's rows. They stay locked until its transaction ends.

The numbering counter of an address (`tabSeries`, `privacy._series_of`) is taken before the addresses, in the order of
an address's insert.

## The gradebook's re-read

Before an answer leaves, `gradebook.unchanged` locks what it shows, as the last queries of the request:

1. the learners behind the earlier columns, from the results as the snapshot has them, without a lock: a result's writer
   holds the `User` row first;
2. in batches of 250 learners: their `User` rows, shared, by primary key (a read answered from a secondary index would
   lock only that index), then the subjects of the same batch, shared. So the subjects of one batch are held while the
   next batch's `User` rows are waited for;
3. for an earlier column none of whose first five learners stands, 1 and 2 again for its other learners.

It compares that the users exist, are the same (`creation`) and are not restricted. The scores stay the snapshot's.

All waits share one budget of two seconds (`LOCK_WAIT_SECONDS`). A database does not tell a session how long it
waited, so a read counts what it took beyond `READ_WORK_SECONDS` (0.05 s). On MariaDB each read is cut at the rest of
the budget by `max_statement_time` (error 1969), which also bounds a read that waits for several rows in turn; on
Postgres `lock_timeout` bounds each wait. `NOWAIT` is not used: during an exam a writer's short hold of a `User` row
would refuse the page.

No cycle with a restriction or a result's writer. One with an erasure is possible, since it rewrites the `User` table
while it holds the person's row. MariaDB breaks it or the budget runs out: the gradebook answers 409
(`ExportChanged`), and the erasure goes on.

## Known cycles

Some rare writes take rows of several learners, or the lesson before the placement, the other way round from a
result's writer. MariaDB detects the deadlock and rolls one transaction back whole. Nothing is left half written: a
result is recorded again, a mark is put off, a confirmation fails and the tool's notice is sent again, or an author's
save fails and is repeated. These cycles are accepted:

| Write | Against |
|---|---|
| a placement's save that starts requiring it (placement, results, progress, `LMS Enrollment`) | a result of another placement of the lesson (`LMS Enrollment`, progress) |
| switching a placement on, or making it required (placement, results, lesson); its locking read of the results may also pass rows of other placements | a result's writer or a mark (its new result row, the lesson shared, then the placement) |
| a lesson's delete (placements, results, marks) | a mark being run (mark, `LMS Enrollment`, results) |
| a course's rename or delete (LMS's rows, placements, results) | a result's writer, a placement's save, a key being made |
| a lesson's or chapter's move, a rename (lesson, then placements) | whatever reads the lesson after the placement; a group's write |
| a group's write (holds the current issue, waits for the placement) | a result's writer (holds its placement, waits for the current issue) |
| a restriction or an erasure during a rename of the user (subject, then the renamed `User` row) | a result's writer |
| two erasures of people whose addresses share a title | each other; the loser is a fault, run it again |

`test_a_result_and_a_confirmation_that_deadlock_lose_one_whole_transaction` and
`test_a_result_and_a_switching_on_that_deadlock_lose_one_whole_transaction` prove two of them.

## Known windows

Not closed:

- A learner's own completion through LMS (`completion.guard_course_progress`) reads the required placements without a
  lock. It can miss one that is being switched on at that moment. This app's own completion reads them locked.
- A lesson that moves into a chapter while the chapter moves, or becomes a SCORM package, is checked against what its
  transaction first read.
- With both job ids of a re-judging run being worked on, and both past their last look at the state, a new generation
  waits for the sweep.
- LMS's writers do not take the `User` row first ([privacy.md](privacy.md#what-an-erasure-leaves)).
