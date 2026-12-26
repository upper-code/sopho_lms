# LMS side ↔ connector interface (version 3)

The contract between `sopho_lms` and a **connector**: a separate app on the same site that opens an external tool and
brings its results back, for example an LTI 1.3 platform. "The tool" below is that external system. Where this document
speaks of LTI (Deep Linking, AGS, `sub`, `context.id`), it says what an LTI connector does with a function; another
connector does the same in its own protocol. [integrating-tools.md](integrating-tools.md) is the summary to read first.

A connector keeps a copy of the `interface-spec` block below and tests its code against it; this app's tests hold the
block against the code.

## The boundary

- The connector **does not import `lms`** and does not patch it, and it does not read or write LMS doctypes. Everything
  it needs from the LMS comes through the functions below; everything `sopho_lms` needs from the connector comes
  as data — the site config keys below. Neither side calls code of the other but through these functions, and no
  Python type crosses the boundary: a lost transaction is an answer, every other exception a fault.
- The interface is shaped for a variant in which the connector runs outside the process of the framework the site runs
  on and calls these functions over HTTP (not built). It needs an HTTP adapter in front of `sopho_lms.connector` and
  the additions this document names for it below, among them an operation key for `create_placement`:
  - every argument and return value is JSON (strings, numbers, booleans, null, lists, objects) — no documents, no
    `frappe._dict`, no datetimes; timestamps are ISO 8601 strings in UTC with a `Z`;
  - an expected refusal is an answer (`{"status": "<reason>"}`), not an exception; an exception is a fault;
  - LMS decisions (who may launch in which role, whether a result passes, whether a lesson is complete) are made by
    `sopho_lms` from LMS data, never taken from the caller;
  - no LTI concept crosses the boundary: `client_id`, `deployment_id`, line items, tokens and keys stay in the
    connector, which maps its own identifiers to a placement name and a site user (`User.name`) before it calls. The
    id of a person the connector hands its tool is the site's own **subject** (`subject_for`, `subject_user`): a
    pseudonymous uuid `sopho_lms` keeps for the site's privacy functions (`sopho_lms.factory`, capability
    `privacy.v1`), not an LTI concept — the LTI connector sends it as its `sub`.
- In-process today, the functions run in the caller's transaction and do not commit; the connector's request
  handler commits or rolls back. Over HTTP each call would be its own transaction.
- The connector's URLs and cross-site paths reach the LMS side as the site config keys `sopho_connector_launch_url`,
  `sopho_connector_choose_material_url`, `sopho_connector_reissue_url` and `sopho_connector_cross_site_paths`
  (below), in process or not, so the LMS side needs no connector code; out of process the connector declares no hook
  either, and the version check moves to the HTTP adapter.

## What sopho_lms gives the connector — `sopho_lms.connector`

The connector reaches these only through one module of its own (its port), which is the piece an HTTP client would
replace. It finds the module by the hook `lms_tool_connector` the LMS side declares,
never by a name of its own, and calls its functions with keyword arguments.

| Function | Answer |
|---|---|
| `interface_version()` | `3` |
| `interface_functions()` | `{"<function>": "<function>(<parameters>)", …}`: every function of this table with its parameters and defaults, written as the spec block's `provides` lines write them, which is as Python writes a signature without annotations, so a parameter's kind shows as `/`, `*`, `*args` or `**kwargs` (`"record_result": "record_result(placement, member, result, source='External')"`) — what the connector compares with its own calls after `interface_version()`, as data. Read-only |
| `subject_for(user)` | `{"status": "ok", "subject": "<uuid>"}` or `{"status": "unknown_user" \| "restricted"}`. The user's subject — the site's pseudonymous id of the person: a uuid4 as the canonical string (lower case, hyphens), made with the user (written here only for a user inserted past the ORM that has none yet), never changed for the user (a rename of the user keeps it) and never reused for anyone else; the connector hands it to its tool as the person's id (LTI `sub`) and keeps it in its own records instead of the user's name where it can. `unknown_user` — no such user, Administrator or Guest, or a disabled user; `restricted` — the person's data is restricted on the company's request (the site's `restrict_subject`): nothing may be issued in their name. A user deleted or erased retires the subject: the same user name made again later gets a new one |
| `subject_user(subject)` | `{"status": "ok", "user": "<User.name>"}` or `{"status": "unknown_subject" \| "restricted" \| "disabled"}`. Any spelling of the uuid is accepted (case, braces, no hyphens). `unknown_subject` — not a uuid, not known on this site, or retired (the user was deleted or erased); `restricted` — as above; `disabled` — the user is disabled. Nothing is accepted in the name of a refused subject (a score, a choice of material, a launch) |
| `get_placement(placement)` | a placement (below) or `null` |
| `placements_for(lesson=None, course=None)` | the placements of one lesson **or** one course, oldest first, active or not; `[]` when neither or both are given; a value that is neither a name nor `null` is a fault (`ValueError`) |
| `create_placement(lesson, title, author, required=True, replaces=None, context_key=None, next_issue=None)` | `{"status": "created", "placement": {…}}` or `{"status": "unknown_lesson" \| "forbidden" \| "invalid" \| "reissue_disabled" \| "unknown_placement" \| "not_holder" \| "moved" \| "reissue_changed" \| "context_changed", "error"?}` (`unknown_lesson` also for a lesson without a course — `lesson_context`'s `no_course`). For the Deep Linking return: an active placement with the doctype's defaults for the rule and the threshold (`Passed`, 60 %; only an author of the course changes them), `title` cut to 140 characters, its course the lesson's course now — **pinned for good** (below, "The lesson's course"); `author` must be the instructor `lesson_context` names, and the connector takes it from its own verified Deep Linking intent and signed response, never from the request; a SCORM lesson is refused (`invalid`). The placement is the author's: its `owner` and `modified_by` are `author`, whatever the caller's session is (the tool's cross-site return comes without one, as Guest). `required` — a boolean (anything else is `invalid`): `false` makes a placement that holds back neither the lesson nor the certificate (a live lesson that sends no score). `replaces` — the placement this one **reissues** (below, "Reissue"): the current issue of its exam (`holder` true) in the same lesson, with the site's flag on (else `reissue_disabled`); `unknown_placement` when there is no such placement, `not_holder` when it is not its exam's current issue (any more), `moved` when it belongs to another course than the lesson's now, `invalid` when it is a placement of another lesson or not a name; `required` is then ignored. The new placement is `Pending` (active, not required, the replaced one's rule and threshold) until `confirm_replacement` — or, for a replaced placement marked lost (`lost_at`), its **next issue**, the current issue at once (active; required when the lost one was required and switched on — a requirement its author switched off stays off; the lost one's rule and threshold; the lost one replaced by it). `next_issue` — with `replaces`, required (a boolean, else `invalid`): what `reissue_context` answered when the connector made its intent, i.e. whether its Deep Linking request named the replaced placement to the tool; the placement's lost mark changed since (an operator's mark between the request and the return) answers `reissue_changed` — the site and the tool never take one choice two ways; the connector asks the author to choose again. `context_key` — the course's key the connector's intent pinned (`reserve_context_key`, before the Deep Linking request): compared with the key of the lesson's course under the course's lock; a lesson moved to another course, or a course deleted and made anew, since the request answers `context_changed` and nothing is written. The connector always passes it (`null` skips the check — for callers other than a Deep Linking return). **Not idempotent** — every call creates a placement. In process, the connector records what it created (its resource link) in the same transaction, and deduplicates Deep Linking responses itself — the shared transaction makes the writes atomic, not unique — so it never calls twice for one response. Over HTTP that cannot hold (a lost answer, a crash before the link is saved): the HTTP variant must add an operation key — the same key returns the same placement — with its interface version. Creating a required placement removes the lesson's unfinished progress rows (as any save that makes a placement active and required does). Decided on the current rows: locking reads of the author's `User` row and subject, with `replaces` the exam's issues (exclusive), the lesson's and its chapter's rows, the author's Course Instructor rows, the course's row and its key |
| `confirm_replacement(placement, replaces)` | `{"status": "confirmed" \| "already", "placement": {…}}` or `{"status": "predecessor_pending" \| "mismatch" \| "unknown_placement"}`. The tool confirmed that `placement` replaces `replaces` — its first launch of `placement` (the connector turns the tool's notice into this call; below, "Reissue"). One transaction of placement rows: `replaces` gets `replaced_by` and `replaced_at` and is required no more — its `active` stays, so a retake in an open window still counts; `placement` becomes the exam's current issue with the replaced one's `active`, `required`, rule and threshold as they are now; the other `Pending` reissues of `replaces` become `Unconfirmed` (and inactive). A `Cancelled` `placement` is confirmed all the same: the tool decides who launches. `already` — this very edge is on record (`replaces`' `replaced_by` is `placement`), checked before anything else, whatever the exam's current issue is now: a repeat is harmless. `predecessor_pending` — `replaces` itself waits for its own confirmation (`Pending`, or `Cancelled` before it): temporary, the connector's caller sends this one again after that one. `mismatch` — this site's history of the exam differs (`placement` was not made to replace `replaces`; `replaces` is in another exam, replaced by another placement, or `Unconfirmed`): final, an operator looks at it. Decided under the exam's issues' locks (exclusive), whatever the caller's transaction read before |
| `reissue_context(placement, user)` | `{"status": "ok", "placement": {…}, "lesson": {"name", "title"}, "course": {"name", "title", "context_key"}, "next_issue": bool}` or `{"status": "reissue_disabled" \| "unknown_placement" \| "no_lesson" \| "moved" \| "unknown_user" \| "restricted" \| "forbidden" \| "not_holder"}`. Before a reissue's Deep Linking request (the connector's intent with `replaces`, from the reissue URL, `sopho_connector_reissue_url`): the site's flag `sopho_reissue` is on, the placement is its exam's current issue in a lesson of its own course, the user an enabled, unrestricted user with a Course Instructor row on that course. `next_issue` — the placement was marked lost at the tool (`lost_at`): the new choice is its next issue, and the connector's Deep Linking request names **no** replaced placement to the tool (an ordinary request); it still passes `replaces` to `create_placement`. Read-only |
| `reserve_context_key(lesson)` | `{"status": "ok", "course": "<name>", "context_key": "<key>"}` or `{"status": "unknown_lesson"}` (no such lesson, or its course is not known). The course's **context key** — the id the connector hands its tool for the course (LTI `context.id`), made now when the course has none (a uuid4; courses that had placements before keys existed have their name as the key): the connector asks before a Deep Linking request (and pins the key in its intent) and before it issues a launch. A rename keeps it; a deleted course's key stays behind as a tombstone, so a new course of the same name gets another; two courses with keys or placements are never merged. A write (the key's row), idempotent; locks: the lesson's and its chapter's rows (shared), the course's row (shared), its key (two first reservations of one course meet on its unique index: the second answers the first's key) |
| `authoring_url(lesson, placement=None)` | a site-relative URL (ASCII: the names in it percent-encoded) or `null`: where an author goes back to after choosing Sopho material for the lesson — `sopho_lms`'s page of the lesson's course that lists its lessons' Sopho material (`/sopho/course/<course>`), at the lesson, or at `placement` when it is a placement of that lesson; the page links on to the lesson in LMS. `null` when the lesson or its course is not known; `placement` other than a name or `null` is a fault (`ValueError`). The page checks who may see it (the course's authors and Moderators); the URL carries no user. The connector answers its Deep Linking return with a redirect there (built on the site's own host) instead of a page of its own. Not the lesson's own address in LMS: that one is LMS's internals (the chapter's and the lesson's positions in the outline, the site's `lms_path`), and the course page shows what was just placed, with its link for the lesson, and links on to the lesson. Read-only |
| `lesson_context(lesson, user)` | below — for the Deep Linking request, before a placement exists |
| `launch_context(placement, user)` | below |
| `record_result(placement, member, result, source="External")` | below |
| `current_results(placement, members=None)` | below |
| `recompute_completion(member, lesson)` | what happened (below) |

**Placement** — `{"name", "title", "lesson", "course", "active", "required", "completion_rule", "pass_percent",
"score_maximum", "reissue_group", "replaces", "replaced_by", "replaced_at", "reissue_state", "holder", "lost_at",
"lost_reason", "lost_note"}`: once the lesson is deleted through LMS, `lesson` is `null` and `active` false (`course`
keeps the course the placement was in; a lesson row removed around LMS leaves the name, and `launch_context` answers
`no_lesson`); `completion_rule` is `Passed` or `Attempted`; `pass_percent` a number 0–100; `score_maximum` reserved
(`null`). The reissue fields (below, "Reissue"): `reissue_group` — the first placement of the exam's issues, `null`
for a placement never reissued; `replaces` — the placement this one was made to replace, or `null`; `replaced_by`,
`replaced_at` (ISO 8601 UTC) — set once a confirmed reissue replaced it; `reissue_state` — `null`, `Pending`,
`Unconfirmed` or `Cancelled`; `holder` — whether it is its exam's current issue (no `replaced_by`, no
`reissue_state`; a placement never reissued is); `lost_at` (ISO 8601 UTC), `lost_reason` (`lost_at_tool` or
`successor_lost`), `lost_note` (the operator's note: which restore) — set when an operator marked it lost at the
tool. The placement's `name` is the stable id the connector keys its own records on (its LTI resource link and line
item).

**`lesson_context(lesson, user)`** — before a Deep Linking request: `{"lesson": {"name", "title"} | null, "course":
{"name", "title", "context_key"} | null, "user", "role": "instructor" | null, "reason"}`; `context_key` — the course's
key when it has one (`reserve_context_key` makes it), else `null`. `instructor` — an enabled user with a
Course Instructor row on the lesson's course (below), and a lesson that is not a SCORM one. `reason`: `instructor`,
`unknown_lesson`, `no_course`, `unknown_user`, `restricted` (the user's subject is restricted: no role whatever the
user's rows say), `not_instructor`, `scorm`. The lesson and the course are answered before the user is looked at, so
with `user` `None` the answer is `{"lesson": {…}, "course": {"name", "title",
"context_key"}, "user": null, "role": null, "reason": "unknown_user"}` for a lesson that is in a course: the
course's `name` and `context_key` (`null` while the course has none) are there, no check of a user is made, and
nothing is written (no key is made — `reserve_context_key` does that); a lesson that is not there or has no course
answers `unknown_lesson` / `no_course` as for any user.

**`launch_context(placement, user)`** — what the connector needs before it issues a launch:

```json
{"placement": {…} | null, "lesson": {"name", "title"} | null, "course": {"name", "title", "context_key"} | null,
 "user": "<User.name>" | null, "role": "instructor" | "learner" | null, "reason": "…"}
```

- **The lesson's course.** LMS keeps it twice: the lesson's own `course` field (what LMS checks lesson access by; a
  copy of the chapter's course, refreshed only when the lesson is saved) and its chapter's course (what LMS records
  progress by). They disagree after a chapter is moved to another course (LMS lets an author edit the chapter's
  course) until each of its lessons is saved again, or after a change around LMS; then the lesson has no course
  here — `no_course` / `no_lesson`: nothing is placed or launched there, `sopho_lms` itself completes nothing there
  (a result is still recorded, with `completion: "no_course"`), and only Moderators manage its placements. A
  learner's own LMS completion of such a lesson follows LMS's rules once the Sopho requirement is met (a pass in any
  course counts there): the gate is about Sopho results, not about repairing the outline. Where the two agree, that
  course decides placement rights, the course a placement and its results are saved with, and which passes count: a
  pass completes a lesson only when its result was scored in the lesson's current course. A course certificate
  counts the placements of the lessons whose own `course` field names the course, and of those only passes scored
  in that course. `context_key` — as in `lesson_context`.
- When the lesson's course differs from the course the placement was made in (the lesson moved), there is no role
  (`moved`): the placement and its results belong to the old course, and a result still arriving for it is recorded
  with `completion: "moved"` — it completes nothing in the new course, now or later (not the learner's own progress
  save, not `recompute_completion`, not the new course's certificate). The placement keeps its flags. A lesson held
  by the active current issue (`holder`) of an exam of another course — required or not — is not moved through
  LMS's documents (the chapter's or the lesson's save, the outline's move: refused until that placement is switched
  off); moved around them, a required one meanwhile **holds back every learner of the new course** on that lesson
  (no one can launch it) until it is switched off — by a Moderator or an author of both courses (the placement's
  controls on `sopho_lms`'s page of the new course, `/sopho/course/<course>`); an author of the new course alone
  cannot change or switch it off.
- **A placement is pinned to its course when it is made**: the tool
  pinned the course (its context) when the placement was placed. Its results, and the connector's grade column for
  it, are that course's: a later save keeps the course (also when the lesson has moved — the case above), pointing
  it at a lesson of another course is refused, and so is switching it on while its lesson is in another course.
  Moving an exam to another course is placing it anew there: a new placement (`create_placement`, from a new Deep
  Linking request — a new resource link and grade column on the connector's side), after which learners pass it
  anew; the old placement keeps its history in the old course (the old course's authors see it in its gradebook,
  the new course's starts empty, the learner keeps the pass). A placement made without a course (its lesson's
  course was not known) is pinned to its lesson instead: it takes the lesson's course once that is known; once it
  has results (stored without a course: they count only while the lesson's course is not known), pointing it at a
  lesson of a known course is refused.
- `instructor` — an enabled user with a Course Instructor row on the course. LMS's own authoring rule is wider
  (Moderators, site administrators); they get no role here. An instructor who is also enrolled is an instructor
  only — never both.
- `learner` — the placement is active, the user has an `LMS Enrollment` of member type `Student` on the course, the
  lesson is readable by the user under LMS's rules (`can_access_lesson`) and not locked by the course's sequence.
- A reissue's states (below, "Reissue"): a `Pending` placement launches only an instructor of the course, and only
  with the site's flag `sopho_reissue` on — everyone else `reissue_pending`; an `Unconfirmed` or a `Cancelled` one,
  and a placement the tool no longer has (`lost_reason` `lost_at_tool`), launch no one (`reissue_unconfirmed`,
  `reissue_cancelled`, `lost`). A replaced placement (`replaced_by`) launches as before: the tool decides who may
  still launch it (a retake in an open window, an attempt started before the reissue).
- `reason` — `instructor`, `learner`, or why there is no role: `unknown_placement`, `no_lesson` (deleted or without
  a course), `moved`, `unknown_user` (missing, disabled or Guest), `restricted` (the user's subject is restricted),
  `reissue_cancelled`, `reissue_unconfirmed`, `lost`, `reissue_pending`, `inactive`, `not_enrolled`, `no_access`,
  `locked`.

The connector re-asks on every issue of a token: an enrolment may be withdrawn between the click and the launch.

**`record_result(placement, member, result, source="External")`** — one external result:

```json
{"score_given": 80, "score_maximum": 100, "activity_progress": "Completed", "grading_progress": "FullyGraded",
 "timestamp": "2026-12-04T10:00:00.123Z", "comment": "optional", "other_fields": ["names", "only"]}
```

- Required: `activity_progress`, `grading_progress`, `timestamp`; a result without one of them is `invalid`. The rest
  may be absent (= `null`).
- `score_given`, `score_maximum` — finite numbers ≥ 0 or `null`; a `score_given` needs a `score_maximum` above 0.
- `activity_progress` ∈ `Initialized`, `Started`, `InProgress`, `Submitted`, `Completed`; `grading_progress` ∈
  `FullyGraded`, `Pending`, `PendingManual`, `Failed`, `NotReady`. The names are the IMS vocabulary, kept because
  it is the standard one; `sopho_lms` does not read AGS messages.
- `timestamp` — ISO 8601 **with a zone**; the order of results is by it, not by arrival. `comment` — text, cut to
  1000 characters. `other_fields` — names of fields the connector received and did not map (debugging); only the
  names are stored, never values.
- `result` must be an object. Any other key is refused (`invalid`): a connector passing its wire format through
  fails loudly. There is no user id in a result — `member` says whose it is.
- `source` ∈ `External`, `Manual`, `Test` (the result's origin label): `External` — received from the external
  tool through the connector, by whatever protocol the connector speaks (`sopho_lms` knows none). Rows stored
  earlier with the label `AGS` are relabelled `External` by a patch; `AGS` is not taken.

Answer — `{"status", "result", "passed", "applied", "completion"[, "payload_differs"]}`:

| status | meaning | the AGS answer the connector gives (its business; for reference) |
|---|---|---|
| `accepted` | newer than every result on record; the current result now | 200 |
| `stale` | older than the last applied one; kept for history (`applied: false`), a pass in it still counts | 409 |
| `duplicate` | the same timestamp with the same values (a re-send): nothing changes | 200 |
| `conflict` | the same timestamp with other values: the first stands | 409 |
| `invalid` (+ `error`) | refused, nothing written | 400 |
| `unknown_placement` | no such placement | 404 |
| `unknown_member` | no such user (or Guest) | 403 |
| `disabled` | the user is disabled: nothing is recorded in their name; decided again after the member's `User` row is locked | 403 |
| `restricted` | the member's subject is restricted (`subject_for`): nothing is recorded in their name | 403 |

`passed` — whether this result passes the placement (`sopho_lms` decides: graded, finished, and for `Passed` at or
above `pass_percent`, compared in decimals). Passing is irreversible. `completion` — what completing the lesson did:
one of `recompute_completion`'s answers below but `unknown_member` / `unknown_lesson` (`completed`,
`already_complete`, `other_sopho_pending`, `not_enrolled`, `locked`, `video_hold`, `lms_requirements_pending`,
`no_course`, `failed`), or `moved` (the lesson is in another course than the placement, above); `null` when no
completion was attempted: the result does not pass, nothing was written (`duplicate`, `conflict`), the placement has
no lesson, its exam's current issue (the group's holder: the placement itself unless it was reissued, below) is
inactive, or the placement does not count for its exam (`Pending`, `Unconfirmed`, `Cancelled`). When the answer is
`other_sopho_pending` or `failed`, `sopho_lms` also marks (member, lesson) in the same transaction and, after the
connector commits, brings the lesson up to date in a fresh transaction (and, should that not run or fail, from the
scheduler, less often after each failure — the mark is kept until the lesson is settled): a lesson whose last required
exam passed is completed without the learner opening it again, once LMS's own rules allow. The mark goes with a
rollback, and nothing of it crosses the boundary. `error` (with `invalid`) is a human-readable text that may be
localized: log it, never branch on it — the statuses are the contract.

**Lost transaction**. When the database rolls the whole transaction back (a deadlock in MariaDB — while
`record_result` completes the lesson, in `confirm_replacement`'s group locks, in any locking read), **every function**
answers `{"status": "transaction_lost"}` — data, not an exception: no type is shared across the boundary. The
connector's own writes in that transaction are gone as well, so it retries its whole request (or answers 5xx and lets
the tool re-send). Before answering, the LMS side rolls the transaction back itself, so nothing queued for after a
commit (realtime events, jobs) runs if the connector still commits. The rollback starts a new transaction: after the
marker the caller writes nothing more in that request — whatever it would write lands in the new transaction, apart
from what was lost — but rolls back and retries the whole request or answers 5xx. Nothing is retried inside
`record_result`. The caller looks for the marker before it reads an answer (other answers are objects of other shapes,
lists, strings or `null`): no other answer of any function is an object with this `status`, so it tells it apart from
every answer by that alone. Any exception a function raises is a fault (the connector's port wraps it in its own type;
the request is rolled back); over HTTP the adapter answers 5xx for both. Whether the connector may submit a result for
this member at all (a launch of this placement by them) is the connector's check, before the call.

**`current_results(placement, members=None)`** — `[{"member", "score_given", "score_maximum", "comment",
"timestamp", "passed", "score_given_present"}]`, sorted by member: each member's current result (the applied one
with the latest timestamp — what a tool reading back its last score expects), `passed` if any of the member's
results passed.
`members` limits the list (a list of user names; anything else is a fault, `ValueError`). The list is the
placement's grade column: it is not filtered by course (a placement's results are its course's once it is pinned;
a placement saved into another course before pinning existed may hold results of both). `score_given` and
`score_maximum` are the stored numbers — `0` also for a result that carried no score (`score_given` absent or
`null` in `record_result`). `score_given_present` tells the two apart: `true` when the current result carried a score,
`false` when it did not — a score of `0` is not "no score", and a later result without a score clears the current
score while `passed` still says whether any result passed — and `null` when it is not known (a row written before
`sopho_lms` recorded it, whose message was redacted since). A tool reading back its results should get no score
where it is `false`.

**Repeats and the score.** A re-send at the same timestamp is a `duplicate` only when it carries the same score:
both without one, or both with the same number (within the column's precision) — a `0` and no score are different
values and answer `conflict`, as does any other changed field.

**`recompute_completion(member, lesson)`** — completes the lesson for the member when every required placement of it
is passed (the group rule, below) and LMS's own rules allow it; idempotent. Answers `completed`, `already_complete`,
`other_sopho_pending`, `not_enrolled`, `locked`, `video_hold`, `lms_requirements_pending`, `no_course`, `failed`,
`unknown_member` or `unknown_lesson`.

### Reissue

The tool may reissue an exam — a new key, the old one compromised — as a new placement of the **same lesson** that
replaces the old one once the tool has seen it launched. The site's flag `sopho_reissue` (site config, off by
default) turns it on: off, the course page offers no "Reissue", `create_placement` refuses `replaces`
(`reissue_disabled`) and a `Pending` placement launches no one; a confirmation is still taken.

- **An exam's issues** form a group: its first placement (`reissue_group` names it once it is first reissued) and
  every placement made to replace one of them (`replaces`). The **current issue** (`holder`: no `replaced_by`, no
  `reissue_state`) is exactly one per group: only it is required, only it is reissued, and the gradebook shows the
  group as one column named by it. A placement never reissued is its own group's current issue.
- **The flow.** An author of the course follows the course page's "Reissue" button (the URL of
  `sopho_connector_reissue_url`); the connector asks `reissue_context`, pins the course's key (`reserve_context_key`),
  pins `next_issue` too, sends the tool a Deep Linking request naming the placement to replace (unless
  `next_issue`), and on the return calls `create_placement(…, replaces=<it>, context_key=<the pinned key>,
  next_issue=<the pinned answer>)`: the new placement is `Pending` — active,
  not required, the replaced one's rule and threshold — and launches only an instructor (whose launch is what the
  tool takes as the reissue's start). The tool tells the connector when it has seen the new placement launched; the
  connector calls `confirm_replacement(<new>, <replaced>)`. Two reissues of one placement may wait at once: the
  first confirmed wins, the other becomes `Unconfirmed`. A chain (A → B → C) is confirmed edge by edge, each by its
  own notice (`predecessor_pending` while the earlier edge waits); nothing is inferred.
- **Cancel.** An author may cancel a `Pending` reissue on the course page: `Cancelled`, inactive; a confirmation that
  comes after it wins (the tool already launches it).
- **The group rule.** A requirement is the current issue's; it is met by a pass, scored in the lesson's course, of
  any **countable** issue — the current one or one it replaced (`reissue_state` empty); `Pending` placements have no
  learner's results, `Unconfirmed` and `Cancelled` ones count for nothing. So the lesson gate, the certificate,
  `sopho_course_summary` and `recompute_completion` count a pass of the replaced exam (a retake in an open window
  included), and `record_result` completes the lesson for a countable issue's pass while the current issue is active
  — the result's own rule decides whether it passes. `current_results` stays per placement (the tool's grade column
  of each issue).
- **The rules of an earlier issue are frozen** — its rule, threshold, title and `required`; of a replaced one only
  `active` changes (an author switches the retake window off). No issue is deleted, and none changes its lesson. The
  reissue fields are written only by these operations: an insert by any other path (the desk, REST) has them
  cleared, and a save keeps what the database holds.
- **Lost at the tool** (after a restore of the tool or of the site;
  [reissue-and-restore.md](reissue-and-restore.md#after-a-restore)): an operator marks the current issue lost
  (`lost_at`; `lost_reason` `lost_at_tool` — the tool no longer has it, it launches no one: `lost`; or
  `successor_lost` — the tool replaced it with an issue this site lost, and the tool still decides who launches it; a
  later restore of the tool may turn the second into the first): it keeps the requirement and its passes, and its
  author places the exam anew as its **next issue** — `reissue_context` answers `next_issue: true`, the connector's
  Deep Linking request is an ordinary one, and `create_placement` with `replaces` makes the new placement the current
  issue at once.
- **The lesson's link** `/sopho/p/<placement>` an author put in the lesson's text is not redirected: a replaced
  issue's page names the current issue and keeps a button to continue an attempt started before the reissue (the
  launch URL; the tool decides who may); an `Unconfirmed` or `Cancelled` one only names the current issue.

## How the two sides find each other — hooks and site config, data only

Neither side calls code of the other through these: a hook here is a value in an app's `hooks.py`, read with the
framework's `get_hooks`, and a site config key a value of the site's configuration.

| Key | Where | Value | What it is |
|---|---|---|---|
| `lms_tool_connector` | hook of the LMS side | the dotted path of the module | the module whose functions (above) the connector calls; without it the connector offers nothing (its paths answer 503) |
| `lms_tool_interface` | hook of the connector | `"3"` | the interface version the connector was written for; the LMS side reports a mismatch after every migrate (`connector.check_connectors`) and counts it in the readiness card (`factory.info()`'s `connector`: `{"interface": 3, "problems": <count>, "connectors": [<apps declaring a connector interface: this hook, or a hook of interface 2 or before>]}`) |
| `sopho_connector_launch_url` | site config | a URL template with `{placement}` | the URL that starts the launch of the placement. The LMS side puts it on the placement page's "Open in Sopho" button (new window) where its own data lets the placement launch (not a reissue `Pending`, `Unconfirmed` or `Cancelled`, not a placement marked lost at the tool) |
| `sopho_connector_choose_material_url` | site config | a URL template with `{lesson}` | the URL where the user, an author of the lesson's course, chooses Sopho material for the lesson (the connector's Deep Linking request). The LMS side puts it on the "Choose Sopho material" button of each lesson on its course page (`/sopho/course/<course>`, same window), only for a user `lesson_context` names `instructor`; the connector checks the right again when the URL is followed |
| `sopho_connector_reissue_url` | site config | a URL template with `{placement}` | the URL where the user, an author of the placement's course, reissues it — chooses the exam anew as its next issue (the connector's Deep Linking request with the placement to replace). The LMS side puts it on the "Reissue" button of an exam's current issue on its course page (same window), with the site's flag `sopho_reissue` on, for a user `lesson_context` names `instructor`; the connector asks `reissue_context` when the URL is followed |
| `sopho_connector_cross_site_paths` | site config | a list of paths | the connector's paths (site-relative, exact, no query) a tool posts to from another site by design — for the LTI connector its Deep Linking return and its authentication request. The LMS side refuses every other write (POST, PUT, PATCH, DELETE) a browser sends from another site (below, "Requests from other sites") and lets these through. A path under `/api/` is never let through, and no path lets a method call through |

**Who writes the site config keys: the connector.** In process, the connector writes its four keys into the site's
configuration on its install and on every migrate (and removes them when it is uninstalled); out of process, the
operator sets them. The LMS side only reads them, when a page is rendered — no network call and no
connector code. A placeholder is replaced by the URL-quoted name. A URL the template gives must be a site-relative
path (one leading `/`, no backslash) or an `https://` URL with a host, with no spaces or control characters; plain
`http://` is refused even for `localhost`. Without the key, or on any other URL, the button is disabled (and the
reason logged).

**Whether a placement launches** is shown by the LMS side from its own data: the page's button by the reissue states
and the lost mark above, for whoever may read the lesson; the role is decided when the URL is followed (the connector
asks `launch_context` then, and refuses a user without one with a page of its own) . Whether the connector still has
the placement — the tool placed it, under the registration the connector is configured with now — is the connector's
own data, which the LMS side does not ask for when it renders a page: a placement the connector does not have (made
around the Deep Linking return, or placed under an earlier registration) shows the button, and the connector's launch
URL answers a page that says the material is not available and that an author of the course places it again. A
connector that is not configured on the site answers that Sopho is not available on the site yet.

**Requests from other sites.** Sites on subdomains of one domain are same-site to each other. `sopho_lms` refuses,
with 403 and an answer that sets no cookie, every request a browser sends from another page than the site's own —
`Sec-Fetch-Site` `cross-site` or `same-site` — that calls a method by any entrance (`?cmd=` on any path, everything
under `/api/`; a few methods a mail reaches by design excepted) or that signs in (`/api/method/login`, `cmd=login`),
and every other write (POST, PUT, PATCH, DELETE) but to the paths of the site config key
`sopho_connector_cross_site_paths`. A request without the header — a machine client such as the tool calling the
connector's token and score endpoints — and one of the site's own pages (`same-origin`) or typed in (`none`) pass. A
link in one of the site's own mails to a method (the invitation, the certificate, …) opened from a web mail gets, in
place of the plain 403, a page of the site that runs nothing and lets the visitor continue to the same URL with a
click; no other method, and none of the connector's, gets that page. The connector's own browser endpoints keep their
own checks (a start or a choice still makes no state on a cross-site GET, below).

**Where the "Choose Sopho material" button is.** LMS offers an app no way into its lesson editor without a patch: the
editor is a Vue SPA (`/lms`, served by `lms/www/_lms.py` from its own `index.html`, which loads no `web_include_js`),
its block tools are a fixed list (`getEditorTools`) with no registry, and the desk form of Course Lesson
(`doctype_js`) does not reach the course's authors (LMS's `Course Creator` role has no desk access). So the button
lives on `sopho_lms`'s own page of the course, `/sopho/course/<course>` (and `/sopho/course` lists the user's
courses), linked from the course's gradebook, from a placement's page for its authors and, for an author of any
course, from the user's own results page `/sopho/results` (the "Sopho" item `sopho_lms` adds to LMS's sidebar); a
site's Moderator may add `/sopho/course` to LMS's sidebar (a URL item of LMS Settings). After the choice the connector
sends the author back there (`authoring_url`).

**The URLs carry no user:** whoever follows one, the connector binds the launch (or the choice) to the user by its own
login flow (an intent it keeps) and asks `sopho_lms` for the role, never by a parameter of the URL; a user name or
e-mail in a URL would also end up in logs. Out of process that binding needs one more piece the HTTP variant adds with
its version: a short-lived intent `sopho_lms` signs for (placement, user) — and (lesson, user) for the choice — or a
server-side call when the page is rendered. In process or not, the connector's launch and choice endpoints must not
create state on a cross-site GET (the `sid` cookie is `SameSite=Lax`): they check `Sec-Fetch-Site` or take the request
by POST.

**Users at the boundary.** `user` and `member` are `User.name` — in the framework the e-mail address: personal data.
The connector keeps them only where it must (its records of a person are keyed by the subject), declares them in its
own `user_data_fields`, and follows a rename (the framework's Personal Data Deletion Request renames the user to an
anonymous id) through `doc_events` on `User` (the framework's core, not LMS). Out of process it has no such events:
the HTTP variant adds a "user renamed / deleted" notification.

**The site's privacy functions and the connector** (`sopho_lms.factory`, capability `privacy.v1`:
[privacy.md](privacy.md)). They are addressed by the subject, and the connector takes part through the framework's own
extension points, with no hook of this interface: `export_subject` exports, and erase profile 1 deletes, the rows
every installed app lists in its `user_data_fields` (the connector's rows of the person among them, by the `filter_by`
field naming the user), and the erasure then deletes the `User` — the connector's `User.on_trash` runs and drops
whatever else it keeps of the person. A restricted subject (`restrict_subject`) and a disabled user get no role from
`launch_context` / `lesson_context`, no subject from `subject_for`, no user from `subject_user`, and `record_result`
refuses their results (`restricted`, `disabled`; decided again after the member's `User` row is locked, the lock a
restriction takes first): the connector issues no launch or Deep Linking request, accepts no Deep Linking return and
no score in their name. Out of process, the HTTP variant replaces both extension points with the connector's own
export and erase calls on the same subject.

`check_connectors` (after every migrate, and for the readiness card) looks at each installed app of the site:
another version than `3` in `lms_tool_interface`, a hook of interface 2 or before (`sopho_lms_connector_interface`, the
URL hooks and the paths hook — such an app is a connector of an older interface, whose hooks are no longer read), an
app other than the LMS side's own declaring `lms_tool_connector`, more than one app declaring a connector interface (the
site config keys are one set for the site), a URL template in the site config that gives no usable URL or lacks its
placeholder, a cross-site path that is not a page's path, and — for the readiness card only — with a connector
installed, any of the three URL keys missing or no usable cross-site path; with none installed, any of the four keys
still set to a non-empty value (such as one left behind by a removal that ran no uninstall hook). The LMS side's own
migrate leaves out these card-only checks: the connector's migrate, which writes the keys, may run after it.

## interface-spec

The machine-checked part. `provides` lines are the functions of the interface with their parameters and defaults;
`hook` lines are the value hooks (above: which side declares each); `config` lines are the site config keys the
connector writes, with a template's placeholder in brackets; the `lost` line is the answer of a lost transaction.
Changing a line is a change of the interface: raise `version` and update both sides.

**History.** Version 1 and version 2 were never published. Version 2 brought the reissue and the course's context key;
version 3 made the boundary data only: a lost transaction is an answer, and the connector's URLs and paths are site
config keys. A connector written for an older version is reported by `check_connectors`; install both sides together.
**Once a site holds a reissued exam, neither side goes back below version 2**: the older code does not know the group
rule, and a learner who passed the replaced issue would be held back by its successor.

<!-- interface-spec:begin -->
```text
version 3
provides interface_version()
provides interface_functions()
provides subject_for(user)
provides subject_user(subject)
provides get_placement(placement)
provides placements_for(lesson=None, course=None)
provides create_placement(lesson, title, author, required=True, replaces=None, context_key=None, next_issue=None)
provides confirm_replacement(placement, replaces)
provides reissue_context(placement, user)
provides reserve_context_key(lesson)
provides authoring_url(lesson, placement=None)
provides lesson_context(lesson, user)
provides launch_context(placement, user)
provides record_result(placement, member, result, source='External')
provides current_results(placement, members=None)
provides recompute_completion(member, lesson)
hook lms_tool_connector
hook lms_tool_interface
config sopho_connector_launch_url(placement)
config sopho_connector_choose_material_url(lesson)
config sopho_connector_reissue_url(placement)
config sopho_connector_cross_site_paths
lost transaction_lost
```
<!-- interface-spec:end -->
