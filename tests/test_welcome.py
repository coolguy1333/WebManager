"""The getting-started guide (/welcome): new people see it once after their
first sign-in (whichever way), a requested page wins, marking it seen is a
CSRF-protected POST, it never shows the deploy key, and people who used
WebManager before it existed are never sent there."""

import os
import re
import sqlite3
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from tests import test_app as base
from tests.test_accounts import AccountsBase, PASSWORD, response
from webmanager import github
from webmanager.db import get_db, migrate_structure

HOST = "https://webmanager.example"


class WelcomeBase(AccountsBase):
    google_claims = base.WebManagerTestCase.google_claims
    google_callback = base.WebManagerTestCase.google_callback

    def welcomed_at(self, email):
        return self.user(email)["welcomed_at"]

    def mark_seen(self, go="skip", host="http://localhost"):
        with self.client.session_transaction(base_url=host) as session:
            session["_csrf_token"] = "tok"
        return self.client.post("/welcome/seen", data={"_csrf_token": "tok", "go": go}, base_url=host)


class FirstSignInTests(WelcomeBase):
    def test_google_first_sign_in_goes_to_the_guide_once(self):
        self.app.config["GOOGLE_CLIENT_ID"] = "id.apps.googleusercontent.com"
        self.app.config["GOOGLE_CLIENT_SECRET"] = "secret"
        self.configure(password=False, open_signup=True)
        claims = self.google_claims(sub="new-sub", email="new@example.com")
        self.assertEqual(self.google_callback(claims).headers["Location"], "/welcome")
        self.assertIsNone(self.welcomed_at("new@example.com"))
        answer = self.mark_seen("start")
        self.assertEqual(answer.headers["Location"], "/new")
        self.assertIsNotNone(self.welcomed_at("new@example.com"))
        with self.client.session_transaction() as session:
            session.clear()
        self.assertEqual(self.google_callback(claims).headers["Location"], "/")

    def test_github_first_sign_in_goes_to_the_guide(self):
        self.configure(password=False, github_on=True)
        answer = self.client.get("/auth/github", base_url=HOST)
        state = parse_qs(urlsplit(answer.headers["Location"]).query)["state"][0]
        emails = [{"email": "gh@example.com", "verified": True, "primary": True}]

        def api(method, url, **kwargs):
            return response(200, emails if url.endswith("/user/emails") else {"id": 99, "login": "gh"})

        with patch.object(github.requests, "post", return_value=response(200, {"access_token": "gho_x"})), \
                patch.object(github.requests, "request", side_effect=api):
            answer = self.client.get(f"/github/callback?code=abc&state={state}", base_url=HOST)
        self.assertEqual(answer.headers["Location"], "/welcome")
        self.mark_seen("skip", host=HOST)
        self.assertIsNotNone(self.welcomed_at("gh@example.com"))

    def test_confirming_an_email_sign_up_goes_to_the_guide_and_skip_ends_it(self):
        self.configure()
        self.signup("dana@example.com")
        page = self.client.get(self.link("/auth/verify")).get_data(as_text=True)
        token = re.search(r'name="token" value="([^"]+)"', page).group(1)
        answer = self.client.post("/auth/verify", data={"_csrf_token": self.csrf(), "token": token})
        self.assertEqual(answer.headers["Location"], "/welcome")
        self.assertEqual(self.mark_seen("skip").headers["Location"], "/")
        with self.client.session_transaction() as session:
            session.clear()
        answer = self.client.post("/auth/password", data={"_csrf_token": self.csrf(), "email": "dana@example.com",
                                                          "password": PASSWORD})
        self.assertEqual(answer.headers["Location"], "/")

    def test_a_requested_page_wins_and_the_dashboard_shows_a_note(self):
        self.configure()
        self.signup("dana@example.com")
        page = self.client.get(self.link("/auth/verify")).get_data(as_text=True)
        token = re.search(r'name="token" value="([^"]+)"', page).group(1)
        self.client.post("/auth/verify", data={"_csrf_token": self.csrf(), "token": token})
        with self.client.session_transaction() as session:
            session.clear()
        answer = self.client.post("/auth/password", data={"_csrf_token": self.csrf(), "email": "dana@example.com",
                                                          "password": PASSWORD, "next": "/teams"})
        self.assertEqual(answer.headers["Location"], "/teams")
        page = self.client.get("/").get_data(as_text=True)
        self.assertIn("data-welcome-note", page)
        self.assertIn("See the getting-started guide", page)
        self.mark_seen()
        self.assertNotIn("data-welcome-note", self.client.get("/").get_data(as_text=True))

    def test_existing_people_are_not_sent_there(self):
        self.login_user(self.admin)
        self.assertNotIn("data-welcome-note", self.client.get("/").get_data(as_text=True))


class MigrationTests(unittest.TestCase):
    def test_everyone_there_before_the_column_counts_as_welcomed(self):
        case = base.WebManagerTestCase()
        case.setUp()
        self.addCleanup(case.tearDown)
        with case.app.app_context():
            database = get_db()
            database.execute("ALTER TABLE users DROP COLUMN welcomed_at")
            database.execute("INSERT INTO users (username, password_hash, email) VALUES ('old', 'x', 'old@example.com')")
            database.commit()
            migrate_structure(database)
            database.commit()
            row = database.execute("SELECT welcomed_at FROM users WHERE username = 'old'").fetchone()
            self.assertIsNotNone(row["welcomed_at"])
            database.execute("INSERT INTO users (username, password_hash, email) VALUES ('new', 'x', 'new@example.com')")
            migrate_structure(database)
            row = database.execute("SELECT welcomed_at FROM users WHERE username = 'new'").fetchone()
            self.assertIsNone(row["welcomed_at"], "a later sign-up starts with it empty")


class PageTests(WelcomeBase):
    def setUp(self):
        super().setUp()
        self.member = self.add_user("dana", "dana@example.com", welcomed=False)
        self.login_user(self.member)

    def page(self):
        answer = self.client.get("/welcome")
        self.assertEqual(answer.status_code, 200)
        return answer.get_data(as_text=True)

    def test_works_with_no_sites_and_opening_it_marks_nothing(self):
        page = self.page()
        self.assertIn("Put a website online", page)
        self.assertIn('href="/new"', page)
        self.assertIn('href="/docs#deploy"', page)
        self.assertIn('href="/account"', page)
        self.assertIn("Get started", page)
        self.assertIn("Skip for now", page)
        self.assertIsNone(self.welcomed_at("dana@example.com"))

    def test_first_name(self):
        with self.app.app_context():
            get_db().execute("UPDATE users SET display_name = 'Dana Scully' WHERE id = ?", (self.member,))
            get_db().commit()
        self.assertIn("Welcome to WebManager, Dana!", self.page())

    def test_the_app_part_follows_app_hosting(self):
        self.app.config["APPS_ENABLED"] = False
        self.assertNotIn("Run an app", self.page())
        self.app.config["APPS_ENABLED"] = True
        self.assertNotIn("Run an app", self.page(), "this person can't create apps")
        self.login_user(self.admin)
        page = self.page()
        self.assertIn("Run an app", page)
        self.assertIn('href="/docs#sites-vs-apps"', page)
        self.assertIn('href="/docs#apps"', page)

    def test_the_github_part(self):
        page = self.page()
        self.assertNotIn("Connect GitHub", page)
        self.assertNotIn("System →", page)
        self.login_user(self.admin)
        self.assertIn("set it up under System → Settings → GitHub", self.page())
        self.login_user(self.member)
        self.configure(password=False, github_on=True)
        page = self.page()
        self.assertIn("Connect GitHub", page)
        self.assertIn('href="/github/connect"', page)
        with self.app.test_request_context():
            get_db().execute("UPDATE users SET github_token = ?, github_login = 'dana-gh' WHERE id = ?",
                             (github.encrypt("gho_x"), self.member))
            get_db().commit()
        self.assertIn("Connected as <strong>@dana-gh</strong>", self.page())

    def test_no_deploy_key_or_ssh_steps(self):
        home = Path(self.temp_directory.name) / "home"
        (home / ".ssh").mkdir(parents=True)
        (home / ".ssh" / "id_ed25519.pub").write_text("ssh-ed25519 AAAAWELCOMEKEY x\n", encoding="utf-8")
        with patch.dict(os.environ, {"HOME": str(home)}):
            page = self.page()
        self.assertNotIn("AAAAWELCOMEKEY", page)
        self.assertNotIn("deploy key", page.lower())
        self.assertNotIn("SSH", page)

    def test_marking_it_seen_needs_a_post_with_a_valid_csrf_token(self):
        self.assertEqual(self.client.get("/welcome/seen").status_code, 405)
        answer = self.client.post("/welcome/seen", data={"go": "skip"})
        self.assertIn(answer.status_code, (400, 403))
        answer = self.client.post("/welcome/seen", data={"_csrf_token": "wrong", "go": "skip"})
        self.assertIn(answer.status_code, (400, 403))
        self.assertIsNone(self.welcomed_at("dana@example.com"))
        self.mark_seen()
        self.assertIsNotNone(self.welcomed_at("dana@example.com"))

    def test_links_to_it(self):
        self.assertIn('href="/welcome"', self.client.get("/account").get_data(as_text=True))
        self.assertIn('href="/welcome"', self.client.get("/docs").get_data(as_text=True))
        self.assertIn("Getting started guide", self.client.get("/").get_data(as_text=True))


if __name__ == "__main__":
    unittest.main()
