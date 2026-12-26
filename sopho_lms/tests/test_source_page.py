# SPDX-FileCopyrightText: 2026 Egor Surov
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The page about the app's source (source_page.py), and what the app's removal puts back
(uninstall.py)."""

import json
import pathlib
import re
import tempfile
from contextlib import contextmanager
from unittest.mock import patch

import frappe
from lms.lms.test_helpers import BaseTestUtils

from sopho_lms import __version__, branding, egress, install, lms_compat, page_style, public_access, source_page, uninstall
from sopho_lms.tests.network import NoNetwork
from sopho_lms.tests.test_cross_site import call, drop_session, make_session

HTML = {"Accept": "text/html"}
COMMIT = "0123456789abcdef0123456789abcdef01234567"
# The HEAD of a checkout made for a test.
HEAD = "89abcdef0123456789abcdef0123456789abcdef"


class TestSourcePage(NoNetwork, BaseTestUtils):
	def test_a_guest_and_a_user_read_what_runs_here(self):
		sid = make_session()
		try:
			pages = [call("GET", source_page.PAGE, None, headers=HTML), call("GET", source_page.PAGE, None, sid=sid, headers=HTML)]
		finally:
			drop_session(sid)
		for page in pages:
			self.assertEqual(page["status"], 200, page["body"][:300])
			main = re.search(r"<main.*?</main>", page["body"], re.S).group(0)
			for text in (branding.BRAND, __version__, "GNU Affero General Public License", "without any warranty", source_page.NOTICES, "Frappe LMS",
				"Frappe Technologies Pvt. Ltd.", "https://github.com/frappe/lms", f'href="{source_page.source_url()}"'):
				self.assertIn(text, main)
			for text in (frappe.local.site, frappe.utils.get_bench_path(), "Administrator", "/home/"):
				self.assertNotIn(text, main)
			# The exact versions the app is built on, their links included: signed-in users only.
			for package in source_page.UPSTREAM:
				self.assertEqual(lms_compat.installed_version(package) in main, page is pages[1], package)
			self.assertEqual("/tree/v" in main, page is pages[1])
			# The framework's own data in the page's scripts.
			boot = json.loads(re.search(r"frappe\.boot = (\{.*\})", page["body"]).group(1))
			self.assertEqual(set(boot), {"lang", "sysdefaults", "time_zone", "assets_json"})

	def test_the_app_s_rules_let_the_page_through(self):
		self.assertTrue(page_style.is_page_path(source_page.PAGE))
		self.assertFalse(public_access.row_closed_to_guests({"item_type": "Route", "to": source_page.PAGE}))
		self.assertEqual(public_access._navigation_problems(), [])
		self.assertEqual(branding.check(), [])
		self.assertFalse([problem for problem in source_page.check() if "plain https address" in problem])

	def test_every_page_leads_to_it(self):
		link = f'href="{source_page.PAGE}"'
		for path in ("/sopho/privacy", "/login"):
			self.assertIn(link, call("GET", path, None, headers=HTML)["body"], path)
		rows = [row for row in frappe.get_single("LMS Settings").sidebar_items if row.item_type == "Route"]
		self.assertEqual([row.route for row in rows if row.route == source_page.PAGE], [source_page.PAGE])
		self.assertIn(source_page.PAGE, [link["route"] for link in install.SIDEBAR_LINKS])

	def test_the_sidebar_s_link_comes_also_past_settings_lms_refuses(self):
		def rows():
			return frappe.get_all("LMS Sidebar Item", filters={"parenttype": "LMS Settings", "route": source_page.PAGE}, fields=["title", "idx"])

		before = rows()
		uninstall.remove_sidebar_links()
		self.assertEqual(rows(), [])
		with patch("lms.lms.doctype.lms_settings.lms_settings.LMSSettings.validate", side_effect=frappe.ValidationError):
			install.add_sidebar_link(source_page.PAGE)
			install.add_sidebar_link(source_page.PAGE)
		self.assertEqual([row.title for row in rows()], [row.title for row in before])

	def test_the_footer_keeps_the_company_s_links(self):
		own = frappe._dict(label="Imprint", url="/imprint")
		items = [own]
		context = frappe._dict(footer_items=items, footer_powered="The company")
		source_page.add_footer_link(context)
		source_page.add_footer_link(context)
		self.assertEqual([item["url"] for item in context.footer_items], ["/imprint", source_page.PAGE])
		self.assertEqual((items, context.footer_powered), ([own], "The company"))
		source_page.add_footer_link(None)

	def test_the_address_is_the_revision_s_or_the_configured_one(self):
		default = source_page.REPOSITORY_URL
		for commit, wanted in ((COMMIT, f"{default}/tree/{COMMIT}"), (None, default)):
			with patch.object(source_page, "revision", return_value=commit), patch.object(source_page, "is_foreign_checkout", return_value=False):
				self.assertEqual(source_page.source_url(), wanted)
				page = self.page()
			self.assertIn(f'data-sopho="source-link" href="{wanted}"', page)
			# The repository beside a revision's own address, once when there is none.
			self.assertEqual(page.count('data-sopho="repository"'), 1 if commit else 0)
			# Without a revision the link is the project's, and says so.
			self.assertEqual("Source code of this version" in page, bool(commit))
			self.assertEqual('data-sopho="revision-unknown"' in page and "The project's repository</a>" in page, not commit)
		own = "https://code.example.com/fork/tree/v2?a=1&b=2"
		with self.conf(own):
			self.assertEqual((source_page.source_url(), source_page.check()), (own, []))
			with patch.object(source_page, "revision", return_value=None), patch.object(source_page, "is_foreign_checkout", return_value=True):
				self.assertEqual(source_page.check(), [])
				page = self.page()
			self.assertIn('href="https://code.example.com/fork/tree/v2?a=1&amp;b=2"', page)
			self.assertIn("Source code of this version", page)
			self.assertNotIn('data-sopho="revision-unknown"', page)
		for wrong in ("http://code.example.com", "javascript:alert(1)", "https://", "//code.example.com", "https://a b.example",
			'https://x.example/"><script>', "https://user:secret@x.example/", "https://x.example:port/", "", 3, ["https://x.example"]):
			with self.conf(wrong):
				self.assertIsNone(source_page.source_url(), wrong)
				self.assertEqual(len(source_page.check()), 1)
		# No address is claimed for a modified version that names its source wrongly.
		with self.conf("http://code.example.com"):
			page = self.page()
		self.assertIn('data-sopho="no-source"', page)
		self.assertNotIn(default, page)
		self.assertNotIn("code.example.com", page)

	@contextmanager
	def installed(self, written=None, remote=None):
		"""The app installed in a folder of its own: written -- what revision.txt holds beside the
		unfilled placeholder; remote -- where the git checkout around it was cloned from (HEAD: HEAD)."""
		with tempfile.TemporaryDirectory() as folder:
			root = pathlib.Path(folder)
			package = root / "package"
			package.mkdir()
			(package / "revision.txt").write_text((written or "$Format:%H$") + "\n")
			if remote:
				(root / ".git").mkdir()
				(root / ".git" / "HEAD").write_text(HEAD + "\n")
				(root / ".git" / "config").write_text(f'[remote "origin"]\n\turl = {remote}\n')
			with patch.object(source_page, "_PACKAGE", package):
				self.forget()
				try:
					yield
				finally:
					self.forget()

	def forget(self):
		source_page.revision.cache_clear()
		source_page.is_foreign_checkout.cache_clear()

	def test_the_page_claims_only_a_revision_the_repository_can_have(self):
		own, fork = source_page.REPOSITORY_URL, "https://code.example.com/fork.git"
		# revision.txt, the remote -> the revision shown, whether it is linked, what check() says.
		for state, written, remote, shown, exact, said in (
			("an archive", COMMIT, None, COMMIT, True, 0),
			("an archive kept in one's own repository", COMMIT, fork, COMMIT, True, 0),
			("the project's checkout", None, own, HEAD, True, 0),
			("another repository's checkout", None, fork, HEAD, False, 1),
			("unknown", None, None, None, False, 1),
		):
			with self.subTest(state), self.installed(written, remote):
				wanted = f"{own}/tree/{shown}" if exact else own
				self.assertEqual((source_page.revision(), source_page.source_url()), (shown, wanted))
				problems = source_page.check()
				self.assertEqual(len(problems), said, problems)
				page = self.page()
				self.assertIn(f'data-sopho="source-link" href="{wanted}"', page)
				self.assertEqual("Source code of this version" in page, exact)
				self.assertEqual('data-sopho="revision-unknown"' in page, not exact)
				self.assertEqual("may not hold the exact source" in page, not exact)
				self.assertEqual(page.count('data-sopho="repository"'), 1 if exact else 0)
				self.assertEqual(f"{own}/tree/" in page, exact)
				for text in ("code.example.com", "fork"):
					self.assertNotIn(text, page + "".join(problems))
				# The site's own address for its source is taken as it is.
				with self.conf("https://code.example.org/ours"):
					self.assertEqual((source_page.source_url(), source_page.check()), ("https://code.example.org/ours", []))
					page = self.page()
				self.assertIn("Source code of this version", page)
				self.assertNotIn('data-sopho="revision-unknown"', page)

	def test_the_checkout_is_read_once_per_process(self):
		with self.installed(remote="https://code.example.com/fork.git"):
			with patch.object(source_page, "is_checkout_of_the_repository", return_value=False) as read:
				self.assertEqual((source_page.source_url(), source_page.source_url()), (source_page.REPOSITORY_URL,) * 2)
				source_page.check()
			read.assert_called_once()

	def test_a_checkout_s_remote_is_read_and_never_given_away(self):
		own = source_page.REPOSITORY_URL
		path = own.removeprefix("https://github.com/")
		with tempfile.TemporaryDirectory() as folder:
			root = pathlib.Path(folder)
			self.assertIsNone(source_page.is_checkout_of_the_repository(root))
			(root / ".git").mkdir()
			self.assertIs(source_page.is_checkout_of_the_repository(root), False)

			def cloned(url, remote="origin"):
				(root / ".git" / "config").write_text(
					f'[core]\n\tbare = false\n[remote "{remote}"]\n\turl = {url}\n\tfetch = +refs/heads/*:refs/remotes/{remote}/*\n[branch "main"]\n\tremote = {remote}\n'
				)
				return source_page.is_checkout_of_the_repository(root)

			for url in (own, f"{own}.git", f"{own}/", f"{own}.git/", f"git@github.com:{path}.git", f"ssh://git@github.com/{path}",
				f"ssh://git@github.com:22/{path}.git", f"https://someone:secret@github.com/{path}.git", own.upper()):
				self.assertIs(cloned(url), True, url)
				# bench get-app names the remote so.
				self.assertIs(cloned(url, "upstream"), True, url)
			for url in (f"{own}-fork", f"https://github.com/someone/{path.split('/')[1]}", f"https://code.example.com/{path}", f"/srv/{path}", "", f"github.com/{path}", f"./github.com/{path}",
				f"https://code.example.com/github.com/{path}", "https://someone:secret@code.example.com/x.git"):
				self.assertIs(cloned(url), False, url)
			self.assertIs(cloned(own, "backup"), False)
			cloned("https://someone:secret@code.example.com/x.git")
			(root / ".git" / "HEAD").write_text(COMMIT + "\n")
			with patch.object(source_page, "_PACKAGE", root / "package"):
				self.forget()
				try:
					problems = source_page.check()
				finally:
					self.forget()
			self.assertEqual(len(problems), 1)
			for text in ("secret", "someone", "code.example.com"):
				self.assertNotIn(text, problems[0])
			(root / ".git" / "config").write_bytes(b"\xff\xfe")
			self.assertIs(source_page.is_checkout_of_the_repository(root), False)

	def conf(self, value):
		return patch.object(frappe.local, "conf", frappe._dict({**frappe.local.conf, source_page.SOURCE_URL_CONFIG: value}))

	def page(self) -> str:
		"""The page rendered in this process, with the test's config."""
		from frappe.utils import set_request
		from frappe.website.serve import get_response

		before = getattr(frappe.local, "request", None)
		try:
			set_request(method="GET", path=source_page.PAGE)
			return get_response().get_data(as_text=True)
		finally:
			frappe.local.request = before

	def test_the_revision_of_an_archive_or_of_a_checkout(self):
		written = (pathlib.Path(source_page.__file__).parent / "revision.txt").read_text(encoding="utf-8").strip()
		self.assertTrue(written == "$Format:%H$" or source_page._COMMIT.fullmatch(written))
		with tempfile.TemporaryDirectory() as folder:
			root = pathlib.Path(folder)
			package = root / "package"
			package.mkdir()
			revision = source_page.revision.__wrapped__
			with patch.object(source_page, "_PACKAGE", package):
				self.assertIsNone(revision())
				git = root / ".git"
				(git / "refs" / "heads").mkdir(parents=True)
				(git / "HEAD").write_text("ref: refs/heads/main\n")
				self.assertIsNone(revision())
				(git / "packed-refs").write_text(f"# pack-refs\n{COMMIT[::-1]} refs/heads/mainline\n{COMMIT} refs/heads/main\n")
				self.assertEqual(revision(), COMMIT)
				(git / "refs" / "heads" / "main").write_text("a" * 40 + "\n")
				self.assertEqual(revision(), "a" * 40)
				(git / "HEAD").write_text("b" * 40 + "\n")
				self.assertEqual(revision(), "b" * 40)
				(git / "HEAD").write_text("ref: refs/../../secret\n")
				self.assertIsNone(revision())
				# An archive's own word first; a file git did not fill says nothing.
				(package / "revision.txt").write_text("$Format:%H$\n")
				self.assertIsNone(revision())
				(package / "revision.txt").write_text(COMMIT + "\n")
				self.assertEqual(revision(), COMMIT)
			# A linked worktree.
			tree, own = root / "tree", git / "worktrees" / "tree"
			tree.mkdir()
			own.mkdir(parents=True)
			(tree / ".git").write_text(f"gitdir: {own}\n")
			(own / "commondir").write_text("../..\n")
			(own / "HEAD").write_text("ref: refs/heads/main\n")
			self.assertEqual(source_page.checkout_revision(tree), "a" * 40)


class TestUninstall(NoNetwork, BaseTestUtils):
	def tearDown(self):
		super().tearDown()
		for doctype in ("Print Format", egress.CERTIFICATE_DOCTYPE, "LMS Settings"):
			frappe.clear_cache(doctype=doctype)

	def default(self):
		return frappe.db.get_value("Property Setter", egress._default_certificate_setter(), "value")

	def test_lms_s_certificate_and_sidebar_are_put_back(self):
		key = frappe.generate_hash(length=6)
		member = self._create_user(f"sopho-un-{key}@example.com", "U", "T", ["LMS Student"]).name
		author = self._create_user(f"sopho-un-author-{key}@example.com", "A", "T", ["Course Creator"]).name
		course = self._create_course(f"Sopho un {key}", instructor=author).name
		self._create_enrollment(member, course)
		certificate = self._create_certificate(course, member).name
		frappe.db.set_value("LMS Certificate", certificate, "template", egress.CERTIFICATE_FORMAT)
		self.assertEqual(self.default(), egress.CERTIFICATE_FORMAT)
		others = [row.name for row in frappe.get_single("LMS Settings").sidebar_items if row.item_type != "Route"]
		# A dry run of the removal: the app is still there.
		with patch.object(frappe.db, "commit") as commit:
			uninstall.before_uninstall()
			uninstall.after_uninstall()
			commit.assert_not_called()
			# A forced removal from a site without the app.
			with patch.object(frappe, "get_installed_apps", return_value=["frappe", "lms"]):
				uninstall.before_uninstall()
				uninstall.after_uninstall()
				commit.assert_not_called()
		uninstall.before_uninstall()
		self.assertEqual(self.default(), egress.CERTIFICATE_FORMAT)
		for _run in range(2):
			with patch.object(frappe.db, "commit") as commit, patch.object(frappe, "get_installed_apps", return_value=["frappe", "lms"]):
				uninstall.after_uninstall()
				commit.assert_called_once()
			self.assertEqual(self.default(), egress.LMS_CERTIFICATE_FORMAT)
			self.assertEqual(frappe.db.get_value("Print Format", egress.LMS_CERTIFICATE_FORMAT, "disabled"), 0)
			self.assertEqual(frappe.db.get_value("LMS Certificate", certificate, "template"), egress.LMS_CERTIFICATE_FORMAT)
			rows = frappe.get_doc("LMS Settings").sidebar_items
			self.assertEqual([row.name for row in rows if row.item_type != "Route"], others)
			self.assertFalse({link["route"] for link in install.SIDEBAR_LINKS} & {row.route for row in rows})

	def test_a_format_a_system_manager_chose_stays(self):
		frappe.db.set_value("Property Setter", egress._default_certificate_setter(), "value", "Standard")
		uninstall.restore_certificate()
		self.assertEqual(self.default(), "Standard")
