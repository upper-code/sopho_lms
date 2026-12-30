# Development

## SCORM packages

Before each request, `security_log.install_filter` adds a filter to the site's `lms.security`
logger. LMS passes the denied path as a warning argument in `lms/page_renderers.py`.
The logger masks the play token before either the bench or the site handler formats the record.

The player stops saving after passing in the same tab. Reopen to resume and save again.
Only the first referenced lesson in a SCORM chapter can save package state. Other lessons
still use their own completion requirements. Replacing the ZIP on the same lesson retains
the saved state. Passing ignores any accompanying content and preserves the previous save.
The serialized suspend string including any wrapper may contain 64,000 Unicode code points.
SCORM 1.2 specifies 4,096 characters and SCORM 2004 fourth edition 64,000. Larger 1.2 saves
depend on this platform. The existing progress row participates in export and erasure.
An older player reads the same status and content without migration. Rolling back restores
its write rules including clearing content on first completion.

Upstream reproduction on MariaDB REPEATABLE READ with a synthetic enrolled student and an
empty lesson progress table: take a plain read in request B, save partial state in A,
start completion in B before A commits, then commit A. B waits on enrollment but its plain
exists query misses the row and its duplicate insert is swallowed. Reverse the requests
to lose the save. Separately, please retain suspend data on pass and allow later saves on
completed lessons without advancing enrollment again.

- [Design](#design)
- [How a lesson is completed](#how-a-lesson-is-completed)
- [Pages and texts](#pages-and-texts)
- [Tests](#tests)
- [Updating the framework and LMS](#updating-the-framework-and-lms)

## Design

- **No patches, no changes to LMS's schema.** The app uses doc events, permission hooks, overrides of whitelisted
  methods and settings. All of `hooks.py` resolves at install time (`tests/test_hook_paths.py`).
- **Two functions are replaced in memory**, because no hook reaches them: LMS's IP lookup
  (`egress.replace_country_lookup`) and the framework's delivery of trial feedback (`egress.replace_trial_feedback`).
  No others.
- **Everything of LMS that is used is listed** in `sopho_lms/lms_compat.py`, imported when it is needed, and checked
  after every migrate and by the tests. A function of LMS that is gone breaks only what needs it.
- **Overrides go by name.** The framework looks an override up by the name in the URL. A module of LMS that imports an
  overridden method is one more URL to the original, so every such name is overridden as well; `lms_compat.check()`
  finds a missing one.
- **`check()` functions** report what an update, a setting or a person changed. They run in `after_migrate`, each
  under a savepoint, and never fail the migrate. One step does: without the index of the reissue groups
  (`reissue.ensure_group_index`) every read of a group would fail.
- **The connector boundary** is data only: [connector-interface.md](connector-interface.md). Nothing of LTI is known
  here, and nothing of a connector is called. A connector outside the framework's process would need an HTTP adapter
  in front of `sopho_lms.connector`; the interface document says what it has to add.
- No module has the name of a folder of the package (`x.py` beside `x/`): some installers check hook paths by folder
  first.

## How a lesson is completed

A **placement** (`Sopho Placement`) puts an external item into a lesson, with a rule: `Passed` at a percentage, or
`Attempted`. A **result** (`Sopho External Result`) is one message from the tool. Results are history: one row per
placement, learner and timestamp, never edited, in the order of their timestamps and not of their arrival. A repeat
with the same values changes nothing.

- **"Passed" is decided here and is irreversible.** 0 points, no score and a repeat are three different things
  (`score_state`).
- **The gate sits on LMS's own rows.** A completion is a row of `LMS Course Progress`, a certificate a document `LMS
  Certificate`. Both are checked before they are saved (`completion.guard_course_progress`,
  `certificate.guard_certificate`), so the rule holds whichever page, method, job or form writes them. The endpoints
  of LMS's page answer as they do for an open quiz: no error, no row.
- **A course** is complete by LMS's rules; its certificate needs every required placement. One that is not required,
  such as a live lesson without a score, holds back neither.
- **The last result completes the lesson** without the learner opening it again. What cannot be done in the result's
  transaction is left as a `Sopho Completion Mark`, run after the commit and by the sweep every five minutes, less
  often after each failure. A completion that waited for an open quiz or assignment of the lesson is looked at once
  more by the sweep (`completion.RECHECKED_ONCE`).
- **A lower pass mark** passes more of the results already received. They are judged again in the background, in
  chunks (`rejudge.py`); the placement and the gradebook show the state, and the sweep restarts a run that stopped. A
  higher mark takes no pass back.
- **A result for a learner whose enrolment ended during the exam** is recorded; the lesson is not completed
  (`not_enrolled`).

**A placement belongs to one course**, from the moment it is made; so do its results. Consequences:

- moving an exam to another course means placing it anew;
- a lesson held by an active current issue does not move to another course, neither by a save nor in the outline.
  Switch the placement off first. One left behind cannot be switched on again in the new course;
- a placement made while its lesson had no course is pinned to the lesson, and takes the course once it is known;
- lessons, chapters and courses with placements are not merged.

`placements.update_placement` (POST) serves the controls on the course page. It loads and saves the document, so
permissions and validation are those of any save. It refuses a placement that changed since the page was shown, and
answers alike for one that does not exist and one the user may not save.

The patches in `sopho_lms/patches/v1` bring rows of earlier versions up to date; on a new site they have nothing to do.
`reconcile_result_courses` and `stale_course_names` only report.

## Pages and texts

The pages under `/sopho/` are rendered on the server and look like LMS's own, in its light or dark theme
(`page_style.py`, `templates/`).

- `public/css/sopho_pages.css` and `public/js/sopho_theme.js` are plain files served from `/assets/sopho_lms/`, with a
  hash of their content in the URL. Without the assets link of `bench build` the pages are unstyled but whole. Nothing
  is loaded from another host, and there are no inline styles.
- LMS keeps the theme in the browser, so the script reads it before the first paint. It also runs on the framework's
  error pages for these addresses and on its account pages (`/me`, `/update-profile`, `/update-password`,
  `/third_party_apps`).
- The button "Choose Sopho material" is on `/sopho/course/<course>`, not in LMS's lesson editor, which an app cannot
  extend ([why](connector-interface.md#how-the-two-sides-find-each-other--hooks-and-site-config-data-only)). A
  Moderator may add `/sopho/course` to LMS's sidebar.

**Translations.** `ru.csv` holds all texts of the pages. `en.csv` and `ka.csv` hold only the texts that replace LMS's
([branding.md](branding.md), `public_access.REPLACED_TEXTS`). An entry of this app translates a text for the whole
site, so a text that the framework or LMS translates is left to them, and one they use, or an ambiguous one, takes
`context="Sopho"`. A test reads their sources for this.

**The certificate** (`print_format/sopho_certificate`): raise its `modified` with every edit, or a migrate keeps the
old one.

## Tests

On a **disposable** site: some tests commit their fixtures and delete them afterwards (`test_concurrency`,
`test_public`, a test of `test_cross_site`).

```sh
bench --site <site> set-config allow_tests true
bench --site <site> run-tests --app sopho_lms
bench --site <site> run-tests --app sopho_lms --module sopho_lms.tests.test_connector
```

Without a bench:

```sh
python3 -m compileall -q sopho_lms
python3 -m unittest sopho_lms.tests.test_hook_paths
uvx ruff@0.17.8 check .
```

These and a build of the package are what CI runs (`.github/workflows/ci.yml`); the suite is run by hand.

- `test_concurrency` races two connections on MariaDB.
- Every test class has `NoNetwork` first among its bases (`tests/network.py`; `test_egress` checks it): a connection
  to anything but the bench's own services fails the test, also one the code would swallow. A subprocess is outside
  the guard.
- Three tests of `test_public` need the bench's realtime server: `SOPHO_TEST_SOCKETIO=http://127.0.0.1:9000`. Without it
  they are skipped, as is the script of the confirmation page on a bench without `node`.
- After changing Python on a running bench, restart it.

## Updating the framework and LMS

Both have no stable interface for apps, so each new version is reviewed.

1. Read what changed upstream. Look by hand at what the checks do not see: for
   [guests](site-policy.md#what-the-check-does-not-see), for [outgoing calls](site-policy.md#the-check), for new
   doctypes of the framework or Payments that hold [personal data](privacy.md#checks), and for new
   [relays](site-policy.md#closed-features).
2. Run the tests on a disposable site of the new versions, and those of your connector.
3. Read the report of the migrate. A new guest method, call site, log, field or route is reported until a list in the
   code says what it is and why.
4. Update your sites, one that matters little first ([operations.md](operations.md#after-an-update)).

A version of this app works with two tested pairs, framework 16.62.2 with LMS 16.6.0 and 16.68.0 with 16.8.0, so that
it can be installed before the upstream apps are updated. What only the older pair has is kept apart:
`egress.FORMER_CALL_SITES`, `branding.FORMER_KEPT_TEXTS`, `branding.FORMER_KEPT_LITERALS`,
`lms_compat.NOT_IN_OLDER_LMS`. Drop these entries with the support for that pair.
