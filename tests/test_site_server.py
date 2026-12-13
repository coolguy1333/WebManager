"""The builtin static server (used where Nginx isn't installed) never serves
a file from outside the site, whatever the checkout links to."""

import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

from webmanager.site_server import StaticSiteHandler

SECRET = "ONLY-ON-THE-SERVER"


@unittest.skipUnless(hasattr(os, "symlink"), "needs symbolic links")
class LinksOutOfTheSiteTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.outside = self.root / "outside"
        self.outside.mkdir()
        (self.outside / "secret.txt").write_text(SECRET, encoding="utf-8")

    def site(self, name):
        site = self.root / name
        (site / "sub").mkdir(parents=True)
        (site / "ok").mkdir()
        (site / "ok" / "index.html").write_text("ok-index", encoding="utf-8")
        (site / "real.html").write_text("real", encoding="utf-8")
        os.symlink(site / "real.html", site / "inside-link.html")
        os.symlink(self.outside / "secret.txt", site / "sub" / "index.html")
        os.symlink(self.outside / "secret.txt", site / "direct.html")
        os.symlink(self.outside, site / "folder-link")
        return site

    def answers(self, site, index_file="index.html", spa=False):
        server = ThreadingHTTPServer(
            ("127.0.0.1", 0),
            lambda *a, **k: StaticSiteHandler(*a, directory=str(site), index_file=index_file, spa_fallback=spa, **k),
        )
        server.RequestHandlerClass.log_message = lambda *a, **k: None
        threading.Thread(target=server.serve_forever, daemon=True).start()
        found = {}
        try:
            for path in ("/", "/sub/", "/sub", "/direct.html", "/folder-link/secret.txt", "/missing/deep",
                         "/inside-link.html", "/ok/", "/ok", "/real.html"):
                try:
                    with urllib.request.urlopen(f"http://127.0.0.1:{server.server_address[1]}{path}",
                                                timeout=5) as response:
                        found[path] = (response.status, response.read().decode())
                except urllib.error.HTTPError as error:
                    found[path] = (error.code, error.read().decode())
        finally:
            server.shutdown()
            server.server_close()
        return found

    def assert_nothing_leaks(self, found):
        for path, (status, body) in found.items():
            with self.subTest(path=path):
                self.assertNotIn(SECRET, body)
        # Ordinary pages, and a link that stays inside the site, still work.
        self.assertEqual(found["/real.html"], (200, "real"))
        self.assertEqual(found["/inside-link.html"], (200, "real"))
        self.assertEqual(found["/ok/"], (200, "ok-index"))
        self.assertEqual(found["/ok"], (200, "ok-index"))  # after the redirect that adds the slash

    def test_an_index_page_that_links_outside_is_refused(self):
        site = self.site("linked-index")
        os.symlink(self.outside / "secret.txt", site / "index.html")
        for spa in (False, True):
            with self.subTest(spa=spa):
                found = self.answers(site, spa=spa)
                self.assert_nothing_leaks(found)
                self.assertEqual(found["/"][0], 403)
                self.assertEqual(found["/sub/"][0], 403)
                self.assertEqual(found["/direct.html"][0], 403)
                self.assertEqual(found["/missing/deep"][0], 404)

    def test_only_the_configured_index_page_is_served_for_a_folder(self):
        # The site's index page is home.html; an index.htm that links outside
        # used to be picked up for the folder anyway.
        site = self.site("other-index")
        os.symlink(self.outside / "secret.txt", site / "index.htm")
        for spa in (False, True):
            with self.subTest(spa=spa):
                found = self.answers(site, index_file="home.html", spa=spa)
                for path, (status, body) in found.items():
                    self.assertNotIn(SECRET, body, path)
                self.assertEqual(found["/"][0], 403)

    def test_a_normal_site_is_served_as_before(self):
        site = self.site("normal")
        (site / "index.html").write_text("home", encoding="utf-8")
        found = self.answers(site)
        self.assert_nothing_leaks(found)
        self.assertEqual(found["/"], (200, "home"))
        self.assertEqual(found["/missing/deep"][0], 404)
        found = self.answers(site, spa=True)
        self.assert_nothing_leaks(found)
        self.assertEqual(found["/missing/deep"], (200, "home"))


if __name__ == "__main__":
    unittest.main()
