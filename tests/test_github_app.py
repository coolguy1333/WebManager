"""Read-only GitHub access through a GitHub App: super admins set it up,
people connect and install it, their repositories come from their own
installations, and Git gets short-lived installation tokens for one
repository at a time, never on a command line or in a stored remote URL.
Connections made through the OAuth App before keep working."""

import base64
import json
import subprocess
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from tests.test_github import CLIENT_SECRET, GitHubBase, response
from webmanager import git_service, github
from webmanager.db import get_db, get_setting

KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
PEM = KEY.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL,
                        serialization.NoEncryption()).decode()
APP_CLIENT_ID = "Iv23liAppClient0001"
OAUTH_CLIENT_ID = "Ov23liOauthClient01"
APP_URL = "https://github.com/apps/webmanager-test"
HOST = "https://webmanager.example"


class FakeGitHub:
    """api.github.com and github.com/login/oauth, answering per user token."""

    def __init__(self):
        self.installations = {}  # user token -> {installation id: [repo full names]}
        self.posts = []
        self.issued = 0

    def request(self, method, url, headers=None, params=None, **kwargs):
        token = (headers or {}).get("Authorization", "").removeprefix("Bearer ")
        mine = self.installations.get(token)
        if mine is None:
            return response(401, {})
        if url.endswith("/user"):
            return response(200, {"id": 1000 + len(token), "login": f"user-{token[-4:]}"})
        if url.endswith("/user/installations"):
            return response(200, {"installations": [{"id": number, "account": {"login": "x"}} for number in mine]})
        number = int(url.split("/user/installations/")[1].split("/")[0])
        return response(200, {"repositories": [
            {"full_name": name, "clone_url": f"https://github.com/{name}.git", "private": True,
             "default_branch": "main", "pushed_at": "2026-11-01T00:00:00Z"} for name in mine.get(number, [])]})

    def post(self, url, headers=None, data=None, json=None, **kwargs):
        self.posts.append((url, headers, data, json))
        if url == github.TOKEN_URL:
            if data.get("grant_type") == "refresh_token":
                return response(200, {"access_token": "ghu_refreshed", "refresh_token": "ghr_new",
                                      "expires_in": 28800})
            return response(200, {"access_token": "ghu_alice", "refresh_token": "ghr_alice", "expires_in": 28800})
        self.issued += 1
        expires = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 3600))
        return response(201, {"token": f"ghs_installation{self.issued}", "expires_at": expires})

    def token_posts(self):
        return [post for post in self.posts if "/access_tokens" in post[0]]


class AppBase(GitHubBase):
    def setUp(self):
        super().setUp()
        github._installation_tokens.clear()
        self.fake = FakeGitHub()
        for target, side_effect in ((github.requests, "request"), (github.requests, "post")):
            patcher = patch.object(target, side_effect, side_effect=getattr(self.fake, side_effect))
            patcher.start()
            self.addCleanup(patcher.stop)

    def configure_app(self, signin_client=OAUTH_CLIENT_ID, own_client=True):
        with self.app.test_request_context():
            database = get_db()
            github.save_settings(database, signin_client, CLIENT_SECRET)
            github.save_app_settings(database, {
                "github_app_id": "123456", "github_app_url": APP_URL, "github_app_private_key": PEM,
                "github_app_client_id": APP_CLIENT_ID if own_client else "",
                "github_app_client_secret": CLIENT_SECRET if own_client else ""})
            database.commit()

    def connect_app(self, user_id, token="ghu_alice", installations=None, expires_in=28800):
        self.fake.installations[token] = installations or {}
        with self.app.test_request_context():
            database = get_db()
            database.execute("UPDATE users SET github_kind = 'app', github_login = 'gh' WHERE id = ?", (user_id,))
            github._store_tokens(database, user_id, {"access_token": token, "refresh_token": f"ghr_{token}",
                                                     "expires_in": expires_in})
            database.commit()

    def git_env(self, user_id, url):
        with self.app.test_request_context():
            return github.git_env_for(get_db(), user_id, url)

    @staticmethod
    def token_in(env):
        if not env:
            return None
        value = env["GIT_CONFIG_VALUE_0"].removeprefix("AUTHORIZATION: basic ")
        return base64.b64decode(value).decode().split(":", 1)[1]


class SettingsTests(AppBase):
    def test_only_super_admins_and_secrets_are_encrypted(self):
        self.login_user(self.alice)
        form = {"_csrf_token": self.csrf(), "github_app_id": "123456", "github_app_url": APP_URL,
                "github_app_private_key": PEM, "github_app_client_id": APP_CLIENT_ID,
                "github_app_client_secret": CLIENT_SECRET}
        self.assertEqual(self.client.post("/admin/github/app", data=form).status_code, 403)
        self.login_user(self.admin)
        form["_csrf_token"] = self.csrf()
        self.client.post("/admin/github/app", data=form)
        with self.app.test_request_context():
            database = get_db()
            self.assertIsNotNone(github.app(database))
            for setting in (github.APP_PRIVATE_KEY_SETTING, github.APP_CLIENT_SECRET_SETTING):
                stored = get_setting(database, setting)
                self.assertNotIn("PRIVATE KEY", stored)
                self.assertNotIn(CLIENT_SECRET, stored)
        page = self.client.get("/admin/?section=updates").get_data(as_text=True)
        self.assertNotIn(CLIENT_SECRET, page)
        self.assertNotIn("BEGIN RSA", page)
        self.assertIn("Contents: Read-only", page)

    def test_bad_values_are_refused(self):
        with self.app.test_request_context():
            database = get_db()
            for form in ({"github_app_id": "abc"},
                         {"github_app_id": "1", "github_app_url": "https://evil.example/apps/x"},
                         {"github_app_id": "1", "github_app_url": APP_URL, "github_app_private_key": "nope"},
                         {"github_app_id": "1", "github_app_url": APP_URL, "github_app_private_key": PEM,
                          "github_app_client_id": "Ov23notAnApp"},
                         {"github_app_id": "1", "github_app_url": APP_URL, "github_app_private_key": PEM}):
                with self.subTest(form=form), self.assertRaises(ValueError):
                    github.save_app_settings(database, form)

    def test_the_card_says_what_the_saved_client_id_is(self):
        self.login_user(self.admin)
        with self.app.test_request_context():
            github.save_settings(get_db(), OAUTH_CLIENT_ID, CLIENT_SECRET)
            get_db().commit()
        self.assertIn('data-client-kind="oauth"', self.client.get("/admin/?section=updates").get_data(as_text=True))
        with self.app.test_request_context():
            github.save_settings(get_db(), APP_CLIENT_ID, CLIENT_SECRET)
            get_db().commit()
        self.assertIn('data-client-kind="app"', self.client.get("/admin/?section=updates").get_data(as_text=True))

    def test_a_github_app_sign_in_client_is_reused(self):
        self.configure_app(signin_client=APP_CLIENT_ID, own_client=False)
        with self.app.test_request_context():
            self.assertEqual(github.app(get_db())["client_id"], APP_CLIENT_ID)


class ConnectTests(AppBase):
    def test_connect_uses_the_app_without_scopes_and_lists_installations(self):
        self.configure_app()
        self.fake.installations["ghu_alice"] = {7: ["alice/shop"]}
        self.login_at(self.alice, HOST)
        answer = self.client.get("/github/connect", base_url=HOST)
        query = parse_qs(urlsplit(answer.headers["Location"]).query)
        self.assertEqual(query["client_id"], [APP_CLIENT_ID])
        self.assertNotIn("scope", query)
        self.assertEqual(query["redirect_uri"], [f"{HOST}/github/callback"])
        self.client.get(f"/github/callback?code=abc&state={query['state'][0]}", base_url=HOST)
        stored = self.stored(self.alice)
        self.assertEqual(stored["github_kind"], "app")
        self.assertNotIn("ghu_alice", stored["github_token"])
        self.assertNotIn("ghr_alice", stored["github_refresh_token"])
        self.assertGreater(float(stored["github_token_expires_at"]), time.time())
        with self.app.app_context():
            rows = get_db().execute("SELECT installation_id, full_name FROM github_app_repositories "
                                    "WHERE user_id = ?", (self.alice,)).fetchall()
        self.assertEqual([tuple(row) for row in rows], [(7, "alice/shop")])

    def test_sign_in_still_uses_the_sign_in_client_and_needs_no_install(self):
        from webmanager import accounts

        self.configure_app()
        with self.app.test_request_context():
            accounts.save_policy(get_db(), {"signin_github": "1"})
            get_db().commit()
        answer = self.client.get("/auth/github", base_url=HOST)
        query = parse_qs(urlsplit(answer.headers["Location"]).query)
        self.assertEqual(query["client_id"], [OAUTH_CLIENT_ID])
        self.assertEqual(query["scope"], ["read:user user:email"])

    def test_back_from_installing_refreshes_without_using_a_code(self):
        self.configure_app()
        self.login_at(self.alice, HOST)
        answer = self.client.get("/github/callback?code=stolen&installation_id=9&setup_action=install",
                                 base_url=HOST)
        self.assertIn("/github/repositories", answer.headers["Location"])
        self.assertEqual(self.fake.posts, [])

    def test_no_installation_yet_points_to_installing(self):
        self.configure_app()
        self.fake.installations["ghu_alice"] = {}
        self.login_at(self.alice, HOST)
        answer = self.client.get("/github/connect", base_url=HOST)
        state = parse_qs(urlsplit(answer.headers["Location"]).query)["state"][0]
        page = self.client.get(f"/github/callback?code=abc&state={state}", base_url=HOST,
                               follow_redirects=True).get_data(as_text=True)
        self.assertIn(f"{APP_URL}/installations/new", page)

    def test_disconnect_forgets_everything(self):
        self.configure_app()
        self.connect_app(self.alice, installations={7: ["alice/shop"]})
        self.assertTrue(self.token_in(self.git_env(self.alice, "https://github.com/alice/shop.git")))
        self.login_user(self.alice)
        self.client.post("/github/disconnect", data={"_csrf_token": self.csrf()})
        stored = self.stored(self.alice)
        self.assertIsNone(stored["github_token"])
        self.assertIsNone(stored["github_refresh_token"])
        with self.app.app_context():
            self.assertIsNone(get_db().execute("SELECT 1 FROM github_app_repositories").fetchone())


class InstallationTokenTests(AppBase):
    def test_git_gets_a_read_only_token_for_that_repository_signed_by_the_app(self):
        self.configure_app()
        self.connect_app(self.alice, installations={7: ["alice/shop", "alice/blog"]})
        env = self.git_env(self.alice, "https://github.com/alice/shop.git")
        self.assertEqual(self.token_in(env), "ghs_installation1")
        url, headers, _data, body = self.fake.token_posts()[0]
        self.assertEqual(url, f"{github.API}/app/installations/7/access_tokens")
        self.assertEqual(body, {"repositories": ["shop"], "permissions": {"contents": "read", "metadata": "read"}})
        jwt = headers["Authorization"].removeprefix("Bearer ")
        head, claims, signature = jwt.split(".")
        KEY.public_key().verify(base64.urlsafe_b64decode(signature + "=="), f"{head}.{claims}".encode(),
                                padding.PKCS1v15(), hashes.SHA256())
        self.assertEqual(json.loads(base64.urlsafe_b64decode(claims + "=="))["iss"], "123456")

    def test_tokens_are_reused_then_renewed_when_they_expire(self):
        self.configure_app()
        self.connect_app(self.alice, installations={7: ["alice/shop"]})
        url = "https://github.com/alice/shop"
        self.assertEqual(self.token_in(self.git_env(self.alice, url)), "ghs_installation1")
        self.assertEqual(self.token_in(self.git_env(self.alice, url)), "ghs_installation1")
        self.assertEqual(len(self.fake.token_posts()), 1)
        later = time.time() + 3600 - github.TOKEN_MARGIN + 5
        with patch.object(github.time, "time", return_value=later):
            self.assertEqual(self.token_in(self.git_env(self.alice, url)), "ghs_installation2")
        self.assertEqual(len(self.fake.token_posts()), 2)

    def test_an_expired_user_token_is_renewed_with_its_refresh_token(self):
        self.configure_app()
        self.connect_app(self.alice, installations={7: ["alice/shop"]}, expires_in=0)
        self.fake.installations["ghu_refreshed"] = {7: ["alice/shop"]}
        with self.app.test_request_context():
            database = get_db()
            database.execute("UPDATE users SET github_token_expires_at = ? WHERE id = ?",
                             (str(int(time.time()) - 10), self.alice))
            database.commit()
            self.assertEqual(github.user_token(database, self.alice), "ghu_refreshed")
        refresh = [post for post in self.fake.posts if post[0] == github.TOKEN_URL][0]
        self.assertEqual(refresh[2]["grant_type"], "refresh_token")
        self.assertEqual(refresh[2]["client_id"], APP_CLIENT_ID)
        self.assertNotIn("ghr_new", self.stored(self.alice)["github_refresh_token"])

    def test_a_replica_never_uses_up_the_refresh_token(self):
        self.configure_app()
        self.connect_app(self.alice, installations={7: ["alice/shop"]})
        manager = self.app.extensions["replication_manager"]
        with self.app.test_request_context():
            database = get_db()
            database.execute("UPDATE users SET github_token_expires_at = ? WHERE id = ?",
                             (str(int(time.time()) - 10), self.alice))
            database.commit()
            with patch.object(type(manager), "is_replica", new=property(lambda _self: True)):
                self.assertIsNone(github.user_token(database, self.alice))
        self.assertEqual(self.fake.posts, [])

    def test_a_person_only_reaches_their_own_installations(self):
        self.configure_app()
        self.connect_app(self.alice, "ghu_alice", installations={7: ["alice/shop"]})
        self.connect_app(self.bob, "ghu_bobby", installations={8: ["bob/site"]})
        with self.app.test_request_context():
            github.app_repositories(get_db(), self.alice, "ghu_alice")
        self.assertEqual(self.git_env(self.bob, "https://github.com/alice/shop.git"), {})
        self.assertEqual(self.fake.token_posts(), [])
        self.assertEqual(self.token_in(self.git_env(self.bob, "https://github.com/bob/site.git")),
                         "ghs_installation1")
        self.assertIn("/installations/8/", self.fake.token_posts()[0][0])
        # The picker lists only what Bob's own token reaches.
        self.login_user(self.bob)
        page = self.client.get("/github/repositories").get_data(as_text=True)
        self.assertIn("bob/site", page)
        self.assertNotIn("alice/shop", page)

    def test_tokens_never_on_a_command_line_or_in_the_saved_remote(self):
        self.configure_app()
        self.connect_app(self.alice, installations={7: ["alice/shop"]})
        env = self.git_env(self.alice, "https://github.com/alice/shop.git")
        calls = []

        def run(command, **kwargs):
            calls.append((command, kwargs.get("env") or {}))
            if "clone" in command:
                Path(command[-1]).mkdir(parents=True, exist_ok=True)
            return subprocess.CompletedProcess(command, 0, "", "")

        target = Path(self.temp_directory.name) / "clone"
        with patch.object(git_service.subprocess, "run", side_effect=run):
            try:
                git_service.clone_repository("https://github.com/alice/shop.git", target, "main", git_env=env)
            except git_service.GitError:
                pass
        self.assertTrue(calls)
        for command, environment in calls:
            self.assertFalse(any("ghs_installation1" in str(part) for part in command), command)
            self.assertNotIn("ghs_installation1", " ".join(map(str, command)))
            self.assertFalse(any("ghs_installation1" in value for value in environment.values()))
        clone = next(environment for command, environment in calls if "clone" in command)
        self.assertEqual(clone["GIT_CONFIG_KEY_0"], "http.https://github.com/.extraheader")
        self.assertEqual(self.token_in(clone), "ghs_installation1")


class PagesTests(AppBase):
    def test_pages_work_for_a_read_only_connection_and_show_no_secrets(self):
        self.configure_app()
        self.connect_app(self.alice, installations={7: ["alice/shop"]})
        self.login_user(self.alice)
        for path in ("/account", "/docs", "/new", "/?view=sources", "/github/repositories"):
            with self.subTest(path=path):
                answer = self.client.get(path)
                self.assertEqual(answer.status_code, 200)
                page = answer.get_data(as_text=True)
                for secret in ("ghu_alice", "ghr_", CLIENT_SECRET, "PRIVATE KEY"):
                    self.assertNotIn(secret, page)
        self.assertIn(f"{APP_URL}/installations/new", self.client.get("/account").get_data(as_text=True))
        self.assertIn("read-only", self.client.get("/github/repositories").get_data(as_text=True))


class OAuthConnectionTests(AppBase):
    def test_an_existing_oauth_connection_still_pulls_and_is_asked_to_reconnect(self):
        self.configure_app()
        self.connect(self.alice, token="gho_oldToken")
        self.assertEqual(self.git_env(self.alice, "https://github.com/alice/shop.git"),
                         github.git_auth_env("gho_oldToken"))
        root = Path(self.temp_directory.name) / "shop" / "public"
        root.mkdir(parents=True)
        (root / "index.html").write_text("hi", encoding="utf-8")
        repository = self.add_repository(self.alice, root)
        with self.app.app_context():
            get_db().execute("UPDATE repositories SET url = 'https://github.com/alice/shop.git' WHERE id = ?",
                             (repository,))
            get_db().commit()
        with patch("webmanager.repository_refresh.clone_repository",
                   side_effect=git_service.GitError("stop")) as clone:
            with self.app.app_context():
                self.app.extensions["repository_refresh_manager"].refresh(repository)
        self.assertEqual(clone.call_args.kwargs["git_env"], github.git_auth_env("gho_oldToken"))
        self.login_user(self.alice)
        page = self.client.get("/account").get_data(as_text=True)
        self.assertIn("Reconnect for read-only access", page)

    def test_without_the_app_connect_works_as_before(self):
        with self.app.test_request_context():
            github.save_settings(get_db(), OAUTH_CLIENT_ID, CLIENT_SECRET)
            get_db().commit()
        self.login_at(self.alice, HOST)
        answer = self.client.get("/github/connect", base_url=HOST)
        query = parse_qs(urlsplit(answer.headers["Location"]).query)
        self.assertEqual(query["client_id"], [OAUTH_CLIENT_ID])
        self.assertEqual(query["scope"], ["repo"])
        self.connect(self.alice)
        self.login_user(self.alice)
        self.assertNotIn("Reconnect for read-only access", self.client.get("/account").get_data(as_text=True))


if __name__ == "__main__":
    unittest.main()
