"""Routing domains through Cloudflare automatically, with Cloudflare's API
faked: off by default, custom hostnames for domains elsewhere, a tunnel rule
and proxied CNAME for zones in the same account, only WebManager's own routes
removed, other tunnel rules and the catch-all kept, never on a replica, a cap
on custom hostnames, retries when Cloudflare is down, and the token never
shown or logged."""

import json
import re
import unittest
from unittest.mock import MagicMock, patch

import requests

from tests.test_own_domains import OwnDomainsBase
from webmanager import cloudflare
from webmanager.db import get_db
from pathlib import Path

TOKEN = "cf-token-" + "x" * 32
ACCOUNT = "a" * 32
ZONE = "b" * 32
OWN_ZONE = "c" * 32
TUNNEL = "6ff42ae2-765d-4adf-8112-31c55c1551ef"


def answer(status=200, result=None, success=True, errors=None):
    response = MagicMock()
    response.status_code = status
    response.json.return_value = {"success": success, "result": result, "errors": errors or []}
    return response


class FakeCloudflare:
    def __init__(self):
        self.zones = {"webmanager.example": ZONE}  # zones in this account
        self.dns = {}  # zone -> [records]
        self.custom = {}  # id -> record
        self.ingress = [{"hostname": "keep.example.org", "service": "http://localhost:3000"},
                        {"service": "http_status:404"}]
        self.config_extra = {"warp-routing": {"enabled": False}}
        self.calls = []
        self.down = False
        self.remote = True
        self.next_id = 1

    def __call__(self, method, url, params=None, json=None, headers=None, timeout=None):
        self.calls.append((method, url, params, json, headers))
        if self.down:
            raise requests.ConnectionError("down")
        path = url.removeprefix(cloudflare.API)
        if path == "/zones" and method == "GET":
            zone = self.zones.get(params["name"])
            return answer(result=[{"id": zone, "name": params["name"]}] if zone else [])
        match = re.fullmatch(r"/zones/(\w+)/dns_records(?:/(\w+))?", path)
        if match:
            zone, record_id = match.groups()
            records = self.dns.setdefault(zone, [])
            if method == "GET":
                return answer(result=[r for r in records if r["name"] == params["name"]])
            if method == "POST":
                record = {**json, "id": f"rec{self.next_id}"}
                self.next_id += 1
                records.append(record)
                return answer(result=record)
            if method == "DELETE":
                self.dns[zone] = [r for r in records if r["id"] != record_id]
                return answer(result={"id": record_id})
        match = re.fullmatch(r"/zones/(\w+)/custom_hostnames(?:/([\w-]+))?", path)
        if match:
            _zone, custom_id = match.groups()
            if custom_id == "fallback_origin":
                return answer(result={"origin": "fallback.webmanager.example", "status": "active"})
            if method == "POST":
                record = {"id": f"ch{self.next_id}", "hostname": json["hostname"], "status": "pending",
                          "ssl": {"status": "pending_validation"},
                          "verification_errors": ["custom hostname does not CNAME to this zone."],
                          "ownership_verification": {"type": "txt", "name": f"_cf-custom-hostname.{json['hostname']}",
                                                     "value": "abc-123"}}
                self.next_id += 1
                self.custom[record["id"]] = record
                return answer(result=record)
            if method == "GET":
                return answer(result=self.custom[custom_id])
            if method == "DELETE":
                self.custom.pop(custom_id, None)
                return answer(result={"id": custom_id})
        if path == f"/zones/{ZONE}":
            return answer(result={"id": ZONE, "name": "webmanager.example"})
        if path == f"/accounts/{ACCOUNT}/cfd_tunnel/{TUNNEL}":
            return answer(result={"id": TUNNEL, "name": "home", "remote_config": self.remote})
        if path == f"/accounts/{ACCOUNT}/cfd_tunnel/{TUNNEL}/configurations":
            if method == "GET":
                return answer(result={"config": {**self.config_extra, "ingress": list(self.ingress)}})
            if method == "PUT":
                self.ingress = json["config"]["ingress"]
                self.config_extra = {k: v for k, v in json["config"].items() if k != "ingress"}
                return answer(result={})
        return answer(404, success=False, errors=[{"code": 7003, "message": f"no route {method} {path}"}])

    def hostnames(self):
        return [rule.get("hostname") for rule in self.ingress]


class CloudflareBase(OwnDomainsBase):
    def setUp(self):
        super().setUp()
        self.fake = FakeCloudflare()
        patcher = patch.object(cloudflare.requests, "request", side_effect=self.fake)
        patcher.start()
        self.addCleanup(patcher.stop)

    def configure(self, cap=100):
        self.login_user(self.admin)
        return self.client.post("/admin/cloudflare", data={
            "_csrf_token": self.csrf(), "api_token": TOKEN, "account_id": ACCOUNT, "tunnel_id": TUNNEL,
            "zone_id": ZONE, "service": "http://localhost:80", "max_custom_hostnames": str(cap)},
            follow_redirects=True)

    def site_on(self, domain_id, slug="shop", owner=None):
        root = Path(self.temp_directory.name) / f"repo-{slug}" / "public"
        root.mkdir(parents=True)
        (root / "index.html").write_text("hi", encoding="utf-8")
        owner = owner or self.alice
        self.port = getattr(self, "port", 43200) + 1
        site_id = self.add_site(owner, self.add_repository(owner, root), root, port=self.port)
        with self.app.app_context():
            database = get_db()
            database.execute("UPDATE sites SET domain_id = ?, slug = ?, name = ? WHERE id = ?",
                             (domain_id, slug, slug.title(), site_id))
            database.commit()
        return site_id

    def sync(self):
        return cloudflare.sync(self.app)

    def routes(self):
        with self.app.app_context():
            return {row["hostname"]: dict(row) for row in get_db().execute("SELECT * FROM cloudflare_routes")}


class OffTests(CloudflareBase):
    def test_off_by_default_makes_no_calls(self):
        row = self.verified_domain()
        self.site_on(row["id"])
        self.assertIsNone(self.sync())
        self.assertEqual(self.fake.calls, [])
        self.login_user(self.alice)
        self.assertNotIn("Routing through Cloudflare", self.client.get("/account").get_data(as_text=True))


class SaasTests(CloudflareBase):
    def test_a_verified_domain_with_a_site_gets_a_custom_hostname_and_an_ingress_rule(self):
        self.configure()
        row = self.verified_domain()
        self.site_on(row["id"])
        self.sync()
        route = self.routes()["shop.alice-shop.test"]
        self.assertEqual(route["kind"], "saas")
        self.assertEqual(route["status"], "needs_dns")
        created = [call for call in self.fake.calls if call[0] == "POST" and call[1].endswith("/custom_hostnames")]
        self.assertEqual(created[0][3], {"hostname": "shop.alice-shop.test", "ssl": {"method": "http", "type": "dv"}})
        self.assertIn("shop.alice-shop.test", self.fake.hostnames())
        self.assertEqual(self.fake.ingress[-1], {"service": "http_status:404"})
        self.login_user(self.alice)
        page = self.client.get("/account").get_data(as_text=True)
        self.assertIn("Needs your DNS change", page)
        self.assertIn("_cf-custom-hostname.shop.alice-shop.test", page)
        # Cloudflare finishes: the next sync shows it live.
        for record in self.fake.custom.values():
            record.update(status="active", ssl={"status": "active"}, verification_errors=[])
        self.sync()
        self.assertEqual(self.routes()["shop.alice-shop.test"]["status"], "live")

    def test_an_unverified_domain_is_never_routed(self):
        self.configure()
        self.allow_domains(self.alice)
        self.add_domain(self.alice)
        self.site_on(self.domain("alice-shop.test")["id"])
        self.sync()
        self.assertEqual(self.routes(), {})


class SameAccountTests(CloudflareBase):
    def test_a_zone_in_the_account_gets_a_tunnel_rule_and_a_proxied_cname(self):
        self.fake.zones["alice-shop.test"] = OWN_ZONE
        self.configure()
        row = self.verified_domain()
        self.site_on(row["id"])
        self.sync()
        route = self.routes()["shop.alice-shop.test"]
        self.assertEqual((route["kind"], route["status"]), ("tunnel_dns", "live"))
        self.assertEqual(self.fake.dns[OWN_ZONE], [{"type": "CNAME", "name": "shop.alice-shop.test",
                                                   "content": f"{TUNNEL}.cfargotunnel.com", "proxied": True,
                                                   "comment": "Managed by WebManager", "id": route["dns_record_id"]}])
        self.assertFalse(any(call[1].endswith("/custom_hostnames") for call in self.fake.calls))
        self.assertIn("shop.alice-shop.test", self.fake.hostnames())

    def test_an_identical_record_is_reused_and_a_different_one_is_left_alone(self):
        self.fake.zones["alice-shop.test"] = OWN_ZONE
        self.fake.dns[OWN_ZONE] = [{"id": "theirs", "type": "CNAME", "name": "shop.alice-shop.test",
                                    "content": f"{TUNNEL}.cfargotunnel.com", "proxied": True},
                                   {"id": "other", "type": "A", "name": "blog.alice-shop.test", "content": "192.0.2.1"}]
        self.configure()
        row = self.verified_domain()
        self.site_on(row["id"], "shop")
        self.site_on(row["id"], "blog")
        self.sync()
        routes = self.routes()
        self.assertIsNone(routes["shop.alice-shop.test"]["dns_record_id"])
        self.assertEqual(routes["blog.alice-shop.test"]["status"], "error")
        self.assertIn("didn't make", routes["blog.alice-shop.test"]["last_error"])
        self.assertEqual(len(self.fake.dns[OWN_ZONE]), 2, "nothing created or changed")
        # Removing the site never deletes the record WebManager didn't make.
        with self.app.app_context():
            get_db().execute("DELETE FROM sites WHERE slug = 'shop'")
            get_db().commit()
        self.sync()
        self.assertEqual({r["id"] for r in self.fake.dns[OWN_ZONE]}, {"theirs", "other"})


class RemovalTests(CloudflareBase):
    def test_removing_the_site_or_the_domain_removes_only_webmanagers_routes(self):
        self.fake.zones["alice-shop.test"] = OWN_ZONE
        self.configure()
        row = self.verified_domain()
        site = self.site_on(row["id"])
        self.sync()
        self.assertIn("shop.alice-shop.test", self.fake.hostnames())
        with self.app.app_context():
            get_db().execute("DELETE FROM sites WHERE id = ?", (site,))
            get_db().commit()
        self.sync()
        self.assertEqual(self.routes(), {})
        self.assertEqual(self.fake.dns[OWN_ZONE], [])
        self.assertEqual(self.fake.hostnames(), ["keep.example.org", None])

        # A saas route goes when the own domain is removed.
        del self.fake.zones["alice-shop.test"]
        self.site_on(row["id"], "again")
        self.sync()
        self.assertEqual(len(self.fake.custom), 1)
        self.login_user(self.alice)
        self.client.post(f"/account/domains/{row['id']}/delete", data={"_csrf_token": self.csrf()})
        self.sync()
        self.assertEqual(self.fake.custom, {})
        # The site moved to the shared default domain, which is routed instead.
        self.assertEqual(set(self.routes()), {"again.webmanager.example"})
        self.assertEqual(self.fake.hostnames(), ["keep.example.org", "again.webmanager.example", None])

    def test_other_rules_and_the_catch_all_are_kept_catch_all_last(self):
        self.fake.ingress = [{"hostname": "keep.example.org", "service": "http://localhost:3000"},
                             {"hostname": "*.wild.example.org", "service": "http://localhost:4000",
                              "originRequest": {"noTLSVerify": True}},
                             {"service": "http_status:418"}]
        self.configure()
        row = self.verified_domain()
        self.site_on(row["id"])
        self.sync()
        self.assertEqual(self.fake.ingress[0], {"hostname": "keep.example.org", "service": "http://localhost:3000"})
        self.assertEqual(self.fake.ingress[1]["originRequest"], {"noTLSVerify": True})
        self.assertEqual(self.fake.ingress[2]["hostname"], "shop.alice-shop.test")
        self.assertEqual(self.fake.ingress[-1], {"service": "http_status:418"})
        self.assertEqual(self.fake.config_extra, {"warp-routing": {"enabled": False}})
        # A rule someone else made for the same hostname is never removed.
        self.fake.ingress.insert(0, {"hostname": "manual.alice-shop.test", "service": "http://x:1"})
        self.site_on(row["id"], "manual")
        self.sync()
        self.assertEqual(self.routes()["manual.alice-shop.test"]["ingress_added"], 0)
        with self.app.app_context():
            get_db().execute("DELETE FROM sites WHERE slug = 'manual'")
            get_db().commit()
        self.sync()
        self.assertIn("manual.alice-shop.test", self.fake.hostnames())


class TunnelFailureTests(CloudflareBase):
    def test_a_failed_tunnel_update_keeps_the_route_to_remove_it_later(self):
        self.configure()
        row = self.verified_domain()
        site = self.site_on(row["id"])
        self.sync()
        with self.app.app_context():
            get_db().execute("DELETE FROM sites WHERE id = ?", (site,))
            get_db().commit()
        real = self.fake.__call__

        def failing_put(method, url, **kwargs):
            if method == "PUT":
                raise requests.ConnectionError("down")
            return real(method, url, **kwargs)

        with patch.object(cloudflare.requests, "request", side_effect=failing_put):
            self.sync()
        self.assertIn("shop.alice-shop.test", self.routes(), "not forgotten while its rule is still there")
        self.assertIn("shop.alice-shop.test", self.fake.hostnames())
        self.sync()
        self.assertEqual(self.routes(), {})
        self.assertNotIn("shop.alice-shop.test", self.fake.hostnames())


class ReplicaAndCapTests(CloudflareBase):
    def test_a_replica_makes_no_calls(self):
        self.configure()
        row = self.verified_domain()
        self.site_on(row["id"])
        self.fake.calls.clear()
        manager = self.app.extensions["replication_manager"]
        with patch.object(type(manager), "is_replica", new=property(lambda _self: True)):
            self.assertIsNone(self.sync())
        self.assertEqual(self.fake.calls, [])

    def test_the_cap_stops_new_custom_hostnames(self):
        self.configure(cap=1)
        row = self.verified_domain()
        self.site_on(row["id"], "one")
        self.site_on(row["id"], "two")
        self.sync()
        routes = self.routes()
        statuses = sorted(route["status"] for route in routes.values())
        self.assertEqual(statuses, ["needs_dns", "waiting_cap"])
        self.assertEqual(len(self.fake.custom), 1)
        capped = next(route for route in routes.values() if route["status"] == "waiting_cap")
        self.assertIn("can't go live yet", capped["last_error"])
        self.login_user(self.admin)
        self.assertIn("cloudflare-cap-warning", self.client.get("/admin/?section=updates").get_data(as_text=True))
        self.login_user(self.alice)
        self.assertIn("Can&#39;t go live yet", self.client.get("/account").get_data(as_text=True))


class OutageTests(CloudflareBase):
    def test_an_outage_is_retried_later_and_never_blocks_saving(self):
        self.configure()
        row = self.verified_domain()
        self.fake.down = True
        # Saving a site doesn't call Cloudflare at all (the worker does, later).
        self.login_user(self.alice)
        self.fake.calls.clear()
        self.client.post("/account", data={"_csrf_token": self.csrf(), "display_name": "Alice"})
        self.assertEqual(self.fake.calls, [])
        self.site_on(row["id"])
        self.sync()
        route = self.routes()["shop.alice-shop.test"]
        self.assertEqual(route["status"], "error")
        self.assertIn("couldn't be reached", route["last_error"])
        self.assertEqual(route["attempts"], 1)
        self.fake.down = False
        self.fake.calls.clear()
        self.sync()
        self.assertFalse(any(call[1].endswith("/custom_hostnames") and call[0] == "POST" for call in self.fake.calls),
                         "waits for its retry time")
        with self.app.app_context():
            get_db().execute("UPDATE cloudflare_routes SET next_attempt_at = 0")
            get_db().commit()
        self.sync()
        self.assertEqual(self.routes()["shop.alice-shop.test"]["status"], "needs_dns")


class SettingsAndSecrecyTests(CloudflareBase):
    def test_test_button_reports_local_tunnels_and_saas(self):
        self.configure()
        self.fake.remote = False
        page = self.client.post("/admin/cloudflare/test", data={"_csrf_token": self.csrf()},
                                follow_redirects=True).get_data(as_text=True)
        self.assertIn("managed locally", page)
        self.assertIn("Cloudflare for SaaS is set up", page)

    def test_only_super_admins_and_the_token_is_never_shown_or_logged(self):
        self.login_user(self.alice)
        self.assertEqual(self.client.post("/admin/cloudflare", data={"_csrf_token": self.csrf(),
                                                                     "account_id": ACCOUNT}).status_code, 403)
        with self.assertLogs("webmanager", "WARNING") as logs:
            self.configure()
            self.fake.down = True
            row = self.verified_domain()
            self.site_on(row["id"])
            self.sync()
            self.app.logger.warning("marker")
        self.assertNotIn(TOKEN, "\n".join(logs.output))
        with self.app.app_context():
            stored = get_db().execute("SELECT value FROM app_settings WHERE key = ?",
                                      (cloudflare.TOKEN_SETTING,)).fetchone()["value"]
            errors = " ".join(str(r["last_error"]) for r in get_db().execute("SELECT * FROM cloudflare_routes"))
        self.assertNotIn(TOKEN, stored)
        self.assertNotIn(TOKEN, errors)
        for user, path in ((self.admin, "/admin/?section=updates"), (self.admin, "/admin/domains"),
                           (self.alice, "/account")):
            self.login_user(user)
            self.assertNotIn(TOKEN, self.client.get(path).get_data(as_text=True))
        self.assertIn(f"Bearer {TOKEN}", self.fake.calls[0][4]["Authorization"])

    def test_odd_answers_never_crash_the_test_button_or_the_sync(self):
        self.configure()
        row = self.verified_domain()
        self.site_on(row["id"])
        self.login_user(self.admin)
        with patch.object(cloudflare.requests, "request", return_value=answer(result=["not", "an", "object"])):
            page = self.client.post("/admin/cloudflare/test", data={"_csrf_token": self.csrf()},
                                    follow_redirects=True)
            self.assertEqual(page.status_code, 200)
            report = self.sync()
        self.assertNotEqual(report, {"error": "unexpected"})

    def test_cloudflare_errors_are_scrubbed(self):
        api = cloudflare.Client(TOKEN)
        with patch.object(cloudflare.requests, "request", return_value=answer(
                400, success=False, errors=[{"code": 1, "message": f"bad token {TOKEN} at https://u:p@x.example "
                                                                   "key=abc"}])):
            with self.assertRaises(cloudflare.CloudflareError) as raised:
                api.call("GET", "/zones")
        message = str(raised.exception)
        self.assertNotIn(TOKEN, message)
        self.assertNotIn("u:p@", message)
        self.assertIn("key=***", message)

    def test_saving_wakes_the_worker_and_shared_domains_are_routed(self):
        worker = self.app.extensions["cloudflare_worker"]
        with patch.object(worker, "request") as wake:
            self.configure()
        wake.assert_called()
        self.login_user(self.admin)
        self.client.post("/admin/domains", data={"_csrf_token": self.csrf(), "name": "team.test"})
        self.site_on(self.domain("team.test")["id"], "teamsite", owner=self.bob)
        self.sync()
        self.assertIn("teamsite.team.test", self.routes())


if __name__ == "__main__":
    unittest.main()
