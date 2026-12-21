"""Read-only live view of a board on the local machine."""
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

SNAPSHOT = "/snapshots/board.jsonl"
MARKER = '<html lang="en" data-source="example">'


def make_server(store, port):
    page = (Path(__file__).resolve().parent / "index.html").read_text(encoding="utf-8")
    if page.count(MARKER) != 1:
        raise ValueError("index.html has no data-source marker")
    page = page.replace(MARKER, f'<html lang="en" data-source="{SNAPSHOT}" data-board="{escape(store.name)}">')

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            # Check the host so that a website cannot reach the board through DNS rebinding.
            if self.headers.get("Host", "").rsplit(":", 1)[0] not in ("127.0.0.1", "localhost"):
                self.send_error(403)
            elif self.path in ("/", "/index.html"):
                self.reply("text/html; charset=utf-8", page)
            elif self.path == SNAPSHOT:
                self.reply("application/x-ndjson; charset=utf-8", store.snapshot())
            else:
                self.send_error(404)

        def reply(self, kind, text):
            data = text.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    return ThreadingHTTPServer(("127.0.0.1", port), Handler)
