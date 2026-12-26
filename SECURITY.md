# Security

## Reporting a vulnerability

Report it privately through GitHub: on the [Security page](https://github.com/upper-code/sopho_lms/security) of the
repository choose **Report a vulnerability**. Please do not open a public issue.

Say which versions of this app, the framework and LMS you used, what an attacker needs (nothing, a learner's account, a
role) and what they gain, and add the request if you can. Do not send data of real people.

## Supported version

The latest release. Fixes are not carried back to earlier ones.

## What counts

- **Guests:** somebody who is not signed in reads data of people, results, or anything that
  [site-policy.md](docs/site-policy.md#what-a-guest-sees) says is closed.
- **Requests from other sites:** another page makes a visitor's browser call a method, sign somebody in or write, past
  the rules and beyond the exceptions of [site-policy.md](docs/site-policy.md#requests-from-other-sites).
- **Results and certificates:** a learner completes a lesson or gets a certificate without the required pass; a result is
  recorded for another person, changed or removed.
- **Roles:** an author reaches another author's course; the site's owner gets past the limits on what they may set, or
  reaches the server.
- **Erasure and export:** data of an erased person stays where [privacy.md](docs/privacy.md) says it goes; a restricted
  person gets in; an export holds data of somebody else, or passwords and keys.
- **The operator's command:** it runs something else than its listed functions, or shows personal data in an answer or a
  log that should have none.
- **Outgoing calls:** the site calls out in a way that [site-policy.md](docs/site-policy.md#outgoing-calls) does not
  describe, or without the setting or the person it says the call needs.

## What the app relies on

- **The framework and LMS.** Sessions, passwords, permissions and the database layer are the framework's. Report a flaw
  that exists without this app to [them](https://github.com/frappe); report it here as well if this app promises to
  close it.
- **The host.** The proxy sets the visitor's address and passes the `Sec-Fetch-*` headers on, uploaded files are served
  in a sandbox, Redis is not public: [requirements to the host](docs/operations.md#requirements-to-the-host-and-its-operator).
- **System Managers, Administrator and whoever has a shell on the bench** are trusted: they can undo every rule here.
- **Other installed apps** run with all rights in the same process. The checks list them; they do not contain them. A
  connector is trusted to say which person a result belongs to.
- **Checks read source code** and miss some things
  ([which](docs/site-policy.md#what-the-check-does-not-see)). A check that misses a new guest method of an update is worth
  an ordinary issue; the open method itself is worth a private report.

The app has not been audited by a third party. The limits in the README and in the document of each topic are known; a
way to make one of them worse than described is worth a report.
