"""The feedback form: the sender gets a copy of what they sent, the people
who answer feedback (super admins, and teams with "Answer feedback") get it in
their inbox and by email, and every reply or status change emails the sender."""

import unittest
from unittest.mock import MagicMock, patch

from tests.test_accounts import AccountsBase
from webmanager import feedback
from webmanager.db import get_db


class FeedbackBase(AccountsBase):
    def setUp(self):
        super().setUp()
        self.alice = self.add_user("alice", "alice@example.com")
        self.bob = self.add_user("bob", "bob@example.com")
        thread = patch.object(feedback.threading, "Thread", side_effect=lambda target, **kw: MagicMock(start=target))
        thread.start()
        self.addCleanup(thread.stop)

    def mail_on(self):
        self.configure(password=False)

    def send(self, user_id, **fields):
        self.login_user(user_id)
        data = {"_csrf_token": self.csrf(), "category": "problem", "subject": "The site does not start",
                "message": "It says 502 when I open it.", **fields}
        return self.client.post("/feedback", data=data, follow_redirects=True)

    def item(self, subject="The site does not start"):
        with self.app.app_context():
            return get_db().execute("SELECT * FROM feedback WHERE subject = ?", (subject,)).fetchone()

    def to(self, address):
        return [(subject, body) for to, subject, body in self.sent if to == address]


class SendTests(FeedbackBase):
    def test_the_sender_gets_a_copy_of_everything_and_the_team_is_told(self):
        self.mail_on()
        root = self.make_site(self.alice)
        page = self.send(self.alice, site_id=str(root), rating="2").get_data(as_text=True)
        self.assertIn("a copy is on its way to alice@example.com", page)
        row = self.item()
        self.assertEqual((row["status"], row["category"], row["site_id"], row["rating"]), ("open", "problem", root, 2))
        (subject, body), = self.to("alice@example.com")
        self.assertEqual(subject, "Your feedback: The site does not start")
        for part in ("Something's broken", "The site does not start", "Site:     Shop", "Ease of use: 2 of 5 (Hard)",
                     "It says 502 when I open it.", f"/feedback/{row['id']}"):
            self.assertIn(part, body)
        (subject, body), = self.to("root@example.com")
        self.assertEqual(subject, "Feedback: The site does not start")
        self.assertIn("alice (alice@example.com) sent new feedback", body)
        self.assertEqual(self.to("bob@example.com"), [], "only the people who answer feedback")

    def make_site(self, owner):
        from pathlib import Path

        from tests import test_app as base

        root = Path(self.temp_directory.name) / f"repo-{owner}" / "public"
        root.mkdir(parents=True)
        (root / "index.html").write_text("hi", encoding="utf-8")
        repository = base.WebManagerTestCase.add_repository(self, owner, root)
        site = base.WebManagerTestCase.add_site(self, owner, repository, root, port=43900 + owner)
        with self.app.app_context():
            get_db().execute("UPDATE sites SET name = 'Shop' WHERE id = ?", (site,))
            get_db().commit()
        return site

    def test_checks_and_limits(self):
        self.mail_on()
        bobs = self.make_site(self.bob)
        cases = [({"category": "rant"}, "Choose what kind"), ({"subject": "x"}, "Give it a subject"),
                 ({"message": "hi"}, "Write a message"), ({"site_id": str(bobs)}, "one of your own sites"),
                 ({"rating": "9"}, "Rate it from 1 to 5")]
        for fields, problem in cases:
            with self.subTest(fields=fields):
                response = self.send(self.alice, **fields)
                self.assertEqual(response.status_code, 422)
                self.assertIn(problem, response.get_data(as_text=True))
        self.assertIsNone(self.item())
        for number in range(feedback.PER_HOUR):
            self.send(self.alice, subject=f"Idea {number}")
        self.assertIn("a lot of feedback in one hour", self.send(self.alice, subject="One more").get_data(as_text=True))
        self.client.post("/auth/logout", data={"_csrf_token": self.csrf()})
        with self.client.session_transaction() as session:
            session.clear()
        response = self.client.post("/feedback", data={"_csrf_token": self.csrf(), "category": "idea",
                                                       "subject": "Anon", "message": "hello there"})
        self.assertIn("/auth/login", response.headers["Location"])

    def test_without_email_it_still_works(self):
        page = self.send(self.alice).get_data(as_text=True)
        self.assertIn("Replies show up here", page)
        self.assertEqual(self.sent, [])
        self.assertIsNotNone(self.item())

    def test_what_people_type_is_shown_as_text(self):
        self.send(self.alice, subject="<script>alert(1)</script>", message="<img src=x onerror=alert(1)>")
        row = self.item("<script>alert(1)</script>")
        page = self.client.get(f"/feedback/{row['id']}").get_data(as_text=True)
        self.assertNotIn("<script>alert(1)</script>", page)
        self.assertIn("&lt;img src=x onerror=alert(1)&gt;", page)


class AnswerTests(FeedbackBase):
    def test_replies_and_status_changes_email_the_sender(self):
        self.mail_on()
        self.send(self.alice)
        row = self.item()
        self.sent.clear()
        self.login_user(self.admin)
        inbox = self.client.get("/feedback/inbox").get_data(as_text=True)
        self.assertIn("The site does not start", inbox)
        self.assertIn("alice@example.com", inbox)
        self.client.post(f"/feedback/{row['id']}/reply", data={"_csrf_token": self.csrf(),
                                                               "body": "Restart it from its page."})
        self.assertEqual(self.item()["status"], "answered")
        (subject, body), = self.to("alice@example.com")
        self.assertEqual(subject, "Reply to your feedback: The site does not start")
        self.assertIn("root replied", body)
        self.assertIn("Restart it from its page.", body)
        # The sender sees it and answers back: waiting for the team again.
        self.sent.clear()
        self.login_user(self.alice)
        page = self.client.get(f"/feedback/{row['id']}").get_data(as_text=True)
        self.assertIn("Restart it from its page.", page)
        self.assertIn("WebManager team", page)
        self.client.post(f"/feedback/{row['id']}/reply", data={"_csrf_token": self.csrf(), "body": "Worked, thanks"})
        self.assertEqual(self.item()["status"], "open")
        self.assertEqual([to for to, _s, _b in self.sent], ["root@example.com"])
        # A status change by the team is emailed; the sender marking it solved isn't.
        self.sent.clear()
        self.login_user(self.admin)
        self.client.post(f"/feedback/{row['id']}/status", data={"_csrf_token": self.csrf(), "status": "closed"})
        (subject, body), = self.to("alice@example.com")
        self.assertEqual(subject, "Your feedback is closed: The site does not start")
        self.login_user(self.alice)
        self.client.post(f"/feedback/{row['id']}/status", data={"_csrf_token": self.csrf(), "status": "open"})
        self.client.post(f"/feedback/{row['id']}/status", data={"_csrf_token": self.csrf(), "status": "closed"})
        self.assertEqual(self.item()["status"], "closed")
        self.assertEqual(len(self.to("alice@example.com")), 1)
        response = self.client.post(f"/feedback/{row['id']}/status", data={"_csrf_token": self.csrf(),
                                                                          "status": "answered"})
        self.assertEqual(response.status_code, 400, "only the team marks it answered")

    def test_a_team_with_the_permission_answers_and_others_see_nothing(self):
        self.mail_on()
        self.send(self.alice)
        row = self.item()
        self.login_user(self.bob)
        self.assertEqual(self.client.get("/feedback/inbox").status_code, 403)
        self.assertEqual(self.client.get(f"/feedback/{row['id']}").status_code, 404)
        self.assertEqual(self.client.post(f"/feedback/{row['id']}/reply", data={
            "_csrf_token": self.csrf(), "body": "x"}).status_code, 404)
        self.assertNotIn("Inbox", self.client.get("/feedback").get_data(as_text=True))
        with self.app.app_context():
            database = get_db()
            group = database.execute("INSERT INTO groups (name) VALUES ('Support')").lastrowid
            database.execute("INSERT INTO group_permissions (group_id, permission_code) VALUES (?, 'feedback.manage')",
                             (group,))
            database.execute("INSERT INTO user_groups (user_id, group_id) VALUES (?, ?)", (self.bob, group))
            database.commit()
        self.assertEqual(self.client.get("/feedback/inbox").status_code, 200)
        self.assertIn("1 waiting", self.client.get("/feedback").get_data(as_text=True))
        self.sent.clear()
        self.client.post(f"/feedback/{row['id']}/reply", data={"_csrf_token": self.csrf(), "body": "On it."})
        self.assertEqual([to for to, _s, _b in self.sent], ["alice@example.com"])
        # New feedback now reaches bob too, unless he turns the emails off.
        self.sent.clear()
        self.send(self.alice, subject="Second one")
        self.assertEqual(sorted(to for to, _s, _b in self.sent),
                         ["alice@example.com", "bob@example.com", "root@example.com"])
        self.login_user(self.bob)
        self.client.post("/feedback/inbox/email", data={"_csrf_token": self.csrf()})
        self.sent.clear()
        self.send(self.alice, subject="Third one")
        self.assertEqual(sorted(to for to, _s, _b in self.sent), ["alice@example.com", "root@example.com"])

    def test_deleting_the_account_deletes_its_feedback(self):
        self.send(self.alice)
        self.login_user(self.admin)
        self.client.post(f"/admin/users/{self.alice}/delete", data={"_csrf_token": self.csrf()})
        with self.app.app_context():
            self.assertEqual(get_db().execute("SELECT COUNT(*) FROM feedback").fetchone()[0], 0)
            self.assertEqual(get_db().execute("SELECT COUNT(*) FROM feedback_messages").fetchone()[0], 0)

    def test_mail_failures_never_lose_feedback(self):
        from webmanager import mailer

        self.mail_on()
        with patch.object(mailer, "send", side_effect=mailer.MailError("down")), \
                self.assertLogs("webmanager", "WARNING"):
            self.send(self.alice)
        self.assertIsNotNone(self.item())


if __name__ == "__main__":
    unittest.main()
