"""Every page ends with Feedback, Docs, a contact address, the version
(linking to the project on GitHub) and the copyright notice; Feedback and
Docs are only there, not in the sidebar; and signing out works from a phone."""

import re
import unittest
from pathlib import Path

from tests.test_accounts import AccountsBase
from webmanager import version
from webmanager.db import get_db, set_setting

# The notice the footer must show, read straight from LICENSE (not through the code under test).
_HOLDER = re.search(r"Copyright \(c\)\s*(\d{4})\s+([^<(\n]+)",
                    (Path(__file__).resolve().parent.parent / "LICENSE").read_text(encoding="utf-8"))
NOTICE = f"© {_HOLDER.group(1)} {_HOLDER.group(2).strip()}"


class FooterTests(AccountsBase):
    def footer(self, path):
        page = self.client.get(path, follow_redirects=True).get_data(as_text=True)
        match = re.search(r'<footer class="page-footer" data-page-footer>(.*?)</footer>', page, re.S)
        self.assertIsNotNone(match, f"{path} has no footer")
        return match.group(1)

    def test_every_page_has_the_footer(self):
        self.login_user(self.admin)
        for path in ("/", "/account", "/docs", "/feedback", "/admin/?section=updates", "/license"):
            with self.subTest(path=path):
                footer = self.footer(path)
                self.assertIn('href="/feedback"', footer)
                self.assertIn('href="/docs"', footer)
                self.assertNotIn("/license", footer)
                self.assertIn(f'<a href="https://github.com/coolguy1333/WebManager" rel="noopener" '
                              f'data-version-link>WebManager {version.VERSION}</a>', footer)
                self.assertIn(NOTICE, footer)
                self.assertNotIn("&lt;", footer)

    def test_signed_out_pages_have_it_without_the_signed_in_links(self):
        footer = self.footer("/auth/login")
        self.assertNotIn("/license", footer)
        self.assertIn('href="https://github.com/coolguy1333/WebManager"', footer)
        self.assertIn(f"WebManager {version.VERSION}", footer)
        self.assertNotIn('href="/feedback"', footer)

    def test_feedback_and_docs_are_not_in_the_sidebar(self):
        self.login_user(self.admin)
        page = self.client.get("/").get_data(as_text=True)
        sidebar = re.search(r'<aside class="sidebar".*?</aside>', page, re.S).group(0)
        self.assertNotIn('href="/feedback"', sidebar)
        self.assertNotIn('href="/docs"', sidebar)
        self.assertNotIn("<span>Feedback</span>", page)
        self.assertNotIn("<span>Docs</span>", page)

    def test_the_contact_address(self):
        self.login_user(self.admin)
        self.assertNotIn("mailto:", self.footer("/"))
        self.configure(password=False)  # email set up, sent from wm@example.com
        self.assertIn('href="mailto:wm@example.com"', self.footer("/"))
        self.client.post("/admin/email", data={"_csrf_token": self.csrf(), "mail_mode": "smtp",
                                               "smtp_host": "mail.example.com", "smtp_from": "wm@example.com",
                                               "contact_email": "help@example.org"})
        self.assertIn('href="mailto:help@example.org"', self.footer("/"))
        page = self.client.post("/admin/email", data={"_csrf_token": self.csrf(), "mail_mode": "smtp",
                                                      "smtp_host": "mail.example.com", "smtp_from": "wm@example.com",
                                                      "contact_email": "not an email"},
                                follow_redirects=True).get_data(as_text=True)
        self.assertIn("The contact address must be an email address", page)
        with self.app.app_context():
            self.assertEqual(get_db().execute("SELECT value FROM app_settings WHERE key = 'contact_email'")
                             .fetchone()[0], "help@example.org")
        self.login_user(self.admin)
        self.assertEqual(self.client.post("/admin/email", data={"contact_email": "x@example.org"}).status_code
                         in (400, 403), True)

    def test_the_license_page_is_public_and_shows_the_license(self):
        page = self.client.get("/license").get_data(as_text=True)
        license_text = (Path(__file__).resolve().parents[1] / "LICENSE").read_text(encoding="utf-8")
        self.assertIn("noncommercial use only", page)
        self.assertIn(license_text.splitlines()[2].strip()[:40], page)


class MobileSignOutTests(AccountsBase):
    def test_sign_out_is_on_your_account_page_and_works(self):
        self.login_user(self.admin)
        page = self.client.get("/account").get_data(as_text=True)
        self.assertRegex(page, r'<form method="post" action="/auth/logout" data-sign-out>')
        self.client.post("/auth/logout", data={"_csrf_token": self.csrf()})
        self.assertIsNone(self.signed_in())

    def test_the_phone_menu_fits_the_visible_screen(self):
        css = (Path(__file__).resolve().parents[1] / "webmanager" / "static" / "app.css").read_text()
        phone = css[css.rindex("@media (max-width: 860px)"):]
        self.assertIn("height: 100dvh", phone)
        self.assertIn("env(safe-area-inset-bottom", phone)
        base = (Path(__file__).resolve().parents[1] / "webmanager" / "templates" / "base.html").read_text()
        self.assertIn("viewport-fit=cover", base)


if __name__ == "__main__":
    unittest.main()
