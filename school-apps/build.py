# SPDX-FileCopyrightText: 2026 Egor Surov
# SPDX-License-Identifier: AGPL-3.0-or-later

import argparse
import re
import zipfile
from pathlib import Path
from xml.etree import ElementTree

ASSETS = set("""
.html .htm .css .js .mjs .json .xml .txt .csv .svg .png .jpg .jpeg .gif .webp .avif
.woff .woff2 .ttf .otf .mp3 .ogg .wav .mp4 .webm .vtt .ico
""".split())


def inspect_package(root):
    files = {}
    for path in root.rglob("*"):
        if path.is_symlink():
            raise ValueError(f"Remove link {path}")
        if path.is_dir() or path.name == ".DS_Store":
            continue
        name = path.relative_to(root).as_posix()
        if path.suffix.lower() not in ASSETS or any(part.startswith(".") for part in Path(name).parts):
            raise ValueError(f"Unexpected file {name}")
        if path.suffix.lower() in {".html", ".htm", ".js", ".mjs", ".css", ".svg", ".json"}:
            source = path.read_text(encoding="utf8")
            source = re.sub(r"""xmlns\s*=\s*(["'])http://www.w3.org/2000/svg\1""", "", source)
            if re.search(r"""(?:https?:|['"(=,\s]\s*//[a-z0-9_\[.-])""", source, re.I):
                raise ValueError(f"Check external reference in {name}")
        files[name] = path
    if len(files) > 10000 or "imsmanifest.xml" not in files:
        raise ValueError("Require root imsmanifest.xml and at most 10,000 files")
    manifest = ElementTree.parse(files["imsmanifest.xml"]).getroot()
    refs = {item.get("identifierref") for item in manifest.findall(".//{*}item")}
    launches = [r.get("href") for r in manifest.findall("./{*}resources/{*}resource")
                if r.get("identifier") in refs and r.get("identifier")]
    if manifest.tag.split("}")[-1] != "manifest" or len(launches) != 1 or launches[0] not in files:
        raise ValueError("Reference exactly one existing launch file")
    if not launches[0].endswith(".html"):
        raise ValueError("Use an HTML launch file ending in .html")
    return files, launches[0]


def build(root, output, limit):
    files, _ = inspect_package(root)
    if output.resolve().is_relative_to(root.resolve()) or output.suffix != ".zip":
        raise ValueError("Choose a .zip outside the activity")
    with output.open("xb") as stream:
        try:
            with zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED) as archive:
                for name, path in sorted(files.items()):
                    archive.write(path, name)
            if stream.tell() > limit:
                raise ValueError(f"ZIP exceeds {limit} bytes")
        except Exception:
            output.unlink()
            raise


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("folder", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--max-bytes", type=int, default=25000000)
    args = parser.parse_args()
    build(args.folder, args.output, args.max_bytes)
