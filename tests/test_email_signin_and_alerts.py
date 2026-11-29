"""Email through the SMTP server (System → Settings → Email): sign-in links
that need no password, and alerts each person chooses to get by webhook, by
email, or both."""

import json
import unittest
from unittest.mock import MagicMock, patch

from tests.test_accounts import AccountsBase
from tests.test_user_webhooks import PUBLIC
from webmanager import accounts, mailer, notifications
from webmanager.db import get_db, set_setting


class SignInLinkBase(AccountsBase):
    def configure_links(self, open_signup=False, mail=True):
        self.configure(password=False, open_signup=open_signup, mail=mail)
        with self.app.app_context():
            set_setting(get_db(), "signin_email_link", "1")
            get_db().commit()

    def ask(self, email):
        return self.client.post("/auth/email-link/send", data={"_csrf_token": self.csrf(), "email": email},
                                follow_redirects=True).get_data(as_text=True)

    def use(self, path):
        token = path.split("token=", 1)[1]
        return self.client.post("/auth/email-link", data={"_csrf_token": self.csrf(), "token": token},
                                follow_redirects=True).get_data(as_text=True)


class SignInLinkTests(SignInLinkBase):
    def test_off_by_default(self):
        self.configure(password=False)
        self.assertNotIn("data-email-link", self.client.get("/auth/login").get_data(as_text=True))
        response = self.client.post("/auth/email-link/send", data={"_csrf_token": self.csrf(),
                                                                   "email": "root@example.com"})
        self.assertEqual(response.status_code, 404)
        self.assertEqual(self.sent, [])

    def test_needs_email_set_up(self):
        self.configure_links(mail=False)
        self.assertNotIn("data-email-link", self.client.get("/auth/login").get_data(as_text=True))

    def test_an_existing_account_signs_in_once_with_the_link(self):
        self.configure_links()
        page = self.client.get("/auth/login").get_data(as_text=True)
        self.assertIn("Email me a sign-in link", page)
        self.assertIn("If that address can sign in here", self.ask("Root@Example.com"))
        to, subject, _body = self.sent[-1]
        self.assertEqual((to, subject), ("root@example.com", "Your WebManager sign-in link"))
        path = self.link("/auth/email-link?token=")
        # Opening the link (a mail scanner, say) only shows a button.
        page = self.client.get(path).get_data(as_text=True)
        self.assertIn("Sign in to WebManager as <strong>root@example.com</strong>", page)
        self.assertIsNone(self.signed_in())
        self.use(path)
        self.assertEqual(self.signed_in(), self.admin)
        # It works once.
        with self.client.session_transaction() as session:
            session.clear()
        self.assertIn("already used", self.use(path))
        self.assertIsNone(self.signed_in())

    def test_unknown_addresses_get_nothing_unless_sign_up_is_open(self):
        self.configure_links()
        self.assertIn("If that address can sign in here", self.ask("stranger@example.com"))
        self.assertEqual(self.sent, [], "never says whether the address has an account")

        self.configure_links(open_signup=True, mail=False)  # email is already set up
        self.ask("new.person@example.com")
        path = self.link("/auth/email-link?token=")
        self.assertIn("Create a WebManager account for", self.client.get(path).get_data(as_text=True))
        self.use(path)
        user = self.user("new.person@example.com")
        self.assertEqual((user["auth_provider"], bool(user["email_verified_at"]), user["is_admin"]),
                         ("email", True, 0))
        self.assertFalse(accounts.has_password(user))
        self.assertEqual(self.signed_in(), user["id"])
        with self.client.session_transaction() as session:
            session.clear()
        self.assertIn("already used", self.use(path), "a second use doesn't make a second account")

    def test_disabled_tampered_and_expired(self):
        self.configure_links()
        dana = self.add_user("dana", "dana@example.com", is_active=False)
        self.ask("dana@example.com")
        self.assertEqual(self.sent, [])
        with self.app.app_context():
            get_db().execute("UPDATE users SET is_active = 1 WHERE id = ?", (dana,))
            get_db().commit()
        self.ask("dana@example.com")
        path = self.link("/auth/email-link?token=")
        self.assertIn("expired or isn&#39;t valid", self.client.get(path + "x", follow_redirects=True)
                      .get_data(as_text=True))
        with patch.object(accounts, "LINK_MAX_AGE", -1):
            self.assertIn("expired", self.use(path))
        with self.app.app_context():
            get_db().execute("UPDATE users SET is_active = 0 WHERE id = ?", (dana,))
            get_db().commit()
        self.use(path)
        self.assertIsNone(self.signed_in(), "a link sent before the account was disabled doesn't work")

    def test_rate_limited_and_needs_the_form_token(self):
        self.configure_links()
        for _ in range(8):
            self.ask("root@example.com")
        self.assertEqual(len(self.sent), 5)
        response = self.client.post("/auth/email-link/send", data={"email": "root@example.com"})
        self.assertIn(response.status_code, (400, 403))

    def test_super_admins_turn_it_on(self):
        self.configure(password=False)
        self.login_user(self.admin)
        self.client.post("/admin/signin", data={"_csrf_token": self.csrf(), "signin_email_link": "1"})
        with self.app.app_context():
            self.assertTrue(accounts.policy(get_db())["email_link"])
        page = self.client.get("/admin/?section=updates").get_data(as_text=True)
        self.assertIn('name="signin_email_link" value="1" checked', page)


class SingleUseLinkTests(SignInLinkBase):
    def sign_out(self):
        with self.client.session_transaction() as session:
            session.clear()

    def test_a_link_works_once_even_when_the_last_sign_in_time_doesnt_change(self):
        self.configure_links()
        with self.app.app_context():
            before = get_db().execute("SELECT last_login_at FROM users WHERE id = ?", (self.admin,)).fetchone()[0]
        self.ask("root@example.com")
        path = self.link("/auth/email-link?token=")
        self.use(path)
        self.assertEqual(self.signed_in(), self.admin)
        # As if signing in had written nothing (what a replica does).
        with self.app.app_context():
            get_db().execute("UPDATE users SET last_login_at = ? WHERE id = ?", (before, self.admin))
            get_db().commit()
        self.sign_out()
        self.assertIn("already used", self.client.get(path, follow_redirects=True).get_data(as_text=True))
        self.assertIn("already used", self.use(path))
        self.assertIsNone(self.signed_in())

    def test_a_replica_never_signs_anyone_in_with_a_link(self):
        self.configure_links()
        self.ask("root@example.com")
        path = self.link("/auth/email-link?token=")
        with patch("webmanager.auth.on_replica", return_value=True):
            page = self.use(path)
        self.assertIn("work on the main server only", page)
        self.assertIsNone(self.signed_in())
        self.use(path)
        self.assertEqual(self.signed_in(), self.admin, "still usable once on the main server")

    def test_the_confirmation_and_reset_links_sign_in_once_too(self):
        self.configure(password=True)
        self.client.post("/auth/signup", data={"_csrf_token": self.csrf(), "email": "dana@example.com",
                                               "password": "correct horse battery",
                                               "password_again": "correct horse battery"})
        token = self.link("/auth/verify").split("token=", 1)[1]
        self.client.post("/auth/verify", data={"_csrf_token": self.csrf(), "token": token})
        dana = self.user("dana@example.com")["id"]
        self.assertEqual(self.signed_in(), dana)
        self.sign_out()
        page = self.client.post("/auth/verify", data={"_csrf_token": self.csrf(), "token": token},
                                follow_redirects=True).get_data(as_text=True)
        self.assertIn("already used", page)
        self.assertIsNone(self.signed_in())
        self.client.post("/auth/forgot", data={"_csrf_token": self.csrf(), "email": "dana@example.com"})
        token = self.link("/auth/reset").split("token=", 1)[1]
        with patch("webmanager.auth.on_replica", return_value=True):
            page = self.client.post("/auth/reset", data={
                "_csrf_token": self.csrf(), "token": token, "password": "another fine password",
                "password_again": "another fine password"}, follow_redirects=True).get_data(as_text=True)
        self.assertIn("only works on the main server", page)
        self.assertIsNone(self.signed_in())


class AlertChoiceTests(AccountsBase):
    def setUp(self):
        super().setUp()
        self.alice = self.add_user("alice", "alice@example.com")
        self.delivered = []
        for patcher in (
            patch.object(notifications, "deliver",
                         side_effect=lambda url, **message: self.delivered.append(("webhook", url, message))
                         or (True, "Delivered (HTTP 204).")),
            patch.object(notifications.threading, "Thread",
                         side_effect=lambda target, **kwargs: MagicMock(start=target)),
            patch.object(notifications.socket, "getaddrinfo", return_value=PUBLIC),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def choose(self, user_id, webhook_url="", **boxes):
        self.login_user(user_id)
        return self.client.post("/account/notifications", data={
            "_csrf_token": self.csrf(), "prefs": "1", "webhook_url": webhook_url,
            **{key: "1" for key, on in boxes.items() if on}}, follow_redirects=True).get_data(as_text=True)

    def emails(self):
        return [(to, subject) for to, subject, _body in self.sent]

    def test_email_needs_email_set_up(self):
        self.configure(password=False, mail=False)
        page = self.choose(self.alice, email_sites=True)
        self.assertIn("Email isn&#39;t set up on this server yet", page)
        page = self.client.get("/account").get_data(as_text=True)
        self.assertIn('name="email_sites" value="1"  disabled', page)
        self.assertIn("Email alerts need email set up", page)

    def test_each_kind_goes_the_ways_chosen(self):
        self.configure(password=False)
        page = self.choose(self.alice, "https://hooks.example/alice", webhook_sources=True, email_sites=True,
                           email_server=True)
        self.assertIn("Your notifications are on (by webhook and by email)", page)
        with self.app.app_context():
            prefs = notifications.user_prefs(get_db().execute("SELECT * FROM users WHERE id = ?",
                                                              (self.alice,)).fetchone())
        self.assertEqual(prefs, {"webhook": {"sources"}, "email": {"sites"}}, "only admins get server alerts")
        notifier = self.app.extensions["notifier"]
        notifier.send("site_down", "Shop is down", "shop.example is not answering", "error",
                      details=[("Site", "Shop"), ("Problem", "HTTP 502")], link="https://wm.example/sites/1",
                      owners=[self.alice])
        self.assertEqual(self.emails(), [("alice@example.com", "[WebManager] Shop is down")])
        self.assertEqual(self.delivered, [])
        body = self.sent[-1][2]
        self.assertIn("Problem  HTTP 502", body)
        self.assertIn("Open in WebManager: https://wm.example/sites/1", body)
        notifier.send("source_update_failed", "Update failed", "x", "error", owners=[self.alice])
        self.assertEqual([url for _kind, url, _message in self.delivered], ["https://hooks.example/alice"])
        self.assertEqual(len(self.sent), 1, "not chosen for email")
        # Turned off entirely.
        self.assertIn("Your notifications are off", self.choose(self.alice))
        self.sent.clear()
        notifier.send("site_down", "Shop is down", "x", "error", owners=[self.alice])
        self.assertEqual(self.sent, [])

    def test_people_with_a_webhook_from_before_keep_getting_everything_there(self):
        self.configure(password=False)
        with self.app.app_context():
            get_db().execute("UPDATE users SET notify_webhook_url = 'https://hooks.example/old' WHERE id = ?",
                             (self.alice,))
            get_db().commit()
        notifier = self.app.extensions["notifier"]
        for event in ("site_down", "site_back", "source_update_waiting"):
            notifier.send(event, "x", "y", "info", owners=[self.alice])
        self.assertEqual(len(self.delivered), 3)
        self.assertEqual(self.sent, [])

    def test_super_admins_can_get_everything_by_email(self):
        self.configure(password=False)
        self.choose(self.admin, email_server=True)
        notifier = self.app.extensions["notifier"]
        notifier.send("backup_failed", "The backup failed", "disk full", "error")
        self.assertEqual(self.emails(), [("root@example.com", "[WebManager] The backup failed")])
        # Once per address, even when the admin also owns the site and chose it.
        self.choose(self.admin, email_server=True, email_sites=True)
        self.sent.clear()
        notifier.send("site_down", "Shop is down", "x", "error", owners=[self.admin])
        self.assertEqual(len(self.sent), 1)
        # A message only for the owners never goes to the admins' "everything".
        self.sent.clear()
        notifier.send("site_down", "Alice's shop is down", "x", "error", owners=[self.alice], admin=False)
        self.assertEqual(self.sent, [])
        # A disabled admin gets nothing.
        with self.app.app_context():
            get_db().execute("UPDATE users SET is_active = 0 WHERE id = ?", (self.admin,))
            get_db().commit()
        notifier.send("backup_failed", "The backup failed", "disk full", "error")
        self.assertEqual(self.sent, [])

    def test_send_a_test_goes_each_way_and_email_is_scrubbed(self):
        self.configure(password=False)
        self.choose(self.alice, "https://hooks.example/alice", webhook_sites=True, email_sites=True)
        opener = MagicMock()
        opener.open.return_value.__enter__.return_value.status = 204
        with patch.object(notifications, "_pinned_opener", return_value=opener):
            page = self.client.post("/account/notifications/test", data={"_csrf_token": self.csrf()},
                                    follow_redirects=True).get_data(as_text=True)
        self.assertIn("Email test sent", page)
        self.assertEqual(self.sent[-1][:2], ("alice@example.com", "[WebManager] TEST: example-shop is down"))
        subject, body = notifications.email_text(
            {"title": "Bad\r\nBcc: x@example.com", "text": "token=abc123 secret", "level": "error",
             "details": [("Key", "password=hunter2")]},
            {"server": "s", "role": "primary", "version": "1"})
        self.assertNotIn("\n", subject)
        self.assertNotIn("hunter2", body)
        self.assertNotIn("abc123", body)

    def test_mail_failures_are_logged_never_raised(self):
        self.configure(password=False)
        self.choose(self.alice, email_sites=True)
        with patch.object(mailer, "send", side_effect=mailer.MailError("Couldn't reach the mail server.")), \
                self.assertLogs("webmanager", "WARNING") as logs:
            self.app.extensions["notifier"].send("site_down", "Shop is down", "x", "error", owners=[self.alice])
        self.assertIn("Couldn't reach the mail server", "\n".join(logs.output))


if __name__ == "__main__":
    unittest.main()
