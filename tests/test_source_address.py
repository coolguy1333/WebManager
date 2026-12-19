"""Changing a source's address after its repository moved: the same source
keeps its sites, domains, addresses, settings and app data; the new address is
tested first (with the owner's GitHub App installations, asked again, so an
organisation's installation is found) and nothing changes if that fails."""

import io
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import PropertyMock, patch

from tests import test_app as base
from tests.test_github_app import AppBase
from webmanager import git_service, github, source_address
from webmanager.apps import ContainerRuntime
from webmanager.db import get_db
from webmanager.replication import ReplicationManager
from webmanager.services import RuntimeManager

OLD = "https://github.com/old-owner/club.git"
NEW = "https://github.com/new-org/club.git"
READABLE = {"ok": True, "message": "Connected. This server can read the repository.",
            "default_branch": "main", "branches": ["main"]}
UNREADABLE = {"ok": False, "message": "No repository at that address, or it's private. Check the address.",
              "default_branch": None, "branches": []}


def snapshot(app, repository_id):
    """Everything about a source and what it feeds, except the source row."""
    with app.app_context():
        database = get_db()
        site_ids = [row["id"] for row in database.execute(
            "SELECT id FROM sites WHERE repository_id = ? ORDER BY id", (repository_id,))]
        marks = ",".join("?" * len(site_ids)) or "NULL"
        return {
            "sites": [dict(row) for row in database.execute(
                f"SELECT * FROM sites WHERE id IN ({marks}) ORDER BY id", site_ids)],
            "domains": [dict(row) for row in database.execute("SELECT * FROM domains ORDER BY id")],
            "aliases": [dict(row) for row in database.execute(
                "SELECT * FROM site_domain_aliases ORDER BY site_id, domain_id")],
        }


class ChangeAddressBase(unittest.TestCase):
    setUp_base = base.WebManagerTestCase.setUp
    tearDown = base.WebManagerTestCase.tearDown
    add_user = base.WebManagerTestCase.add_user
    login_user = base.WebManagerTestCase.login_user
    add_repository = base.WebManagerTestCase.add_repository
    add_site = base.WebManagerTestCase.add_site
    csrf = base.WebManagerTestCase.csrf

    def setUp(self):
        self.setUp_base()
        self.admin = self.add_user("root", "root@example.com", is_admin=True)
        self.login_user(self.admin)
        checkout = Path(self.app.config["REPOSITORY_ROOT"]) / str(self.admin) / "1"
        (checkout / "public").mkdir(parents=True)
        (checkout / "public" / "index.html").write_text("hi", encoding="utf-8")
        self.repository = self.add_repository(self.admin, checkout / "public")
        self.site = self.add_site(self.admin, self.repository, checkout / "public", status="running")
        self.pending = checkout.parent / ".1.pending"
        self.pending.mkdir()
        with self.app.app_context():
            database = get_db()
            other_domain = database.execute(
                "INSERT INTO domains (name, is_default) VALUES ('example.org', 0)").lastrowid
            self.app_site = database.execute(
                """
                INSERT INTO sites (user_id, repository_id, domain_id, name, slug, folder, document_root,
                                   index_file, port, nginx_config, status, kind, app_env)
                SELECT user_id, repository_id, domain_id, 'Club app', 'club-app', '.', document_root,
                       index_file, 43101, nginx_config, 'running', 'app', '{"KEY": "value"}'
                FROM sites WHERE id = ?
                """, (self.site,)).lastrowid
            database.execute("INSERT INTO site_domain_aliases (site_id, domain_id, hostname_prefix) "
                             "VALUES (?, ?, 'club')", (self.site, other_domain))
            database.execute(
                """
                UPDATE repositories
                SET url = ?, name = 'club', branch = 'main', hook_token = 'hook-token-1',
                    update_mode = 'auto', auto_refresh_minutes = 60,
                    next_refresh_at = '2999-01-01 00:00:00', status = 'update_available',
                    pending_path = ?, pending_commit = 'abc123', pending_at = CURRENT_TIMESTAMP,
                    current_commit = 'def456'
                WHERE id = ?
                """, (OLD, str(self.pending), self.repository))
            database.commit()

    def source(self):
        with self.app.app_context():
            return dict(get_db().execute("SELECT * FROM repositories WHERE id = ?", (self.repository,)).fetchone())

    def change(self, address=NEW, branch=None, access=READABLE):
        form = {"_csrf_token": self.csrf(), "repository_url": address}
        if branch is not None:
            form["branch"] = branch
        with patch("webmanager.source_address.test_repository_access", return_value=access) as tested:
            response = self.client.post(f"/repositories/{self.repository}/address", data=form,
                                        follow_redirects=True)
        return response.get_data(as_text=True), tested

    def last_activity(self):
        with self.app.app_context():
            return dict(get_db().execute("SELECT * FROM activity ORDER BY id DESC LIMIT 1").fetchone())


class ChangeAddressTests(ChangeAddressBase):
    def test_the_address_changes_and_everything_else_stays(self):
        before_source, before = self.source(), snapshot(self.app, self.repository)
        with patch.object(RuntimeManager, "remove_app") as removed, \
                patch.object(ContainerRuntime, "remove_volume") as volume_removed, \
                patch.object(RuntimeManager, "stop_site") as stopped:
            page, tested = self.change(branch="main")
        self.assertIn("now comes from https://github.com/new-org/club.git", page)
        self.assertEqual(tested.call_args.args, (NEW, "main"))
        after_source = self.source()
        self.assertEqual(after_source["id"], self.repository)
        self.assertEqual((after_source["url"], after_source["branch"], after_source["name"]), (NEW, "main", "club"))
        # Sites (with their app data volume names), domains and extra addresses are untouched.
        self.assertEqual(snapshot(self.app, self.repository), before)
        self.assertEqual(len(before["sites"]), 2)
        removed.assert_not_called()
        volume_removed.assert_not_called()
        stopped.assert_not_called()
        # Its settings stay; the update from the old address is dropped and the next check is now.
        for kept in ("user_id", "local_path", "hook_token", "update_mode", "auto_refresh_minutes",
                     "current_commit", "created_at"):
            self.assertEqual(after_source[kept], before_source[kept], kept)
        self.assertEqual(after_source["status"], "ready")
        self.assertIsNone(after_source["pending_commit"])
        self.assertIsNone(after_source["pending_path"])
        self.assertFalse(self.pending.exists())
        self.assertLess(after_source["next_refresh_at"], "2999")
        self.assertTrue((Path(after_source["local_path"]) / "public" / "index.html").is_file())
        entry = self.last_activity()
        self.assertEqual((entry["action"], entry["ok"]), ("Changed a source's address", 1))
        self.assertIn(NEW, entry["detail"])

    def test_a_failed_access_test_changes_nothing(self):
        before_source, before = self.source(), snapshot(self.app, self.repository)
        page, tested = self.change("https://github.com/new-org/missing", access=UNREADABLE)
        tested.assert_called_once()
        self.assertIn("so the address was not changed", page)
        self.assertEqual(self.source(), before_source)
        self.assertEqual(snapshot(self.app, self.repository), before)
        self.assertTrue(self.pending.exists())
        entry = self.last_activity()
        self.assertEqual((entry["action"], entry["ok"]), ("Changed a source's address", 0))

    def test_the_branch_stays_unless_given_and_blank_means_the_default(self):
        with patch("webmanager.source_address.test_repository_access", return_value=READABLE):
            with self.app.app_context():
                outcome = source_address.change_address(self.app, get_db(), self.repository, NEW,
                                                        actor_is_admin=True)
                self.assertEqual(outcome["branch"], "main")
                outcome = source_address.change_address(self.app, get_db(), self.repository, NEW, "",
                                                        actor_is_admin=True)
                self.assertIsNone(outcome["branch"])
                with self.assertRaises(source_address.AddressError):
                    source_address.change_address(self.app, get_db(), self.repository, NEW, "",
                                                  actor_is_admin=True)

    def test_not_during_a_running_update(self):
        manager = self.app.extensions["repository_refresh_manager"]
        before = self.source()
        with manager.repository_lock(self.repository):
            page, _tested = self.change()
        self.assertIn("running right now", page)
        self.assertEqual(self.source(), before)

    def test_someone_who_cant_manage_it_gets_nothing(self):
        before = self.source()
        self.login_user(self.add_user("eve", "eve@example.com"))
        with patch("webmanager.source_address.test_repository_access", return_value=READABLE) as tested:
            response = self.client.post(f"/repositories/{self.repository}/address",
                                        data={"_csrf_token": self.csrf(), "repository_url": NEW})
        self.assertEqual(response.status_code, 404)
        tested.assert_not_called()
        self.assertEqual(self.source(), before)

    def test_non_admins_cant_switch_to_ssh_or_a_forbidden_host(self):
        eve = self.add_user("eve", "eve@example.com")
        with self.app.app_context():
            get_db().execute("UPDATE repositories SET user_id = ? WHERE id = ?", (eve, self.repository))
            get_db().commit()
        self.login_user(eve)
        before = self.source()
        page, tested = self.change("git@github.com:new-org/club.git")
        self.assertIn("not changed", page)
        tested.assert_not_called()
        with patch("webmanager.git_service.check_repository_host",
                   side_effect=git_service.GitError("That host is not allowed.")):
            page, tested = self.change("https://internal.example/club.git")
        self.assertIn("not allowed", page)
        tested.assert_not_called()
        self.assertEqual(self.source(), before)

    def test_the_sources_page_offers_it(self):
        page = self.client.get(f"/?view=sources&address={self.repository}").get_data(as_text=True)
        self.assertIn(f'action="/repositories/{self.repository}/address"', page)
        self.assertIn("Change address", page)
        self.assertIn(f'value="{OLD}"', page)


class CommandTests(ChangeAddressBase):
    def run_command(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with patch("webmanager.create_app", return_value=self.app), redirect_stdout(out), redirect_stderr(err):
            code = source_address.run_command(list(argv))
        return code, out.getvalue(), err.getvalue()

    def test_lists_sources_and_changes_one(self):
        code, out, _err = self.run_command()
        self.assertEqual(code, 0)
        self.assertIn(f"{self.repository}  club  {OLD}  [main]  2 site(s)", out)
        before = snapshot(self.app, self.repository)
        with patch("webmanager.source_address.test_repository_access", return_value=READABLE):
            code, out, err = self.run_command(str(self.repository), NEW, "--branch", "main")
        self.assertEqual(code, 0, err)
        self.assertIn("now comes from", out)
        self.assertEqual(self.source()["url"], NEW)
        self.assertEqual(snapshot(self.app, self.repository), before)
        entry = self.last_activity()
        self.assertEqual((entry["actor"], entry["ok"]), ("WebManager", 1))
        self.assertIn("(server command)", entry["detail"])

    def test_a_failure_changes_nothing_and_says_why(self):
        before = self.source()
        with patch("webmanager.source_address.test_repository_access", return_value=UNREADABLE):
            code, _out, err = self.run_command(str(self.repository), NEW)
        self.assertEqual(code, 1)
        self.assertIn("Not changed", err)
        self.assertEqual(self.source(), before)
        self.assertEqual(self.last_activity()["ok"], 0)

    def test_refused_on_a_replica(self):
        before = self.source()
        with patch.object(ReplicationManager, "is_replica", new_callable=PropertyMock, return_value=True), \
                patch("webmanager.source_address.test_repository_access", return_value=READABLE) as tested:
            code, _out, err = self.run_command(str(self.repository), NEW)
        self.assertEqual(code, 1)
        self.assertIn("replica", err)
        tested.assert_not_called()
        self.assertEqual(self.source(), before)


class MovedToAnOrganisationTests(AppBase):
    """A private repository that moved from its owner's account to an
    organisation: reached through the organisation's installation of the App."""

    def setUp(self):
        super().setUp()
        self.configure_app()
        root = Path(self.temp_directory.name) / "repo" / "public"
        root.mkdir(parents=True)
        self.repository = self.add_repository(self.alice, root)
        with self.app.app_context():
            get_db().execute("UPDATE repositories SET url = ?, name = 'club' WHERE id = ?", (OLD, self.repository))
            get_db().commit()
        self.connect_app(self.alice, installations={11: ["old-owner/club"]})

    def test_found_through_the_org_installation_and_the_old_token_is_forgotten(self):
        # Pulled before the move: a token for the old address is kept in memory.
        self.assertTrue(self.token_in(self.git_env(self.alice, OLD)))
        self.assertIn((11, "old-owner/club"), github._installation_tokens)
        # The repository moves to an organisation the App is installed on (installation 22).
        self.fake.installations["ghu_alice"] = {11: [], 22: ["new-org/Club"]}
        self.login_user(self.alice)
        seen = {}

        def access(url, branch, git_env=None, git_options=None):
            seen["token"] = self.token_in(git_env)
            return READABLE

        with patch("webmanager.source_address.test_repository_access", side_effect=access), \
                patch("webmanager.source_address.owner_git_options", return_value=[]):
            page = self.client.post(f"/repositories/{self.repository}/address", data={
                "_csrf_token": self.csrf(), "repository_url": "https://github.com/new-org/club"},
                follow_redirects=True).get_data(as_text=True)
        self.assertIn("now comes from", page)
        self.assertTrue(seen["token"])
        self.assertIn("/app/installations/22/access_tokens", self.fake.token_posts()[-1][0])
        with self.app.app_context():
            row = get_db().execute("SELECT url FROM repositories WHERE id = ?", (self.repository,)).fetchone()
            saved = get_db().execute("SELECT installation_id FROM github_app_repositories WHERE user_id = ? "
                                     "AND full_name = 'new-org/Club'", (self.alice,)).fetchone()
        self.assertEqual(row["url"], NEW)
        self.assertEqual(saved["installation_id"], 22)
        self.assertFalse([key for key in github._installation_tokens if key[1] == "old-owner/club"])
        # Later pulls find the organisation's installation, whatever the case of the name.
        self.assertTrue(self.token_in(self.git_env(self.alice, NEW)))

    def test_a_moved_repository_is_found_even_with_the_old_installation_saved(self):
        """An installation saved for a repository that no longer reaches it:
        GitHub is asked again instead of giving up."""
        self.git_env(self.alice, OLD)
        with self.app.app_context():
            database = get_db()
            database.execute("UPDATE github_app_repositories SET full_name = 'new-org/club' WHERE user_id = ?",
                             (self.alice,))
            database.commit()
        github._installation_tokens.clear()
        self.fake.installations["ghu_alice"] = {11: [], 22: ["new-org/club"]}
        real_post = self.fake.post

        def refuse_old_installation(url, **kwargs):
            if "/installations/11/" in url:
                self.fake.posts.append((url, None, None, None))
                from tests.test_github import response
                return response(422, {})
            return real_post(url, **kwargs)

        with patch.object(github.requests, "post", side_effect=refuse_old_installation):
            self.assertTrue(self.token_in(self.git_env(self.alice, NEW)))
        self.assertIn("/app/installations/22/access_tokens", self.fake.token_posts()[-1][0])

    def test_without_the_app_on_the_new_owner_nothing_changes(self):
        self.fake.installations["ghu_alice"] = {11: []}
        self.login_user(self.alice)
        with patch("webmanager.source_address.test_repository_access", return_value={
                    "ok": False, "message": "This repository is private, so the server can't read it from "
                    "this address.", "default_branch": None, "branches": []}), \
                patch("webmanager.source_address.owner_git_options", return_value=[]):
            page = self.client.post(f"/repositories/{self.repository}/address", data={
                "_csrf_token": self.csrf(), "repository_url": NEW}, follow_redirects=True).get_data(as_text=True)
        self.assertIn("install the app on the account or organisation that owns it", page)
        with self.app.app_context():
            self.assertEqual(get_db().execute("SELECT url FROM repositories WHERE id = ?",
                                              (self.repository,)).fetchone()["url"], OLD)

    def test_forget_repository_drops_only_that_repository(self):
        github._installation_tokens[(11, "old-owner/club")] = ("t1", 9e12)
        github._installation_tokens[(11, "old-owner/other")] = ("t2", 9e12)
        github.forget_repository("https://github.com/Old-Owner/Club.git")
        self.assertEqual(list(github._installation_tokens), [(11, "old-owner/other")])


class ExplainTransientFailuresTests(unittest.TestCase):
    def test_resets_and_server_errors_are_explained_without_local_paths(self):
        for detail in ("Cloning into '/var/lib/webmanager/repositories/1/..2.pending.clone-0123'...\n"
                       "fatal: unable to access 'https://github.com/a/b/': Recv failure: Connection reset by peer",
                       "Cloning into '/x'...\nfatal: unable to access 'https://github.com/a/b.git/': "
                       "The requested URL returned error: 503"):
            message = git_service.explain_git_error(detail, "https://github.com/a/b.git")
            self.assertIn("tries again at the next check", message)
            self.assertNotIn("/var/lib", message)


if __name__ == "__main__":
    unittest.main()
