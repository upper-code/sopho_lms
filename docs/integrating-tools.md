# Integrating an external tool with Sopho LMS

A **tool** here is a separately developed app installed on the same site as `sopho_lms` (the other documents call it a
**connector**, and "the tool" the external service behind it), which places material of an external service in
lessons, opens it for the right people and sends their results back. The interface between the two is
[`connector-interface.md`](connector-interface.md): the functions of `sopho_lms.connector`, two hooks and four site
config keys, with the exact parameters, answers and locks. This page summarises it and states the rules; where they
differ on a detail of the interface, that document holds.

## Finding the interface and its version

- This app's hook `lms_tool_connector` names the module whose functions a tool calls. A tool reads the hook with the
  framework's `get_hooks` and never names the module in its own code. It declares no such hook itself.
- A tool declares the interface version it was written for in its hook `lms_tool_interface` (a string, now `"3"`).
- Before it serves anything, a tool checks `interface_version()` and compares `interface_functions()` — every
  function with its parameters and defaults — with the calls it makes. Arguments are passed by keyword.
- This app checks the installed tools after every migrate (`connector.check_connectors`) and reports a mismatch. A
  site takes one tool: the site config keys are one set.

## Calls and answers

- **JSON both ways:** strings, numbers, booleans, `null`, lists and objects; timestamps are ISO 8601 strings in UTC
  with a `Z`. No documents, no framework types, no shared exception classes. A tool that makes each call through a
  JSON round trip finds a value that breaks this in its own tests.
- **A refusal is an answer** (`{"status": "<reason>"}`), not an exception. An exception is a fault: roll the request
  back.
- The functions run in the caller's transaction and do not commit: the tool commits or rolls back.
- **Lost transaction:** any function may answer `{"status": "transaction_lost"}` — the database rolled the whole
  transaction back (this app has already done the rollback), and the tool's own writes in it are gone too. Look for
  this marker before reading any other answer; write nothing more in that request — a write would land in a new
  transaction; roll back and retry the whole request, or answer 5xx so that the caller sends it again.
- **The LMS decides** who may open a placement and in which role, whether a result passes and whether a lesson is
  complete. A tool passes none of these in, and asks again every time it grants access: `launch_context` for opening a
  placement, `lesson_context` for choosing material, `reissue_context` for a reissue (its `next_issue` is kept and
  passed to `create_placement`).
- **People:** `user` and `member` are `User.name`, personal data. The id of a person to give to an external service is
  the site's pseudonymous subject (`subject_for`, `subject_user`). A tool keeps personal data only where it must,
  declares the rows that hold it in its own `user_data_fields` (the site's export and erasure read them), follows a
  rename of a user through `doc_events` on `User` — the framework's doctype — and drops whatever else it keeps of the
  person in `User.on_trash`.

## Site config keys a tool writes

This app never calls a tool. What it needs from one is data in the site config, which the tool writes on its install
and on every migrate and removes on uninstall (for a tool outside the framework's process, the operator sets it):

| Key | Value | Used for |
|---|---|---|
| `sopho_connector_launch_url` | a URL template with `{placement}` | the button that opens a placement, on its page |
| `sopho_connector_choose_material_url` | a URL template with `{lesson}` | the "Choose Sopho material" button of a lesson, on the course page for its authors |
| `sopho_connector_reissue_url` | a URL template with `{placement}` | the "Reissue" button of an exam, on the course page (with the site flag `sopho_reissue`) |
| `sopho_connector_cross_site_paths` | a list of the tool's paths | the paths another site posts to by design |

**How this app reads them.** The URL templates are read when a page is rendered: the placeholder is replaced by the
URL-quoted name, and the result must be a site-relative path (one leading `/`, no backslash) or an `https://` URL with
a host, without spaces or control characters. Without a usable URL the launch and "Choose Sopho material" buttons are
disabled and there is no "Reissue" button; a set value that gives an unusable URL is logged. A template without its
placeholder gives every item the same URL (reported by `check_connectors`).

The paths matter for a request a browser sends from another page than the site's own (`Sec-Fetch-Site` `cross-site`
or `same-site`): any method but GET, HEAD and OPTIONS is refused unless the request's path is listed. A listed path is
exact and site-relative, without a query, and not `/`, `/api` or under `/api/`. Listing a path lets no method call
through.

A URL carries no user. The tool binds the request to the session's user itself, asks this app for the role
(`lesson_context`, `launch_context`), and creates no state on a cross-site GET.

## What a tool must not do

- Import the LMS (`lms`) or this app, or name their code by a dotted path. The one module of this app it loads is the
  one the hook names, and it calls only the functions the interface lists — no other function, method URL or class.
- Read or write the LMS's doctypes and tables, or this app's.
- Patch either: no overrides of their endpoints or doctype classes, no document events on their doctypes, no custom
  fields or property changes on them, no replacing of functions in memory.
- Copy code of this app.

## Copyright terms for a tool

In the view of the copyright holder of `sopho_lms`, Egor Surov, a project that integrates with Sopho LMS only through
this interface, following the rules of this document, does not thereby become a work based on `sopho_lms`, and is not by
that alone subject to the copyleft of `sopho_lms`. Whether that is so is for the law to decide, not for a document. The
permission below does not depend on it.

**Additional permission under section 7 of the GNU Affero General Public License version 3.** The copyright holder of
`sopho_lms`, Egor Surov, additionally permits you to combine a separately developed tool that uses only this interface with
`sopho_lms`, to run them together, and to convey the combination, with the tool under terms of your choice: the terms of
the AGPL-3.0 need not apply to the tool because of that combination. The limits of this permission:

- it covers only interaction through the documented interface ([`connector-interface.md`](connector-interface.md): the
  functions of `sopho_lms.connector` and the hooks and site config keys it lists), by a tool that keeps the rules of
  this document;
- it gives no right to copy code of `sopho_lms`, and does not cover a tool that contains such code;
- it changes nothing for `sopho_lms` itself: the app and every modification of it stay under the AGPL-3.0, section 13
  included;
- it covers only the rights of the copyright holder of `sopho_lms`, and does not extend to code of the LMS, of the
  framework or of anyone else, nor to the parts of this app that are adapted from other projects
  ([THIRD-PARTY-NOTICES.md](../THIRD-PARTY-NOTICES.md)).

Contributors give the same permission for their code ([CONTRIBUTING.md](../CONTRIBUTING.md#licence-of-contributions)).

As section 7 of the AGPL-3.0 provides, a person who conveys a copy of `sopho_lms` may remove this additional
permission from that copy.
