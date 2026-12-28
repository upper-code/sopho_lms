# Site policy

What this app decides for the whole site: who sees what without signing in, what other sites may make a browser do, how
long logs stay, what the owner may set, and what leaves the site. Nothing of the framework or LMS is patched: it is done
with hooks, permission hooks, overrides of single methods and settings, and two functions replaced in memory. The terms
"operator", "company" and "owner" are defined in the [README](../README.md#documents).

- [What a guest sees](#what-a-guest-sees)
- [Services a visitor's browser loads](#services-a-visitors-browser-loads)
- [Logs and deleted documents](#logs-and-deleted-documents)
- [Requests from other sites](#requests-from-other-sites)
- [Rate limits and shared networks](#rate-limits-and-shared-networks)
- [The sign-in's letters](#the-sign-ins-letters)
- [What the owner may set](#what-the-owner-may-set)
- [Uploads](#uploads)
- [Closed features: Flow, MCP, trial feedback](#closed-features)
- [Outgoing calls](#outgoing-calls)

## What a guest sees

Code: `sopho_lms/public_access.py`, `sopho_lms/discussions.py`. The course and batch storefront stays open; people do
not show.

The site config key `sopho_lms_public_surfaces` opens a surface again. Set it at the company's request and record that:

```json
"sopho_lms_public_surfaces": ["certificates", "jobs"]
```

| Surface | What a guest would get from LMS | What a guest gets here | Opened by |
|---|---|---|---|
| A published certificate by its name: its page, `/certificate?certificate_id=`, print and PDF | the learner's name, course, date, evaluator | the sign-in and back; other methods than GET and HEAD: 403 | `certificates` |
| Instructors in the storefront's methods | name, user name, photo, bio | an empty list | `instructors` |
| Course reviews | text, rating, the author's name and photo | an empty list; the count stays | `reviews` |
| The job board | the posts and how many applied to each | nothing; its pages lead to the sign-in | `jobs` (a post's applications and form stay closed) |
| A profile page, also through the SPA page's `app_path` | full name, photo, bio in the page's meta tags | the sign-in; other methods 403 | — |
| A batch's video call accounts | their names | `null` | — |
| Site statistics: page and methods | sign-ups, enrolments, completions, certificates per day | nothing; the page leads to the sign-in | — |
| LMS's pages outside the storefront: forms, quizzes, assignments, settings, billing | an empty page, but the title of a quiz in the meta tags | the sign-in | — |
| Links in the sidebar that a guest cannot open | links to nowhere | hidden, as LMS hides a row that is switched off | — |
| Discussions on the realtime server | every reply with its author, sent to every open socket | the same events, empty. LMS's pages only use them to reload | — |
| The realtime server's room check | whether any document exists | 403 alike | — |
| Methods of a document through REST | whether a document exists, so whether an address has a user | 403 alike | — |
| Methods of test modules | LMS's original method past the rules above | refused, for signed-in people too | — (this app's own on a site with `allow_tests`) |
| Sign-up pages | forms that cannot work while sign-up is off | the sign-in | — |

**Open on purpose:** courses, batches, outlines and the lessons LMS previews; how many people are enrolled in a course
and how many seats a batch has left; a print by a document share key; public files by their URL; the framework's web
search and sitemap, which hold web pages and no LMS documents. LMS's own switch `allow_guest_access` closes the whole
storefront.

**Statistics are never opened**: a site's counts are the company's business data.

How it works:

- *Pages.* `GUEST_SPA_ROUTES` is an allow-list of LMS's routes. A path is open only when an open route matches it and no
  other does, so a route that LMS adds is closed until reviewed. Paths are read as the framework's resolver reads them:
  `/%20lms/user/<name>` and `.html` are the same page. This guard is a convenience: LMS's own navigation in the browser
  never asks the server, and the data stays closed by the methods.
- *Methods.* A guest gets the same answer without people (`GUEST_VIEWS`, `GUEST_HIDDEN`, `GUEST_EMPTY`). The view sits
  in the overrides that also carry the [rate limits](#rate-limits-and-shared-networks), or in overrides of its own.
- *The sidebar.* LMS Settings are never written; only a guest's answer differs (`GUEST_SIDEBAR`).
- *Where a guard runs.* `guard_guest_requests` is an `auth_hooks` hook, after the framework read an API key or token: a
  request with a person's key is that person's.

Limits:

- LMS keeps the sidebar's answer in the browser for whoever uses it. The sign-in pages delete it
  (`sopho_forget_sidebar.js`), so that a person does not keep a guest's sidebar. Not covered: a sign-in that skips those
  pages (an e-mailed link, a connector's own), and what a signed-in person's browser still holds after a sign-out.
  The links it shows then lead to the sign-in.
- A guest's direct link to a course that somebody renamed to a name with `/` does not open.
- LMS's card "Log in or sign up to enroll" says "Log in" only in English, Russian and Georgian. A guest sees the
  language of the Guest user or of System Settings. For another language add its text to
  `translations/<language>.csv`. The framework has no language `ka` of its own: create the Language document for
  Georgian.
- The empty discussion events still tell a socket when, and how often, somebody writes.
- A signed-in person can tell by the framework's REST API whether a document exists.

### What the check sees

`public_access.check()` runs after every migrate and is part of `privacyProblems`. It reads the Python sources of the
framework, LMS and Payments, and the routes of LMS's frontend, and reports:

- a guest method nobody reviewed (`GUEST_METHODS`; this app's: `OWN_GUEST_METHODS`), or a reviewed one that is gone;
- an installed app whose guest methods nobody reviewed. An app that is not on the bench is skipped;
- a role permission given to Guest, an API Server Script open to guests;
- a storefront method that is reachable without its guest view, an override or hook that is gone;
- a sidebar row or route of LMS nobody reviewed, or LMS's frontend source missing or unreadable (a bench's `get-app`
  ships it);
- a publication into the realtime room `website`, or a realtime event open to guests, nobody reviewed
  (`WEBSITE_PUBLICATIONS`, `REALTIME_GUEST_EVENTS`);
- a replaced text or the sidebar's cache key gone from LMS;
- open sign-up, `allow_tests`, `developer_mode`, an entry of `sopho_lms_public_surfaces` that names no surface.

### What the check does not see

Review these by hand at every update of the framework, LMS or Payments:

- what a page's `get_context` prints, and the meta tags LMS renders for an `app_path`;
- a publication into `user:Guest`, the room all guests share, or into a room named by a variable;
- a guest method made by code the reading does not follow;
- a Node socket under another name than `socket`, `io`, `realtime` or `nsp`; a Python socket's emit without a room; a
  Node publication next to a regular expression that confuses the removal of comments;
- what a signed-in person learns.

## Services a visitor's browser loads

LMS's pages make the browser load from other hosts, which then see the visitor's IP address and may set cookies. This
app does not block them: the videos are the lessons' content. **Name them in the site's privacy notice** as recipients
of the address, possibly in another country.

| Host | For |
|---|---|
| `cdn.plyr.io` | the video player's icons and blank video |
| YouTube (`www.youtube-nocookie.com` for lesson videos, `www.youtube.com` for a course's preview) and Vimeo | embedded videos |
| `noembed.com` | the title of a YouTube video, asked by the player |
| `cdn.jsdelivr.net` | the style of code blocks; only if LMS's code sets a theme, which it does not now |

Add any other video host that your lessons embed. `/sopho/privacy` is a request form, not a privacy notice.

## Logs and deleted documents

Code: `sopho_lms/retention.py`. The framework deletes old logs once a day (Log Settings), some after 90 days, some
never. Here `RETENTION` is the longest any site keeps them. It is applied after installation and every migrate: a
missing row is added, a longer or empty one shortened, a shorter one kept.

| Log | Days |
|---|---|
| Activity Log, Access Log, Route History, Deleted Document, Notification Log, View Log, Web Page View, API Request Log, Integration Request, Webhook Request Log, OAuth Bearer Token, Reminder, Flow Session, Attachment Queue, Automation Run, DuckDB Sync | 30 |
| Error Log, Email Queue, Unhandled Email, Prepared Report | 14 |
| Scheduled Job Log, Submission Queue | 7 |

The measure: no log about people for longer than 30 days, mails and errors 14. To keep a log longer, change `RETENTION`
in the code; a longer row in Log Settings lasts until the next migrate.

- A document deleted by mistake can be restored from the desk for 30 days. An erasure does not wait for that: it
  removes the deleted documents that name the person at once.
- Not logs, and kept: Version, Comment, Communication. They are the documents' history.
- Not cleared, because the framework offers no way: Permission Log, SMS Log, Console Log, Data Import Log, Patch Log.
  They hold little about people, and an erasure clears the person's addresses in them.
- The bench's log files, database logs and backups are the operator's to clean.

`retention.check()` reports a missing or longer row, a log doctype that `RETENTION` does not name, and a scheduler
that does not run the daily jobs: off, paused, a job stopped or failing, no completed run for two days. A site [closed
by the operator](operations.md#suspending-a-site) with all three keys is no problem. A job that is only late is
counted as [`retentionLate`](operations.md#info-the-readiness-card).

## Requests from other sites

Code: `sopho_lms/cross_site.py`. Whitelisted methods answer GET by default, and the framework's CSRF check covers only
requests with a session, so a link on another page could run a method as the visitor or sign the visitor in as somebody
else. Sites on subdomains of one domain are "same-site" to each other, which cookies do not tell apart.

A request that a browser marks `Sec-Fetch-Site: cross-site` or `same-site` gets 403 when it

| does this | except |
|---|---|
| calls a method, by any entrance (`?cmd=` on any path, everything under `/api/`) | `ping`, the framework's mail links (unsubscribe, read receipt), and methods in `sopho_lms_cross_site_methods` |
| signs in (`/api/method/login`, `cmd=login`); refused before the credentials are read | — |
| writes: any method but GET, HEAD and OPTIONS, on any other path | the paths in `sopho_connector_cross_site_paths` |

The answer sets no cookie, or it would sign the visitor out. A request without the header (a machine, an old browser),
of the site's own pages (`same-origin`) or typed in (`none`) passes. A request with a session id in its query or form
is refused too (`owner_policy.refuse_sid_in_query`): it could plant somebody else's session. So `bench browse --user`
does not work on such a site.

**`sopho_lms_cross_site_methods`** is for a method that another site sends the browser to, such as a calendar's OAuth
return. List the name in the URL **and** the name of the method that an override puts behind it. For LMS's Google
Calendar return these are `frappe.integrations.doctype.google_calendar.google_calendar.google_callback` and
`lms.lms.api.google_calendar_callback`; for a method that this app overrides, its `sopho_lms....` name. The check
reports a method that is unreachable for want of the second name. Social sign-ins, the e-mailed sign-in link and LDAP
sign in as whoever the link is for; listing one makes that reachable from any site, and every migrate says so.

**A link in a mail, opened in a web mail**, is a request from another site. For four kinds of links the 403 is a page of
the site that names the action and offers "Continue"; the click then comes from the site itself:

| Link (`CONFIRMABLE_METHODS`) | Method |
|---|---|
| an invitation | `frappe.core.api.user_invitation.accept_invitation` |
| a certificate | `frappe.utils.print_format.download_pdf` |
| a download of personal data | `frappe.utils.file_manager.download_file` |
| a workflow action | `frappe.workflow.doctype.workflow_action.workflow_action.apply_action` |

Not simply allowed, because an invitation signs the visitor in. The page runs nothing, sets no cookie, cannot be
framed or cached, and its link becomes active only after the page was visible and focused for a second, so that
another site cannot put it under a click. This is for a link followed at the top level of the window (GET or HEAD),
and only while no other app's override stands behind the method. Every other method gets the plain 403: most answer
GET, and some change data by themselves.

What stays open: a visitor persuaded to click "Continue"; a link opened from a messenger or a mail program (`none`); a
browser without fetch metadata (Safari before 16.4); scripts of the site itself, which is why
[uploads](#uploads) are limited.

## Rate limits and shared networks

Code: `sopho_lms/ip_limits.py`. LMS limits its busiest methods per IP address (500 calls an hour, for signed-in learners
too), and the framework closes the sign-in to an address after some wrong passwords. A school behind one address would
lock itself out. The file `sopho_ip_limits.json` gives named networks a multiple of the limits:

```json
[{"cidr": "203.0.113.0/24", "multiplier": 20, "note": "School 5, main building"}]
```

- In the bench's `sites/` folder it holds for every site, in a site's own folder for that one. Both are read; the
  largest multiplier counts. Put a school's network into the file of its own site.
- The multiplier is 1 to 100; there is no "no limit". An IPv4 network wider than /16, an IPv6 one wider than /48, and
  an entry with host bits set are left out, logged, and reported after a migrate. A file that is not valid JSON counts
  as empty.
- A change is seen at the next limited call. Write the file atomically (a temporary file, then a rename), and let only
  the operator write it.
- It rests on the [visitor's true address](operations.md#requirements-to-the-host-and-its-operator).

| Limit | For a listed network |
|---|---|
| LMS's catalogue, lesson and media methods, the first password (`lms_compat.RATE_LIMITED`) | multiplied |
| the framework's password reset and e-mailed sign-in link (`FRAPPE_RATE_LIMITED`) | multiplied |
| the sign-in lockout per address (`allow_consecutive_login_attempts` in System Settings) | multiplied; the lockout per user is unchanged |
| sign-up, mails and reports about a job post, LMS's uploads, which are counted per user (`RATE_LIMITED_KEPT`); the framework's comments, contact form, web forms | as upstream has them |

Each overridden method is built from the original, with the same whitelisting, counter and window. One whose shape is
not the expected one is served as upstream serves it, and reported. The password reset is the exception: it stays this
app's own ([below](#the-sign-ins-letters)), limited to `password_reset_limit` of System Settings (3 without one) an hour
per IP address, multiplied for a listed network, and is reported all the same. When many people of one school sign in at
the same moment, the count of failures is approximate. A fault here never fails a sign-in: the address then counts as
not listed, and the fault is logged at most once an hour.

## The sign-in's letters

Code: `sopho_lms/sign_in.py`.

**The password reset.** The letter is prepared and sent by a background job; the request only accepts the address. The
framework's own method runs in the job, and the framework's limit per IP address applies to the request.

- The job runs in the queue `short`, with that queue's time limit.
- The address waits in the site's Redis cache until the job takes it, an hour at most; the job's arguments hold a random
  key (its record names the session's user, as every job's). After that hour, when the cache is cleared meanwhile
  (`clear-cache`, an update, the erasure of a person) or when a worker dies, the letter is lost: the person asks again.
  A job that finds its key gone leaves a line in the app's log (`sopho_lms.log`).
- A new letter replaces the link of an earlier one. Letters may arrive out of order: if a link does not work, ask for a new one.
- The letter is in the language of the request. An address longer than 320 characters counts as empty: the page shows
  the usual message.
- The letter's addresses name the site, never the request's `Host`. When the request came over https
  (`X-Forwarded-Proto`, without it the request's own scheme) and the site configures neither `host_name` nor `hostname`,
  they are https ones.
- When the Redis cache does not answer, the framework's limit, which asks it first, fails the request: the page shows the
  framework's general error (status 500).
- When the queue takes no job (its Redis is down, too many jobs are waiting), the person reads that the letter cannot be
  sent now (status 500). The app's log and the Error Log get the error's class, as far as they can be written.
- A request or a job in `maintenance_mode` sends nothing; the page shows the usual message (with
  `allow_reads_during_maintenance` off, the framework refuses the request itself).

The site needs a running worker of the queue `short` for these letters. `lms_compat.check()` reports a framework whose
method takes other arguments.

**The sign-in by an e-mailed link** (System Settings, `login_with_email_link`) is the company's choice. It is off after the
installation of this app and after the first update that has this setting, unless it is the only way in (below). Switch it on when the company asks, and record that:

```sh
echo '{"on": true}' | bench --site <site> sopho-lms email_link_sign_in --input -
```

A link mailed before the switch was turned off works until its own expiry (`login_with_email_link_expiry`, in minutes).

The setting itself holds the decision. No migrate changes it, and it goes with the site's database into a backup and out
of it. The owner cannot switch it: System Settings are a System Manager's.

Where the link is the only way in (the password sign-in is off, and neither a configured social login nor LDAP is on),
the installation and the update print that it stays on, and later migrates do not try again. The function refuses there too
(`onlyWayIn`): switch the link off once there is another way in.

## What the owner may set

Code: `sopho_lms/owner_policy.py`. A company site's owner holds Moderator, Course Creator and Batch Evaluator, and is
**never a System Manager**. LMS lets these roles write some fields that reach further than their own pages. The server
limits them on every save, whichever way it comes; a System Manager is exempt.

| Field | Rule |
|---|---|
| LMS Settings, `livecode_url` | only a System Manager, and only `https`. The server posts learners' code there, and every learner's page loads a script from it |
| LMS Settings, `show_usd_equivalent` | only a System Manager may turn it on: it asks an outside service for exchange rates |
| LMS Settings, `disable_signup` | only a System Manager may turn it off, that is, open sign-up |
| LMS Badge | about the learner's own LMS activity and given to that learner. Conditions compare fields with plain values, without calls or arithmetic. Checked in the normalised form the framework runs. Switching off and renaming are always allowed |
| LMS Batch, `custom_script`, `custom_component` | stay empty |
| Event: e-mail fields | an address without a display name |

`owner_policy.check()` reports any other field these roles may write that the framework does not sanitize
(`KNOWN_UNSANITIZED`), and an enabled user who holds System Manager together with an owner's role. `stored_problems()`
reports values from before the policy. The version of the rules is `ownerPolicy` in
[`info()`](operations.md#info-the-readiness-card).

## Uploads

The framework limits upload types only when System Settings lists them, and does not sanitize SVG. On a site without a
list anyone signed in could put a page with a script into the public files. After installation and every migrate
(`owner_policy.apply_uploads`):

- HTML, SVG, JS and XML types are taken out of the list, with the types a browser shows as a document
  (`SCRIPTABLE_UPLOADS`);
- an empty list becomes the default: `PNG JPG JPEG GIF WEBP AVIF BMP PDF DOC DOCX ODT XLS XLSX ODS CSV PPT PPTX ODP TXT
  MP4 MOV WEBM OGG OGV MP3 M4A OGA OPUS WEBA WAV ZIP`;
- a list that is exactly an earlier default of this app (`EARLIER_DEFAULT_UPLOADS`) becomes the present one;
- a System Manager's own list of other types stays.

A type that is missing from the list is also dropped from an imported course, without a word. An assignment that asks
for `.xml` is refused. What was uploaded before is [nginx's
part](operations.md#requirements-to-the-host-and-its-operator).

## Closed features

Code: `sopho_lms/closed_features.py`. Closed for everyone, System Managers and Administrator included, because each lets
an outside service read the site or sends its data out. `check()` counts what is open again in `egressProblems`.

**Flow**, the framework's AI assistant:

- Every method of `frappe.flow` that a request names is refused before it runs, under any name: an override's name, a
  document's method, a path with a trailing slash, a method the framework runs on a request's behalf (`RELAYS`:
  `upload_file`'s `method`, a search's `query` and so on). A relay told to run a relay, and a name that is no dotted
  path, are refused too.
- Its doctypes are refused by permission hooks. The framework lets Administrator past those: Administrator can still
  read, save and delete Flow's documents, but every save keeps the switches off.
- Models, providers, agents, public chats, triggers and the sync of knowledge sources are switched off; its scheduled
  jobs are stopped, kept stopped, and cannot be run by hand. `/flow` leads to the desk.
- A System Manager still sees Flow's launcher in the desk. All it calls is refused.
- The framework's own hook `frappe.flow.triggers.dispatch` still runs on every document; without triggers it does
  nothing.
- `RELAYS` is the result of reading the framework's versions 16.62.2 and 16.68, not a proof that there are no others.
  Read it again with every new version.

**The MCP server** (`/api/v2/mcp`), through which an AI app reads and writes the site as the user who connected it:
`enable_mcp` is 0, and the path is refused whatever the setting. LMS's OAuth client for its vendor's gateway, and any
other client that returns to the gateway's host, is deleted after every migrate with its tokens and codes, since LMS
makes it again.

**Trial feedback** to the vendor of the framework: the methods of the framework and LMS that send it are refused. The
first would carry a System Manager's name and address to a sales system, the second mails its support.

## Outgoing calls

Code: `sopho_lms/egress.py`. The site calls no other host by itself. What calls out because the owner or a System
Manager asked for it, or because it is the site's own work, is reviewed and listed; whether the host lets it through
is the operator's decision.

### Switched off

| Call | When upstream makes it | How it is off |
|---|---|---|
| ip-api.com, over plain HTTP, with the visitor's address | every sign-up, and every price shown to somebody without a country | LMS's `get_country_code` is replaced in memory (`egress.no_country_code`). LMS then shows no dollar price and no Indian tax, and a new user has no country |
| falcon.frappe.io, with a learner's code | a programming exercise, while `livecode_url` is empty | the submission is refused until a runner is set |
| falcon.frappe.io, from the browser | the page of a programming exercise, while `livecode_url` is empty; its Run button too | **not reachable for an app.** Set a runner of your own, or do not use programming exercises |
| school.frappe.io, with the answers of the first setup | LMS's setup page | the answers stay on the site |
| api.github.com, releases of all apps | weekly | `disable_system_update_notification` is set |
| the vendor's telemetry (Pulse) | with `pulse_api_key` | `enable_telemetry` is 0; the key is reported |
| Sentry; the vendor's billing, AI gateway and push relay; error reports by mail | with a [key](../README.md#configuration) or an environment variable | reported |
| api.frankfurter.app, exchange rates | every price, with `show_usd_equivalent` | the owner may not turn it on; reported |
| cdn.crowdin.com, a script in the page | the pseudo-language `eo`; a link with `?_lang=eo` is enough | a request in `eo` is answered in the site's language, the language is disabled |
| fonts.googleapis.com, from the server | every certificate in LMS's format | certificates print with `Sopho Certificate`, which names no other host, escapes every value and shows a logo only from the site's own `/files/`; LMS's format is disabled |
| Google Fonts, or a download of Chromium | a request that names a PDF generator or a print font | taken out of the request, except a System Manager's; [Print Settings](operations.md#requirements-to-the-host-and-its-operator) are set to a local generator |
| the vendor's sales system (trial feedback) | a click in LMS's trial panel, and an hourly retry | the methods are refused; the delivery is replaced in memory (`egress.no_trial_feedback`), so that nothing queued earlier is sent either |
| the vendor's support, by the site's mail | a report in LMS's trial panel | the methods are refused |
| AI providers, web search, the MCP gateway | Flow, MCP | [closed](#closed-features) |

The two replacements are made before every request and job, or as soon as the module is loaded. They hold for the whole
process, so for every site it serves. `bench console` and `bench execute` have none.

### Left, because somebody asks for it

| Call | Who turns it on |
|---|---|
| SMTP, IMAP and POP | the site's mail account |
| the connector's endpoints | the connector's work |
| Zoom, Google (OAuth, Calendar, Meet) | the owner, for live classes; Google Settings are a System Manager's |
| Unsplash, from server and browser | the owner, with a key |
| payment gateways | a System Manager |
| webhooks, Slack, SMS, LDAP, connected apps, social sign-ins, geolocation, imports from Google Sheets, Server Scripts | a System Manager |
| an image by its URL, in an upload or a document | a signed-in person; the framework refuses private addresses |
| a letter head or print style that names another host | a System Manager. Any request may name one, a guest's certificate print too, so the check reports them |
| Google Analytics, `head_html`, a theme's font, a print format's font | a Website Manager, a desk user or a System Manager |
| the marketplace and cloud pages, hourly billing questions of LMS | only with `pilot_endpoint` and `pilot_auth_token`, the keys of the bench manager Pilot; reported, not counted by `info()` |
| bench commands (GitHub, PyPI) | the operator |

### The check

`egress.check()` runs after every migrate; `info()` counts it as `egressProblems`, without the two Pilot keys. It
reports a switch that was turned back, a key that turns a call on, a hook that is gone, certificate templates, letter
heads and print styles that name another host, LMS's demo content (it embeds videos, and its people have addresses at a
real mail domain), and an installed app that nobody reviewed.

It also reads the Python sources of the framework, LMS, Payments and Flow's package `flow_harness`: every function
that refers to an HTTP, mail or AI client has to be in `KNOWN_CALL_SITES`, with the number of its references. A few
functions are safe only because of what their callers check; a new caller of one is reported (`CALLERS`).

It is a search of the source, not a proof. It does not see

- a client reached another way: an object handed in, `getattr`, a method of a client object;
- a new caller of another reviewed function;
- what a subprocess fetches (wkhtmltopdf, Chromium, git);
- templates, JSON, CSS and the browser's side; the tables above are the review of those;
- the environment of other processes than its own.

Every test of this app runs under a network guard ([development.md](development.md#tests)).
