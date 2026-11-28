"""A replica is a backup server for super admins: everyone else is refused
at every way of signing in, nothing is created or changed in the replica's
database, and once promoted the server works like any primary."""

import json
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from tests import test_app as base
from tests.test_accounts import AccountsBase, PASSWORD, response
from tests.test_replication import _FakeHTTPResponse
from webmanager import accounts, github, peer_http
from webmanager.db import get_db
from werkzeug.security import generate_password_hash

PRIMARY = "https://primary.example"
HOST = "https://webmanager.example"


class ReplicaBase(AccountsBase):
    google_claims = base.WebManagerTestCase.google_claims
    google_callback = base.WebManagerTestCase.google_callback

    def setUp(self):
        super().setUp()
        self.manager = self.app.extensions["replication_manager"]
        self.addCleanup(setattr, self.manager, "primary_url", "")
        self.addCleanup(setattr, self.manager, "token", "")
        self.member = self.add_user("dana", "dana@example.com", "google-dana")

    def replica(self):
        self.manager.primary_url = PRIMARY
        self.manager.token = "s3cret-s3cret-s3cret"

    def promote(self):
        self.manager.primary_url = ""

    def snapshot(self):
        with self.app.app_context():
            return "\n".join(line for line in get_db().iterdump())

    def session_user(self, host="http://localhost"):
        with self.client.session_transaction(base_url=host) as session:
            return session.get("user_id")

    def set_session(self, user_id, host="http://localhost"):
        with self.client.session_transaction(base_url=host) as session:
            session["user_id"] = user_id
            session["_csrf_token"] = "tok"


class GoogleTests(ReplicaBase):
    def setUp(self):
        super().setUp()
        self.app.config["GOOGLE_CLIENT_ID"] = "test-client.apps.googleusercontent.com"
        self.app.config["GOOGLE_CLIENT_SECRET"] = "test-client-secret"

    def test_a_non_admin_is_refused_and_the_primary_is_never_asked(self):
        self.replica()
        before = self.snapshot()
        for claims in (self.google_claims(sub="google-dana", email="dana@example.com"),
                       self.google_claims(sub="new-person", email="new@example.com")):
            with patch.object(peer_http, "open_peer") as primary:
                answer = self.google_callback(claims)
            primary.assert_not_called()
            self.assertIn("/auth/login", answer.headers["Location"])
            self.assertIsNone(self.session_user())
        self.assertEqual(self.snapshot(), before)
        page = self.client.get("/auth/login").get_data(as_text=True)
        self.assertIn("backup server, for administrators only", page)

    def test_a_super_admin_signs_in(self):
        admin = self.add_user("boss", "boss@example.com", "google-boss", is_admin=True)
        self.replica()
        with patch.object(peer_http, "open_peer",
                          return_value=_FakeHTTPResponse(json.dumps({"user_id": admin}).encode())):
            answer = self.google_callback(self.google_claims(sub="google-boss", email="boss@example.com"))
        self.assertNotIn("/auth/login", answer.headers["Location"])
        self.assertEqual(self.session_user(), admin)

    def test_after_promotion_anyone_signs_in_as_usual(self):
        self.replica()
        self.promote()
        answer = self.google_callback(self.google_claims(sub="google-dana", email="dana@example.com"))
        self.assertNotIn("/auth/login", answer.headers["Location"])
        self.assertEqual(self.session_user(), self.member)

    def test_a_primary_is_unchanged(self):
        answer = self.google_callback(self.google_claims(sub="google-dana", email="dana@example.com"))
        self.assertEqual(self.session_user(), self.member)
        self.assertNotIn("/auth/login", answer.headers["Location"])


class HandoffTests(ReplicaBase):
    REPLICA = "https://replica.example"

    def handoff(self, user_id):
        hub = self.app.extensions["mesh_hub"]
        hub.urls.append(self.REPLICA)
        self.addCleanup(hub.urls.remove, self.REPLICA)
        self.replica()
        location = self.client.get("/auth/via-primary", base_url=self.REPLICA).headers["Location"]
        self.promote()  # the primary's half
        primary = self.app.test_client()
        with primary.session_transaction(base_url=PRIMARY) as session:
            session["user_id"] = user_id
        parts = urlsplit(location)
        back = urlsplit(primary.get(f"{parts.path}?{parts.query}", base_url=PRIMARY).headers["Location"])
        self.replica()
        return self.client.get(f"{back.path}?{back.query}", base_url=self.REPLICA)

    def test_a_non_admin_is_refused_at_handoff_completion(self):
        before = self.snapshot()
        answer = self.handoff(self.member)
        self.assertTrue(answer.headers["Location"].endswith("/auth/login"))
        self.assertIsNone(self.session_user(self.REPLICA))
        self.assertEqual(self.snapshot(), before)

    def test_a_super_admin_completes_the_handoff(self):
        answer = self.handoff(self.admin)
        self.assertFalse(answer.headers["Location"].endswith("/auth/login"))
        self.assertEqual(self.session_user(self.REPLICA), self.admin)


class GitHubTests(ReplicaBase):
    def setUp(self):
        super().setUp()
        self.configure(password=False, github_on=True)

    def sign_in(self, profile, emails):
        answer = self.client.get("/auth/github", base_url=HOST)
        state = parse_qs(urlsplit(answer.headers["Location"]).query)["state"][0]

        def api(method, url, **kwargs):
            return response(200, emails if url.endswith("/user/emails") else profile)

        with patch.object(github.requests, "post", return_value=response(200, {"access_token": "gho_x"})), \
                patch.object(github.requests, "request", side_effect=api):
            return self.client.get(f"/github/callback?code=abc&state={state}", base_url=HOST)

    def test_non_admins_are_refused_and_nothing_is_written(self):
        with self.app.app_context():
            database = get_db()
            database.execute("UPDATE users SET github_login_id = '41' WHERE id = ?", (self.member,))
            database.commit()
        self.replica()
        before = self.snapshot()
        cases = (
            ({"id": 41, "login": "dana"}, [{"email": "dana@example.com", "verified": True, "primary": True}]),
            ({"id": 42, "login": "new"}, [{"email": "new@example.com", "verified": True, "primary": True}]),
            # an admin's address, but not linked yet: linking would write here
            ({"id": 43, "login": "root"}, [{"email": "root@example.com", "verified": True, "primary": True}]),
        )
        for profile, emails in cases:
            answer = self.sign_in(profile, emails)
            self.assertIn("/auth/login", answer.headers["Location"])
            self.assertIsNone(self.session_user(HOST))
        self.assertEqual(self.snapshot(), before)

    def test_an_already_linked_super_admin_signs_in_without_writing(self):
        with self.app.app_context():
            database = get_db()
            database.execute("UPDATE users SET github_login_id = '7' WHERE id = ?", (self.admin,))
            database.commit()
        self.replica()
        before = self.snapshot()
        self.sign_in({"id": 7, "login": "root"}, [{"email": "root@example.com", "verified": True, "primary": True}])
        self.assertEqual(self.session_user(HOST), self.admin)
        self.assertEqual(self.snapshot(), before)

    def test_after_promotion_github_sign_up_works(self):
        self.replica()
        self.promote()
        self.sign_in({"id": 42, "login": "new"}, [{"email": "new@example.com", "verified": True, "primary": True}])
        self.assertIsNotNone(self.user("new@example.com"))
        self.assertEqual(self.session_user(HOST), self.user("new@example.com")["id"])


class PasswordAndSessionTests(ReplicaBase):
    def setUp(self):
        super().setUp()
        self.configure(password=True)
        with self.app.app_context():
            database = get_db()
            database.execute("UPDATE users SET password_hash = ?, email_verified_at = CURRENT_TIMESTAMP",
                             (generate_password_hash(PASSWORD),))
            database.commit()

    def test_the_password_sign_in_is_forwarded_and_a_non_admins_session_is_ended(self):
        self.replica()
        primary = _FakeHTTPResponse(b"", status=303, headers=[("Location", "/")])
        with patch.object(peer_http, "open_peer", side_effect=[primary, _FakeHTTPResponse(b"", status=500)]) as sent:
            self.client.post("/auth/password", data={"_csrf_token": self.csrf(), "email": "dana@example.com",
                                                     "password": PASSWORD})
        self.assertEqual(sent.call_args_list[0][0][0].full_url, f"{PRIMARY}/auth/password")
        # The primary's answer signed Dana in; on the replica that session ends.
        self.set_session(self.member)
        answer = self.client.get("/")
        self.assertIn("/auth/login", answer.headers["Location"])
        self.assertIsNone(self.session_user())
        page = self.client.get("/auth/login").get_data(as_text=True)
        self.assertIn("backup server, for administrators only", page)
        self.assertIn(PRIMARY, page)

    def test_an_existing_non_admin_session_is_ended_but_an_admins_is_kept(self):
        self.set_session(self.member)
        self.assertEqual(self.client.get("/").status_code, 200)
        self.replica()
        self.assertIn("/auth/login", self.client.get("/").headers["Location"])
        self.assertIsNone(self.session_user())
        self.set_session(self.admin)
        self.assertEqual(self.client.get("/").status_code, 200)

    def test_sign_up_is_hidden_and_refused_and_forgot_password_stays(self):
        self.replica()
        page = self.client.get("/auth/login").get_data(as_text=True)
        self.assertNotIn("Create an account", page)
        self.assertIn("Forgot your password?", page)
        self.assertIn("/auth/login", self.client.get("/auth/signup").headers["Location"])
        before = self.snapshot()
        with patch.object(peer_http, "open_peer") as primary:
            answer = self.signup(email="new@example.com")
        primary.assert_not_called()
        self.assertIn("/auth/login", answer.headers["Location"])
        self.assertEqual(self.snapshot(), before)

    def test_after_promotion_a_non_admin_signs_in_and_signs_up(self):
        self.replica()
        self.promote()
        self.assertIn("Create an account", self.client.get("/auth/login").get_data(as_text=True))
        self.password_login("dana@example.com")
        self.assertEqual(self.session_user(), self.member)
        with self.client.session_transaction() as session:
            session.clear()
        self.signup(email="new@example.com")
        self.assertIsNotNone(self.user("new@example.com"))

    def test_a_primary_is_unchanged(self):
        page = self.client.get("/auth/login").get_data(as_text=True)
        self.assertNotIn("backup server", page)
        self.assertIn("Create an account", page)
        self.password_login("dana@example.com")
        self.assertEqual(self.session_user(), self.member)


if __name__ == "__main__":
    unittest.main()
