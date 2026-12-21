"""The sign-in cookie's name with secure cookies on, and ending an account's
other sign-ins (password change, reset, "Sign out everywhere")."""

import tempfile
import unittest
from pathlib import Path

from webmanager import accounts, create_app, replication, security
from webmanager.db import get_db

from tests.test_accounts import PASSWORD, AccountsBase


class SessionCookieNameTests(unittest.TestCase):
    def make(self, secure):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        return create_app({
            "TESTING": True, "SECRET_KEY": "test-secret", "INSTANCE_PATH": str(root / "data"),
            "DATABASE": str(root / "test.sqlite3"), "REPOSITORY_ROOT": str(root / "repositories"),
            "NGINX_ROOT": str(root / "nginx"), "LOG_ROOT": str(root / "logs"),
            "SESSION_COOKIE_SECURE": secure,
        })

    def test_secure_cookies_use_the_host_only_name(self):
        app = self.make(True)
        self.assertEqual(app.config["SESSION_COOKIE_NAME"], "__Host-session")
        with app.test_request_context("/", base_url="https://dashboard.example"):
            from flask import session

            session["user_id"] = 1
            response = app.make_response("")
            app.session_interface.save_session(app, session, response)
        cookie = next(value for value in response.headers.getlist("Set-Cookie") if value.startswith("__Host-session="))
        attributes = [part.strip().lower() for part in cookie.split(";")[1:]]
        # What a browser demands of a "__Host-" cookie.
        self.assertIn("secure", attributes)
        self.assertIn("path=/", attributes)
        self.assertFalse([part for part in attributes if part.startswith("domain")])

    def test_plain_http_keeps_the_plain_name(self):
        self.assertEqual(self.make(False).config["SESSION_COOKIE_NAME"], "session")

    def test_a_relayed_sign_in_cookie_gets_this_servers_name(self):
        relay = replication._cookie_for_this_server
        from_secure_primary = "__Host-session=abc.def; Secure; HttpOnly; Path=/; SameSite=Lax"
        self.assertEqual(
            relay(from_secure_primary, False, security.PLAIN_SESSION_COOKIE),
            "session=abc.def; HttpOnly; Path=/; SameSite=Lax",
        )
        to_secure = relay("session=abc.def; HttpOnly; Path=/; SameSite=Lax", True, security.HOST_SESSION_COOKIE)
        self.assertTrue(to_secure.startswith("__Host-session=abc.def;"))
        parts = [part.strip() for part in to_secure.split(";")]
        self.assertEqual(parts.count("Secure"), 1)
        self.assertEqual(parts.count("Path=/"), 1)
        self.assertEqual(relay("other=1; Domain=primary.example; Secure", False), "other=1")


class OtherSignInsEndTests(AccountsBase):
    def setUp(self):
        super().setUp()
        self.configure(password=True, open_signup=True)
        self.signup(email="dana@example.com")
        with self.app.app_context():
            database = get_db()
            database.execute("UPDATE users SET email_verified_at = CURRENT_TIMESTAMP")
            database.commit()
            self.dana = database.execute("SELECT id FROM users WHERE email = 'dana@example.com'").fetchone()["id"]

    def sign_in(self):
        """Another browser, signed in as Dana."""
        browser = self.app.test_client()
        page = browser.get("/auth/login")
        self.assertEqual(page.status_code, 200)
        with browser.session_transaction() as state:
            token = state["_csrf_token"]
        browser.post("/auth/password", data={"_csrf_token": token, "email": "dana@example.com", "password": PASSWORD})
        self.assertTrue(self.is_in(browser))
        return browser

    @staticmethod
    def is_in(browser) -> bool:
        return browser.get("/account").status_code == 200

    @staticmethod
    def token(browser):
        with browser.session_transaction() as state:
            return state["_csrf_token"]

    def test_changing_the_password_signs_out_the_other_browsers_only(self):
        here, elsewhere = self.sign_in(), self.sign_in()
        accounts._attempts.clear()
        here.post("/auth/password/change", data={
            "_csrf_token": self.token(here), "current": PASSWORD,
            "password": "a brand new password 9", "password_again": "a brand new password 9",
        })
        self.assertTrue(self.is_in(here))
        self.assertFalse(self.is_in(elsewhere))

    def test_sign_out_everywhere_ends_every_sign_in(self):
        here, elsewhere = self.sign_in(), self.sign_in()
        response = here.post("/auth/sign-out-everywhere", data={"_csrf_token": self.token(here)})
        self.assertIn(response.status_code, (302, 303))
        self.assertFalse(self.is_in(here))
        self.assertFalse(self.is_in(elsewhere))
        accounts._attempts.clear()
        self.assertTrue(self.is_in(self.sign_in()))

    def test_sign_out_everywhere_needs_the_form_token(self):
        here = self.sign_in()
        self.assertEqual(here.post("/auth/sign-out-everywhere").status_code, 400)
        self.assertTrue(self.is_in(here))

    def test_a_copy_of_the_database_without_the_column_still_signs_in(self):
        with self.app.app_context():
            database = get_db()
            self.assertEqual(accounts.session_epoch(database, self.dana), 0)
            database.execute("ALTER TABLE users DROP COLUMN session_epoch")
            database.commit()
            self.assertEqual(accounts.session_epoch(database, self.dana), 0)
            accounts.end_other_sign_ins(database, self.dana)  # nothing to raise; must not fail
        self.assertTrue(self.is_in(self.sign_in()))

    def test_the_account_page_offers_it(self):
        page = self.sign_in().get("/account").get_data(as_text=True)
        self.assertIn("Sign out everywhere", page)


if __name__ == "__main__":
    unittest.main()
