"""Every page ends with Feedback, Docs, the version, a contact address and
the license; and signing out works from a phone."""

import re
import unittest
from pathlib import Path

from tests.test_accounts import AccountsBase
from webmanager import version
from webmanager.db import get_db, set_setting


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
                self.assertIn('href="/license"', footer)
                self.assertIn(f"WebManager {version.VERSION}", footer)
                self.assertIn("© 2026 Lawson Fingland", footer)
                self.assertNotIn("&lt;", footer)

    def test_signed_out_pages_have_it_without_the_signed_in_links(self):
        footer = self.footer("/auth/login")
        self.assertIn('href="/license"', footer)
        self.assertIn(f"WebManager {version.VERSION}", footer)
        self.assertNotIn('href="/feedback"', footer)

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
