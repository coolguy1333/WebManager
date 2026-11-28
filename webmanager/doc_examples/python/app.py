"""A tiny app with no dependencies: a guest book kept in /data."""
import hmac
import html
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs

PORT = int(os.environ.get("PORT", "8080"))
DATA = Path(os.environ.get("DATA_DIR", "/data")) / "guestbook.json"
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "")


def load():
    try:
        return json.loads(DATA.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []


class Handler(BaseHTTPRequestHandler):
    def send(self, status, body, kind="text/html; charset=utf-8"):
        data = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path == "/health":
            return self.send(200, "ok", "text/plain")
        entries = "".join(f"<li>{html.escape(entry)}</li>" for entry in load())
        self.send(200, f"<h1>Guest book</h1><form method=post><input name=message>"
                       f"<button>Sign</button></form><ul>{entries}</ul>"
                       f"<form method=post><input name=password type=password placeholder='Admin password'>"
                       f"<button>Clear the book</button></form>")

    def do_POST(self):
        length = min(int(self.headers.get("Content-Length") or 0), 10_000)
        form = parse_qs(self.rfile.read(length).decode("utf-8"))
        password = form.get("password", [""])[0]
        message = form.get("message", [""])[0].strip()
        if password and ADMIN_PASSWORD and hmac.compare_digest(password, ADMIN_PASSWORD):
            DATA.write_text("[]", encoding="utf-8")
        elif message:
            DATA.write_text(json.dumps(load() + [message[:200]]), encoding="utf-8")
        self.send_response(303)
        self.send_header("Location", "/")
        self.end_headers()


if __name__ == "__main__":
    print(f"Listening on {PORT}", flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
