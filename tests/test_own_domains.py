"""Domains people add to their own account: allowed by plan or custom
limits, proved with a DNS TXT record, visible and usable only by their owner
and super admins, and released safely when removed or the account goes."""

import struct
import unittest
from pathlib import Path
from unittest.mock import patch

from flask import g

from tests import test_app as base
from webmanager import own_domains
from webmanager.db import get_db, migrate_structure
from webmanager.domains import available_domains, default_domain
from webmanager.services import RuntimeManager


class OwnDomainsBase(unittest.TestCase):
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
        self.alice = self.add_user("alice", "alice@example.com")
        self.bob = self.add_user("bob", "bob@example.com")
        for patcher in (
            patch.object(RuntimeManager, "start_site", return_value="nginx"),
            patch.object(RuntimeManager, "stop_site", return_value=None),
            patch.object(RuntimeManager, "restart_site", return_value="nginx"),
            patch.object(RuntimeManager, "start_app_async", return_value=True),
            patch.object(RuntimeManager, "apply_nginx_configs", return_value=None),
            patch.object(RuntimeManager, "sync_nginx_configs", return_value=None),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def allow_domains(self, user_id, limit=None):
        with self.app.app_context():
            database = get_db()
            database.execute("UPDATE users SET can_add_domains = 1, max_domains = ? WHERE id = ?", (limit, user_id))
            database.commit()

    def add_domain(self, user_id, name="alice-shop.test"):
        self.login_user(user_id)
        return self.client.post("/account/domains", data={"_csrf_token": self.csrf(), "domain": name},
                                follow_redirects=True)

    def domain(self, name):
        with self.app.app_context():
            return get_db().execute("SELECT * FROM domains WHERE name = ?", (name,)).fetchone()

    def verify(self, user_id, domain_id, found):
        self.login_user(user_id)
        with patch.object(own_domains, "txt_records", return_value=found):
            return self.client.post(f"/account/domains/{domain_id}/verify", data={"_csrf_token": self.csrf()},
                                    follow_redirects=True)

    def verified_domain(self, user_id=None, name="alice-shop.test"):
        user_id = user_id or self.alice
        self.allow_domains(user_id)
        self.add_domain(user_id, name)
        row = self.domain(name)
        self.verify(user_id, row["id"], [f"webmanager-verify={row['verify_token']}"])
        return self.domain(name)


class PlanTests(OwnDomainsBase):
    def test_fresh_plans_only_advanced_adds_domains(self):
        with self.app.app_context():
            rows = {row["name"]: (row["can_add_domains"], row["max_domains"])
                    for row in get_db().execute("SELECT * FROM plans").fetchall()}
        self.assertEqual(rows, {"Starter": (0, 0), "Basic": (0, 0), "Advanced": (1, 3)})

    def test_upgrade_adds_the_columns_without_giving_anyone_domains(self):
        with self.app.app_context():
            database = get_db()
            database.execute("ALTER TABLE plans DROP COLUMN can_add_domains")
            database.execute("ALTER TABLE plans DROP COLUMN max_domains")
            database.execute("ALTER TABLE users DROP COLUMN can_add_domains")
            database.execute("ALTER TABLE users DROP COLUMN max_domains")
            database.execute("DROP INDEX domains_owner_idx")
            for column in ("owner_user_id", "verify_token", "verified_at"):
                database.execute(f"ALTER TABLE domains DROP COLUMN {column}")
            database.commit()
            migrate_structure(database)
            database.commit()
            plans = database.execute("SELECT can_add_domains, max_domains FROM plans").fetchall()
            self.assertTrue(all(tuple(row) == (0, 0) for row in plans))
            self.assertIsNone(database.execute("SELECT owner_user_id FROM domains LIMIT 1").fetchone()[0])

    def test_plan_form_saves_domain_fields(self):
        self.login_user(self.admin)
        with self.app.app_context():
            plan = get_db().execute("SELECT * FROM plans WHERE name = 'Basic'").fetchone()
        self.client.post(f"/admin/plans/{plan['id']}", data={
            "_csrf_token": self.csrf(), "name": "Basic", "max_sites": "3", "max_sources": "2", "max_apps": "1",
            "can_add_domains": "1", "max_domains": "2",
        })
        self.assertEqual(self.domain_limits(self.alice), (True, 2))

    def domain_limits(self, user_id):
        with self.app.app_context():
            database = get_db()
            user = database.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
            limits = own_domains.allowance(database, user)
            return limits["allowed"], limits["limit"]

    def test_person_override_only_by_super_admins(self):
        self.assertEqual(self.domain_limits(self.alice), (False, None))
        self.login_user(self.admin)
        self.client.post(f"/admin/users/{self.alice}", data={
            "_csrf_token": self.csrf(), "is_active": "on", "username": "alice", "email": "alice@example.com",
            "can_add_domains": "1", "max_domains": "5",
        })
        self.assertEqual(self.domain_limits(self.alice), (True, 5))
        self.login_user(self.bob)
        response = self.client.post(f"/admin/users/{self.alice}", data={
            "_csrf_token": self.csrf(), "can_add_domains": "0", "max_domains": "0",
        })
        self.assertIn(response.status_code, (302, 303, 403))
        self.assertEqual(self.domain_limits(self.alice), (True, 5))


class AddingTests(OwnDomainsBase):
    def test_plan_without_domains_is_refused(self):
        page = self.add_domain(self.alice).get_data(as_text=True)
        self.assertIn("doesn&#39;t include adding your own domains", page)
        self.assertIsNone(self.domain("alice-shop.test"))
        self.assertIn("include your own domains. Your sites use the shared ones", self.client.get("/account").get_data(as_text=True))

    def test_added_domain_shows_the_txt_record(self):
        self.allow_domains(self.alice)
        page = self.add_domain(self.alice).get_data(as_text=True)
        row = self.domain("alice-shop.test")
        self.assertEqual(row["owner_user_id"], self.alice)
        self.assertIsNone(row["verified_at"])
        self.assertIn("_webmanager-verify.alice-shop.test", page)
        self.assertIn(f"webmanager-verify={row['verify_token']}", page)
        self.assertIn("Waiting for proof", page)

    def test_limit(self):
        self.allow_domains(self.alice, limit=1)
        self.add_domain(self.alice, "one.test")
        page = self.add_domain(self.alice, "two.test").get_data(as_text=True)
        self.assertIn("limit of 1 own domain", page)
        self.assertIsNone(self.domain("two.test"))

    def test_refusals(self):
        self.allow_domains(self.alice)
        self.allow_domains(self.bob)
        self.add_domain(self.bob, "bobs.test")
        with self.app.app_context():
            database = get_db()
            database.execute("INSERT INTO domains (name) VALUES ('shared.test')")
            database.execute("INSERT INTO blocked_domains (name) VALUES ('bad.test')")
            database.execute("INSERT INTO dashboard_domains (name, is_primary) VALUES ('panel.mine.test', 0)")
            database.commit()
        cases = {
            "bobs.test": "already been added",
            "BOBS.test": "already been added",
            "shop.bobs.test": "someone else",
            "bad.test": "blocked",
            "x.bad.test": "blocked",
            "panel.mine.test": "dashboard",
            "mine.test": "dashboard",
            "webmanager.example": "already been added",
            "sites.shared.test": "shares",
            "x.webmanager.example": "dashboard",
            "not a domain": "valid domain",
        }
        for name, reason in cases.items():
            with self.subTest(name=name):
                page = self.add_domain(self.alice, name).get_data(as_text=True)
                self.assertIn(reason, page)
        with self.app.app_context():
            self.assertEqual(get_db().execute(
                "SELECT COUNT(*) FROM domains WHERE owner_user_id = ?", (self.alice,)).fetchone()[0], 0)


class VerifyAndVisibilityTests(OwnDomainsBase):
    def names_for(self, user_id):
        with self.app.test_request_context():
            database = get_db()
            g.user = database.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
            return {row["name"] for row in available_domains(database)}

    def test_wrong_or_missing_record_does_not_verify(self):
        self.allow_domains(self.alice)
        self.add_domain(self.alice)
        row = self.domain("alice-shop.test")
        self.assertIn("No TXT record", self.verify(self.alice, row["id"], []).get_data(as_text=True))
        self.assertIn("not the right value", self.verify(self.alice, row["id"], ["webmanager-verify=nope"]).get_data(as_text=True))
        self.assertIsNone(self.domain("alice-shop.test")["verified_at"])
        self.assertNotIn("alice-shop.test", self.names_for(self.alice))

    def test_lookup_failure_is_explained(self):
        self.allow_domains(self.alice)
        self.add_domain(self.alice)
        row = self.domain("alice-shop.test")
        self.login_user(self.alice)
        with patch.object(own_domains, "txt_records", side_effect=own_domains.DNSLookupError("timed out")):
            page = self.client.post(f"/account/domains/{row['id']}/verify", data={"_csrf_token": self.csrf()},
                                    follow_redirects=True).get_data(as_text=True)
        self.assertIn("DNS lookup didn&#39;t work", page)

    def test_verified_domain_is_only_for_its_owner_and_super_admins(self):
        row = self.verified_domain()
        self.assertIsNotNone(row["verified_at"])
        self.assertIn("alice-shop.test", self.names_for(self.alice))
        self.assertIn("alice-shop.test", self.names_for(self.admin))
        self.assertNotIn("alice-shop.test", self.names_for(self.bob))
        self.assertIn("webmanager.example", self.names_for(self.bob))
        self.login_user(self.bob)
        self.assertNotIn("alice-shop.test", self.client.get("/account").get_data(as_text=True))

    def test_someone_else_cannot_put_a_site_on_it(self):
        from webmanager.deployments import validate_site_domains

        row = self.verified_domain()
        with self.app.test_request_context():
            database = get_db()
            g.user = database.execute("SELECT * FROM users WHERE id = ?", (self.bob,)).fetchone()
            with self.assertRaisesRegex(ValueError, "Unknown domain"):
                validate_site_domains(database, [row], False)
            g.user = database.execute("SELECT * FROM users WHERE id = ?", (self.alice,)).fetchone()
            validate_site_domains(database, [row], False)

    def test_others_cannot_verify_or_remove_it(self):
        row = self.verified_domain()
        self.login_user(self.bob)
        for action in ("verify", "delete"):
            response = self.client.post(f"/account/domains/{row['id']}/{action}", data={"_csrf_token": self.csrf()})
            self.assertEqual(response.status_code, 404)
        self.assertIsNotNone(self.domain("alice-shop.test"))

    def test_never_the_default(self):
        row = self.verified_domain()
        self.login_user(self.admin)
        page = self.client.post(f"/admin/domains/{row['id']}/default", data={"_csrf_token": self.csrf()},
                                follow_redirects=True).get_data(as_text=True)
        self.assertIn("can&#39;t be the default", page)
        with self.app.app_context():
            self.assertEqual(default_domain(get_db())["name"], "webmanager.example")

    def test_admin_domains_page_names_the_owner(self):
        self.verified_domain()
        self.login_user(self.admin)
        page = self.client.get("/admin/domains").get_data(as_text=True)
        self.assertIn("Own domain of alice@example.com", page)


class ReleaseTests(OwnDomainsBase):
    def site_on(self, domain_id, status="running", slug="shop"):
        root = Path(self.temp_directory.name) / f"repo-{slug}" / "public"
        root.mkdir(parents=True)
        (root / "index.html").write_text("hi", encoding="utf-8")
        repository = self.add_repository(self.alice, root)
        site_id = self.add_site(self.alice, repository, root, status=status)
        with self.app.app_context():
            database = get_db()
            database.execute("UPDATE sites SET domain_id = ?, slug = ?, name = ? WHERE id = ?",
                             (domain_id, slug, slug.title(), site_id))
            database.commit()
        return site_id

    def site(self, site_id):
        with self.app.app_context():
            return get_db().execute("SELECT * FROM sites WHERE id = ?", (site_id,)).fetchone()

    def test_removing_moves_sites_to_the_shared_default_after_a_warning(self):
        row = self.verified_domain()
        site_id = self.site_on(row["id"])
        self.login_user(self.alice)
        page = self.client.get("/account").get_data(as_text=True)
        self.assertIn("These use it: Shop. They move to webmanager.example", page)
        with patch.object(RuntimeManager, "restart_site", return_value="nginx") as restart:
            page = self.client.post(f"/account/domains/{row['id']}/delete", data={"_csrf_token": self.csrf()},
                                    follow_redirects=True).get_data(as_text=True)
        self.assertIn("Shop moved to shop.webmanager.example", page)
        self.assertIsNone(self.domain("alice-shop.test"))
        site = self.site(site_id)
        self.assertEqual(site["status"], "running")
        self.assertIn("shop.webmanager.example", site["nginx_config"])
        self.assertNotIn("alice-shop.test", site["nginx_config"])
        restart.assert_called_once_with(site_id)

    def test_without_a_shared_default_sites_are_stopped(self):
        row = self.verified_domain()
        site_id = self.site_on(row["id"])
        with self.app.app_context():
            database = get_db()
            database.execute("UPDATE domains SET is_default = 0")
            database.commit()
        self.login_user(self.alice)
        self.assertIn("will be stopped: Shop", self.client.get("/account").get_data(as_text=True))
        with patch.object(RuntimeManager, "stop_site", return_value=None) as stop:
            self.client.post(f"/account/domains/{row['id']}/delete", data={"_csrf_token": self.csrf()})
        stop.assert_called_once_with(site_id)
        self.assertIsNone(self.site(site_id)["domain_id"])

    def test_an_extra_address_on_it_is_just_dropped(self):
        row = self.verified_domain()
        with self.app.app_context():
            shared = default_domain(get_db())["id"]
        site_id = self.site_on(shared)
        with self.app.app_context():
            database = get_db()
            database.execute("INSERT INTO site_domain_aliases (site_id, domain_id, use_domain_root) VALUES (?, ?, 0)",
                             (site_id, row["id"]))
            database.commit()
        self.login_user(self.alice)
        self.client.post(f"/account/domains/{row['id']}/delete", data={"_csrf_token": self.csrf()})
        site = self.site(site_id)
        self.assertEqual(site["domain_id"], shared)
        with self.app.app_context():
            self.assertEqual(get_db().execute("SELECT COUNT(*) FROM site_domain_aliases").fetchone()[0], 0)

    def test_deleting_the_account_releases_its_domains(self):
        row = self.verified_domain()
        # A super admin's site on alice's domain moves when alice's account goes.
        site_id = self.site_on(row["id"])
        with self.app.app_context():
            database = get_db()
            database.execute("UPDATE sites SET user_id = ? WHERE id = ?", (self.admin, site_id))
            database.execute("UPDATE repositories SET user_id = ?", (self.admin,))
            database.commit()
        self.login_user(self.admin)
        page = self.client.post(f"/admin/users/{self.alice}/delete", data={"_csrf_token": self.csrf()},
                                follow_redirects=True).get_data(as_text=True)
        self.assertIn("Deleted the account of alice", page)
        self.assertIsNone(self.domain("alice-shop.test"))
        self.assertEqual(self.site(site_id)["domain_id"], default_domain_id(self))


def default_domain_id(test):
    with test.app.app_context():
        return default_domain(get_db())["id"]


class DnsParserTests(unittest.TestCase):
    def answer(self, ident, strings_per_record, rcode=0, truncated=False):
        flags = 0x8180 | rcode | (0x0200 if truncated else 0)
        header = struct.pack("!HHHHHH", ident, flags, 1, len(strings_per_record), 0, 0)
        name = "_webmanager-verify.shop.test"
        question = b"".join(bytes([len(label)]) + label.encode() for label in name.split(".")) + b"\0"
        question += struct.pack("!HH", 16, 1)
        answers = b""
        for strings in strings_per_record:
            rdata = b"".join(bytes([len(part)]) + part.encode() for part in strings)
            answers += b"\xc0\x0c" + struct.pack("!HHIH", 16, 1, 300, len(rdata)) + rdata
        return header + question + answers

    def test_reads_txt_records_split_into_strings(self):
        message = self.answer(7, [["webmanager-verify=", "abc"], ["v=spf1 -all"]])
        self.assertEqual(own_domains._parse(message, 7), (False, ["webmanager-verify=abc", "v=spf1 -all"]))

    def test_no_such_name_is_empty_and_errors_raise(self):
        self.assertEqual(own_domains._parse(self.answer(1, [], rcode=3), 1), (False, []))
        with self.assertRaises(own_domains.DNSLookupError):
            own_domains._parse(self.answer(1, [], rcode=2), 1)
        with self.assertRaises(own_domains.DNSLookupError):
            own_domains._parse(self.answer(1, []), 2)
        self.assertEqual(own_domains._parse(self.answer(1, [], truncated=True), 1), (True, []))

    def test_query_asks_for_txt(self):
        ident, query = own_domains._query("_webmanager-verify.shop.test")
        self.assertEqual(struct.unpack("!H", query[:2])[0], ident)
        self.assertTrue(query.endswith(struct.pack("!HH", 16, 1)))


if __name__ == "__main__":
    unittest.main()
