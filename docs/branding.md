# Names and texts

People on a site see the site's own name. The framework and LMS show the name of their project in some places; this app
replaces it there, without patching either. The authors and licences of both are named on `/sopho/source` and in the
[README](../README.md). Code: `sopho_lms/branding.py`.

| Where | Upstream shows | This app shows | How |
|---|---|---|---|
| Footer of the website pages | "Built on Frappe" | "Sopho LMS" | `add_footer`, while `footer_powered` of Website Settings is empty or holds the upstream text. Your own footer stays |
| Sign-in page, headers of mails, LMS's page title, sidebar and app manifest, desk | "Frappe", the default site name | the site's name; "Sopho LMS" while there is none | `apply` (below) |
| Name in an authenticator app | "Frappe Framework" | "Sopho LMS", unless you set `otp_issuer_name` | `apply` |
| Prompt to install LMS as an app | "Install Frappe Learning" | "Install the app" | translations |
| Settings of the code runner | an offer of the vendor's hosted server | that only a System Manager sets it, and that exercises are off while it is empty | translations |
| Course price without the Payments app | a hint to the vendor's marketplace | a hint to ask the administrator | translations |
| Template of a batch mail | signed "Frappe Learning" | signed "Sopho LMS" | translations |
| Mail accounts | "Frappe Mail ..." | "Mail service ..." | translations |
| Sidebar card for guests | "Log in or sign up ..." | "Log in ..." | translations ([why](site-policy.md#what-a-guest-sees)) |

**The site's name.** Set yours as `app_name` in Website Settings, or with
[`set_up_site`](operations.md#set_up_site). `branding.apply` runs after installation and every migrate:

- an empty or upstream name in Website Settings and System Settings becomes "Sopho LMS";
- the name of Website Settings is copied into System Settings, which LMS uses to sign some mails, as long as the name
  there is empty, upstream, "Sopho LMS", or the earlier copy. A different name that a System Manager put there is
  never overwritten.

**Languages.** Everybody chooses a language in their profile. The texts are replaced in English, Russian and Georgian
(`translations/en.csv`, `ru.csv`, `ka.csv`). For any other language the override of LMS's `get_translations` puts the
English replacement in place of a text that is not translated or still names the project; the rest of the language
stays as it is.

**Kept** (`KEPT_TEXTS`, `KEPT_LITERALS`, with the reasons): LMS's setup page, which only a System Manager sees; menus
of the vendor's hosting; LMS's demo course; links to the upstream documentation. Out of reach without a patch: two
texts that LMS shows without translating them (the title of the first-steps panel, "Welcome to Frappe Learning", and
the option "Frappe Mail"), the `generator` tag and a comment in a page's source, and the desk.

**The check.** `branding.check()` runs after every migrate and in the tests. It reports a replaced text that is gone
from LMS, a new text with the project's name, a missing hook or override, a site name that is empty or upstream, and a
translation that brings the name back. It is **not** counted in `info()`: no site is held back by a wording.
