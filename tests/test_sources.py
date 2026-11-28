"""The Sources page: paste any repository address, test the connection, see
the deploy key with steps, and see what each source feeds before removing it."""

import json
import os
import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch

from tests import test_app as base
from webmanager import git_service
from webmanager.db import get_db


class NormalizeUrlTests(unittest.TestCase):
    def test_pasted_addresses_become_git_addresses(self):
        cases = {
            "github.com/you/site": ("https://github.com/you/site.git", None),
            "https://github.com/you/site": ("https://github.com/you/site.git", None),
            "https://github.com/you/site/": ("https://github.com/you/site.git", None),
            "https://github.com/you/site.git": ("https://github.com/you/site.git", None),
            "https://github.com/you/site/tree/dev/docs": ("https://github.com/you/site.git", "dev"),
            "https://gitlab.com/group/site/-/tree/main": ("https://gitlab.com/group/site.git", "main"),
            "https://codeberg.org/you/site/src/branch/main": ("https://codeberg.org/you/site.git", "main"),
            "https://github.com/you/site?tab=readme": ("https://github.com/you/site.git", None),
        }
        for pasted, expected in cases.items():
            with self.subTest(pasted=pasted):
                self.assertEqual(git_service.normalize_repo_url(pasted), expected)

    def test_ssh_addresses_are_left_alone(self):
        for pasted in ("git@github.com:you/site.git", "ssh://git@gitea.example.com:2222/you/site.git"):
            with self.subTest(pasted=pasted):
                self.assertEqual(git_service.normalize_repo_url(pasted), (pasted, None))

    def test_blank(self):
        self.assertEqual(git_service.normalize_repo_url("   "), ("", None))


class SshUrlTests(unittest.TestCase):
    def test_is_ssh_url(self):
        for url in ("git@github.com:a/b.git", "ssh://git@x.example/a.git", "SSH://git@x.example:2222/a.git"):
            self.assertTrue(git_service.is_ssh_url(url), url)
        for url in ("https://github.com/a/b.git", "http://x/a.git", "git://x/a.git", "", "github.com/a/b"):
            self.assertFalse(git_service.is_ssh_url(url), url)


class ExplainErrorTests(unittest.TestCase):
    def test_hints_never_tell_the_reader_to_use_ssh_or_add_the_key(self):
        explain = git_service.explain_git_error
        for detail in ("fatal: could not read Username for 'https://github.com': terminal prompts disabled",
                       "remote: Repository not found.\nfatal: repository 'x' not found"):
            message = explain(detail, "https://github.com/a/b.git")
            self.assertNotIn("SSH", message)
            self.assertNotIn("add the server's deploy key", message)

    def test_plain_words_for_common_failures(self):
        explain = git_service.explain_git_error
        self.assertIn("deploy key can't read",
                      explain("git@github.com: Permission denied (publickey).", "git@github.com:a/b.git"))
        self.assertIn("private", explain("fatal: could not read Username for 'https://github.com': "
                                         "terminal prompts disabled", "https://github.com/a/b.git"))
        self.assertIn("No repository at that address",
                      explain("remote: Repository not found.\nfatal: repository 'x' not found", "https://x/a/b.git"))
        self.assertIn("typo", explain("fatal: unable to access: Could not resolve host: gitbub.com"))
        self.assertIn("couldn't reach", explain("ssh: connect to host x port 22: Connection timed out"))
        self.assertIn("identity changed", explain("Host key verification failed."))
        self.assertIn("no branch called dev",
                      explain("warning: Could not find remote branch dev to clone.\nfatal: Remote branch dev not found",
                              branch="dev"))
        self.assertEqual(explain("something else entirely"), "")


def fake_ls_remote(stdout="", stderr="", returncode=0):
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr=stderr)


class AccessTestTests(unittest.TestCase):
    LISTING = "ref: refs/heads/main\tHEAD\nabc\tHEAD\nabc\trefs/heads/main\ndef\trefs/heads/dev\n"

    def test_readable_repository(self):
        with patch.object(git_service.subprocess, "run", return_value=fake_ls_remote(self.LISTING)) as run:
            result = git_service.test_repository_access("https://example.com/a/b.git")
        self.assertTrue(result["ok"])
        self.assertEqual(result["default_branch"], "main")
        self.assertEqual(result["branches"], ["main", "dev"])
        # Never prompts for a password or trusts local paths.
        command = run.call_args.args[0]
        self.assertIn("protocol.file.allow=never", command)
        self.assertEqual(run.call_args.kwargs["env"]["GIT_TERMINAL_PROMPT"], "0")
        self.assertIn("BatchMode=yes", run.call_args.kwargs["env"]["GIT_SSH_COMMAND"])

    def test_missing_branch_lists_the_real_ones(self):
        with patch.object(git_service.subprocess, "run", return_value=fake_ls_remote(self.LISTING)):
            result = git_service.test_repository_access("https://example.com/a/b.git", "prod")
        self.assertFalse(result["ok"])
        self.assertIn("no branch called prod", result["message"])
        self.assertIn("main, dev", result["message"])

    def test_empty_repository(self):
        with patch.object(git_service.subprocess, "run", return_value=fake_ls_remote("")):
            result = git_service.test_repository_access("https://example.com/a/b.git")
        self.assertFalse(result["ok"])
        self.assertIn("empty", result["message"])

    def test_failures_are_explained_and_never_raise(self):
        failed = fake_ls_remote(stderr="git@x: Permission denied (publickey).", returncode=128)
        with patch.object(git_service.subprocess, "run", return_value=failed):
            result = git_service.test_repository_access("git@x.example:a/b.git")
        self.assertFalse(result["ok"])
        self.assertIn("deploy key", result["message"])
        with patch.object(git_service.subprocess, "run", side_effect=subprocess.TimeoutExpired("git", 25)):
            self.assertIn("didn't answer", git_service.test_repository_access("https://x.example/a.git")["message"])
        with patch.object(git_service.subprocess, "run", side_effect=FileNotFoundError()):
            self.assertIn("isn't installed", git_service.test_repository_access("https://x.example/a.git")["message"])


class DeployKeyTests(unittest.TestCase):
    def test_creates_a_key_with_private_permissions(self):
        import tempfile

        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)

            def keygen(command, **_kwargs):
                private = Path(command[command.index("-f") + 1])
                private.write_text("PRIVATE", encoding="utf-8")
                private.with_name(private.name + ".pub").write_text("ssh-ed25519 AAAA webmanager-deploy-key\n",
                                                                    encoding="utf-8")
                return fake_ls_remote()

            with patch.object(git_service.subprocess, "run", side_effect=keygen) as run:
                key = git_service.create_deploy_key(home)
                # A second call keeps the key it has.
                self.assertEqual(git_service.create_deploy_key(home), key)
            self.assertEqual(run.call_count, 1)
            self.assertEqual(key, "ssh-ed25519 AAAA webmanager-deploy-key")
            self.assertEqual(os.stat(home / ".ssh").st_mode & 0o777, 0o700)
            self.assertEqual(os.stat(home / ".ssh" / "id_ed25519").st_mode & 0o777, 0o600)


class SourcesPageTests(unittest.TestCase):
    setUp_base = base.WebManagerTestCase.setUp
    tearDown = base.WebManagerTestCase.tearDown
    add_user = base.WebManagerTestCase.add_user
    login_user = base.WebManagerTestCase.login_user
    add_repository = base.WebManagerTestCase.add_repository
    add_site = base.WebManagerTestCase.add_site
    csrf = base.WebManagerTestCase.csrf

    def setUp(self):
        self.setUp_base()
        self.home = Path(self.temp_directory.name) / "home"
        (self.home / ".ssh").mkdir(parents=True)
        patcher = patch.dict(os.environ, {"HOME": str(self.home)})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.alice = self.add_user("alice", "alice@example.com")
        self.login_user(self.alice)

    def page(self):
        return self.client.get("/?view=sources").get_data(as_text=True)

    def test_empty_state_and_add_card(self):
        page = self.page()
        self.assertIn("No sources yet", page)
        self.assertIn("Add a source", page)
        self.assertIn("Test connection", page)
        self.assertIn('action="/sources/test"', page.replace("formaction", "action"))

    def admin(self):
        admin = self.add_user("root", "root@example.com", is_admin=True)
        self.login_user(admin)
        return admin

    def test_shows_the_deploy_key_with_steps_for_each_host_to_super_admins(self):
        (self.home / ".ssh" / "id_ed25519.pub").write_text("ssh-ed25519 AAAATESTKEY webmanager\n", encoding="utf-8")
        self.admin()
        page = self.page()
        self.assertIn("ssh-ed25519 AAAATESTKEY webmanager", page)
        for host in ("GitHub", "GitLab", "Gitea / Forgejo"):
            self.assertIn(f"<strong>{host}</strong>", page)
        self.assertIn("data-copy", page)
        self.assertIn("one deploy key be used on only one repository", page)

    def test_key_and_ssh_steps_are_hidden_from_everyone_else(self):
        (self.home / ".ssh" / "id_ed25519.pub").write_text("ssh-ed25519 AAAATESTKEY webmanager\n", encoding="utf-8")
        for path in ("/?view=sources", "/new", "/docs"):
            with self.subTest(path=path):
                page = self.client.get(path).get_data(as_text=True)
                self.assertNotIn("AAAATESTKEY", page)
                self.assertNotIn("/sources/deploy-key", page)
                self.assertNotIn("Make the server's deploy key", page)
                self.assertNotIn("Deploy keys</em>", page)
                self.assertNotIn("SSH address</strong>", page)
                self.assertIn("ask an administrator", page.lower())

    def test_non_admins_are_offered_connect_github_when_it_is_set_up(self):
        with patch("webmanager.github.client", return_value=("Ov23abc", "secret")):
            for path in ("/?view=sources", "/new"):
                with self.subTest(path=path):
                    self.assertIn("Connect GitHub", self.client.get(path).get_data(as_text=True))

    def test_without_a_key_only_admins_get_the_make_button(self):
        self.assertNotIn("/sources/deploy-key", self.page())
        response = self.client.post("/sources/deploy-key", data={"_csrf_token": self.csrf()})
        self.assertEqual(response.status_code, 403)
        self.admin()
        self.assertIn("/sources/deploy-key", self.page())
        with patch("webmanager.deployments.create_deploy_key", return_value="ssh-ed25519 X") as create:
            response = self.client.post("/sources/deploy-key", data={"_csrf_token": self.csrf()})
        self.assertIn(response.status_code, (302, 303))
        self.assertEqual(create.call_args.args[0], self.home)

    def test_super_admins_see_ssh_sources_owned_by_others(self):
        root = Path(self.temp_directory.name) / "repo"
        root.mkdir(parents=True)
        repository_id = self.add_repository(self.alice, root)
        https_id = self.add_repository(self.alice, root)
        with self.app.app_context():
            database = get_db()
            database.execute("UPDATE repositories SET url = 'git@github.com:alice/secret.git', name = 'secret' "
                             "WHERE id = ?", (repository_id,))
            database.execute("UPDATE repositories SET url = 'https://github.com/alice/open.git', name = 'open' "
                             "WHERE id = ?", (https_id,))
            database.commit()
        self.assertNotIn("ssh-check", self.page())
        self.admin()
        page = self.page()
        self.assertIn('id="ssh-check"', page)
        check = page[page.index('id="ssh-check"'):]
        check = check[:check.index("</div>\n    </div>")]
        self.assertIn("git@github.com:alice/secret.git", check)
        self.assertNotIn("alice/open.git", check)

    def test_each_source_shows_what_uses_it_and_remove_names_them(self):
        root = Path(self.temp_directory.name) / "repo" / "public"
        root.mkdir(parents=True)
        (root / "index.html").write_text("hi", encoding="utf-8")
        repository_id = self.add_repository(self.alice, root)
        site_id = self.add_site(self.alice, repository_id, root)
        with self.app.app_context():
            database = get_db()
            database.execute("UPDATE sites SET name = 'Shop front' WHERE id = ?", (site_id,))
            database.execute("UPDATE repositories SET branch = 'main', last_refreshed_at = CURRENT_TIMESTAMP")
            database.commit()
        page = self.page()
        self.assertIn("Used by", page)
        self.assertIn(f'href="/sites/{site_id}"', page)
        self.assertIn("Shop front", page)
        self.assertIn("These use it and are deleted with it: Shop front", page)
        self.assertIn("Pull now", page)
        self.assertIn("Last pull", page)
        self.assertIn("pulled", page)

    def test_test_connection_answers_json(self):
        result = {"ok": True, "message": "Connected. This server can read the repository.",
                  "default_branch": "main", "branches": ["main"]}
        with patch("webmanager.deployments.test_repository_access", return_value=result) as tested, \
                patch("webmanager.deployments.check_repository_host"):
            response = self.client.post("/sources/test", headers={"Accept": "application/json"}, data={
                "_csrf_token": self.csrf(), "repository_url": "github.com/you/site/tree/dev",
            })
        body = json.loads(response.get_data(as_text=True))
        self.assertTrue(body["ok"])
        self.assertEqual(body["branch"], "dev")
        self.assertEqual(tested.call_args.args, ("https://github.com/you/site.git", "dev"))

    def test_test_connection_checks_the_host_for_non_admins(self):
        with patch("webmanager.deployments.check_repository_host",
                   side_effect=git_service.GitError("That host is not allowed.")), \
                patch("webmanager.deployments.test_repository_access") as tested:
            response = self.client.post("/sources/test", headers={"Accept": "application/json"}, data={
                "_csrf_token": self.csrf(), "repository_url": "https://internal.example/a/b.git",
            })
        body = json.loads(response.get_data(as_text=True))
        self.assertFalse(body["ok"])
        self.assertIn("not allowed", body["message"])
        tested.assert_not_called()

    def test_test_connection_without_javascript_flashes(self):
        with patch("webmanager.deployments.test_repository_access",
                   return_value={"ok": False, "message": "No repository at that address.",
                                 "default_branch": None, "branches": []}), \
                patch("webmanager.deployments.check_repository_host"):
            response = self.client.post("/sources/test", data={
                "_csrf_token": self.csrf(), "repository_url": "https://github.com/you/nothing",
            }, follow_redirects=True)
        self.assertIn("No repository at that address.", response.get_data(as_text=True))

    def test_non_admins_cant_use_ssh_addresses(self):
        for address in ("git@github.com:you/private.git", "ssh://git@gitea.example.com:2222/you/private.git"):
            for path in ("/sources/test", "/repositories/inspect"):
                with self.subTest(address=address, path=path), \
                        patch.object(git_service.subprocess, "run") as run, \
                        patch("webmanager.deployments.clone_repository") as clone:
                    response = self.client.post(path, headers={"Accept": "application/json"}, data={
                        "_csrf_token": self.csrf(), "repository_url": address,
                    }, follow_redirects=True)
                    page = response.get_data(as_text=True)
                    self.assertIn("only super admins can use", page)
                    run.assert_not_called()
                    clone.assert_not_called()
        with self.app.app_context():
            self.assertIsNone(get_db().execute("SELECT 1 FROM repositories").fetchone())

    def test_refusal_points_at_connect_github_when_it_is_set_up(self):
        with patch("webmanager.github.client", return_value=("Ov23abc", "secret")):
            response = self.client.post("/sources/test", headers={"Accept": "application/json"}, data={
                "_csrf_token": self.csrf(), "repository_url": "git@github.com:you/private.git",
            })
        self.assertIn("connect your GitHub account", json.loads(response.get_data(as_text=True))["message"])
        response = self.client.post("/sources/test", headers={"Accept": "application/json"}, data={
            "_csrf_token": self.csrf(), "repository_url": "git@github.com:you/private.git",
        })
        self.assertIn("ask an administrator", json.loads(response.get_data(as_text=True))["message"])

    def test_super_admins_can_still_use_ssh_addresses(self):
        self.admin()
        result = {"ok": True, "message": "Connected. This server can read the repository.",
                  "default_branch": "main", "branches": ["main"]}
        with patch("webmanager.deployments.test_repository_access", return_value=result) as tested:
            response = self.client.post("/sources/test", headers={"Accept": "application/json"}, data={
                "_csrf_token": self.csrf(), "repository_url": "git@github.com:you/private.git",
            })
        self.assertTrue(json.loads(response.get_data(as_text=True))["ok"])
        self.assertEqual(tested.call_args.args[0], "git@github.com:you/private.git")
        with patch("webmanager.deployments.clone_repository") as clone, \
                patch("webmanager.deployments.repository_commit", return_value="a" * 40), \
                patch("webmanager.deployments.find_index_folders", return_value=[]):
            self.client.post("/repositories/inspect", data={
                "_csrf_token": self.csrf(), "repository_url": "git@github.com:you/private.git",
            })
        self.assertEqual(clone.call_args.args[0], "git@github.com:you/private.git")

    def test_failure_hints_dont_send_non_admins_to_the_deploy_key(self):
        failed = {"ok": False, "message": "This repository is private, so the server can't read it from this address.",
                  "default_branch": None, "branches": []}
        with patch("webmanager.deployments.test_repository_access", return_value=dict(failed)), \
                patch("webmanager.deployments.check_repository_host"):
            body = json.loads(self.client.post("/sources/test", headers={"Accept": "application/json"}, data={
                "_csrf_token": self.csrf(), "repository_url": "https://gitlab.com/you/private",
            }).get_data(as_text=True))
        self.assertNotIn("deploy key", body["message"])
        self.assertNotIn("SSH", body["message"])
        self.assertIn("ask an administrator", body["message"])
        self.admin()
        with patch("webmanager.deployments.test_repository_access", return_value=dict(failed)):
            body = json.loads(self.client.post("/sources/test", headers={"Accept": "application/json"}, data={
                "_csrf_token": self.csrf(), "repository_url": "https://gitlab.com/you/private",
            }).get_data(as_text=True))
        self.assertIn("deploy key", body["message"])

    def test_test_connection_needs_csrf(self):
        response = self.client.post("/sources/test", data={"repository_url": "https://github.com/a/b"})
        self.assertIn(response.status_code, (400, 403))


if __name__ == "__main__":
    unittest.main()
