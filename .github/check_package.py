# SPDX-FileCopyrightText: 2026 Egor Surov
# SPDX-License-Identifier: AGPL-3.0-or-later

"""What the built packages contain (`python -m build --outdir dist`, then `check_package.py dist`): every
file of the app in both, byte for byte, the licence and the notices in both, the documents (all of docs/
and those at the root) in the source package. A file of the app or of docs/ that git does not know is not
to be in a package. Run from the repository's root."""

import pathlib
import subprocess
import sys
import tarfile
import zipfile

# Named besides "every file of the app", so that a rule that leaves out a whole kind is seen.
EXPECTED = (
	"sopho_lms/revision.txt",
	"sopho_lms/patches.txt",
	"sopho_lms/modules.txt",
	"sopho_lms/hooks.py",
	"sopho_lms/templates/sopho_page.html",
	"sopho_lms/www/sopho/source.html",
	"sopho_lms/public/js/sopho_theme.js",
	"sopho_lms/public/css/sopho_pages.css",
	"sopho_lms/translations/ru.csv",
	"sopho_lms/sopho_lms/doctype/sopho_placement/sopho_placement.json",
	"sopho_lms/sopho_lms/print_format/sopho_certificate/sopho_certificate.json",
)
# The licence, the notices, the additional permission and the interface it covers: in the wheel too.
LICENCES = ("LICENSE", "THIRD-PARTY-NOTICES.md", "docs/integrating-tools.md", "docs/connector-interface.md")
DOCUMENTS = ("README.md", "CHANGELOG.md", "SECURITY.md", "CONTRIBUTING.md")


def one(folder: pathlib.Path, pattern: str) -> pathlib.Path:
	found = sorted(folder.glob(pattern))
	if len(found) != 1:
		sys.exit(f"expected one {pattern} in {folder}, found {len(found)}")
	return found[0]


def main(folder: str) -> int:
	tracked = subprocess.run(["git", "ls-files", "-z"], check=True, capture_output=True, text=True).stdout.split("\0")
	app = {name for name in tracked if name.startswith("sopho_lms/")}
	problems = [f"not in the repository: {name}" for name in EXPECTED if name not in app]

	with zipfile.ZipFile(one(pathlib.Path(folder), "*.whl")) as archive:
		wheel = {name: archive.read(name) for name in archive.namelist() if not name.endswith("/")}
	with tarfile.open(one(pathlib.Path(folder), "*.tar.gz")) as archive:
		source = {
			member.name.split("/", 1)[1]: archive.extractfile(member).read() for member in archive.getmembers() if member.isfile()
		}

	documents = {name for name in tracked if name.startswith("docs/")}
	for label, content, folder_of, files in (
		("wheel", wheel, "sopho_lms/", app),
		("source package", source, "sopho_lms/", app),
		("source package", source, "docs/", documents),
	):
		inside = {name for name in content if name.startswith(folder_of)}
		problems += [f"{label}: {name} is missing" for name in sorted(files - inside)]
		problems += [f"{label}: {name} is not in the repository" for name in sorted(inside - files)]
		problems += [f"{label}: {name} differs" for name in sorted(files & inside) if content[name] != pathlib.Path(name).read_bytes()]
	for name in LICENCES:
		inside = [found for path, found in wheel.items() if path.endswith(f".dist-info/licenses/{name}")]
		content = pathlib.Path(name).read_bytes()
		if inside != [content]:
			problems.append(f"wheel: {name} is missing or differs")
		if source.get(name) != content:
			problems.append(f"source package: {name} is missing or differs")
	problems += [f"source package: {name} is missing" for name in DOCUMENTS if name not in source]
	metadata = next(text for path, text in wheel.items() if path.endswith(".dist-info/METADATA")).decode()
	if "\nLicense-Expression: AGPL-3.0-or-later\n" not in metadata:
		problems.append("wheel: the metadata does not name the licence AGPL-3.0-or-later")

	print("\n".join(problems) or f"{len(app)} files of the app, the licence and the notices are in both packages")
	return 1 if problems else 0


if __name__ == "__main__":
	sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else "dist"))
