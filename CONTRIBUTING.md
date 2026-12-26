# Contributing

Bug reports, fixes, translations and documentation are welcome. For a larger change open an issue first, so that we can
agree on the way before you write it. Report a vulnerability privately: [SECURITY.md](SECURITY.md).

## Licence of contributions

Contributions come in under the terms the project goes out under: **AGPL-3.0-or-later and the
[additional permission for tools](docs/integrating-tools.md#copyright-terms-for-a-tool)** under its section 7. You keep
your copyright. By opening a pull request you say that you may give the work under these terms, and that you give it under
both; without the second, one contribution would take the permission away from everybody.

A new source file begins with the two lines `SPDX-FileCopyrightText` (its author) and `SPDX-License-Identifier:
AGPL-3.0-or-later`, in a template as a Jinja comment. Code taken from elsewhere must be compatible with the AGPL version
3: name its origin, holder and licence in the file and in [THIRD-PARTY-NOTICES.md](THIRD-PARTY-NOTICES.md). The
additional permission cannot cover such code.

`sopho_lms/connector.py` and `sopho_lms/hooks.py`, the two sides of the connector interface, carry a third line that
points to the permission: `# Additional permission under AGPL section 7: docs/integrating-tools.md`. Keep it.

## Setting up a bench

You need a bench as [the framework describes it](https://docs.frappe.io/framework/user/en/installation), MariaDB with
`innodb_snapshot_isolation = OFF` ([why](README.md#requirements)) and Redis.

```sh
bench init --frappe-branch version-16 frappe-bench && cd frappe-bench
bench get-app https://github.com/frappe/payments
bench get-app --branch version-16 lms
bench get-app https://github.com/<you>/sopho_lms
bench new-site test.localhost
bench --site test.localhost install-app payments lms sopho_lms
bench --site test.localhost set-config allow_tests true
```

LMS 16.8 needs the Payments app; this app does not.

## Tests

**On a disposable site only: some tests commit and delete data.**

```sh
bench --site test.localhost run-tests --app sopho_lms
```

Without a bench, from the repository's root:

```sh
python3 -m compileall -q sopho_lms
python3 -m unittest sopho_lms.tests.test_hook_paths
uvx ruff@0.17.8 check .
```

CI runs only these and a build of the package. **It has no bench, so it does not run the test suite**: run it yourself
and say in the pull request with which versions of the framework and LMS. More about the tests:
[docs/development.md](docs/development.md#tests).

## Style

English in code, comments, commits and documents. Tabs in Python, JavaScript, CSS and templates; lines of code up to
about 120 columns. Comments say why, not what. The name of a test states the behaviour
(`test_a_disabled_member_is_answered_disabled`). A document changes with the code it describes and says how things are,
not how they came to be. What an operator, an author or a connector notices goes into [CHANGELOG.md](CHANGELOG.md).

## Rules that are easy to break

[CLAUDE.md](CLAUDE.md#rules) has them all; these are the ones that cost most.

- No patches of LMS or the framework, no changes to LMS's schema. What is used of LMS goes through `lms_compat.py`.
- The connector interface takes and returns JSON only. Any change of it raises `INTERFACE_VERSION`.
- "Passed" is never taken back, and a stored result is never edited.
- The learner's `User` row is locked first ([docs/concurrency.md](docs/concurrency.md)). A new write path needs a test
  on MariaDB.
- **A released erase profile never changes**, and its pinned digest in the tests is never updated. A new field with
  personal data is classified; a change of what is erased is a new profile.
- A new guest method, outgoing call, realtime event or log fails a check until a list says why it is there. Write the
  reason; do not silence the check.
- Every test class has `NoNetwork` first among its bases.
