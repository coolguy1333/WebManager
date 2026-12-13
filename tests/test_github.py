"""Connecting a GitHub account: a super admin sets up the OAuth App, people
connect and pick their repositories (private ones too), and the token is
only ever sent to github.com, encrypted at rest, for sources they own."""

import base64
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlsplit

from tests import test_app as base
from webmanager import git_service, github
from webmanager.db import get_db, get_setting

CLIENT_ID = "Iv1.0123456789abcdef"
CLIENT_SECRET = "0123456789abcdef0123456789abcdef01234567"
TOKEN = "gho_realLookingToken0123456789"


def response(status=200, payload=None):
    answer = MagicMock()
    answer.status_code = status
    answer.ok = status < 400
    answer.json.return_value = payload
    return answer


class GitHubBase(unittest.TestCase):
    setUp_base = base.WebManagerTestCase.setUp
    tearDown = base.WebManagerTestCase.tearDown
    add_user = base.WebManagerTestCase.add_user
    login_user = base.WebManagerTestCase.login_user
    add_repository = base.WebManagerTestCase.add_repository
    csrf = base.WebManagerTestCase.csrf

    def setUp(self):
        self.setUp_base()
        self.admin = self.add_user("root", "root@example.com", is_admin=True)
        self.alice = self.add_user("alice", "alice@example.com")
        self.bob = self.add_user("bob", "bob@example.com")
        github._repo_cache.clear()

    def configure(self):
        with self.app.test_request_context():
            database = get_db()
            github.save_settings(database, CLIENT_ID, CLIENT_SECRET)
            database.commit()

    def connect(self, user_id, token=TOKEN, login="alice-gh"):
        with self.app.test_request_context():
            database = get_db()
            database.execute("UPDATE users SET github_token = ?, github_login = ? WHERE id = ?",
                             (github.encrypt(token), login, user_id))
            database.commit()

    def login_at(self, user_id, host):
        with self.client.session_transaction(base_url=host) as session:
            session["user_id"] = user_id

    def stored(self, user_id):
        with self.app.app_context():
            return get_db().execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()


class TokenScopeTests(unittest.TestCase):
    def test_header_is_scoped_to_github(self):
        env = github.git_auth_env("abc")
        self.assertEqual(env["GIT_CONFIG_KEY_0"], "http.https://github.com/.extraheader")
        self.assertEqual(env["GIT_CONFIG_VALUE_0"],
                         "AUTHORIZATION: basic " + base64.b64encode(b"x-access-token:abc").decode())
        self.assertEqual(github.git_auth_env(None), {})

    def test_only_https_github_addresses(self):
        self.assertTrue(github.is_github_url("https://github.com/you/site.git"))
        for url in ("git@github.com:you/site.git", "http://github.com/you/site.git",
                    "https://gitlab.com/you/site.git", "https://github.com.evil.example/x.git",
                    "https://evil.example/github.com/x.git"):
            with self.subTest(url=url):
                self.assertFalse(github.is_github_url(url))

    def test_token_never_on_the_command_line(self):
        with patch.object(git_service.subprocess, "run") as run:
            run.return_value = MagicMock(returncode=0, stdout="ref: refs/heads/main\tHEAD\nx\trefs/heads/main\n",
                                         stderr="")
            git_service.test_repository_access("https://github.com/a/b.git", git_env=github.git_auth_env(TOKEN))
        command = run.call_args.args[0]
        self.assertNotIn(TOKEN, " ".join(command))
        self.assertIn("GIT_CONFIG_VALUE_0", run.call_args.kwargs["env"])

    def test_ls_remote_asks_for_head_and_branches(self):
        # Regression: "--heads" with "HEAD" matched nothing, so every real
        # repository was reported as empty.
        with patch.object(git_service.subprocess, "run") as run:
            run.return_value = MagicMock(returncode=0, stdout="ref: refs/heads/main\tHEAD\nx\tHEAD\nx\trefs/heads/main\n",
                                         stderr="")
            result = git_service.test_repository_access("https://example.com/a/b.git")
        command = run.call_args.args[0]
        self.assertNotIn("--heads", command)
        self.assertEqual(command[-2:], ["HEAD", "refs/heads/*"])
        self.assertTrue(result["ok"])
        self.assertEqual((result["default_branch"], result["branches"]), ("main", ["main"]))


class AdminSettingsTests(GitHubBase):
    def test_only_super_admins(self):
        self.login_user(self.alice)
        response_ = self.client.post("/admin/github", data={"_csrf_token": self.csrf(),
                                                           "github_client_id": CLIENT_ID,
                                                           "github_client_secret": CLIENT_SECRET})
        self.assertEqual(response_.status_code, 403)
        with self.app.app_context():
            self.assertIsNone(get_setting(get_db(), github.CLIENT_ID_SETTING))

    def test_save_keep_and_clear(self):
        self.login_user(self.admin)
        page = self.client.get("/admin/?section=updates").get_data(as_text=True)
        self.assertIn("/github/callback", page)
        self.client.post("/admin/github", data={"_csrf_token": self.csrf(), "github_client_id": CLIENT_ID,
                                                "github_client_secret": CLIENT_SECRET})
        with self.app.test_request_context():
            database = get_db()
            self.assertNotIn(CLIENT_SECRET, get_setting(database, github.CLIENT_SECRET_SETTING))
            self.assertEqual(github.client(database), (CLIENT_ID, CLIENT_SECRET))
        # A blank secret keeps the saved one, and it's never shown.
        self.client.post("/admin/github", data={"_csrf_token": self.csrf(), "github_client_id": CLIENT_ID,
                                                "github_client_secret": ""})
        page = self.client.get("/admin/?section=updates").get_data(as_text=True)
        self.assertNotIn(CLIENT_SECRET, page)
        with self.app.test_request_context():
            self.assertEqual(github.client(get_db()), (CLIENT_ID, CLIENT_SECRET))
        self.client.post("/admin/github", data={"_csrf_token": self.csrf(), "github_client_id": "",
                                                "github_client_secret": ""})
        with self.app.test_request_context():
            self.assertIsNone(github.client(get_db()))

    def test_bad_values_are_refused(self):
        self.login_user(self.admin)
        page = self.client.post("/admin/github", data={"_csrf_token": self.csrf(), "github_client_id": "x y $(z)",
                                                       "github_client_secret": CLIENT_SECRET},
                                follow_redirects=True).get_data(as_text=True)
        self.assertIn("doesn&#39;t look like a GitHub client ID", page)


class ConnectFlowTests(GitHubBase):
    def test_not_set_up(self):
        self.login_user(self.alice)
        page = self.client.get("/github/connect", follow_redirects=True).get_data(as_text=True)
        self.assertIn("GitHub isn&#39;t set up on this server yet", page)
        self.assertEqual(self.client.get("/github/repositories").status_code, 404)

    def start(self):
        self.configure()
        self.login_at(self.alice, "https://webmanager.example")
        answer = self.client.get("/github/connect", base_url="https://webmanager.example")
        self.assertEqual(answer.status_code, 302)
        location = urlsplit(answer.headers["Location"])
        self.assertEqual(f"{location.scheme}://{location.netloc}{location.path}", github.AUTHORIZE_URL)
        return {key: values[0] for key, values in parse_qs(location.query).items()}

    def test_connect_asks_github_for_repo_access(self):
        params = self.start()
        self.assertEqual(params["client_id"], CLIENT_ID)
        self.assertEqual(params["scope"], "repo")
        self.assertEqual(params["redirect_uri"], "https://webmanager.example/github/callback")
        self.assertTrue(params["state"])

    def test_connect_from_another_address_goes_to_the_callback_address_first(self):
        self.configure()
        self.login_at(self.alice, "https://replica1.webmanager.example")
        answer = self.client.get("/github/connect", base_url="https://replica1.webmanager.example")
        self.assertEqual(answer.headers["Location"], "https://webmanager.example/github/connect")

    def finish(self, params, user=None):
        with patch.object(github.requests, "post", return_value=response(200, {"access_token": TOKEN})) as post, \
                patch.object(github.requests, "request",
                             return_value=response(200, {"login": "alice-gh", "id": 42})):
            answer = self.client.get(f"/github/callback?code=abc&state={params['state']}",
                                     base_url="https://webmanager.example", follow_redirects=True)
        return answer.get_data(as_text=True), post

    def test_callback_stores_the_token_encrypted(self):
        params = self.start()
        page, post = self.finish(params)
        self.assertIn("Connected GitHub as @alice-gh", page)
        self.assertNotIn(TOKEN, page)
        self.assertEqual(post.call_args.kwargs["data"]["client_secret"], CLIENT_SECRET)
        row = self.stored(self.alice)
        self.assertEqual(row["github_login"], "alice-gh")
        self.assertNotIn(TOKEN, row["github_token"])
        with self.app.test_request_context():
            self.assertEqual(github.token_for(get_db(), self.alice), TOKEN)
            self.assertTrue(get_db().execute(
                "SELECT 1 FROM activity WHERE action = 'Connected GitHub' AND user_id = ?", (self.alice,)).fetchone())

    def test_state_from_someone_else_or_forged_is_refused(self):
        params = self.start()
        self.login_at(self.bob, "https://webmanager.example")
        page, post = self.finish(params)
        self.assertIn("wasn&#39;t started from this account", page)
        post.assert_not_called()
        self.assertIsNone(self.stored(self.bob)["github_token"])
        self.login_at(self.alice, "https://webmanager.example")
        page, post = self.finish({"state": "forged"})
        self.assertIn("expired or wasn&#39;t started here", page)
        post.assert_not_called()

    def test_state_can_be_used_once(self):
        params = self.start()
        self.finish(params)
        self.connect(self.alice, token="")  # clear
        page, post = self.finish(params)
        self.assertIn("wasn&#39;t started from this account", page)
        post.assert_not_called()

    def test_disconnect_forgets_and_revokes(self):
        self.configure()
        self.connect(self.alice)
        self.login_user(self.alice)
        with patch.object(github.requests, "delete") as delete:
            self.client.post("/github/disconnect", data={"_csrf_token": self.csrf()})
        self.assertIsNone(self.stored(self.alice)["github_token"])
        self.assertEqual(delete.call_args.kwargs["json"], {"access_token": TOKEN})
        self.assertEqual(delete.call_args.kwargs["auth"], (CLIENT_ID, CLIENT_SECRET))


class RepositoryPickerTests(GitHubBase):
    REPOS = [
        {"full_name": "alice/secret-shop", "clone_url": "https://github.com/alice/secret-shop.git", "private": True,
         "default_branch": "main", "description": "My shop", "pushed_at": "2026-11-20T10:00:00Z"},
        {"full_name": "alice/blog", "clone_url": "https://github.com/alice/blog.git", "private": False,
         "default_branch": "gh-pages", "description": "", "pushed_at": "2026-11-01T10:00:00Z"},
    ]

    def test_not_connected_goes_to_connect(self):
        self.configure()
        self.login_user(self.alice)
        answer = self.client.get("/github/repositories")
        self.assertIn("/github/connect?next=repos", answer.headers["Location"])

    def test_lists_repositories_with_add_buttons(self):
        self.configure()
        self.connect(self.alice)
        root = Path(self.temp_directory.name) / "blog" / "public"
        root.mkdir(parents=True)
        repository = self.add_repository(self.alice, root)
        with self.app.app_context():
            get_db().execute("UPDATE repositories SET url = 'https://github.com/alice/blog.git' WHERE id = ?",
                             (repository,))
            get_db().commit()
        self.login_user(self.alice)
        with patch.object(github.requests, "request", return_value=response(200, self.REPOS)) as call:
            page = self.client.get("/github/repositories").get_data(as_text=True)
        self.assertEqual(call.call_args.kwargs["headers"]["Authorization"], f"Bearer {TOKEN}")
        self.assertIn("alice/secret-shop", page)
        self.assertIn("Private", page)
        self.assertIn('value="https://github.com/alice/secret-shop.git"', page)
        self.assertIn('name="branch" value="main"', page)
        self.assertIn("Added", page)  # alice/blog is already a source
        self.assertNotIn(TOKEN, page)
        with patch.object(github.requests, "request", return_value=response(200, self.REPOS)):
            filtered = self.client.get("/github/repositories?q=shop&refresh=1").get_data(as_text=True)
        self.assertIn("alice/secret-shop", filtered)
        self.assertNotIn("alice/blog<", filtered)

    def test_a_source_added_by_its_ssh_address_counts_as_added(self):
        self.configure()
        self.connect(self.alice)
        root = Path(self.temp_directory.name) / "shop" / "public"
        root.mkdir(parents=True)
        repository = self.add_repository(self.alice, root)
        with self.app.app_context():
            get_db().execute("UPDATE repositories SET url = 'git@github.com:Alice/Secret-Shop.git' WHERE id = ?",
                             (repository,))
            get_db().commit()
        self.login_user(self.alice)
        with patch.object(github.requests, "request", return_value=response(200, self.REPOS)):
            page = self.client.get("/github/repositories").get_data(as_text=True)
        # The shop is there already; only the blog can be added.
        self.assertNotIn('value="https://github.com/alice/secret-shop.git"', page)
        self.assertIn('value="https://github.com/alice/blog.git"', page)

    def test_revoked_access_says_reconnect(self):
        self.configure()
        self.connect(self.alice)
        self.login_user(self.alice)
        with patch.object(github.requests, "request", return_value=response(401, {})):
            page = self.client.get("/github/repositories").get_data(as_text=True)
        self.assertIn("Connect GitHub again", page)


class TokenUseTests(GitHubBase):
    def test_adding_a_github_source_clones_with_your_token_only(self):
        self.configure()
        self.connect(self.alice)
        self.connect(self.bob, token="gho_bobs")
        self.login_user(self.alice)
        with patch("webmanager.deployments.clone_repository", side_effect=git_service.GitError("stop")) as clone, \
                patch("webmanager.deployments.check_repository_host"):
            self.client.post("/repositories/inspect", data={
                "_csrf_token": self.csrf(), "repository_url": "https://github.com/alice/secret-shop"})
            env = clone.call_args.kwargs["git_env"]
            self.assertEqual(env, github.git_auth_env(TOKEN))
            self.client.post("/repositories/inspect", data={
                "_csrf_token": self.csrf(), "repository_url": "https://gitlab.com/alice/site.git"})
            self.assertEqual(clone.call_args.kwargs["git_env"], {})

    def test_failure_hint_suggests_connecting(self):
        self.configure()
        self.login_user(self.alice)
        with patch("webmanager.deployments.clone_repository", side_effect=git_service.GitError("No repository.")), \
                patch("webmanager.deployments.check_repository_host"):
            page = self.client.post("/repositories/inspect", data={
                "_csrf_token": self.csrf(), "repository_url": "https://github.com/alice/secret-shop"},
                follow_redirects=True).get_data(as_text=True)
        self.assertIn("connect your GitHub account", page)

    def test_scheduled_updates_use_the_owners_token(self):
        self.configure()
        self.connect(self.alice)
        root = Path(self.temp_directory.name) / "shop" / "public"
        root.mkdir(parents=True)
        (root / "index.html").write_text("hi", encoding="utf-8")
        repository = self.add_repository(self.alice, root)
        with self.app.app_context():
            get_db().execute("UPDATE repositories SET url = 'https://github.com/alice/shop.git' WHERE id = ?",
                             (repository,))
            get_db().commit()
        manager = self.app.extensions["repository_refresh_manager"]
        with patch("webmanager.repository_refresh.clone_repository",
                   side_effect=git_service.GitError("stop")) as clone:
            with self.app.app_context():
                manager.refresh(repository)
        self.assertEqual(clone.call_args.kwargs["git_env"], github.git_auth_env(TOKEN))

    def test_test_connection_says_it_used_github(self):
        self.configure()
        self.connect(self.alice)
        self.login_user(self.alice)
        ok = {"ok": True, "message": "Connected.", "default_branch": "main", "branches": ["main"]}
        with patch("webmanager.deployments.test_repository_access", return_value=ok) as tested, \
                patch("webmanager.deployments.check_repository_host"):
            body = self.client.post("/sources/test", headers={"Accept": "application/json"}, data={
                "_csrf_token": self.csrf(), "repository_url": "github.com/alice/secret-shop"}).get_json()
        self.assertIn("through your GitHub account", body["message"])
        self.assertEqual(tested.call_args.kwargs["git_env"], github.git_auth_env(TOKEN))


class PagesTests(GitHubBase):
    def test_account_and_sources_offer_github_once_set_up(self):
        self.login_user(self.alice)
        self.assertIn("set up on this server yet", self.client.get("/account").get_data(as_text=True))
        self.configure()
        account = self.client.get("/account").get_data(as_text=True)
        self.assertIn('href="/github/connect"', account)
        self.assertIn("Connect GitHub", self.client.get("/?view=sources").get_data(as_text=True))
        self.assertIn("Connect GitHub", self.client.get("/new").get_data(as_text=True))
        self.connect(self.alice)
        account = self.client.get("/account").get_data(as_text=True)
        self.assertIn("@alice-gh", account)
        self.assertIn("/github/disconnect", account)
        self.assertNotIn(TOKEN, account)


if __name__ == "__main__":
    unittest.main()


class CallbackUrlTests(GitHubBase):
    def test_signin_and_connect_use_the_same_exact_callback_and_it_can_be_pinned(self):
        from webmanager import accounts

        self.configure()
        with self.app.test_request_context(base_url="https://webmanager.example"):
            self.assertEqual(accounts.github_callback_url(), github.callback_url())
            self.assertTrue(github.callback_url().endswith("/github/callback"))
            database = get_db()
            github.save_settings(database, CLIENT_ID, "", "https://panel.example.com/github/callback")
            self.assertEqual(github.callback_url(), "https://panel.example.com/github/callback")
            self.assertEqual(accounts.github_callback_url(), "https://panel.example.com/github/callback")
            with self.assertRaises(ValueError):
                github.save_settings(database, CLIENT_ID, "", "https://evil.example/elsewhere")
