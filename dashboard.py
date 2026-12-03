#!/usr/bin/env python3
"""Read-only Development view. The HTTP listener is always IPv4 loopback."""
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

import dev
import scan

ASSETS = Path(__file__).with_name("dashboard")
ROUTES = {"/": ("index.html", "text/html; charset=utf-8"),
          "/app.js": ("app.js", "text/javascript; charset=utf-8"),
          "/style.css": ("style.css", "text/css; charset=utf-8")}


def catalog_rows(path, max_age=None):
    try:
        catalog = json.loads(path.read_text(encoding="utf-8"))
        if max_age is not None and dev.timestamp_age(catalog["generated_at"]) > max_age:
            return []
        rows = catalog["sessions"]
    except (OSError, ValueError, KeyError, TypeError):
        return []
    if not isinstance(rows, list):
        return []
    previews = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        port = row.get("port")
        project = row.get("project") or row.get("name")
        if type(port) is not int or not 1 <= port <= 65535 or not isinstance(project, str):
            continue
        if row.get("url") != dev.url_for(port):
            continue
        branch = row.get("branch")
        previews.append({"project": project, "port": port, "url": dev.url_for(port),
                         "branch": branch if isinstance(branch, str) else ""})
    return previews


class Handler(BaseHTTPRequestHandler):
    def send(self, body, content_type, status=200):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'self'; frame-ancestors 'none'; base-uri 'none'")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def do_GET(self):
        try:
            host = urlsplit("//" + self.headers.get("Host", "")).hostname
        except ValueError:
            host = None
        if host not in {"127.0.0.1", "localhost", dev.HOSTNAME.lower()}:
            return self.send(b"Unknown host\n", "text/plain", 403)
        if self.path == "/api/previews":
            rows = {row["port"]: row for row in catalog_rows(scan.CATALOG_PATH, 30)}
            rows.update({row["port"]: row for row in catalog_rows(dev.CATALOG_PATH)})
            body = json.dumps(sorted(rows.values(), key=lambda row: (row["project"], row["port"]))).encode()
            return self.send(body, "application/json")
        if self.path not in ROUTES:
            return self.send(b"Not found\n", "text/plain", 404)
        name, content_type = ROUTES[self.path]
        self.send((ASSETS / name).read_bytes(), content_type)

    do_HEAD = do_GET

    def log_message(self, *_):
        pass


if __name__ == "__main__":
    with ThreadingHTTPServer(("127.0.0.1", dev.DASHBOARD_PORT), Handler) as server:
        server.serve_forever()
