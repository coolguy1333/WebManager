"""Teams and sharing for people who aren't administrators: anyone makes
personal teams and shares their own sites with a person or a team."""

import unittest
from pathlib import Path
from unittest.mock import patch

from tests import test_app as base
from webmanager.db import get_db
from webmanager.services import RuntimeManager


class SharingBase(unittest.TestCase):
    setUp_base = base.WebManagerTestCase.setUp
    tearDown = base.WebManagerTestCase.tearDown
    add_user = base.WebManagerTestCase.add_user
    login_user = base.WebManagerTestCase.login_user
    add_repository = base.WebManagerTestCase.add_repository
    add_site = base.WebManagerTestCase.add_site
    csrf = base.WebManagerTestCase.csrf

    def setUp(self):
        self.setUp_base()
        self.alice = self.add_user("alice", "alice@example.com")
        self.bob = self.add_user("bob", "bob@example.com")
        self.carol = self.add_user("carol", "carol@example.com")
        root = Path(self.temp_directory.name) / "alice-repo" / "public"
        root.mkdir(parents=True)
        (root / "index.html").write_text("hi", encoding="utf-8")
        self.site = self.add_site(self.alice, self.add_repository(self.alice, root), root, status="running")
        for patcher in (
            patch.object(RuntimeManager, "start_site", return_value="nginx"),
            patch.object(RuntimeManager, "stop_site", return_value=None),
            patch.object(RuntimeManager, "restart_site", return_value="nginx"),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def post(self, user_id, path, **data):
        self.login_user(user_id)
        return self.client.post(path, data={"_csrf_token": self.csrf(), **data}, follow_redirects=True)

    def share(self, user_id, **data):
        return self.post(user_id, f"/sites/{self.site}/shares", **data)

    def sees(self, user_id) -> bool:
        self.login_user(user_id)
        listed = f'/sites/{self.site}"' in self.client.get("/?view=sites").get_data(as_text=True)
        page = self.client.get(f"/sites/{self.site}").status_code == 200
        self.assertEqual(listed, page)
        return page

    def make_team(self, owner, name="Friends", members=()):
        self.post(owner, "/teams", name=name)
        with self.app.app_context():
            team_id = get_db().execute("SELECT id FROM teams WHERE owner_user_id = ? AND name = ?",
                                       (owner, name)).fetchone()["id"]
        for email in members:
            self.post(owner, f"/teams/{team_id}/members", email=email)
        return team_id


class ShareWithAPersonTests(SharingBase):
    def test_someone_who_can_only_view_is_not_asked_to_approve_updates(self):
        self.share(self.alice, email="bob@example.com", role="viewer")
        with self.app.app_context():
            get_db().execute("UPDATE repositories SET pending_commit = ?", ("a" * 40,))
            get_db().execute("UPDATE sites SET runtime_backend = 'nginx'").connection.commit()
        self.login_user(self.bob)
        page = self.client.get(f"/sites/{self.site}").get_data(as_text=True)
        self.assertNotIn("view=sources#source-", page)  # Manage led to their own, empty Sources page
        self.assertNotIn("Need your approval", page)
        self.assertIn("Need the owner&#39;s approval", page)
        self.assertNotIn("needs attention", page)
        listed = self.client.get("/?view=sites").get_data(as_text=True)
        self.assertIn('data-status="running"', listed)
        self.assertNotIn('data-status="attention"', listed)
        # The owner is asked once, by the approval panel, not twice.
        self.login_user(self.alice)
        page = self.client.get(f"/sites/{self.site}").get_data(as_text=True)
        self.assertEqual(page.count("waiting for approval"), 1)
        self.assertIn(f'view=sources#source-', page)
        self.assertIn('data-status="attention"', self.client.get("/?view=sites").get_data(as_text=True))

    def test_adding_someone_twice_says_they_are_already_in(self):
        team = self.make_team(self.alice, members=("bob@example.com",))
        page = self.post(self.alice, f"/teams/{team}/members", email="bob@example.com").get_data(as_text=True)
        self.assertIn("is already in Friends", page)
        self.assertNotIn("Added", page)
        self.assertIn("data-confirm=\"Remove ", page)

    def test_view_only(self):
        self.assertFalse(self.sees(self.bob))
        page = self.share(self.alice, email="BOB@example.com", role="viewer").get_data(as_text=True)
        self.assertIn("Shared Demo with bob", page)
        self.assertTrue(self.sees(self.bob))
        self.assertFalse(self.sees(self.carol))
        # Viewing doesn't allow running it.
        self.assertEqual(self.post(self.bob, f"/sites/{self.site}/stop").status_code, 404)
        teams_page = self.client.get("/teams").get_data(as_text=True)
        self.assertIn("Demo", teams_page)
        self.assertIn("Can view · Shared with you by", teams_page)

    def test_can_manage_runs_it_but_cannot_delete_or_reshare(self):
        self.share(self.alice, email="bob@example.com", role="operator")
        self.login_user(self.bob)
        with patch.object(RuntimeManager, "restart_site", return_value="nginx") as restart:
            self.post(self.bob, f"/sites/{self.site}/restart")
        restart.assert_called_once()
        self.assertEqual(self.client.get(f"/sites/{self.site}/settings").status_code, 200)
        page = self.client.get(f"/sites/{self.site}").get_data(as_text=True)
        self.assertNotIn(f"/sites/{self.site}/delete", page)
        self.assertNotIn('id="sharing"', page)
        self.assertIn("Shared with you (can manage)", page)
        deleted = self.post(self.bob, f"/sites/{self.site}/delete").get_data(as_text=True)
        self.assertIn("Only the site&#39;s owner can delete it", deleted)
        with self.app.app_context():
            self.assertIsNotNone(get_db().execute("SELECT 1 FROM sites WHERE id = ?", (self.site,)).fetchone())
        self.assertEqual(self.share(self.bob, email="carol@example.com").status_code, 404)

    def test_stop_sharing(self):
        self.share(self.alice, email="bob@example.com")
        with self.app.app_context():
            share_id = get_db().execute("SELECT id FROM site_shares").fetchone()["id"]
        self.post(self.alice, f"/sites/{self.site}/shares/{share_id}/delete")
        self.assertFalse(self.sees(self.bob))

    def test_refusals(self):
        self.assertIn("No account here has that email", self.share(self.alice, email="nobody@example.com").get_data(as_text=True))
        self.assertIn("already have full access", self.share(self.alice, email="alice@example.com").get_data(as_text=True))
        # Not your site.
        self.assertEqual(self.share(self.bob, email="carol@example.com").status_code, 404)
        self.assertEqual(self.share(self.alice, email="bob@example.com", role="admin").status_code, 400)
        with self.app.app_context():
            self.assertEqual(get_db().execute("SELECT COUNT(*) FROM site_shares").fetchone()[0], 0)

    def test_sharing_again_updates_the_role(self):
        self.share(self.alice, email="bob@example.com", role="viewer")
        self.share(self.alice, email="bob@example.com", role="operator")
        with self.app.app_context():
            rows = get_db().execute("SELECT role FROM site_shares").fetchall()
        self.assertEqual([row["role"] for row in rows], ["operator"])


class TeamTests(SharingBase):
    def test_anyone_can_make_a_team_and_share_with_it(self):
        team = self.make_team(self.alice, members=["bob@example.com"])
        self.share(self.alice, team_id=str(team), role="viewer")
        self.assertTrue(self.sees(self.bob))
        self.assertFalse(self.sees(self.carol))
        self.post(self.alice, f"/teams/{team}/members", email="carol@example.com")
        self.assertTrue(self.sees(self.carol))

    def test_team_page(self):
        self.make_team(self.alice, members=["bob@example.com"])
        self.login_user(self.alice)
        page = self.client.get("/teams").get_data(as_text=True)
        self.assertIn("Friends", page)
        self.assertIn("bob@example.com", page)
        self.login_user(self.bob)
        page = self.client.get("/teams").get_data(as_text=True)
        self.assertIn("owned by alice", page)
        self.assertNotIn("bob@example.com", page.split("Your teams")[1].split("Shared with you")[0])

    def test_a_member_can_share_their_site_with_the_team_and_the_owner_sees_it(self):
        team = self.make_team(self.bob, members=["alice@example.com"])
        self.share(self.alice, team_id=str(team))
        self.assertTrue(self.sees(self.bob))  # the team's owner

    def test_cannot_share_with_a_team_you_are_not_in(self):
        team = self.make_team(self.bob, members=["carol@example.com"])
        self.assertEqual(self.share(self.alice, team_id=str(team)).status_code, 404)

    def test_leaving_removing_and_deleting_end_access(self):
        team = self.make_team(self.alice, members=["bob@example.com", "carol@example.com"])
        self.share(self.alice, team_id=str(team))
        self.post(self.bob, f"/teams/{team}/members/{self.bob}/remove")  # bob leaves
        self.assertFalse(self.sees(self.bob))
        self.post(self.alice, f"/teams/{team}/members/{self.carol}/remove")
        self.assertFalse(self.sees(self.carol))
        self.post(self.alice, f"/teams/{team}/members", email="bob@example.com")
        self.assertTrue(self.sees(self.bob))
        self.post(self.alice, f"/teams/{team}/delete")
        self.assertFalse(self.sees(self.bob))
        with self.app.app_context():
            self.assertEqual(get_db().execute("SELECT COUNT(*) FROM site_shares").fetchone()[0], 0)

    def test_only_the_owner_changes_a_team(self):
        team = self.make_team(self.alice, members=["bob@example.com"])
        self.assertEqual(self.post(self.bob, f"/teams/{team}/members", email="carol@example.com").status_code, 404)
        self.assertEqual(self.post(self.bob, f"/teams/{team}/rename", name="Mine").status_code, 404)
        self.assertEqual(self.post(self.bob, f"/teams/{team}/delete").status_code, 404)
        self.assertEqual(self.post(self.carol, f"/teams/{team}/members/{self.bob}/remove").status_code, 404)

    def test_names_and_limits(self):
        self.make_team(self.alice)
        page = self.post(self.alice, "/teams", name="friends").get_data(as_text=True)
        self.assertIn("already have a team called friends", page)
        self.assertIn("Give the team a name", self.post(self.alice, "/teams", name="   ").get_data(as_text=True))
        # Another person may use the same name.
        self.make_team(self.bob)
        with patch("webmanager.sharing.MAX_TEAMS", 1):
            self.assertIn("up to 1 teams", self.post(self.alice, "/teams", name="Second").get_data(as_text=True))

    def test_a_personal_team_grants_no_permissions(self):
        team = self.make_team(self.alice, members=["bob@example.com"])
        self.assertTrue(team)
        self.login_user(self.bob)
        self.assertEqual(self.client.get("/admin/").status_code, 403)
        self.assertNotIn("People &amp; access", self.client.get("/").get_data(as_text=True))

    def test_deleting_an_account_removes_its_teams_and_shares(self):
        team = self.make_team(self.carol, members=["alice@example.com"])
        self.share(self.alice, email="bob@example.com")
        self.share(self.alice, team_id=str(team))
        with self.app.app_context():
            database = get_db()
            database.execute("DELETE FROM users WHERE id IN (?, ?)", (self.bob, self.carol))
            database.commit()
            self.assertEqual(database.execute("SELECT COUNT(*) FROM teams").fetchone()[0], 0)
            self.assertEqual(database.execute("SELECT COUNT(*) FROM site_shares").fetchone()[0], 0)


class AdministratorGrantsUnchangedTests(SharingBase):
    def test_admin_granted_manage_can_still_delete(self):
        with self.app.app_context():
            database = get_db()
            database.execute("INSERT INTO site_acl (site_id, user_id, role) VALUES (?, ?, 'operator')",
                             (self.site, self.bob))
            database.commit()
        self.login_user(self.bob)
        self.assertIn(f"/sites/{self.site}/delete", self.client.get(f"/sites/{self.site}").get_data(as_text=True))


class SharingCardTests(SharingBase):
    def test_owner_sees_the_sharing_card_with_their_teams(self):
        self.make_team(self.alice, name="Designers")
        self.login_user(self.alice)
        page = self.client.get(f"/sites/{self.site}").get_data(as_text=True)
        self.assertIn('id="sharing"', page)
        self.assertIn("Team: Designers", page)
        self.assertIn("Only you can see this right now", page)

    def test_nav_has_teams_for_everyone(self):
        self.login_user(self.carol)
        page = self.client.get("/").get_data(as_text=True)
        self.assertIn('href="/teams"', page)


if __name__ == "__main__":
    unittest.main()
