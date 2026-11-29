"""Administrators' teams (groups) on the Teams page: a read-only "Teams an
administrator added you to" section, "Shared with you" built from
site_access_levels (so it never disagrees with the Sites list) with where
each site's access comes from, and one line on a site's page saying why."""

import unittest
from pathlib import Path

from tests.test_sharing import SharingBase
from webmanager.access_control import site_access_levels, site_access_sources
from webmanager.db import get_db


class AdminTeamsBase(SharingBase):
    def setUp(self):
        super().setUp()
        root = Path(self.temp_directory.name) / "carol-repo" / "public"
        root.mkdir(parents=True)
        (root / "index.html").write_text("hi", encoding="utf-8")
        repository = self.add_repository(self.carol, root)
        with self.app.app_context():
            database = get_db()
            self.pool_site = self.add_site_named(database, self.carol, repository, root, "pool-site", 43301)
            self.group = database.execute(
                "INSERT INTO groups (name, description) VALUES ('Design', 'The design people')").lastrowid
            database.execute("INSERT INTO user_groups (user_id, group_id) VALUES (?, ?)", (self.bob, self.group))
            database.execute("INSERT INTO site_acl (site_id, group_id, role) VALUES (?, ?, 'viewer')",
                             (self.site, self.group))
            self.pool = database.execute("INSERT INTO pools (name) VALUES ('Shop')").lastrowid
            database.execute("INSERT INTO pool_sites (pool_id, site_id) VALUES (?, ?)", (self.pool, self.pool_site))
            database.execute("INSERT INTO pool_acl (pool_id, group_id, role) VALUES (?, ?, 'operator')",
                             (self.pool, self.group))
            database.execute("INSERT INTO group_permissions (group_id, permission_code) VALUES (?, 'apps.host')",
                             (self.group,))
            database.commit()

    def add_site_named(self, database, owner, repository, root, slug, port):
        row = dict(database.execute("SELECT * FROM sites WHERE id = ?", (self.site,)).fetchone())
        row.pop("id")
        row.update(user_id=owner, repository_id=repository, slug=slug, name=slug.title(), port=port,
                   document_root=str(root.resolve()))
        return database.execute(f"INSERT INTO sites ({', '.join(row)}) VALUES ({', '.join('?' for _ in row)})",
                                tuple(row.values())).lastrowid

    def teams_page(self, user_id):
        self.login_user(user_id)
        return self.client.get("/teams").get_data(as_text=True)


class TeamsPageTests(AdminTeamsBase):
    def test_a_member_sees_the_admin_team_its_sites_pools_and_permissions(self):
        page = self.teams_page(self.bob)
        section = page[page.index('id="admin-teams"'):page.index('id="shared-with-you"')]
        self.assertIn("Teams an administrator added you to", section)
        self.assertIn("Design", section)
        self.assertIn("Admin team", section)
        self.assertIn("An administrator manages these teams", section)
        self.assertIn(f'href="/sites/{self.site}"', section)
        self.assertIn("Can view", section)
        self.assertIn("The Shop pool (Can manage)", section)
        self.assertIn(f'href="/sites/{self.pool_site}"', section)
        self.assertIn("Host apps", section)
        self.assertNotIn("Leave team", section)
        self.assertNotIn("/teams/", section.replace('href="/teams"', ""), "no forms to change it")

    def test_shared_with_you_says_where_access_comes_from(self):
        page = self.teams_page(self.bob)
        shared = page[page.index('id="shared-with-you"'):]
        self.assertIn("Through the Design admin team", shared)
        self.assertIn("Through the Shop pool, given to the Design admin team", shared)

    def test_the_list_matches_site_access_levels(self):
        team = self.make_team(self.alice, members=["bob@example.com"])
        self.share(self.alice, team_id=str(team), role="operator")
        page = self.teams_page(self.bob)
        with self.app.app_context():
            levels = site_access_levels(get_db(), self.bob)
        listed = {int(part.split('"')[0]) for part in page.split('data-shared-site="')[1:]}
        self.assertEqual(listed, set(levels))
        self.assertIn("Can manage · ", page)  # the team share raised Demo to manage, as on the Sites list
        self.assertIn("Shared with your team Friends by alice@example.com", page)

    def test_own_sites_are_not_listed(self):
        with self.app.app_context():
            get_db().execute("INSERT INTO user_groups (user_id, group_id) VALUES (?, ?)", (self.alice, self.group))
            get_db().commit()
            self.assertNotIn(self.site, site_access_sources(get_db(), self.alice))
        page = self.teams_page(self.alice)
        self.assertNotIn(f'data-shared-site="{self.site}"', page)

    def test_someone_in_no_admin_team_sees_no_such_section(self):
        page = self.teams_page(self.carol)
        self.assertNotIn("Teams an administrator added you to", page)
        self.assertNotIn('id="admin-teams"', page)

    def test_personal_teams_show_as_before(self):
        self.make_team(self.carol, name="Pals", members=["alice@example.com"])
        page = self.teams_page(self.carol)
        self.assertIn("Your teams", page)
        self.assertIn("Pals", page)
        self.assertIn("Rename or delete", page)
        page = self.teams_page(self.alice)
        self.assertIn("Member · owned by carol@example.com", page)
        self.assertIn("Leave team", page)


class SitePageTests(AdminTeamsBase):
    def test_a_non_owner_sees_why_they_have_access(self):
        self.login_user(self.bob)
        page = self.client.get(f"/sites/{self.pool_site}").get_data(as_text=True)
        self.assertIn("data-access-reason", page)
        self.assertIn("Through the Shop pool, given to the Design admin team.", page)
        self.share(self.alice, email="bob@example.com", role="viewer")
        self.login_user(self.bob)
        page = self.client.get(f"/sites/{self.site}").get_data(as_text=True)
        self.assertIn("Shared with you by alice@example.com", page)
        self.assertIn("Through the Design admin team", page)

    def test_the_owner_sees_no_reason_but_the_admin_access_in_sharing(self):
        self.login_user(self.alice)
        page = self.client.get(f"/sites/{self.site}").get_data(as_text=True)
        self.assertNotIn("data-access-reason", page)
        sharing = page[page.index('id="sharing"'):]
        self.assertIn("An administrator also gave access to", sharing)
        self.assertIn("Design", sharing)
        self.assertIn("Admin team", sharing)


class SystemAccessLabelTests(AdminTeamsBase):
    def test_system_access_labels_admin_teams(self):
        admin = self.add_user("root", "root@example.com", is_admin=True)
        self.login_user(admin)
        page = self.client.get("/admin/?section=teams").get_data(as_text=True)
        self.assertIn("Admin team", page)
        self.assertIn("admin team", page)


if __name__ == "__main__":
    unittest.main()
