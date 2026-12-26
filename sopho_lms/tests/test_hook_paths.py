# SPDX-FileCopyrightText: Frappe Technologies Pvt. Ltd. and contributors
# SPDX-FileCopyrightText: 2026 Egor Surov
# SPDX-License-Identifier: AGPL-3.0-only
#
# How a hook path is read (the module file its parts name, the top-level names of a module) is adapted
# from Frappe Pilot (pilot/core/app/validator/hooks.py, branch develop; AGPL-3.0, so this file is under
# version 3 only). Modified in 2026: files read without a bench, definitions kept so that a class's
# method is checked, a module named without a function refused, tests of its own. See
# THIRD-PARTY-NOTICES.md.

"""Every dotted path of this app in hooks.py resolves the way the installer of a bench manager (Frappe's
Pilot) resolves it before it installs or updates the app -- without a bench: the files are read, not
imported, and Frappe is not needed (`python3 -m unittest sopho_lms.tests.test_hook_paths` from the
repository's root).

Pilot's hooks check walks a path's parts as folders first: a folder of the name is entered even when a
module file of the same name sits beside it, and a folder without __init__.py ends the walk with "no
module". Python's import prefers that module file, so the app's other tests never see it: the module
`public.py` beside the asset folder `public/` was refused this way (now `public_access.py`). The
named function (or class, and a class's method; a Jinja hook may name a whole module) must be in the
module -- read from its AST, with Pilot's reading of a module's top-level names (also inside `if` and
`try`). Paths built at import (ip_limits' overrides, the redirects) are not in hooks.py's text, and
Pilot does not see them either.
"""

from __future__ import annotations

import ast
import tempfile
import unittest
from pathlib import Path

try:
	from sopho_lms.tests.network import NoNetwork

	GUARD = True
except ImportError:  # no bench: Frappe is not installed, and nothing here calls out
	GUARD = False

	class NoNetwork:
		pass


def _under_guard() -> bool:
	"""Whether the network guard can run: it reads its hosts from the site's config, so Frappe without
	a site (this module run alone) has none -- decided when the tests run, not at import."""
	if not GUARD:
		return False
	import frappe

	return bool(getattr(frappe.local, "site", None))


PACKAGE = Path(__file__).resolve().parent.parent
APP = PACKAGE.name
# Hooks whose path may name a whole module (Frappe's Jinja hooks register every function in it; the
# connector interface's module, which a connector calls functions of).
MODULE_HOOKS = frozenset({"jinja", "lms_tool_connector"})


def _of_app(value: str, app: str = APP) -> bool:
	"""Whether a string looks like a path of this app: one of its colon-separated parts (Pilot reads a
	Jinja-style "alias:path" after the last colon) starts as one, past leading spaces and dots -- so a
	path with a trailing colon, a leading dot or a leading space is read (and refused by path_error), not
	passed over; whether it is well formed and resolves is path_error's."""
	return any(part.lstrip(" \t.").startswith(f"{app}.") for part in value.split(":"))


def _statements(body: list[ast.stmt]) -> list[ast.stmt]:
	"""hooks.py's statements, those inside `if` and `try` too (not the `if` or `try` itself)."""
	found = []
	for node in body:
		if isinstance(node, ast.If):
			found += _statements(node.body + node.orelse)
		elif isinstance(node, ast.Try):
			found += _statements(node.body + node.orelse + node.finalbody + [s for h in node.handlers for s in h.body])
		else:
			found.append(node)
	return found


def _written_name(statement: ast.stmt) -> str | None:
	"""The name a statement writes: `x = ...`, `x[...] = ...`, `x += ...`, `x.update(...)`."""
	targets = []
	if isinstance(statement, ast.Assign):
		targets = statement.targets
	elif isinstance(statement, (ast.AugAssign, ast.AnnAssign)):
		targets = [statement.target]
	elif isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Call):
		targets = [statement.value.func.value] if isinstance(statement.value.func, ast.Attribute) else []
	for target in targets:
		while isinstance(target, (ast.Subscript, ast.Attribute)):
			target = target.value
		if isinstance(target, ast.Name):
			return target.id
	return None


def hook_paths(source: str) -> list[tuple[str, int, tuple[str, ...]]]:
	"""Every string of hooks.py that starts as a path of this app, with its line and the hooks it is
	written to: in assignments, lists, tuples, sets, dictionaries (keys and values, nested: doc_events,
	scheduler_events, override_whitelisted_methods...), an `update(...)` call or a subscript
	assignment alike, inside `if` and `try` too. A constant (`_SAVE_PROGRESS = "..."`) is written to
	the hooks that use it (and to its own name, but for a private one: Frappe reads no `_` name as a
	hook); a fragment of an f-string is no path, an f-string without a substitution is read as a
	plain string."""
	statements = [(statement, _written_name(statement)) for statement in _statements(ast.parse(source).body)]
	used_by: dict[str, set[str]] = {}
	for statement, name in statements:
		for node in ast.walk(statement):
			if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) and name and node.id != name:
				used_by.setdefault(node.id, set()).add(name)
	found = []
	for statement, name in statements:
		written = (used_by.get(name, set()) | {name}) if name else set()
		hooks = tuple(sorted({hook for hook in written if not hook.startswith("_")} or written))
		fragments = {
			id(part)
			for node in ast.walk(statement)
			if isinstance(node, ast.JoinedStr) and not all(isinstance(part, ast.Constant) for part in node.values)
			for part in node.values
		}
		found += [
			(node, hooks)
			for node in ast.walk(statement)
			if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in fragments and _of_app(node.value)
		]
	found.sort(key=lambda item: (item[0].lineno, item[0].col_offset))
	return [(node.value, node.lineno, hooks) for node, hooks in found]


def find_module(package: Path, parts: list[str]) -> tuple[Path | None, list[str]]:
	"""Pilot's `_find_module`: the module file a path's parts name (None: "no module") and the
	attributes after it. A folder of the name is entered before a module file of it is looked at."""
	current = package
	for index, part in enumerate(parts):
		if (current / part).is_dir():
			current = current / part
		elif (current / f"{part}.py").is_file():
			return current / f"{part}.py", parts[index + 1 :]
		else:
			return _package_init(current), parts[index:]
	return _package_init(current), []


def _package_init(package: Path) -> Path | None:
	init = package / "__init__.py"
	return init if init.is_file() else None


def _reachable(body: list[ast.stmt]) -> list[ast.stmt]:
	"""Pilot's `reachable_statements`: a module's statements, those inside `if` and `try` too."""
	found = []
	for node in body:
		found.append(node)
		if isinstance(node, ast.If):
			found += _reachable(node.body + node.orelse)
		elif isinstance(node, ast.Try):
			found += _reachable(node.body + node.orelse + node.finalbody + [s for h in node.handlers for s in h.body])
	return found


def _names(body: list[ast.stmt]) -> dict[str, ast.AST | None]:
	"""The names a module (or a class body) defines -> their definition (None: an import or a
	plain assignment), as Pilot reads a module's top-level symbols; "*" for a wildcard import."""
	names: dict[str, ast.AST | None] = {}
	for node in _reachable(body):
		if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
			names[node.name] = node
		elif isinstance(node, (ast.Import, ast.ImportFrom)):
			for alias in node.names:
				names[alias.asname or alias.name.split(".", 1)[0]] = None
		elif isinstance(node, ast.Assign):
			names.update({target.id: None for target in node.targets if isinstance(target, ast.Name)})
		elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
			names[node.target.id] = None
	return names


def path_error(package: Path, dotted: str, hooks: tuple[str, ...] = ()) -> str | None:
	"""What is wrong with a dotted path of the package's app, or None: Pilot's verdict ("no module",
	"has no"), and further than Pilot reads -- a path naming a module and no function in it, and a
	class's method that is not in the class, and a part that is no Python name (a space, an empty part)."""
	if dotted.count(":") > 1:
		return f"'{dotted}' has more than one alias"
	app, *parts = dotted.rsplit(":", 1)[-1].split(".")
	if app != package.name:
		if _of_app(dotted, package.name):
			return f"'{dotted}' is not a dotted path of Python names"  # a trailing colon, a leading dot or space
		return f"not a path of {package.name}"
	if not parts or not all(part.isidentifier() for part in parts):
		return f"'{dotted}' is not a dotted path of Python names"
	module, attributes = find_module(package, parts)
	if module is None:
		return f"no module '{dotted}'"
	module_named = not attributes
	if module_named and not (hooks and set(hooks) <= MODULE_HOOKS):
		return f"'{dotted}' names a module, not a function in it"
	try:
		names = _names(ast.parse(module.read_text(encoding="utf-8"), filename=str(module)).body)
	except SyntaxError as error:
		return f"cannot parse '{module.name}': line {error.lineno}: {error.msg}"
	if module_named:
		return None  # a Jinja hook's module: Frappe registers its functions
	if "*" in names:
		return None  # a wildcard import: Pilot accepts whatever follows
	label = module.parent.name if module.stem == "__init__" else module.stem
	if attributes[0] not in names:
		return f"'{label}' has no '{attributes[0]}'"
	definition = names[attributes[0]]
	if len(attributes) > 1:
		if not isinstance(definition, ast.ClassDef):
			return f"'{label}.{attributes[0]}' is not a class defined there: '{'.'.join(attributes[1:])}' cannot be read"
		if len(attributes) > 2 or attributes[1] not in _names(definition.body):
			return f"'{label}.{attributes[0]}' has no '{'.'.join(attributes[1:])}'"
	return None


class TestHookPaths(NoNetwork, unittest.TestCase):
	# Under the network guard whenever it can run (_under_guard); otherwise past it to TestCase.
	@classmethod
	def setUpClass(cls):
		(super() if _under_guard() else super(NoNetwork, cls)).setUpClass()

	@classmethod
	def tearDownClass(cls):
		(super() if _under_guard() else super(NoNetwork, cls)).tearDownClass()

	def setUp(self):
		(super() if _under_guard() else super(NoNetwork, self)).setUp()

	def test_every_path_in_hooks_resolves_as_the_installer_resolves_it(self):
		paths = hook_paths((PACKAGE / "hooks.py").read_text(encoding="utf-8"))
		problems = [
			f"line {line}: {'/'.join(hooks)} -> {path}: {error}"
			for path, line, hooks in paths
			if (error := path_error(PACKAGE, path, hooks))
		]
		self.assertEqual(problems, [])
		found = {path for path, _line, _hooks in paths}
		# The hooks an installer once refused and the one of the same module: read here.
		self.assertIn(f"{APP}.public_access.guard_guest_requests", found)
		self.assertIn(f"{APP}.public_access.certificate_website_permission", found)
		self.assertIn(f"{APP}.completion.sweep", found)  # scheduler_events, nested
		self.assertIn(f"{APP}.discussions.realtime_has_permission", found)  # a subscript assignment
		self.assertIn(f"{APP}.egress.capture_user_persona", found)  # inside update(...)

	def test_no_folder_of_the_package_shares_its_name_with_a_module(self):
		# The cause of the refusal itself: the installer enters the folder, Python imports the module.
		clashes = sorted(
			str(module.relative_to(PACKAGE))
			for module in PACKAGE.rglob("*.py")
			if "__pycache__" not in module.parts and module.with_suffix("").is_dir()
		)
		self.assertEqual(clashes, [])

	def test_the_reading_refuses_what_the_installer_refuses(self):
		with tempfile.TemporaryDirectory() as folder:
			package = Path(folder) / APP
			(package / "public").mkdir(parents=True)
			(package / "public" / ".gitkeep").write_text("")
			(package / "public.py").write_text("def guard():\n\tpass\n")
			(package / "pkg").mkdir()
			(package / "pkg" / "__init__.py").write_text("")
			(package / "pkg" / "mod.py").write_text(
				"import os\nif os.sep:\n\tdef inside_if():\n\t\tpass\n"
				"try:\n\tfrom json import loads as parsed\nexcept ImportError:\n\tparsed = None\n"
				"class Thing:\n\tdef method(self):\n\t\tpass\n"
			)
			(package / "star.py").write_text("from os.path import *\n")
			(package / "broken.py").write_text("def (:\n")
			# The folder wins over public.py beside it, as in the refusal.
			self.assertEqual(path_error(package, f"{APP}.public.guard"), f"no module '{APP}.public.guard'")
			self.assertEqual(path_error(package, f"{APP}.missing.guard"), f"no module '{APP}.missing.guard'")
			self.assertIsNone(path_error(package, f"{APP}.pkg.mod.inside_if"))
			self.assertIsNone(path_error(package, f"{APP}.pkg.mod.parsed"))
			self.assertIsNone(path_error(package, f"{APP}.pkg.mod.Thing"))
			self.assertIsNone(path_error(package, f"{APP}.pkg.mod.Thing.method"))
			self.assertIsNone(path_error(package, f"jenv:{APP}.pkg.mod.Thing"))
			self.assertIsNone(path_error(package, f"{APP}.star.anything"))
			self.assertEqual(path_error(package, f"{APP}.pkg.mod.gone"), "'mod' has no 'gone'")
			self.assertEqual(path_error(package, f"{APP}.pkg.mod.Thing.gone"), "'mod.Thing' has no 'gone'")
			self.assertIn("is not a class", path_error(package, f"{APP}.pkg.mod.inside_if.x"))
			self.assertIn("names a module", path_error(package, f"{APP}.pkg.mod"))
			self.assertIn("names a module", path_error(package, f"{APP}.pkg.mod", ("auth_hooks",)))
			self.assertIn("names a module", path_error(package, f"{APP}.pkg.mod", ("auth_hooks", "jinja")))
			self.assertIsNone(path_error(package, f"{APP}.pkg.mod", ("jinja",)))  # Jinja takes a module's functions
			self.assertIn("cannot parse 'broken.py'", path_error(package, f"{APP}.broken", ("jinja",)))
			self.assertIn("more than one alias", path_error(package, f"a:{APP}.bad:{APP}.pkg.mod.Thing"))
			self.assertIn("cannot parse 'broken.py'", path_error(package, f"{APP}.broken.f"))
			# A malformed path of the app is read and refused, not passed over.
			for malformed in (
				f"{APP}.pkg.mod.inside_if ",
				f"{APP}.pkg..mod",
				f"{APP}.",
				f"{APP}.pkg.mod.in-side",
				f"{APP}.pkg.mod.inside_if:",  # a trailing colon: Pilot refuses it
				f".{APP}.pkg.mod.inside_if",
				f" {APP}.pkg.mod.inside_if",
			):
				self.assertIn("is not a dotted path", path_error(package, malformed), malformed)
			self.assertEqual(path_error(package, "lms.x.y"), f"not a path of {APP}")
			self.assertEqual(
				hook_paths(
					f'a = "{APP}.x.f"\nb = {{"D": {{"e": ["{APP}.y.g"]}}}}\nb.update({{"{APP}.k": "{APP}.z.h"}})\n'
					f'b["k"] = "{APP}.w.i"\nc = ("{APP}", "lms.x.y", "{APP}/x.py")\nd += ["{APP}.v.j "]\n'
					f'if x:\n\tjinja = {{"methods": ["{APP}.pkg.mod"]}}\ntry:\n\te = "{APP}.t.f"\nexcept E:\n\tpass\n'
					f'_MODULE = "{APP}.pkg.mod"\njinja["filters"] = [_MODULE]\n'
					f'g = f"{APP}.{{m}}.f"\nh = "my-alias:{APP}.u.f"\n'
					f'i = "{APP}.s.f:"\nj = ".{APP}.r.f"\nk = " {APP}.q.f"\nl = f"{APP}.p.f"\n'
					f'read = ["{APP}.o.f"]\nreader = read + ["{APP}.n.f"]\n'
					f'bare = ["{APP}.", "{APP}..", "alias:{APP}."]\n'
				),
				[
					(f"{APP}.x.f", 1, ("a",)),
					(f"{APP}.y.g", 2, ("b",)),
					(f"{APP}.k", 3, ("b",)),
					(f"{APP}.z.h", 3, ("b",)),
					(f"{APP}.w.i", 4, ("b",)),
					(f"{APP}.v.j ", 6, ("d",)),
					(f"{APP}.pkg.mod", 8, ("jinja",)),
					(f"{APP}.t.f", 10, ("e",)),
					(f"{APP}.pkg.mod", 13, ("jinja",)),
					(f"my-alias:{APP}.u.f", 16, ("h",)),
					(f"{APP}.s.f:", 17, ("i",)),
					(f".{APP}.r.f", 18, ("j",)),
					(f" {APP}.q.f", 19, ("k",)),
					(f"{APP}.p.f", 20, ("l",)),  # an f-string without a substitution: a plain string
					(f"{APP}.o.f", 21, ("read", "reader")),  # a hook another one reads keeps its own name
					(f"{APP}.n.f", 22, ("reader",)),
					(f"{APP}.", 23, ("bare",)),  # a trailing dot keeps a path of the app read
					(f"{APP}..", 23, ("bare",)),
					(f"alias:{APP}.", 23, ("bare",)),
				],
			)
