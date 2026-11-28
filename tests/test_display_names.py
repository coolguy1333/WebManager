"""A display name is chosen by the person, so it can't be trusted on its own:
the Logs show the account's email next to it, and nobody may be called
"WebManager", the name of everything WebManager does by itself."""

import html
import unittest

from tests import test_app as base
from webmanager import activity
from webmanager.db import get_db


class Case(unittest.TestCase):
    setUp_base = base.WebManagerTestCase.setUp
    tearDown = base.WebManagerTestCase.tearDown
    add_user = base.WebManagerTestCase.add_user
    login_user = base.WebManagerTestCase.login_user
    csrf = base.WebManagerTestCase.csrf
    google_callback = base.WebManagerTestCase.google_callback
    google_claims = base.WebManagerTestCase.google_claims

    def setUp(self):
        self.setUp_base()
        self.root = self.add_user("root", "root@example.com", is_admin=True)
        self.mallory = self.add_user("mallory", "mallory@example.com")

    def name_of(self, user_id):
        with self.app.app_context():
            return get_db().execute("SELECT display_name FROM users WHERE id = ?", (user_id,)).fetchone()[0]


class ReservedNameTests(Case):
    def test_look_alikes_are_reserved(self):
        for name in ("WebManager", "webmanager", "WEB MANAGER", "Web-Manager", "Ｗｅｂ Ｍａｎａｇｅｒ",
                     "Web​Manager", " webmanager "):
            with self.subTest(name=name):
                self.assertTrue(activity.is_reserved_name(name))
        for name in ("WebManager Fan", "Web", "Alice", ""):
            with self.subTest(name=name):
                self.assertFalse(activity.is_reserved_name(name))

    def test_your_account_refuses_it(self):
        self.login_user(self.mallory)
        response = self.client.post("/account", data={"_csrf_token": self.csrf(), "display_name": "Webmanager"},
                                    follow_redirects=True)
        self.assertIn("reserved for WebManager", html.unescape(response.get_data(as_text=True)))
        self.assertIsNone(self.name_of(self.mallory))

    def test_a_super_admin_edit_refuses_it_too(self):
        self.login_user(self.root)
        response = self.client.post(f"/admin/users/{self.mallory}", data={
            "_csrf_token": self.csrf(), "is_active": "on", "username": "mallory", "display_name": "WebManager",
        }, follow_redirects=True)
        self.assertIn("reserved for WebManager", html.unescape(response.get_data(as_text=True)))
        self.assertIsNone(self.name_of(self.mallory))

    def test_a_google_name_cannot_be_it(self):
        self.app.config["GOOGLE_ALLOWED_EMAILS"] = "new@example.com"
        self.google_callback(self.google_claims(sub="new-sub", email="new@example.com", name="WebManager"))
        with self.app.app_context():
            row = get_db().execute("SELECT display_name FROM users WHERE email = 'new@example.com'").fetchone()
        self.assertEqual(row["display_name"], "new@example.com")


class LogsShowTheAccountTests(Case):
    def test_the_email_is_shown_next_to_a_chosen_name(self):
        with self.app.app_context():
            database = get_db()
            database.execute("UPDATE users SET display_name = 'Root Admin' WHERE id = ?", (self.mallory,))
            database.commit()
            user = database.execute("SELECT * FROM users WHERE id = ?", (self.mallory,)).fetchone()
            activity.record(database, "Deleted a site", user=user)
            activity.record(database, "Made a backup")  # WebManager itself
        self.login_user(self.root)
        page = html.unescape(self.client.get("/admin/activity").get_data(as_text=True))
        self.assertIn("Root Admin", page)
        self.assertIn("mallory@example.com", page)
        self.assertIn('<span class="badge">WebManager</span>', page)

    def test_a_deleted_account_says_so(self):
        with self.app.app_context():
            database = get_db()
            user = database.execute("SELECT * FROM users WHERE id = ?", (self.mallory,)).fetchone()
            activity.record(database, "Did something", user=user)
            database.execute("DELETE FROM users WHERE id = ?", (self.mallory,))
            database.commit()
        self.login_user(self.root)
        page = self.client.get("/admin/activity").get_data(as_text=True)
        self.assertIn(f"deleted account #{self.mallory}", page)

    def test_searching_by_email_finds_the_entries(self):
        with self.app.app_context():
            database = get_db()
            database.execute("UPDATE users SET display_name = 'Someone Else' WHERE id = ?", (self.mallory,))
            user = database.execute("SELECT * FROM users WHERE id = ?", (self.mallory,)).fetchone()
            activity.record(database, "Changed a site", user=user)
        self.login_user(self.root)
        page = self.client.get("/admin/activity?q=mallory@example").get_data(as_text=True)
        self.assertIn("Changed a site", page)


if __name__ == "__main__":
    unittest.main()
