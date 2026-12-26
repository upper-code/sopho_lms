# Licence and third-party notices

## This app

Sopho LMS (`sopho_lms`), Copyright (c) 2026 Egor Surov, is free software: you can redistribute it and modify it under
the terms of the GNU Affero General Public License as published by the Free Software Foundation, either version 3 or (at
your option) any later version. It is distributed without any warranty. The text is in [LICENSE](LICENSE).

Source files name the holder and the licence in their first lines. **The files that cannot hold a comment (JSON, CSV and
other data) and those without such lines are under the same copyright and licence**, but for what is named below.

**Additional permission under section 7.** The copyright holder permits you to combine a separately developed tool with
this app through the documented connector interface, to run them together and to convey the combination, with the tool
under terms of your choice. The exact text and its limits are in
[docs/integrating-tools.md](docs/integrating-tools.md#copyright-terms-for-a-tool). It covers the app's own code only, not
what is adapted from other projects below, nor LMS or the framework themselves.

## Adapted from other projects

All files below were modified in 2026.

### Frappe LMS

[Frappe LMS](https://github.com/frappe/lms), branch `version-16`, by Frappe Technologies Pvt. Ltd. and contributors. Its
`license.txt` is the GNU Affero General Public License, version 3, and its `package.json` states `AGPL-3.0-or-later`; the
files it is adapted from carry no notice of their own there.

| File here | Adapted from | What was changed |
|---|---|---|
| `sopho_lms/public/js/sopho_theme.js` | the theme script in `frontend/index.html` | a file of its own, wrapped in a function; works without `matchMedia` |
| `sopho_lms/sopho_lms/print_format/sopho_certificate/sopho_certificate.json` | `lms/lms/print_format/certificate/certificate.json` | nothing from another host, every value escaped, certificates of batches, classes instead of inline styles |
| `sopho_lms/tests/test_concurrency.py`, how the races run their threads | `lms/tests/test_locked_reads.py` | an order of the locks, an answer per thread, this app's calls |

### Frappe Pilot

[Frappe Pilot](https://github.com/frappe/pilot), branch `develop`, by Frappe Technologies Pvt. Ltd. and contributors. Its
`license.txt` is the GNU Affero General Public License, version 3, and no "or later" statement comes with it: **the one
file below is under version 3 only** (`AGPL-3.0-only`), unlike the rest of this app.

| File here | Adapted from | What was changed |
|---|---|---|
| `sopho_lms/tests/test_hook_paths.py`, how a hook path is read | `pilot/core/app/validator/hooks.py` | files read without a bench, definitions kept so that a class's method is checked, a module named without a function refused, tests of its own |

## Quoted from the framework and LMS

- `sopho_lms/translations/*.csv` and the tables of `sopho_lms/branding.py` and `sopho_lms/public_access.py` hold texts of
  LMS and the framework as keys, because a translation is found by the original text. Some replacements repeat most of
  the original.
- The review tables (`lms_compat.py`, `egress.py`, `public_access.py`, `privacy.py`, `site_operations.py` and others) name
  functions, doctypes, fields, routes and files of both. Tests quote a few lines of their code to compare with.

The pages under `/sopho/` are made to look like LMS, whose interface is built with
[frappe-ui](https://github.com/frappe/frappe-ui) (MIT). The stylesheet is this app's own; no code, font, icon or image of
frappe-ui is included.

## Needed, not included

Nothing of these is in this repository or its packages. They are installed separately, under their own licences.

| Project | Licence | Holder |
|---|---|---|
| [Frappe Framework](https://github.com/frappe/frappe) 16 | MIT | Frappe Technologies Pvt. Ltd. |
| [Frappe LMS](https://github.com/frappe/lms) 16 | AGPL-3.0-or-later | Frappe Technologies Pvt. Ltd. and contributors |
| [Payments](https://github.com/frappe/payments), which LMS 16.8 installs; this app does not need it | MIT | Frappe Technologies Pvt. Ltd. |

This is an independent project, not affiliated with or endorsed by Frappe Technologies; Frappe is a trademark of its owner.
