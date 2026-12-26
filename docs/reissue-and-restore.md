# Reissued exams, course keys, and restores

- [Reissue](#reissue)
- [Course keys](#course-keys)
- [After a restore](#after-a-restore)

## Reissue

Code: `sopho_lms/reissue.py`. An external tool may issue an exam anew, for example because its key became known. The new
issue is a new placement in the **same lesson** that replaces the old one as soon as the tool confirms it. The site
config key `sopho_reissue` turns this on (off by default); a connector provides `sopho_connector_reissue_url`. The calls
between this app and a connector are in [connector-interface.md](connector-interface.md#reissue).

1. An author follows "Reissue" on the course page and chooses the exam in the tool.
2. The new placement is **Pending**: active, not required, with the old rule and pass mark. Only an instructor can
   open it ("Open once" on the course page). That first launch is what the tool confirms.
3. With the confirmation (`connector.confirm_replacement`) it becomes the exam's **current issue** and takes over the
   old one's switches, rule and pass mark as they are then. The old one is no longer required, but stays active, so
   that an attempt in an open window still counts.

If two reissues of one placement wait, the first confirmed wins and the other becomes **Unconfirmed**. An author may
**cancel** a pending one; a confirmation that comes later wins over the cancel, since the tool already launches it.

**The group rule.** All issues of one exam form a group.

| Issue | Holds the requirement | Its passes count | Launches |
|---|---|---|---|
| current ("holder") | yes | yes | learners |
| replaced | no | yes | as the tool decides |
| Pending | no | no | instructors |
| Unconfirmed, Cancelled | no | no | nobody |

A pass of any issue that counts, scored in the lesson's course, meets the requirement — in the lesson, in LMS's
progress, the certificate, `sopho_course_summary`, and after re-judging. A result completes the lesson while the
current issue is active.

**What cannot be changed**, by any way in (REST, desk, connector):

- the group's fields are written only by these operations; an ordinary insert clears them, a save keeps what the
  database holds;
- no issue is deleted or moved to another lesson, and a placement is never renamed;
- rule, pass mark, title and "required" of an earlier issue are frozen; only `active` of a replaced one can change.

Once a site holds a reissued exam, do not go back to a version of this app or of the connector from before connector
interface 2: the older code does not know the group rule and would hold back learners who passed the replaced issue.

## Course keys

Code: `sopho_lms/course_key.py`, doctype `Sopho Course Key`. The key is the id the connector gives its tool for a
course, so that the tool tells courses apart by something that a rename does not change.

- Made with the course's first placement, or reserved before a choice of material (`connector.reserve_context_key`)
  and checked again when the placement is made.
- A rename keeps it. A deleted course leaves it as a tombstone, so a new course of the same name gets another.
- Two courses are not merged while either has a key or a placement.
- Courses that had placements before keys existed got their name as the key (patch `course_keys`).

## After a restore

When the site or the external tool goes back to an older database, placements may be missing on one side. These
functions run through [the command](operations.md#the-command). First follow the general order in
[operations.md](operations.md#after-a-restore).

| Situation | Function |
|---|---|
| The tool lost a placement this site has | `mark_lost(placement, restore=null)` |
| The tool replaced a placement with an issue that this site lost | `mark_successor_lost(placement, restore=null)` |
| Lessons link placements this site lost | `dangling_placement_links(course)` |
| A learner's pass was lost, because the tool sends only the last score again | `record_manual_result(...)` |

**The marks.** `restore` is a note of yours, such as the restore's id; it is kept on the placement. Answers: `marked`,
`already`, `not_holder`, `unknown_placement`. A marked placement keeps the requirement and its passes. One lost at the
tool launches nobody; one whose successor is lost still launches as the tool decides. Its author then places the exam
anew as the **next issue**: an ordinary choice for the tool, and the current issue at once here.

**The author needs `sopho_reissue` on for that.** The marks themselves work without it, but then the course page has
no button and says so, and a required placement goes on holding back learners who have not passed any issue that
counts. A placement marked for its successor may later be marked lost at the tool; the reason and the note change,
with a comment as the record.

**`dangling_placement_links`** answers `ok` with `links` (`lesson`, `placement`), or `unknown_course`. It reads only;
the author edits the lessons.

**`record_manual_result(placement, member, timestamp, score_given, score_maximum, comment)`** writes a graded,
completed result with the source `Manual`:

- `timestamp` (ISO 8601 with a zone) is a suggestion: a moment before the score that the tool sent again. The function
  looks at the site's own history and writes strictly below the current result, at an instant no other result holds. So
  the manual result is history (`stale`), its pass counts, and the learner's current score stays what it was.
- Without any result of this learner and placement the suggestion is taken as it is, and the manual result is the
  current one (`accepted`).
- `comment` is required, up to 1000 characters, and names the operation: which restore, and why. The same call with
  the same comment, compared as you sent it, is recognised as a repeat (`duplicate`) and writes nothing; so use a
  comment of its own for every operation. It may not be blank after the framework's filter, which drops text like
  `<R1>`.
- An issue that does not count (Pending, Unconfirmed, Cancelled) answers `not_countable`: a pass there would repair
  nothing.
- Other answers are those of [`record_result`](connector-interface.md): `invalid`, `unknown_placement`,
  `unknown_member`, `disabled`, `restricted`, `conflict`. `accepted`, `stale`, `duplicate` and `conflict` name the
  `timestamp` that was used; a refusal has none, so read `status` first, and `error` with `invalid`.

Which assignments a restore of the tool lost is known to the tool and the connector. This site keeps only your note.
