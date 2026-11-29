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


class ExpiryTests(OwnDomainsBase):
    def claim(self, owner, name, days_old, verified=False):
        self.allow_domains(owner)
        self.add_domain(owner, name)
        with self.app.app_context():
            database = get_db()
            database.execute("UPDATE domains SET created_at = datetime('now', ?), verified_at = ? WHERE name = ?",
                             (f"-{days_old} days", "2020-01-01 00:00:00" if verified else None, name))
            database.commit()

    def test_an_old_unverified_claim_no_longer_blocks_another_account(self):
        self.claim(self.bob, "taken.test", 8)
        self.allow_domains(self.alice)
        self.add_domain(self.alice, "taken.test")
        self.assertEqual(self.domain("taken.test")["owner_user_id"], self.alice)

    def test_a_recent_unverified_claim_still_blocks(self):
        self.claim(self.bob, "taken.test", 6)
        self.allow_domains(self.alice)
        page = self.add_domain(self.alice, "taken.test").get_data(as_text=True)
        self.assertIn("already been added", page)
        self.assertEqual(self.domain("taken.test")["owner_user_id"], self.bob)

    def test_the_admin_form_prunes_too(self):
        self.claim(self.bob, "old.test", 8)
        self.claim(self.alice, "new.test", 6)
        self.login_user(self.admin)
        self.client.post("/admin/domains", data={"_csrf_token": self.csrf(), "name": "old.test"})
        self.assertIsNone(self.domain("old.test")["owner_user_id"])
        page = self.client.post("/admin/domains", data={"_csrf_token": self.csrf(), "name": "new.test"},
                                follow_redirects=True).get_data(as_text=True)
        self.assertEqual(self.domain("new.test")["owner_user_id"], self.alice)

    def test_verified_and_in_use_domains_are_never_pruned(self):
        self.claim(self.bob, "proved.test", 400, verified=True)
        self.claim(self.alice, "used.test", 30)
        repository = self.add_repository(self.alice, Path(self.temp_directory.name))
        site = self.add_site(self.alice, repository, Path(self.temp_directory.name))
        with self.app.app_context():
            database = get_db()
            database.execute("UPDATE sites SET domain_id = ? WHERE id = ?", (self.domain("used.test")["id"], site))
            database.commit()
            self.assertEqual(own_domains.prune_unverified(database), [])
        self.assertIsNotNone(self.domain("proved.test"))
        self.assertIsNotNone(self.domain("used.test"))

    def test_the_watchdog_prunes_on_the_primary_only(self):
        self.claim(self.bob, "old.test", 8)
        watchdog = self.app.extensions["watchdog"]
        manager = self.app.extensions["replication_manager"]
        with patch.object(type(manager), "is_replica", new=property(lambda _self: True)):
            with self.app.app_context():
                watchdog._prune_unverified_domains(get_db())
        self.assertIsNotNone(self.domain("old.test"))
        with self.app.app_context():
            watchdog._prune_unverified_domains(get_db())
        self.assertIsNone(self.domain("old.test"))

    def test_account_page_shows_the_deadline(self):
        self.claim(self.alice, "mine.test", 2)
        page = self.client.get("/account").get_data(as_text=True)
        self.assertIn("UTC or it's removed", page)
        self.assertIn("Verify by", page)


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


class FakeNameserver:
    """A tiny DNS server on 127.0.0.1 that plays both roles: a caching
    resolver (recursion asked) that still says the record doesn't exist, and
    the domain's authoritative nameserver (no recursion) that has it."""

    def __init__(self, txt=None, auth_rcode=0, resolver_rcode=3):
        import socket
        import threading

        self.txt = txt or {}
        self.auth_rcode = auth_rcode
        self.resolver_rcode = resolver_rcode
        self.asked = []
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        self.running = True
        self.thread = threading.Thread(target=self.serve, daemon=True)
        self.thread.start()

    @staticmethod
    def encode(name):
        return b"".join(bytes([len(label)]) + label.encode() for label in name.split(".") if label) + b"\0"

    def serve(self):
        while self.running:
            try:
                data, client = self.sock.recvfrom(4096)
            except OSError:
                return
            ident, flags = struct.unpack("!HH", data[:4])
            offset, labels = 12, []
            while data[offset]:
                labels.append(data[offset + 1:offset + 1 + data[offset]].decode())
                offset += 1 + data[offset]
            question = data[12:offset + 5]
            name = ".".join(labels).lower()
            qtype = struct.unpack("!H", data[offset + 1:offset + 3])[0]
            recursive = bool(flags & 0x0100)
            self.asked.append((name, qtype, recursive))
            answers, additional, rcode = [], [], 0
            if qtype == 2:  # NS: only example-zone.test is a zone
                if name == "example-zone.test":
                    ns = self.encode("ns1.example-zone.test")
                    answers.append(b"\xc0\x0c" + struct.pack("!HHIH", 2, 1, 300, len(ns)) + ns)
                    additional.append(self.encode("ns1.example-zone.test") + struct.pack("!HHIH", 1, 1, 300, 4)
                                      + bytes([127, 0, 0, 1]))
                else:
                    rcode = 3 if name.startswith("_webmanager-verify") else 0
            elif qtype == 16:
                if recursive:
                    rcode = self.resolver_rcode  # a stale cached "no such name"
                elif self.auth_rcode:
                    rcode = self.auth_rcode
                elif name in self.txt:
                    value = self.txt[name].encode()
                    rdata = bytes([len(value)]) + value
                    answers.append(b"\xc0\x0c" + struct.pack("!HHIH", 16, 1, 60, len(rdata)) + rdata)
                else:
                    rcode = 3
            header = struct.pack("!HHHHHH", ident, 0x8000 | (flags & 0x0100) | 0x0400 | rcode, 1, len(answers), 0,
                                 len(additional))
            self.sock.sendto(header + question + b"".join(answers) + b"".join(additional), client)

    def stop(self):
        self.running = False
        self.sock.close()


class AuthoritativeLookupTests(OwnDomainsBase):
    """Check now asks the domain's own nameservers, so a resolver's cached
    "not found" doesn't block verification; failures say exactly what the
    DNS answered."""

    def setUp(self):
        super().setUp()
        self.allow_domains(self.alice)
        self.add_domain(self.alice, "example-zone.test")
        self.row = self.domain("example-zone.test")
        self.name = "_webmanager-verify.example-zone.test"

    def serve(self, **kwargs):
        server = FakeNameserver(**kwargs)
        self.addCleanup(server.stop)
        for patcher in (patch.object(own_domains, "_nameservers", return_value=["127.0.0.1"]),
                        patch.object(own_domains, "DNS_PORT", server.port)):
            patcher.start()
            self.addCleanup(patcher.stop)
        return server

    def check_now(self):
        self.login_user(self.alice)
        return self.client.post(f"/account/domains/{self.row['id']}/verify", data={"_csrf_token": self.csrf()},
                                follow_redirects=True).get_data(as_text=True)

    def test_the_record_is_found_at_the_authoritative_nameserver_despite_a_cached_miss(self):
        server = self.serve(txt={self.name: f"webmanager-verify={self.row['verify_token']}"})
        page = self.check_now()
        self.assertIn("is verified", page)
        self.assertTrue(self.domain("example-zone.test")["verified_at"])
        self.assertIn((self.name, 16, False), server.asked, "asked the zone's nameserver directly")
        self.assertIn(("example-zone.test", 2, True), server.asked, "found it with an NS lookup")

    def test_nxdomain_from_the_nameserver_is_shown_on_the_domain(self):
        self.serve()
        page = self.check_now()
        self.assertIn("NXDOMAIN (no such name)", page)
        self.assertIn("ns1.example-zone.test (the domain&#39;s nameserver)", page)
        self.assertIn("data-verify-error", page)
        self.assertIn("NXDOMAIN", self.domain("example-zone.test")["verify_error"])
        self.assertIsNone(self.domain("example-zone.test")["verified_at"])

    def test_wrong_value_and_servfail_are_explained(self):
        self.serve(txt={self.name: "webmanager-verify=nope"})
        self.assertIn("not the right value (it says webmanager-verify=nope)", self.check_now())
        self.serve(auth_rcode=2, resolver_rcode=2)
        page = self.check_now()
        self.assertIn("SERVFAIL", page)
        self.assertIn("The DNS lookup didn&#39;t work", page)

    def test_a_timeout_names_the_server(self):
        import socket

        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as silent:
            silent.bind(("127.0.0.1", 0))
            with patch.object(own_domains, "_nameservers", return_value=["127.0.0.1"]), \
                    patch.object(own_domains, "DNS_PORT", silent.getsockname()[1]):
                with self.assertRaises(own_domains.DNSLookupError) as raised:
                    own_domains.txt_records(self.name, timeout=0.2)
        self.assertIn("127.0.0.1 timed out", str(raised.exception))


if __name__ == "__main__":
    unittest.main()


class EndToEndTests(OwnDomainsBase):
    """Deploying on an own domain through the real pages."""

    def repository_for(self, user_id, folder):
        root = Path(self.temp_directory.name) / f"repo-{user_id}" / folder
        root.mkdir(parents=True)
        (root / "index.html").write_text("hi", encoding="utf-8")
        return self.add_repository(user_id, root)

    def deploy(self, repository, slug, domain_id, root=False):
        return self.client.post(f"/repositories/{repository}/deploy-choice", data={
            "_csrf_token": self.csrf(), "choice": "site:public", "site_name": slug.title(), "slug": slug,
            "domain_id": str(domain_id), **({"use_domain_root": "on"} if root else {}),
        }, follow_redirects=True)

    def test_owner_deploys_on_it_others_cannot(self):
        row = self.verified_domain()
        repository = self.repository_for(self.alice, "public")
        self.login_user(self.alice)
        choose = self.client.get(f"/repositories/{repository}/select").get_data(as_text=True)
        self.assertIn('data-domain="alice-shop.test"', choose)
        self.deploy(repository, "shop", row["id"])
        with self.app.app_context():
            site = get_db().execute("SELECT * FROM sites WHERE slug = 'shop'").fetchone()
        self.assertEqual(site["domain_id"], row["id"])
        self.assertIn("shop.alice-shop.test", site["nginx_config"])
        settings = self.client.get(f"/sites/{site['id']}/settings").get_data(as_text=True)
        self.assertIn("alice-shop.test", settings)

        bob_repository = self.repository_for(self.bob, "public")
        self.login_user(self.bob)
        self.assertNotIn("alice-shop.test", self.client.get(f"/repositories/{bob_repository}/select").get_data(as_text=True))
        self.deploy(bob_repository, "evil", row["id"])
        with self.app.app_context():
            self.assertIsNone(get_db().execute("SELECT 1 FROM sites WHERE slug = 'evil'").fetchone())

    def test_unverified_domain_cannot_be_used_even_by_its_owner(self):
        self.allow_domains(self.alice)
        self.add_domain(self.alice)
        row = self.domain("alice-shop.test")
        repository = self.repository_for(self.alice, "public")
        self.login_user(self.alice)
        self.assertNotIn('data-domain="alice-shop.test"',
                         self.client.get(f"/repositories/{repository}/select").get_data(as_text=True))
        self.deploy(repository, "shop", row["id"])
        with self.app.app_context():
            self.assertIsNone(get_db().execute("SELECT 1 FROM sites WHERE slug = 'shop'").fetchone())

    def test_bare_domain(self):
        row = self.verified_domain()
        repository = self.repository_for(self.alice, "public")
        self.login_user(self.alice)
        self.deploy(repository, "shop", row["id"], root=True)
        with self.app.app_context():
            site = get_db().execute("SELECT * FROM sites WHERE slug = 'shop'").fetchone()
        self.assertEqual(site["use_domain_root"], 1)
        self.assertRegex(site["nginx_config"], r"server_name alice-shop\.test;")


class WordingAndVerifyDetailsTests(OwnDomainsBase):
    def test_pages_dont_mention_super_admins(self):
        self.allow_domains(self.alice)
        self.login_user(self.alice)
        account = self.client.get("/account").get_data(as_text=True)
        section = account[account.index('id="domains"'):]
        self.assertNotIn("super admin", section.lower())
        self.assertIn("private to your account", section)
        docs = self.client.get("/docs").get_data(as_text=True)
        topic = docs[docs.index('id="own-domains"'):docs.index('id="analytics"')]
        self.assertNotIn("super admin", topic.lower())

    def test_quotes_pasted_with_the_value_are_fine(self):
        self.allow_domains(self.alice)
        self.add_domain(self.alice)
        row = self.domain("alice-shop.test")
        self.verify(self.alice, row["id"], [f'"webmanager-verify={row["verify_token"]}"'])
        self.assertIsNotNone(self.domain("alice-shop.test")["verified_at"])

    def test_name_with_the_domain_twice_is_explained(self):
        self.allow_domains(self.alice)
        self.add_domain(self.alice)
        row = self.domain("alice-shop.test")
        value = f"webmanager-verify={row['verify_token']}"
        answers = {"_webmanager-verify.alice-shop.test.alice-shop.test": [value]}
        self.login_user(self.alice)
        with patch.object(own_domains, "txt_records", side_effect=lambda name: answers.get(name, [])):
            page = self.client.post(f"/account/domains/{row['id']}/verify", data={"_csrf_token": self.csrf()},
                                    follow_redirects=True).get_data(as_text=True)
        self.assertIn("added the domain to the name again", page)
        self.assertIsNone(self.domain("alice-shop.test")["verified_at"])


try:
    import dnslib  # noqa: F401
except ImportError:  # optional: only for the real DNS server check
    dnslib = None


@unittest.skipIf(dnslib is None, "dnslib isn't installed")
class RealDnsServerTests(unittest.TestCase):
    """txt_records against a real DNS server on this machine (dnslib)."""

    def setUp(self):
        import socket

        from dnslib.server import DNSServer
        from dnslib.zoneresolver import ZoneResolver

        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.bind(("127.0.0.1", 0))
            self.port = probe.getsockname()[1]
        zone = (
            '_webmanager-verify.shop.test. 60 IN TXT "webmanager-verify=abc"\n'
            '_webmanager-verify.shop.test. 60 IN TXT "other=1"\n'
            '_webmanager-verify.split.test. 60 IN TXT "webmanager-verify=" "def"\n'
            f'_webmanager-verify.big.test. 60 IN TXT "{"y" * 250}" "{"z" * 250}" "{"w" * 250}"\n'
            "shop.test. 60 IN A 192.0.2.1\n"
        )
        resolver = ZoneResolver(zone)

        class Quiet:
            def __getattr__(self, _name):
                return lambda *args, **kwargs: None

        self.servers = [DNSServer(resolver, port=self.port, address="127.0.0.1", logger=Quiet()),
                        DNSServer(resolver, port=self.port, address="127.0.0.1", tcp=True, logger=Quiet())]
        for server in self.servers:
            server.start_thread()
        patcher = patch.object(own_domains, "_nameservers", return_value=["127.0.0.1"])
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        for server in self.servers:
            server.stop()

    def test_lookups(self):
        lookup = lambda name: own_domains.txt_records(name, port=self.port)  # noqa: E731
        self.assertEqual(lookup("_webmanager-verify.shop.test"), ["webmanager-verify=abc", "other=1"])
        self.assertEqual(lookup("_webmanager-verify.split.test"), ["webmanager-verify=def"])
        self.assertEqual(len(lookup("_webmanager-verify.big.test")[0]), 750)
        self.assertEqual(lookup("_webmanager-verify.none.test"), [])
        self.assertEqual(lookup("shop.test"), [])
