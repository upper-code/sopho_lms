# SPDX-FileCopyrightText: 2026 Egor Surov
# SPDX-License-Identifier: AGPL-3.0-or-later

import argparse
import hashlib
import mimetypes
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from build import inspect_package  # noqa: E402


def render_player(folder, launch):
    identity = str(folder.resolve()) + "\0" + launch
    package_id = hashlib.sha256(identity.encode()).hexdigest()
    template = Path(__file__).with_name("player.html").read_bytes()
    return template.replace(b"PACKAGE_ID", package_id.encode()).replace(b"LAUNCH", quote(launch, safe="/").encode())


class Player(BaseHTTPRequestHandler):
    def do_GET(self):
        path = unquote(urlsplit(self.path).path)
        if path == "/":
            body = render_player(args.folder, launch)
            media = "text/html"
        elif path.startswith("/lesson/") and path[8:] in files:
            asset = files[path[8:]]
            body = asset.read_bytes()
            media = mimetypes.guess_type(asset.name)[0] or "application/octet-stream"
        else:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", media + ("; charset=utf-8" if media.startswith("text/") else ""))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("folder", type=Path)
    parser.add_argument("--port", type=int, default=8080)
    args = parser.parse_args()
    files, launch = inspect_package(args.folder)
    print(f"http://127.0.0.1:{args.port}/", flush=True)
    ThreadingHTTPServer(("127.0.0.1", args.port), Player).serve_forever()
