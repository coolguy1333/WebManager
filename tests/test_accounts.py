"""Signing up and signing in with an email and password, or with GitHub."""

import re
import unittest
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlsplit

from werkzeug.security import generate_password_hash

from tests import test_app as base
from webmanager import accounts, github, mailer
from webmanager.db import get_db

PASSWORD = "correct horse battery"


def response(status=200, payload=None):
    answer = MagicMock()
    answer.status_code = status
    answer.ok = status < 400
    answer.json.return_value = payload
    return answer


class AccountsBase(unittest.TestCase):
    setUp_base = base.WebManagerTestCase.setUp
    tearDown = base.WebManagerTestCase.tearDown
    add_user = base.WebManagerTestCase.add_user
    login_user = base.WebManagerTestCase.login_user

    def setUp(self):
        self.setUp_base()
        self.admin = self.add_user("root", "root@example.com", is_admin=True)
        accounts._attempts.clear()
        self.sent = []
        patcher = patch.object(mailer, "send", side_effect=lambda db, to, subject, body: self.sent.append((to, subject, body)))
        patcher.start()
        self.addCleanup(patcher.stop)

    def csrf(self):
        with self.client.session_transaction() as session:
            session.setdefault("_csrf_token", "tok")
            return session["_csrf_token"]

    def configure(self, password=True, github_on=False, open_signup=True, mail=True):
        with self.app.test_request_context():
            database = get_db()
            accounts.save_policy(database, {"signin_password": "1" if password else "",
                                            "signin_github": "1" if github_on else "",
                                            "signup_open": "1" if open_signup else ""})
            if mail:
                database.execute("INSERT INTO app_settings (key, value) VALUES ('smtp_host', 'mail.example.com'), "
                                 "('smtp_from', 'wm@example.com')")
            if github_on:
                github.save_settings(database, "Iv1.0123456789abcdef", "0123456789abcdef0123456789abcdef01234567")
            database.commit()

    def signup(self, email="dana@example.com", password=PASSWORD, again=None, **extra):
        return self.client.post("/auth/signup", data={
            "_csrf_token": self.csrf(), "email": email, "password": password,
            "password_again": password if again is None else again, **extra})

    def link(self, path_start):
        body = self.sent[-1][2]
        url = re.search(r"(https?://\S+)", body).group(1)
        self.assertIn(path_start, url)
        return re.sub(r"^https?://[^/]+", "", url)

    def user(self, email):
        with self.app.app_context():
            return get_db().execute("SELECT * FROM users WHERE email = ? COLLATE NOCASE", (email,)).fetchone()

    def signed_in(self, host="http://localhost"):
        with self.client.session_transaction(base_url=host) as session:
            return session.get("user_id")

    def password_login(self, email="dana@example.com", password=PASSWORD):
        return self.client.post("/auth/password", data={"_csrf_token": self.csrf(), "email": email,
                                                        "password": password}, follow_redirects=True)


class OffByDefaultTests(AccountsBase):
    def test_nothing_changes_until_turned_on(self):
        page = self.client.get("/auth/login").get_data(as_text=True)
        self.assertNotIn('action="/auth/password"', page)
        self.assertNotIn("/auth/signup", page)
        # With Google set up, the sign-up page offers only Google.
        signup = self.client.get("/auth/signup").get_data(as_text=True)
        self.assertIn("Sign up with Google", signup)
        self.assertNotIn('name="password"', signup)
        self.assertNotIn("Sign up with GitHub", signup)
        self.assertEqual(self.client.post("/auth/password", data={"_csrf_token": self.csrf()}).status_code, 404)
        self.assertEqual(self.client.get("/auth/forgot").status_code, 404)
        self.assertEqual(self.client.get("/auth/github").status_code, 302)

    def test_password_signup_needs_email_set_up(self):
        self.configure(mail=False)
        page = self.client.get("/auth/login").get_data(as_text=True)
        self.assertIn('action="/auth/password"', page)  # existing password accounts can still sign in
        self.assertNotIn('name="password_again"', self.client.get("/auth/signup").get_data(as_text=True))
        self.assertEqual(self.signup().status_code, 404)
        self.assertIsNone(self.user("dana@example.com"))

    def test_only_super_admins_change_the_settings(self):
        member = self.add_user("alice", "alice@example.com")
        self.login_user(member)
        for path in ("/admin/signin", "/admin/email", "/admin/email/test"):
            with self.subTest(path=path):
                self.assertEqual(self.client.post(path, data={"_csrf_token": self.csrf(), "signin_password": "1",
                                                              "smtp_host": "evil.example"}).status_code, 403)
        with self.app.test_request_context():
            self.assertFalse(accounts.policy(get_db())["password_login"])


class EmailSignupTests(AccountsBase):
    def test_full_signup(self):
        self.configure()
        answer = self.signup("Dana@Example.com", display_name="Dana")
        self.assertIn("Check your email", answer.get_data(as_text=True))
        self.assertEqual(self.sent[-1][0], "dana@example.com")
        account = self.user("dana@example.com")
        self.assertIsNone(account["email_verified_at"])
        self.assertTrue(account["password_hash"].startswith("scrypt:"))
        self.assertEqual((account["is_admin"], account["auth_provider"], account["display_name"]), (0, "password", "Dana"))
        # Not until the address is confirmed.
        self.assertIn("Confirm your email first", self.password_login().get_data(as_text=True))
        self.assertIsNone(self.signed_in())
        # The link shows a button (a mail scanner opening it changes nothing).
        path = self.link("/auth/verify")
        page = self.client.get(path).get_data(as_text=True)
        self.assertIsNone(self.user("dana@example.com")["email_verified_at"])
        token = re.search(r'name="token" value="([^"]+)"', page).group(1)
        self.client.post("/auth/verify", data={"_csrf_token": self.csrf(), "token": token})
        self.assertEqual(self.signed_in(), account["id"])
        self.assertIsNotNone(self.user("dana@example.com")["email_verified_at"])

    def test_password_sign_in(self):
        self.configure()
        with self.app.app_context():
            database = get_db()
            database.execute("INSERT INTO users (username, email, password_hash, auth_provider, email_verified_at) "
                             "VALUES ('dana', 'dana@example.com', ?, 'password', CURRENT_TIMESTAMP)",
                             (generate_password_hash(PASSWORD),))
            database.commit()
        self.assertIn("don&#39;t match an account", self.password_login(password="wrong one!!").get_data(as_text=True))
        self.assertIn("don&#39;t match an account", self.password_login(email="nobody@example.com").get_data(as_text=True))
        self.password_login("DANA@example.com")
        self.assertEqual(self.signed_in(), self.user("dana@example.com")["id"])

    def test_a_failed_sign_in_keeps_the_email_but_not_in_the_address(self):
        self.configure()
        answer = self.client.post("/auth/password", data={"_csrf_token": self.csrf(), "email": "Who@Example.com",
                                                          "password": "wrong one!!"})
        self.assertNotIn("email", answer.headers["Location"])
        self.assertNotIn("who", answer.headers["Location"].lower())
        page = self.client.get(answer.headers["Location"]).get_data(as_text=True)
        self.assertIn('value="who@example.com"', page)
        # Once: it isn't kept for the next visit.
        self.assertNotIn("who@example.com", self.client.get("/auth/login").get_data(as_text=True))

    def test_google_accounts_cannot_be_signed_into_with_a_password(self):
        self.configure()
        for placeholder in ("legacy-password-hash", "google-sso-only", ""):
            with self.subTest(placeholder=placeholder):
                with self.app.app_context():
                    get_db().execute("UPDATE users SET password_hash = ? WHERE id = ?", (placeholder, self.admin))
                    get_db().commit()
                self.password_login("root@example.com", placeholder or "x")
                self.assertIsNone(self.signed_in())

    def test_signup_never_reveals_or_touches_an_existing_account(self):
        self.configure()
        answer = self.signup("root@example.com")
        self.assertIn("Check your email", answer.get_data(as_text=True))
        self.assertEqual(self.sent[-1][1], "You already have a WebManager account")
        account = self.user("root@example.com")
        self.assertEqual((account["password_hash"], account["is_admin"]), ("legacy-password-hash", 1))

    def test_invited_only_when_not_open(self):
        self.configure(open_signup=False)
        self.app.config["GOOGLE_ALLOWED_EMAILS"] = "dana@example.com"
        self.app.config["GOOGLE_ALLOWED_DOMAINS"] = "team.example"
        self.assertIn("only for invited addresses", self.signup("eve@example.com").get_data(as_text=True))
        self.assertIsNone(self.user("eve@example.com"))
        self.signup("dana@example.com")
        self.signup("sam@team.example")
        self.assertIsNotNone(self.user("dana@example.com"))
        self.assertIsNotNone(self.user("sam@team.example"))

    def test_password_rules(self):
        self.configure()
        cases = {"short": ("short", None), "mismatch": (PASSWORD, "different password"),
                 "email": ("dana@example.com", None), "easy": ("aaaaaaaaaaaa", None)}
        for name, (password, again) in cases.items():
            with self.subTest(name=name):
                answer = self.signup(password=password, again=again)
                self.assertEqual(answer.status_code, 422)
        self.assertIsNone(self.user("dana@example.com"))

    def test_reserved_display_name_is_dropped(self):
        self.configure()
        self.signup(display_name="Web Manager")
        self.assertIsNone(self.user("dana@example.com")["display_name"])

    def test_mail_failure_leaves_no_account(self):
        self.configure()
        with patch.object(mailer, "send", side_effect=mailer.MailError("down")):
            answer = self.signup()
        self.assertEqual(answer.status_code, 503)
        self.assertIsNone(self.user("dana@example.com"))

    def test_tampered_or_expired_links(self):
        self.configure()
        self.signup()
        path = self.link("/auth/verify")
        self.assertIn("isn&#39;t valid", self.client.get(path + "x", follow_redirects=True).get_data(as_text=True))
        with patch.object(accounts, "VERIFY_MAX_AGE", -1):
            self.assertIn("expired", self.client.get(path, follow_redirects=True).get_data(as_text=True))

    def test_rate_limits(self):
        self.configure()
        with self.app.app_context():
            database = get_db()
            database.execute("INSERT INTO users (username, email, password_hash, auth_provider, email_verified_at) "
                             "VALUES ('dana', 'dana@example.com', ?, 'password', CURRENT_TIMESTAMP)",
                             (generate_password_hash(PASSWORD),))
            database.commit()
        for _ in range(10):
            self.password_login(password="wrong guess!!")
        self.assertIn("Too many tries", self.password_login().get_data(as_text=True))
        self.assertIsNone(self.signed_in())


class PasswordResetTests(AccountsBase):
    def setUp(self):
        super().setUp()
        self.configure()
        with self.app.app_context():
            database = get_db()
            database.execute("INSERT INTO users (username, email, password_hash, auth_provider) "
                             "VALUES ('dana', 'dana@example.com', ?, 'password')", (generate_password_hash(PASSWORD),))
            database.commit()

    def reset(self, path, password):
        page = self.client.get(path).get_data(as_text=True)
        token = re.search(r'name="token" value="([^"]+)"', page).group(1)
        return self.client.post("/auth/reset", data={"_csrf_token": self.csrf(), "token": token,
                                                     "password": password, "password_again": password})

    def test_reset_works_once_and_confirms_the_address(self):
        self.client.post("/auth/forgot", data={"_csrf_token": self.csrf(), "email": "dana@example.com"})
        path = self.link("/auth/reset")
        self.reset(path, "a brand new secret")
        self.assertIsNotNone(self.signed_in())
        self.assertIsNotNone(self.user("dana@example.com")["email_verified_at"])
        with self.client.session_transaction() as session:
            session.clear()
        self.assertIn("already used", self.client.get(path, follow_redirects=True).get_data(as_text=True))
        self.password_login(password=PASSWORD)
        self.assertIsNone(self.signed_in())
        self.password_login(password="a brand new secret")
        self.assertIsNotNone(self.signed_in())

    def test_no_email_for_unknown_or_google_accounts(self):
        for email in ("nobody@example.com", "root@example.com"):
            self.client.post("/auth/forgot", data={"_csrf_token": self.csrf(), "email": email})
        self.assertEqual(self.sent, [])

    def test_change_password(self):
        with self.app.app_context():
            get_db().execute("UPDATE users SET email_verified_at = CURRENT_TIMESTAMP")
            get_db().commit()
        self.login_user(self.user("dana@example.com")["id"])
        self.assertIn('id="password"', self.client.get("/account").get_data(as_text=True))
        page = self.client.post("/auth/password/change", data={"_csrf_token": self.csrf(), "current": "nope",
                                "password": "a brand new secret", "password_again": "a brand new secret"},
                                follow_redirects=True).get_data(as_text=True)
        self.assertIn("current password isn&#39;t right", page)
        self.client.post("/auth/password/change", data={"_csrf_token": self.csrf(), "current": PASSWORD,
                         "password": "a brand new secret", "password_again": "a brand new secret"})
        with self.client.session_transaction() as session:
            session.clear()
        self.password_login(password="a brand new secret")
        self.assertIsNotNone(self.signed_in())


class GitHubSignInTests(AccountsBase):
    HOST = "https://webmanager.example"

    def setUp(self):
        super().setUp()
        self.configure(password=False, github_on=True)

    def signed_in(self, host=HOST):
        return super().signed_in(host)

    def sign_out(self):
        with self.client.session_transaction(base_url=self.HOST) as session:
            session.clear()

    def start(self):
        answer = self.client.get("/auth/github?next=/teams", base_url="https://webmanager.example")
        location = urlsplit(answer.headers["Location"])
        self.assertEqual(f"{location.scheme}://{location.netloc}{location.path}", github.AUTHORIZE_URL)
        return {key: values[0] for key, values in parse_qs(location.query).items()}

    def finish(self, params, profile, emails):
        def api(method, url, **kwargs):
            return response(200, emails if url.endswith("/user/emails") else profile)

        with patch.object(github.requests, "post", return_value=response(200, {"access_token": "gho_x"})), \
                patch.object(github.requests, "request", side_effect=api):
            return self.client.get(f"/github/callback?code=abc&state={params['state']}",
                                   base_url="https://webmanager.example")

    def test_asks_only_for_profile_and_email(self):
        params = self.start()
        self.assertEqual(params["scope"], "read:user user:email")
        self.assertEqual(params["redirect_uri"], "https://webmanager.example/github/callback")

    def test_new_account_from_the_verified_primary_address(self):
        params = self.start()
        answer = self.finish(params, {"id": 77, "login": "dana-gh", "name": "Dana"}, [
            {"email": "old@example.com", "verified": True, "primary": False},
            {"email": "Dana@Example.com", "verified": True, "primary": True},
            {"email": "fake@example.com", "verified": False, "primary": False}])
        self.assertEqual(answer.headers["Location"], "/teams")
        account = self.user("dana@example.com")
        self.assertEqual((account["github_login_id"], account["auth_provider"], account["is_admin"]), ("77", "github", 0))
        self.assertIsNotNone(account["email_verified_at"])
        self.assertEqual(self.signed_in(), account["id"])

    def test_links_an_existing_account_by_verified_address_only(self):
        params = self.start()
        self.finish(params, {"id": 5, "login": "x"}, [{"email": "root@example.com", "verified": False, "primary": True},
                                                       {"email": "x@example.com", "verified": True, "primary": False}])
        self.assertIsNone(self.user("root@example.com")["github_login_id"])
        self.sign_out()
        params = self.start()
        self.finish(params, {"id": 6, "login": "root-gh"}, [{"email": "root@example.com", "verified": True, "primary": True}])
        self.assertEqual(self.user("root@example.com")["github_login_id"], "6")
        self.assertEqual(self.signed_in(), self.admin)

    def test_invited_only_and_disabled_accounts(self):
        with self.app.test_request_context():
            accounts.save_policy(get_db(), {"signin_github": "1"})
            get_db().commit()
        params = self.start()
        self.finish(params, {"id": 9, "login": "eve"}, [{"email": "eve@example.com", "verified": True, "primary": True}])
        self.assertIsNone(self.user("eve@example.com"))
        self.assertIsNone(self.signed_in())
        with self.app.app_context():
            get_db().execute("UPDATE users SET is_active = 0, github_login_id = '6' WHERE id = ?", (self.admin,))
            get_db().commit()
        params = self.start()
        self.finish(params, {"id": 6, "login": "root-gh"}, [])
        self.assertIsNone(self.signed_in())

    def test_state_must_be_from_this_browser(self):
        params = self.start()
        with self.client.session_transaction(base_url="https://webmanager.example") as session:
            session.pop("github_signin_nonce", None)
        with patch.object(github.requests, "post") as post:
            self.client.get(f"/github/callback?code=abc&state={params['state']}",
                            base_url="https://webmanager.example")
        post.assert_not_called()
        self.assertIsNone(self.signed_in())


if __name__ == "__main__":
    unittest.main()
