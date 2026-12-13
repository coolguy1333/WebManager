import argparse
import contextlib
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlsplit


class StaticSiteHandler(SimpleHTTPRequestHandler):
    server_version = "WebManagerStatic/1.0"

    def __init__(self, *args, directory=None, index_file="index.html", spa_fallback=False, **kwargs):
        self.index_file = index_file
        self.spa_fallback = spa_fallback
        self.site_root = Path(directory).resolve()
        super().__init__(*args, directory=directory, **kwargs)

    def list_directory(self, path):
        self.send_error(403, "Directory listing is disabled")
        return None

    def _inside_root(self, path) -> bool:
        """Follow links first: a file in the checkout may be a link to
        anywhere on this server, and the checkout is whatever its owner
        committed."""
        resolved = Path(path).resolve()
        return resolved == self.site_root or self.site_root in resolved.parents

    def send_head(self):
        request_path = unquote(urlsplit(self.path).path)
        # Match the managed Nginx config: never serve dotfiles or dot-folders
        # such as .git/, .env, or .htpasswd from the repository checkout.
        if any(part.startswith(".") for part in request_path.split("/") if part):
            self.send_error(404, "File not found")
            return None
        requested_path = Path(self.translate_path(request_path))
        if not self._inside_root(requested_path):
            self.send_error(403, "Requested path is outside the site root")
            return None
        # Every file opened below is checked here, by name: the base class
        # would otherwise pick index.html or index.htm for a folder by itself
        # and open it wherever it points.
        if requested_path.is_dir():
            if not request_path.endswith("/"):
                return super().send_head()  # only redirects to add the slash
            index = requested_path / self.index_file
            if not index.is_file():
                self.send_error(403, "Directory listing is disabled")
                return None
            if not self._inside_root(index):
                self.send_error(403, "Requested path is outside the site root")
                return None
            self.path = f"{request_path}{self.index_file}"
        elif self.spa_fallback and not requested_path.exists():
            fallback = self.site_root / self.index_file
            if not fallback.is_file() or not self._inside_root(fallback):
                self.send_error(404, "File not found")
                return None
            self.path = f"/{self.index_file}"
        return super().send_head()

    def send_error(self, code, message=None, explain=None):
        if code != 404:
            return super().send_error(code, message, explain)
        # Match the Nginx behaviour: the site's own 404.html, else a clean page.
        custom = self.site_root / "404.html"
        try:
            body = custom.read_bytes() if custom.is_file() and not custom.is_symlink() else None
        except OSError:
            body = None
        if body is None:
            from .nginx import HOSTED_404_PAGE

            body = HOSTED_404_PAGE.encode("utf-8")
        self.send_response(404, message)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)
        return None

    def log_message(self, format, *args):
        print(f"{self.address_string()} - {format % args}", flush=True)


def serve(root: Path, port: int, index_file: str, spa_fallback: bool):
    handler = lambda *args, **kwargs: StaticSiteHandler(
        *args,
        directory=str(root),
        index_file=index_file,
        spa_fallback=spa_fallback,
        **kwargs,
    )
    server = ThreadingHTTPServer(("0.0.0.0", port), handler)
    with contextlib.suppress(KeyboardInterrupt):
        server.serve_forever()
    server.server_close()


def main():
    parser = argparse.ArgumentParser(description="Serve one WebManager static site.")
    parser.add_argument("--root", required=True)
    parser.add_argument("--port", required=True, type=int)
    parser.add_argument("--index", default="index.html")
    parser.add_argument("--spa", action="store_true")
    args = parser.parse_args()
    serve(Path(args.root), args.port, args.index, args.spa)


if __name__ == "__main__":
    main()
