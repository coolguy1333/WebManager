"""Choosing who can use each shared domain: Everyone (the default, and what
every existing domain gets), Super admins only, or chosen administrators'
teams and people. Existing sites keep their address and can still be
edited; the default domain stays open to everyone; only super admins
change it."""

import unittest
from pathlib import Path

from flask import g

from tests.test_own_domains import OwnDomainsBase
from webmanager import deployments
from webmanager.db import get_db, migrate_structure
from webmanager.domains import available_domains


class DomainAccessBase(OwnDomainsBase):
    def setUp(self):
        super().setUp()
        self.login_user(self.admin)
        self.client.post("/admin/domains", data={"_csrf_token": self.csrf(), "name": "team.test"})
        self.shared = self.domain("team.test")
        with self.app.app_context():
            database = get_db()
            self.group = database.execute("INSERT INTO groups (name) VALUES ('Design')").lastrowid
            database.execute("INSERT INTO user_groups (user_id, group_id) VALUES (?, ?)", (self.bob, self.group))
            database.commit()

    def set_access(self, access, groups=(), people="", user=None, domain_id=None):
        self.login_user(user or self.admin)
        return self.client.post(f"/admin/domains/{domain_id or self.shared['id']}/access", data={
            "_csrf_token": self.csrf(), "access": access, "group_ids": [str(g) for g in groups], "people": people,
        }, follow_redirects=True)

    def usable(self, user_id, name="team.test"):
        with self.app.test_request_context():
            database = get_db()
            user = database.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
            return name in [row["name"] for row in available_domains(database, user)]

    def repository_for(self, user_id, name="public"):
        root = Path(self.temp_directory.name) / f"repo-{user_id}-{name}" / "public"
        root.mkdir(parents=True)
        (root / "index.html").write_text("hi", encoding="utf-8")
        return self.add_repository(user_id, root)

    def deploy(self, user_id, slug, domain_id):
        repository = self.repository_for(user_id, slug)
        self.login_user(user_id)
        self.client.post(f"/repositories/{repository}/deploy-choice", data={
            "_csrf_token": self.csrf(), "choice": "site:public", "site_name": slug.title(), "slug": slug,
            "domain_id": str(domain_id)}, follow_redirects=True)
        with self.app.app_context():
            return get_db().execute("SELECT * FROM sites WHERE slug = ?", (slug,)).fetchone()


class DefaultsTests(DomainAccessBase):
    def test_existing_domains_are_everyone_and_nothing_changes(self):
        with self.app.app_context():
            database = get_db()
            rows = database.execute("SELECT access FROM domains").fetchall()
            self.assertEqual({row["access"] for row in rows}, {"everyone"})
            migrate_structure(database)
            self.assertEqual(database.execute("SELECT COUNT(*) FROM domain_access").fetchone()[0], 0)
        for user in (self.alice, self.bob, self.admin):
            self.assertTrue(self.usable(user))
        self.assertIsNotNone(self.deploy(self.alice, "shop", self.shared["id"]))


class AdminsOnlyTests(DomainAccessBase):
    def test_hidden_from_non_admins_and_a_forged_form_is_refused(self):
        page = self.set_access("admins").get_data(as_text=True)
        self.assertIn("Super admins only", page)
        self.assertFalse(self.usable(self.alice))
        self.assertTrue(self.usable(self.admin))
        repository = self.repository_for(self.alice, "pick")
        self.login_user(self.alice)
        self.assertNotIn('data-domain="team.test"',
                         self.client.get(f"/repositories/{repository}/select").get_data(as_text=True))
        self.assertIsNone(self.deploy(self.alice, "forged", self.shared["id"]))
        self.assertIsNotNone(self.deploy(self.admin, "boss", self.shared["id"]))


class ChosenTests(DomainAccessBase):
    def test_chosen_team_members_and_people_only(self):
        page = self.set_access("chosen", groups=[self.group], people="alice@example.com").get_data(as_text=True)
        self.assertIn("Design (admin team), alice@example.com", page)
        self.assertTrue(self.usable(self.bob), "member of the chosen admin team")
        self.assertTrue(self.usable(self.alice), "picked by email")
        carol = self.add_user("carol", "carol@example.com")
        self.assertFalse(self.usable(carol))
        self.assertIsNone(self.deploy(carol, "nope", self.shared["id"]))
        self.assertIsNotNone(self.deploy(self.bob, "bobs", self.shared["id"]))

    def test_a_personal_team_cannot_be_chosen(self):
        self.login_user(self.alice)
        self.client.post("/teams", data={"_csrf_token": self.csrf(), "name": "Friends"})
        with self.app.app_context():
            team = get_db().execute("SELECT id FROM teams WHERE name = 'Friends'").fetchone()["id"]
            # A personal team id that doesn't match any admin team.
            fake = team + 1000
        page = self.set_access("chosen", groups=[fake]).get_data(as_text=True)
        self.assertIn("Only administrators", page)
        self.assertEqual(self.domain("team.test")["access"], "everyone")
        admin_page = self.client.get("/admin/domains").get_data(as_text=True)
        self.assertNotIn("Friends", admin_page)

    def test_unknown_people_are_refused(self):
        page = self.set_access("chosen", people="nobody@example.com").get_data(as_text=True)
        self.assertIn("No account has the email nobody@example.com", page)
        self.assertEqual(self.domain("team.test")["access"], "everyone")


class ExistingSitesTests(DomainAccessBase):
    def test_a_site_already_on_it_keeps_working_and_can_be_edited(self):
        site = self.deploy(self.alice, "shop", self.shared["id"])
        config = site["nginx_config"]
        self.set_access("admins")
        with self.app.app_context():
            after = get_db().execute("SELECT * FROM sites WHERE id = ?", (site["id"],)).fetchone()
        self.assertEqual((after["domain_id"], after["nginx_config"]), (self.shared["id"], config))
        self.login_user(self.alice)
        settings = self.client.get(f"/sites/{site['id']}/settings")
        self.assertEqual(settings.status_code, 200)
        self.assertIn("team.test", settings.get_data(as_text=True))
        with self.app.test_request_context():
            database = get_db()
            g.user = database.execute("SELECT * FROM users WHERE id = ?", (self.alice,)).fetchone()
            domain = database.execute("SELECT * FROM domains WHERE id = ?", (self.shared["id"],)).fetchone()
            bindings = [{"domain": domain, "use_domain_root": False, "hostname_prefix": None}]
            # Editing the site, which is already on the domain: allowed.
            deployments.validate_site_bindings(database, bindings, "shop", exclude_site_id=site["id"],
                                               allowed_blocked_domain_ids={self.shared["id"]: None})
            # Putting another site on it: refused.
            with self.assertRaises(ValueError):
                deployments.validate_site_bindings(database, bindings, "other")


class DefaultDomainTests(DomainAccessBase):
    def default(self):
        with self.app.app_context():
            return get_db().execute("SELECT * FROM domains WHERE is_default = 1").fetchone()

    def test_the_default_domain_cannot_be_restricted(self):
        default = self.default()
        page = self.set_access("admins", domain_id=default["id"]).get_data(as_text=True)
        self.assertIn("stays open to everyone", page)
        self.assertEqual(self.default()["access"], "everyone")

    def test_a_restricted_domain_cannot_become_the_default(self):
        self.set_access("admins")
        page = self.client.post(f"/admin/domains/{self.shared['id']}/default", data={"_csrf_token": self.csrf()},
                                follow_redirects=True).get_data(as_text=True)
        self.assertIn("can&#39;t be the default", page)
        self.assertEqual(self.domain("team.test")["is_default"], 0)


class OnlySuperAdminsTests(DomainAccessBase):
    def test_only_super_admins_change_it_and_it_is_logged(self):
        response = self.set_access("admins", user=self.alice)
        self.assertEqual(self.domain("team.test")["access"], "everyone")
        self.login_user(self.alice)
        self.assertEqual(self.client.post(f"/admin/domains/{self.shared['id']}/access",
                                          data={"_csrf_token": self.csrf(), "access": "admins"}).status_code, 403)
        self.assertEqual(self.client.post(f"/admin/domains/{self.shared['id']}/access",
                                          data={"access": "admins"}).status_code, 400)
        self.set_access("admins")
        with self.app.app_context():
            actions = [row["action"] for row in get_db().execute("SELECT action FROM activity")]
        self.assertIn("Changed who can use a domain", actions)

    def test_own_domains_keep_their_rule(self):
        row = self.verified_domain()
        self.login_user(self.admin)
        response = self.client.post(f"/admin/domains/{row['id']}/access",
                                    data={"_csrf_token": self.csrf(), "access": "everyone"})
        self.assertEqual(response.status_code, 404)
        self.assertTrue(self.usable(self.alice, "alice-shop.test"))
        self.assertFalse(self.usable(self.bob, "alice-shop.test"))


if __name__ == "__main__":
    unittest.main()
