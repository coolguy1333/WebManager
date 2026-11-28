"""Plans (Starter, Basic, Advanced…) set how many sites, apps and Git sources
someone may have and whether they may host apps; super admins manage them,
everyone sees their own on Your account."""

import html
import unittest

from tests import test_app as base
from webmanager import plans, quotas
from webmanager.db import get_db


class Case(unittest.TestCase):
    setUp_base = base.WebManagerTestCase.setUp
    tearDown = base.WebManagerTestCase.tearDown
    add_user = base.WebManagerTestCase.add_user
    login_user = base.WebManagerTestCase.login_user
    csrf = base.WebManagerTestCase.csrf

    def setUp(self):
        self.setUp_base()
        self.root = self.add_user("root", "root@example.com", is_admin=True)
        self.bob = self.add_user("bob", "bob@example.com")
        self.login_user(self.root)

    def db(self):
        return get_db()

    def plan_id(self, name):
        with self.app.app_context():
            return self.db().execute("SELECT id FROM plans WHERE name = ?", (name,)).fetchone()["id"]

    def limit(self, user_id, kind):
        with self.app.app_context():
            return quotas.limit_for(self.db(), user_id, kind)

    def post(self, path, **data):
        response = self.client.post(path, data={"_csrf_token": self.csrf(), **data}, follow_redirects=True)
        return response, html.unescape(response.get_data(as_text=True))


class SeedTests(Case):
    def test_starter_basic_and_advanced_with_basic_as_the_default(self):
        with self.app.app_context():
            names = [plan["name"] for plan in plans.all_plans(self.db())]
            default = plans.default_plan_id(self.db())
        self.assertEqual(names, ["Starter", "Basic", "Advanced"])
        self.assertEqual(default, self.plan_id("Basic"))

    def test_basic_keeps_todays_default_limits_and_grants_nothing_new(self):
        self.assertEqual(self.limit(self.bob, "sites"), quotas.DEFAULT_MAX_SITES)
        self.assertEqual(self.limit(self.bob, "sources"), quotas.DEFAULT_MAX_SOURCES)
        self.login_user(self.bob)
        page = self.client.get("/account").get_data(as_text=True)
        self.assertIn("Basic plan", page)

    def test_seeding_runs_once(self):
        with self.app.app_context():
            database = self.db()
            database.execute("DELETE FROM plans WHERE name = 'Starter'")
            plans.seed(database)
            self.assertIsNone(database.execute("SELECT 1 FROM plans WHERE name = 'Starter'").fetchone())


class LimitTests(Case):
    def test_a_persons_plan_sets_their_limits(self):
        self.post(f"/admin/users/{self.bob}", is_active="on", role="member", plan_id=str(self.plan_id("Starter")),
                  username="bob", display_name="Bob")
        self.assertEqual(self.limit(self.bob, "sites"), 1)
        self.post(f"/admin/users/{self.bob}", is_active="on", role="member", plan_id=str(self.plan_id("Advanced")),
                  username="bob", display_name="Bob")
        self.assertEqual(self.limit(self.bob, "sites"), 20)

    def test_custom_limits_override_the_plan(self):
        self.post(f"/admin/users/{self.bob}", is_active="on", role="member", plan_id=str(self.plan_id("Starter")),
                  username="bob", display_name="Bob", max_sites="7", max_sources="", max_apps="")
        self.assertEqual(self.limit(self.bob, "sites"), 7)
        self.assertEqual(self.limit(self.bob, "sources"), 1)  # the plan's

    def test_changing_a_plan_changes_everyone_on_it(self):
        basic = self.plan_id("Basic")
        self.post(f"/admin/plans/{basic}", name="Basic", max_sites="9", max_sources="4", max_apps="0")
        self.assertEqual(self.limit(self.bob, "sites"), 9)
        self.assertIsNone(self.limit(self.bob, "apps"), "0 = unlimited")

    def test_quota_is_enforced_from_the_plan(self):
        starter = self.plan_id("Starter")
        with self.app.app_context():
            database = self.db()
            database.execute("UPDATE users SET plan_id = ? WHERE id = ?", (starter, self.bob))
            database.execute(
                "INSERT INTO repositories (user_id, name, url, local_path) VALUES (?, 'r', 'u', '/x')", (self.bob,)
            )
            database.commit()
            self.assertIn("limit", quotas.check(database, self.bob, "sources"))

    def test_super_admins_are_never_limited(self):
        self.assertIsNone(self.limit(self.root, "sites"))


class AppHostingByPlanTests(Case):
    def test_a_plan_can_let_its_people_host_apps(self):
        self.app.config["APPS_ENABLED"] = True
        self.login_user(self.bob)
        self.assertNotIn("Deploy an app", self.client.get("/?view=apps").get_data(as_text=True))
        with self.app.app_context():
            database = self.db()
            database.execute("UPDATE users SET plan_id = ? WHERE id = ?", (self.plan_id("Advanced"), self.bob))
            database.commit()
        self.assertIn("Deploy an app", self.client.get("/?view=apps").get_data(as_text=True))


class ManagePlansTests(Case):
    def test_add_rename_and_make_default(self):
        _response, page = self.post("/admin/plans", name="Pro", max_sites="50", max_sources="20", max_apps="5",
                                    can_host_apps="1")
        self.assertIn("Added the Pro plan", page)
        pro = self.plan_id("Pro")
        self.post(f"/admin/plans/{pro}/default")
        with self.app.app_context():
            self.assertEqual(plans.default_plan_id(self.db()), pro)
        self.assertEqual(self.limit(self.bob, "sites"), 50)  # bob is on the default plan

    def test_bad_values_and_duplicate_names_are_refused(self):
        for data, message in (
            ({"name": "", "max_sites": "1", "max_sources": "1", "max_apps": "1"}, "Give the plan a name"),
            ({"name": "X", "max_sites": "-1", "max_sources": "1", "max_apps": "1"}, "Sites: must be between"),
            ({"name": "X", "max_sites": "lots", "max_sources": "1", "max_apps": "1"}, "Sites: enter a whole number"),
            ({"name": "basic", "max_sites": "1", "max_sources": "1", "max_apps": "1"}, "already a plan called"),
        ):
            with self.subTest(data=data):
                _response, page = self.post("/admin/plans", **data)
                self.assertIn(message, page)

    def test_deleting_a_plan_moves_its_people_to_the_default(self):
        starter = self.plan_id("Starter")
        with self.app.app_context():
            database = self.db()
            database.execute("UPDATE users SET plan_id = ? WHERE id = ?", (starter, self.bob))
            database.commit()
        _response, page = self.post(f"/admin/plans/{starter}/delete")
        self.assertIn("1 person is on the default plan now", page)
        self.assertEqual(self.limit(self.bob, "sites"), quotas.DEFAULT_MAX_SITES)

    def test_the_default_plan_cannot_be_deleted(self):
        _response, page = self.post(f"/admin/plans/{self.plan_id('Basic')}/delete")
        self.assertIn("can't be deleted", page)

    def test_only_super_admins(self):
        self.login_user(self.bob)
        for path in ("/admin/plans", f"/admin/plans/{self.plan_id('Basic')}",
                     f"/admin/plans/{self.plan_id('Basic')}/default", f"/admin/plans/{self.plan_id('Starter')}/delete"):
            with self.subTest(path=path):
                response = self.client.post(path, data={"_csrf_token": self.csrf(), "name": "Hacked", "max_sites": "0",
                                                         "max_sources": "0", "max_apps": "0"})
                self.assertEqual(response.status_code, 403)
        self.assertNotEqual(self.client.get("/admin/?section=plans").status_code, 200)

    def test_a_person_cannot_change_their_own_plan_or_role(self):
        self.login_user(self.bob)
        self.client.post(f"/admin/users/{self.bob}", data={
            "_csrf_token": self.csrf(), "role": "admin", "is_admin": "on", "plan_id": str(self.plan_id("Advanced")),
            "max_sites": "0", "is_active": "on",
        })
        with self.app.app_context():
            row = self.db().execute("SELECT is_admin, plan_id, max_sites FROM users WHERE id = ?", (self.bob,)).fetchone()
        self.assertEqual((row["is_admin"], row["plan_id"], row["max_sites"]), (0, None, None))

    def test_the_pages_render(self):
        self.assertIn("Add a plan", self.client.get("/admin/?section=plans").get_data(as_text=True))
        people = self.client.get("/admin/?section=people").get_data(as_text=True)
        self.assertIn('name="plan_id"', people)
        self.assertIn('name="role"', people)


class PerAppCapsTests(Case):
    """A plan (or one person's custom caps) sets the most memory and CPU its
    people may give one app; blank means the server's setting."""

    def caps(self, user_id):
        from webmanager import app_limits

        with self.app.app_context():
            return app_limits.owner_caps(self.db(), user_id, self.app.config)

    def test_the_server_setting_by_default(self):
        self.assertEqual(self.caps(self.bob), {"memory_mb": self.app.config["APP_MAX_MEMORY_MB"],
                                                "cpus": float(self.app.config["APP_MAX_CPUS"])})
        self.assertIsNone(self.caps(self.root), "super admins: only the machine")

    def test_the_plan_then_the_person(self):
        basic = self.plan_id("Basic")
        self.post(f"/admin/plans/{basic}", name="Basic", max_sites="3", max_sources="2", max_apps="1",
                  max_app_memory_mb="512", max_app_cpus="0.5")
        self.assertEqual(self.caps(self.bob), {"memory_mb": 512, "cpus": 0.5})
        self.post(f"/admin/users/{self.bob}", is_active="on", role="member", plan_id="", username="bob",
                  display_name="Bob", max_sites="", max_sources="", max_apps="",
                  max_app_memory_mb="1024", max_app_cpus="")
        self.assertEqual(self.caps(self.bob), {"memory_mb": 1024, "cpus": 0.5})

    def test_bad_values_are_refused(self):
        basic = self.plan_id("Basic")
        for memory, cpus, message in (("10", "", "Memory per app"), ("", "500", "CPUs per app"),
                                      ("lots", "", "Memory per app"), ("9999999", "", "what this server has")):
            with self.subTest(memory=memory, cpus=cpus):
                _response, page = self.post(f"/admin/plans/{basic}", name="Basic", max_sites="3", max_sources="2",
                                            max_apps="1", max_app_memory_mb=memory, max_app_cpus=cpus)
                self.assertIn(message, page)

    def test_the_resources_page_holds_people_to_their_plan(self):
        from unittest.mock import patch

        from webmanager import app_limits

        basic = self.plan_id("Basic")
        with self.app.app_context():
            database = self.db()
            database.execute("UPDATE plans SET max_app_memory_mb = 300, max_app_cpus = 0.25, can_host_apps = 1 WHERE id = ?",
                             (basic,))
            repository = database.execute(
                "INSERT INTO repositories (user_id, name, url, local_path) VALUES (?, 'r', 'u', '/x')", (self.bob,)
            ).lastrowid
            site = database.execute(
                """INSERT INTO sites (user_id, repository_id, name, slug, folder, document_root, index_file, port,
                   nginx_config, status, kind) VALUES (?, ?, 'A', 'a', '.', '/x', '', 8200, '', 'stopped', 'app')""",
                (self.bob, repository),
            ).lastrowid
            database.commit()
        self.app.config["APPS_ENABLED"] = True
        self.login_user(self.bob)
        with patch.object(app_limits, "host_capacity", return_value={"memory_mb": 8192, "cpus": 8}):
            _response, page = self.post(f"/sites/{site}/resources", memory_mb="2048", cpus="", pids="")
            self.assertIn("Memory must be between 64 and 300 MB", page)
            _response, page = self.post(f"/sites/{site}/resources", memory_mb="", cpus="1", pids="")
            self.assertIn("CPU must be between 0.1 and 0.25 CPUs", page)
            self.post(f"/sites/{site}/resources", memory_mb="256", cpus="0.25", pids="")
        with self.app.app_context():
            row = self.db().execute("SELECT app_memory_mb, app_cpus FROM sites WHERE id = ?", (site,)).fetchone()
        self.assertEqual((row["app_memory_mb"], row["app_cpus"]), (256, 0.25))

    def test_an_apps_default_memory_never_passes_the_cap(self):
        from webmanager import app_limits

        limits = app_limits.defaults(self.app.config, 2048, {"memory_mb": 300, "cpus": 0.25})
        self.assertEqual(limits["memory_mb"], 300)
        self.assertLessEqual(limits["cpus"], 0.25)


class PerAppCapsUpgradeTests(Case):
    def test_upgrading_seeds_existing_plans_with_todays_server_caps(self):
        from webmanager import db as db_module

        with self.app.app_context():
            database = self.db()
            # A 2.0.0 database: plans without the two columns.
            database.executescript("""
                CREATE TABLE plans_old AS SELECT id, name, max_sites, max_apps, max_sources, can_host_apps,
                    position, created_at FROM plans;
                DROP TABLE plans;
                ALTER TABLE plans_old RENAME TO plans;
            """)
            self.app.config["APP_MAX_MEMORY_MB"] = 1536
            self.app.config["APP_MAX_CPUS"] = 1.5
            db_module.migrate_structure(database)
            rows = database.execute("SELECT DISTINCT max_app_memory_mb, max_app_cpus FROM plans").fetchall()
        self.assertEqual([tuple(row) for row in rows], [(1536, 1.5)])

    def test_blank_means_the_server_setting(self):
        basic = self.plan_id("Basic")
        self.post(f"/admin/plans/{basic}", name="Basic", max_sites="3", max_sources="2", max_apps="1",
                  max_app_memory_mb="", max_app_cpus="")
        with self.app.app_context():
            row = self.db().execute("SELECT max_app_memory_mb, max_app_cpus FROM plans WHERE id = ?", (basic,)).fetchone()
        self.assertEqual((row[0], row[1]), (0, 0))
        from webmanager import app_limits

        with self.app.app_context():
            caps = app_limits.owner_caps(self.db(), self.bob, self.app.config)
        self.assertEqual(caps["memory_mb"], self.app.config["APP_MAX_MEMORY_MB"])


class OverCapTests(Case):
    def test_an_app_over_its_new_cap_keeps_running_and_says_so(self):
        from unittest.mock import patch

        from webmanager import app_limits

        with self.app.app_context():
            database = self.db()
            database.execute("UPDATE plans SET max_app_memory_mb = 256, max_app_cpus = 0.5, can_host_apps = 1")
            repository = database.execute(
                "INSERT INTO repositories (user_id, name, url, local_path) VALUES (?, 'r', 'u', '/x')", (self.bob,)
            ).lastrowid
            site = database.execute(
                """INSERT INTO sites (user_id, repository_id, name, slug, folder, document_root, index_file, port,
                   nginx_config, status, kind, app_memory_mb, app_cpus)
                   VALUES (?, ?, 'A', 'a', '.', '/x', '', 8201, '', 'running', 'app', 1024, 1)""",
                (self.bob, repository),
            ).lastrowid
            database.commit()
            limits = app_limits.effective(
                database.execute("SELECT * FROM sites WHERE id = ?", (site,)).fetchone(), self.app.config, None,
                app_limits.owner_caps(database, self.bob, self.app.config),
            )
        self.assertEqual(limits["memory_mb"], 1024, "it keeps what it had")
        self.app.config["APPS_ENABLED"] = True
        self.login_user(self.bob)
        with patch.object(app_limits, "host_capacity", return_value={"memory_mb": 8192, "cpus": 8}):
            page = html.unescape(self.client.get(f"/sites/{site}/resources").get_data(as_text=True))
            self.assertIn("higher than its owner's plan now allows", page)
            self.assertIn("Memory is 1024 MB; the plan allows 256 MB", page)
            _response, page = self.post(f"/sites/{site}/resources", memory_mb="2048", cpus="1", pids="")
            self.assertIn("Memory must be between 64 and 256 MB", page)
            # Unchanged is fine (keeps running); lowering is fine.
            self.post(f"/sites/{site}/resources", memory_mb="1024", cpus="0.5", pids="")
        with self.app.app_context():
            row = self.db().execute("SELECT app_memory_mb, app_cpus FROM sites WHERE id = ?", (site,)).fetchone()
        self.assertEqual((row[0], row[1]), (1024, 0.5))


class AccountPageTests(Case):
    def test_shows_your_effective_app_caps(self):
        self.app.config["APPS_ENABLED"] = True
        with self.app.app_context():
            database = self.db()
            database.execute("UPDATE plans SET can_host_apps = 1, max_app_memory_mb = 700, max_app_cpus = 0.75")
            database.execute("UPDATE users SET app_max_cpus = 1.25 WHERE id = ?", (self.bob,))
            database.commit()
        self.login_user(self.bob)
        from unittest.mock import patch

        from webmanager import app_limits

        with patch.object(app_limits, "host_capacity", return_value={"memory_mb": 8192, "cpus": 8}):
            page = html.unescape(self.client.get("/account").get_data(as_text=True))
        self.assertIn("up to 700 MB", page)
        self.assertIn("up to 1.25", page)
        self.assertIn("set for you by an administrator", page)

    def test_shows_your_plan_and_usage_and_saves_your_name(self):
        self.login_user(self.bob)
        page = html.unescape(self.client.get("/account").get_data(as_text=True))
        self.assertIn("Basic plan", page)
        self.assertIn(f"of {quotas.DEFAULT_MAX_SITES}", page)
        self.post("/account", display_name="  Bobby  B ")
        with self.app.app_context():
            self.assertEqual(self.db().execute("SELECT display_name FROM users WHERE id = ?", (self.bob,)).fetchone()[0],
                             "Bobby B")

    def test_only_your_own_name(self):
        self.login_user(self.bob)
        self.post("/account", display_name="X", is_admin="1", plan_id="3", max_sites="0", user_id=str(self.root))
        with self.app.app_context():
            row = self.db().execute("SELECT * FROM users WHERE id = ?", (self.root,)).fetchone()
            bob = self.db().execute("SELECT * FROM users WHERE id = ?", (self.bob,)).fetchone()
        self.assertNotEqual(row["display_name"], "X")
        self.assertEqual((bob["is_admin"], bob["plan_id"], bob["max_sites"]), (0, None, None))


if __name__ == "__main__":
    unittest.main()
