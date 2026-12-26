/* SPDX-FileCopyrightText: Frappe Technologies Pvt. Ltd. and contributors
   SPDX-FileCopyrightText: 2026 Egor Surov
   SPDX-License-Identifier: AGPL-3.0-or-later

   Adapted from Frappe LMS (frontend/index.html, its theme bootstrap; branch version-16), which its
   package.json licenses under AGPL-3.0-or-later. Modified in 2026: a file of its own instead of an
   inline script, wrapped in a function, and it works in a browser without matchMedia. See
   THIRD-PARTY-NOTICES.md.

   The LMS SPA's theme on the app's server pages (page_style.py), before the first paint: loaded in
   <head>. Keep the rules in step with LMS's (also src/utils/theme.ts): the user's choice in
   localStorage `themePreference` (light, dark, system), else the older resolved key `theme`, else the
   system's; set as <html data-theme>, which Frappe's website styles and the app's stylesheet both
   follow. Reads only: the SPA owns the keys. */
(function () {
	try {
		var preference = localStorage.getItem("themePreference");
		if (preference !== "light" && preference !== "dark" && preference !== "system") {
			var legacy = localStorage.getItem("theme");
			preference = legacy === "dark" || legacy === "light" ? legacy : "system";
		}
		document.documentElement.setAttribute(
			"data-theme",
			preference === "system"
				? window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches
					? "dark"
					: "light"
				: preference
		);
	} catch (error) {
		/* Private-mode localStorage throws: the light default stays. */
	}
})();
