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
TARGET = f"{TUNNEL}.cfargotunnel.com"
DASHBOARD = "webmanager.example"  # the test app's dashboard address (and default domain)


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
        self.dns_denied = set()
        self.other_tunnels = {}  # id -> {"name", "ingress", "remote"}
        self.fallback = {"origin": "fallback.webmanager.example", "status": "active"}

    def __call__(self, method, url, params=None, json=None, headers=None, timeout=None):
        self.calls.append((method, url, params, json, headers))
        if self.down:
            raise requests.ConnectionError("down")
        path = url.removeprefix(cloudflare.API)
        if path == "/zones" and method == "GET":
            assert params["account.id"] == ACCOUNT
            return answer(result=[{"id": zone, "name": name} for name, zone in self.zones.items()])
        match = re.fullmatch(r"/zones/(\w+)/dns_records(?:/(\w+))?", path)
        if match:
            zone, record_id = match.groups()
            if zone in self.dns_denied:
                return answer(403, success=False, errors=[{"code": 10000, "message": "Authentication error"}])
            records = self.dns.setdefault(zone, [])
            if method == "GET":
                return answer(result=[dict(r) for r in records])
            if method == "POST":
                record = {**json, "id": f"rec{self.next_id}"}
                self.next_id += 1
                records.append(record)
                return answer(result=record)
            if method == "PATCH":
                for record in records:
                    if record["id"] == record_id:
                        record.update(json)
                        return answer(result=dict(record))
                return answer(404, success=False, errors=[{"code": 81044, "message": "Record not found"}])
            if method == "DELETE":
                self.dns[zone] = [r for r in records if r["id"] != record_id]
                return answer(result={"id": record_id})
        match = re.fullmatch(r"/zones/(\w+)/custom_hostnames(?:/([\w-]+))?", path)
        if match:
            _zone, custom_id = match.groups()
            if custom_id == "fallback_origin":
                return answer(result=self.fallback)
            if method == "GET" and custom_id is None:
                return answer(result=[dict(r) for r in self.custom.values()])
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
        if path == f"/accounts/{ACCOUNT}/cfd_tunnel" and method == "GET":
            listed = [{"id": TUNNEL, "name": "home", "remote_config": self.remote}]
            listed += [{"id": tid, "name": other["name"], "remote_config": other.get("remote", True)}
                       for tid, other in self.other_tunnels.items()]
            return answer(result=listed)
        match = re.fullmatch(rf"/accounts/{ACCOUNT}/cfd_tunnel/([0-9a-f-]{{36}})/configurations", path)
        if match and match.group(1) in self.other_tunnels and method == "GET":
            return answer(result={"config": {"ingress": self.other_tunnels[match.group(1)]["ingress"]}})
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

    def hostnames(self, dashboard=False):
        """The rules' hostnames in order (without the dashboard's own rule)."""
        return [rule.get("hostname") for rule in self.ingress if dashboard or rule.get("hostname") != DASHBOARD]


class CloudflareBase(OwnDomainsBase):
    def setUp(self):
        super().setUp()
        self.fake = FakeCloudflare()
        patcher = patch.object(cloudflare.requests, "request", side_effect=self.fake)
        patcher.start()
        self.addCleanup(patcher.stop)

    def configure(self, cap=100, service="http://localhost:80"):
        self.login_user(self.admin)
        return self.client.post("/admin/cloudflare", data={
            "_csrf_token": self.csrf(), "api_token": TOKEN, "account_id": ACCOUNT, "tunnel_id": TUNNEL,
            "zone_id": ZONE, "service": service, "max_custom_hostnames": str(cap)},
            follow_redirects=True)

    def own_zone_site(self, slug="shop"):
        """alice-shop.test in this Cloudflare account, verified, with a site."""
        self.fake.zones["alice-shop.test"] = OWN_ZONE
        row = self.domain("alice-shop.test") or self.verified_domain()
        self.site_on(row["id"], slug)
        return row

    def rule(self, hostname):
        return next((rule for rule in self.fake.ingress if rule.get("hostname") == hostname), None)

    def record(self, zone, name):
        return next((r for r in self.fake.dns.get(zone, []) if r["name"] == name), None)

    def report(self):
        with self.app.app_context():
            return cloudflare.report(get_db())

    def writes(self):
        return [call for call in self.fake.calls if call[0] != "GET"]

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

    def routes(self, dashboard=False):
        """cloudflare_routes by hostname (without the dashboard's own route)."""
        with self.app.app_context():
            return {row["hostname"]: dict(row) for row in get_db().execute("SELECT * FROM cloudflare_routes")
                    if dashboard or row["hostname"] != DASHBOARD}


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

    def test_a_tunnel_cname_is_adopted_and_an_a_record_is_left_alone(self):
        self.fake.zones["alice-shop.test"] = OWN_ZONE
        self.fake.dns[OWN_ZONE] = [{"id": "theirs", "type": "CNAME", "name": "shop.alice-shop.test",
                                    "content": f"{TUNNEL.upper()}.cfargotunnel.com.", "proxied": True},
                                   {"id": "other", "type": "A", "name": "blog.alice-shop.test", "content": "192.0.2.1"}]
        self.configure()
        row = self.verified_domain()
        self.site_on(row["id"], "shop")
        self.site_on(row["id"], "blog")
        self.sync()
        routes = self.routes()
        self.assertEqual((routes["shop.alice-shop.test"]["dns_record_id"], routes["shop.alice-shop.test"]["dns_made"],
                          routes["shop.alice-shop.test"]["status"]), ("theirs", 0, "live"))
        blog = routes["blog.alice-shop.test"]
        self.assertEqual(blog["status"], "error")
        self.assertIn("won't replace (A record → 192.0.2.1)", blog["last_error"])
        self.assertEqual(len(self.fake.dns[OWN_ZONE]), 2, "nothing created or changed")
        # Same account: the tunnel rule is added even though the DNS step failed.
        self.assertIn("blog.alice-shop.test", self.fake.hostnames())
        self.assertEqual(blog["rule_ok"], 1)
        # An adopted record is WebManager's: it goes when the site does. The A record stays.
        with self.app.app_context():
            get_db().execute("DELETE FROM sites WHERE slug = 'shop'")
            get_db().commit()
        self.sync()
        self.assertEqual({r["id"] for r in self.fake.dns[OWN_ZONE]}, {"other"})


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
        self.assertEqual(self.fake.hostnames(), ["again.webmanager.example", "keep.example.org", None])

    def test_other_rules_and_the_catch_all_are_kept_catch_all_last(self):
        self.fake.ingress = [{"hostname": "keep.example.org", "service": "http://localhost:3000"},
                             {"hostname": "*.wild.example.org", "service": "http://localhost:4000",
                              "originRequest": {"noTLSVerify": True}},
                             {"service": "http_status:418"}]
        self.configure()
        row = self.verified_domain()
        self.site_on(row["id"])
        self.sync()
        others = [rule for rule in self.fake.ingress if rule.get("hostname") not in (DASHBOARD, "shop.alice-shop.test")]
        self.assertEqual(others, [{"hostname": "keep.example.org", "service": "http://localhost:3000"},
                                  {"hostname": "*.wild.example.org", "service": "http://localhost:4000",
                                   "originRequest": {"noTLSVerify": True}},
                                  {"service": "http_status:418"}])
        self.assertEqual(self.fake.hostnames(), ["shop.alice-shop.test", "keep.example.org", "*.wild.example.org",
                                                 None])
        self.assertEqual(self.fake.config_extra, {"warp-routing": {"enabled": False}})

    def test_an_exact_rule_for_a_wanted_hostname_is_adopted_and_removed_with_it(self):
        self.configure()
        row = self.verified_domain()
        self.fake.ingress.insert(0, {"hostname": "Manual.alice-shop.test", "service": "http://localhost:80/",
                                     "originRequest": {"httpHostHeader": "manual.alice-shop.test"}})
        self.site_on(row["id"], "manual")
        self.sync()
        route = self.routes()["manual.alice-shop.test"]
        self.assertEqual((route["ingress_added"], route["rule_made"]), (1, 0))
        adopted = [rule for rule in self.fake.ingress if rule.get("hostname") == "manual.alice-shop.test"]
        self.assertEqual(adopted, [{"hostname": "manual.alice-shop.test", "service": "http://localhost:80",
                                    "originRequest": {"httpHostHeader": "manual.alice-shop.test"}}])
        with self.app.app_context():
            get_db().execute("DELETE FROM sites WHERE slug = 'manual'")
            get_db().commit()
        self.sync()
        self.assertNotIn("manual.alice-shop.test", self.fake.hostnames())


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


class SelfHealingTests(CloudflareBase):
    def test_a_deleted_rule_and_record_are_put_back_and_live_means_both_exist(self):
        self.configure()
        self.own_zone_site()
        self.sync()
        self.assertEqual(self.routes()["shop.alice-shop.test"]["status"], "live")
        # Someone deletes the tunnel rule and the DNS record by hand.
        self.fake.ingress = [rule for rule in self.fake.ingress if rule.get("hostname") != "shop.alice-shop.test"]
        self.fake.dns[OWN_ZONE] = []
        self.sync()
        route = self.routes()["shop.alice-shop.test"]
        self.assertEqual(route["status"], "live")
        self.assertIsNotNone(self.rule("shop.alice-shop.test"))
        self.assertEqual(self.record(OWN_ZONE, "shop.alice-shop.test")["content"], TARGET)
        self.assertEqual((route["rule_ok"], route["dns_ok"], route["dns_made"]), (1, 1, 1))
        # The record can't be made again: the route isn't Live, though its rule is there.
        self.fake.dns[OWN_ZONE] = []
        self.fake.dns_denied.add(OWN_ZONE)
        self.sync()
        route = self.routes()["shop.alice-shop.test"]
        self.assertEqual(route["status"], "error")
        self.assertIn("couldn't be read", route["last_error"])
        self.assertIsNotNone(self.rule("shop.alice-shop.test"))

    def test_changing_the_service_fixes_only_webmanagers_rules(self):
        self.configure()
        self.own_zone_site()
        self.sync()
        self.assertEqual(self.rule("shop.alice-shop.test")["service"], "http://localhost:80")
        self.configure(service="http://localhost:8081")
        self.sync()
        self.assertEqual(self.rule("shop.alice-shop.test")["service"], "http://localhost:8081")
        self.assertEqual(self.rule(DASHBOARD)["service"], "http://localhost:8081")
        self.assertEqual(self.rule("keep.example.org")["service"], "http://localhost:3000")
        self.assertEqual(self.routes()["shop.alice-shop.test"]["service"], "http://localhost:8081")

    def test_webmanagers_rules_go_above_wildcards_and_keep_path_rules_above_them(self):
        self.fake.ingress = [{"hostname": "*.alice-shop.test", "service": "http://localhost:80"},
                             {"hostname": "shop.alice-shop.test", "path": "^/api", "service": "http://localhost:9000"},
                             {"hostname": "keep.example.org", "service": "http://localhost:3000"},
                             {"service": "http_status:404"}]
        self.configure()
        self.own_zone_site()
        self.sync()
        order = self.fake.hostnames(dashboard=True)
        self.assertLess(order.index("shop.alice-shop.test", 1), order.index("*.alice-shop.test"))
        self.assertEqual(self.fake.ingress[0]["path"], "^/api", "the more specific path rule stays first")
        self.assertLess(order.index(DASHBOARD), order.index("*.alice-shop.test"))
        self.assertEqual(order[-1], None)
        # Everyone else's rules keep their order.
        self.assertLess(order.index("*.alice-shop.test"), order.index("keep.example.org"))
        # Nothing changes on the next sync: no write at all.
        self.fake.calls.clear()
        self.sync()
        self.assertEqual(self.writes(), [])

    def test_api_calls_stay_low(self):
        self.configure()
        self.own_zone_site("one")
        self.own_zone_site("two")
        self.sync()
        self.fake.calls.clear()
        self.sync()
        paths = [call[1].removeprefix(cloudflare.API) for call in self.fake.calls]
        self.assertEqual(paths.count(f"/accounts/{ACCOUNT}/cfd_tunnel/{TUNNEL}/configurations"), 1)
        self.assertEqual(paths.count(f"/zones/{OWN_ZONE}/dns_records"), 1)
        self.assertEqual(paths.count(f"/zones/{ZONE}/dns_records"), 1)
        self.assertEqual(self.writes(), [])


class ServiceGuardTests(CloudflareBase):
    def test_a_different_service_on_the_persons_routes_pauses_changes_until_they_agree(self):
        self.fake.ingress = [{"hostname": "*.alice-shop.test", "service": "http://localhost:8081"},
                             {"service": "http_status:404"}]
        self.configure()
        self.own_zone_site()
        self.fake.calls.clear()
        self.sync()
        # shop is routed today (by the wildcard): nothing about it changes.
        self.assertIsNone(self.rule("shop.alice-shop.test"), "no rule jumps above the working wildcard")
        self.assertIsNone(self.record(OWN_ZONE, "shop.alice-shop.test"))
        self.assertEqual(self.fake.hostnames(), ["*.alice-shop.test", None])
        # The dashboard isn't routed by anything: it gets its route and record all the same.
        self.assertIsNotNone(self.rule(DASHBOARD))
        self.assertEqual(self.record(ZONE, DASHBOARD)["content"], TARGET)
        self.assertEqual(self.report()["paused"], "http://localhost:8081")
        self.login_user(self.admin)
        page = self.client.get("/admin/?section=updates").get_data(as_text=True)
        self.assertIn("data-cloudflare-paused", page)
        self.assertIn("http://localhost:8081", page)
        page = self.client.post("/admin/cloudflare/test", data={"_csrf_token": self.csrf()},
                                follow_redirects=True).get_data(as_text=True)
        self.assertIn("use http://localhost:8081, but the Service setting is http://localhost:80", page)
        # Set the Service to what the working routes use: WebManager takes over.
        self.configure(service="http://localhost:8081")
        self.sync()
        self.assertIsNone(self.report()["paused"])
        order = self.fake.hostnames()
        self.assertLess(order.index("shop.alice-shop.test"), order.index("*.alice-shop.test"))
        self.assertEqual(self.routes()["shop.alice-shop.test"]["status"], "live")

    def test_default_service_matches_the_gateway(self):
        self.assertEqual(cloudflare.DEFAULT_SERVICE, "http://localhost:8080")
        sites_conf = (Path(__file__).resolve().parents[1] / "deploy" / "debian" / "nginx-sites.conf").read_text()
        self.assertIn("listen 8080 default_server;", sites_conf)
        readme = (Path(__file__).resolve().parents[1] / "README.md").read_text()
        self.assertIn("(default\n`http://localhost:8080`", readme)
        self.assertNotIn("(default\n`http://localhost:80`)", readme)
        self.login_user(self.admin)
        page = self.client.get("/admin/?section=updates").get_data(as_text=True)
        self.assertIn("WebManager's address as seen from the machine running cloudflared", page)


class AdoptAndReplaceTests(CloudflareBase):
    def test_records_pointing_at_webmanager_another_way_become_the_tunnel_cname(self):
        self.fake.dns[OWN_ZONE] = [
            {"id": "d1", "type": "CNAME", "name": "shop.alice-shop.test", "content": "WebManager.example.",
             "proxied": True},
            {"id": "d2", "type": "CNAME", "name": "blog.alice-shop.test", "content": "fallback.webmanager.example",
             "proxied": False},
            {"id": "d3", "type": "CNAME", "name": "elsewhere.alice-shop.test", "content": "other.example.net",
             "proxied": True},
            {"id": "d4", "type": "TXT", "name": "shop.alice-shop.test", "content": "v=spf1 -all"},
        ]
        self.configure()
        for slug in ("shop", "blog", "elsewhere"):
            self.own_zone_site(slug)
        self.sync()
        routes = self.routes()
        for name, record_id in (("shop.alice-shop.test", "d1"), ("blog.alice-shop.test", "d2")):
            record = self.record(OWN_ZONE, name)
            self.assertEqual((record["id"], record["content"], record["proxied"]), (record_id, TARGET, True))
            self.assertEqual((routes[name]["status"], routes[name]["dns_record_id"], routes[name]["dns_made"]),
                             ("live", record_id, 0))
        self.assertEqual(self.record(OWN_ZONE, "elsewhere.alice-shop.test")["content"], "other.example.net")
        self.assertIn("CNAME record → other.example.net", routes["elsewhere.alice-shop.test"]["last_error"])
        manual = {item["hostname"]: item for item in self.report()["manual"]}
        self.assertIn(f"CNAME elsewhere.alice-shop.test → {TARGET} (proxied), replacing the CNAME record → "
                      "other.example.net", manual["elsewhere.alice-shop.test"]["dns"])
        self.assertIsNone(manual["elsewhere.alice-shop.test"]["route"], "its tunnel rule is already there")

    def test_a_domain_root_gets_a_proxied_cname_at_the_apex(self):
        self.configure()
        site = self.site_on(self.own_zone_site("other") and self.domain("alice-shop.test")["id"], "rootsite")
        with self.app.app_context():
            get_db().execute("UPDATE sites SET use_domain_root = 1 WHERE id = ?", (site,))
            get_db().commit()
        self.sync()
        record = self.record(OWN_ZONE, "alice-shop.test")
        self.assertEqual((record["type"], record["content"], record["proxied"]), ("CNAME", TARGET, True))
        self.assertIsNotNone(self.rule("alice-shop.test"))
        self.assertEqual(self.routes()["alice-shop.test"]["status"], "live")


class DashboardTests(CloudflareBase):
    def test_dashboard_addresses_are_routed_and_hand_made_ones_never_deleted(self):
        self.fake.ingress.insert(0, {"hostname": "panel.webmanager.example", "service": "http://localhost:80"})
        self.fake.dns[ZONE] = [{"id": "p1", "type": "CNAME", "name": "panel.webmanager.example", "content": TARGET,
                                "proxied": True}]
        with self.app.app_context():
            get_db().execute("INSERT INTO dashboard_domains (name, is_primary) VALUES ('panel.webmanager.example', 0)")
            get_db().commit()
        self.configure()
        self.sync()
        routes = self.routes(dashboard=True)
        self.assertEqual((routes[DASHBOARD]["status"], routes[DASHBOARD]["dashboard"], routes[DASHBOARD]["rule_made"],
                          routes[DASHBOARD]["dns_made"]), ("live", 1, 1, 1))
        self.assertEqual(self.record(ZONE, DASHBOARD)["content"], TARGET)
        panel = routes["panel.webmanager.example"]
        self.assertEqual((panel["status"], panel["ingress_added"], panel["rule_made"], panel["dns_made"]),
                         ("live", 1, 0, 0))
        # Both dashboard addresses go away: only what WebManager made is removed.
        with self.app.app_context():
            get_db().execute("DELETE FROM dashboard_domains")
            get_db().commit()
        self.sync()
        self.assertEqual(self.routes(dashboard=True), {})
        self.assertIsNotNone(self.rule("panel.webmanager.example"))
        self.assertIsNotNone(self.record(ZONE, "panel.webmanager.example"))
        self.assertIsNone(self.rule(DASHBOARD))
        self.assertIsNone(self.record(ZONE, DASHBOARD))


class ReportTests(CloudflareBase):
    def test_wildcards_are_not_needed_only_when_every_name_has_its_own_route_and_record(self):
        self.fake.ingress = [{"hostname": "*.alice-shop.test", "service": "http://localhost:80"},
                             {"hostname": "*.elsewhere.test", "service": "http://localhost:80"},
                             {"hostname": "pve.alice-shop.test", "service": "https://10.0.0.5:8006"},
                             {"service": "http_status:404"}]
        self.fake.dns[OWN_ZONE] = [
            {"id": "w", "type": "CNAME", "name": "*.alice-shop.test", "content": TARGET, "proxied": True},
            {"id": "pve", "type": "CNAME", "name": "pve.alice-shop.test", "content": TARGET, "proxied": True},
            # mc has a record pointing at the tunnel but no exact route: only the wildcard route carries it.
            {"id": "mc", "type": "CNAME", "name": "mc.alice-shop.test", "content": TARGET, "proxied": True},
            {"id": "mx", "type": "A", "name": "mail.alice-shop.test", "content": "192.0.2.9"},
        ]
        self.configure()
        self.own_zone_site()
        self.sync()
        others = {item["hostname"]: item for item in self.report()["others"]}
        self.assertEqual(others["*.alice-shop.test"]["verdict"], "keep")
        self.assertEqual(others["*.alice-shop.test"]["names"], ["mc.alice-shop.test"])
        self.assertIn("isn't needed", others["*.alice-shop.test"]["wildcard_dns"],
                      "every exact route and address has its own DNS record")
        self.assertEqual(others["*.elsewhere.test"]["verdict"], "unknown")
        self.assertIn("can't read the zone for elsewhere.test", others["*.elsewhere.test"]["reason"])
        self.assertEqual(others["pve.alice-shop.test"]["verdict"], "keep")
        managed = {item["hostname"]: item for item in self.report()["managed"]}
        self.assertEqual(managed["shop.alice-shop.test"]["label"], "Live")
        self.assertIn("DNS record: yes", managed["shop.alice-shop.test"]["dns"])
        # mc gets its own route: the wildcard route isn't needed any more.
        self.fake.ingress.insert(0, {"hostname": "mc.alice-shop.test", "service": "tcp://10.0.0.6:25565"})
        self.sync()
        others = {item["hostname"]: item for item in self.report()["others"]}
        self.assertEqual(others["*.alice-shop.test"]["verdict"], "not_needed")
        self.login_user(self.admin)
        page = self.client.get("/admin/?section=updates").get_data(as_text=True)
        self.assertIn('data-hostname="*.alice-shop.test" data-verdict="not_needed"', page)
        self.assertIn("Not needed", page)
        self.assertNotIn("Safe to delete", page)
        self.assertIn('data-report-wildcard-records', page)

    def test_a_duplicate_exact_route_is_safe_and_unrouted_addresses_are_explained(self):
        self.fake.ingress.insert(0, {"hostname": "shop.alice-shop.test", "service": "http://localhost:80"})
        self.fake.ingress.insert(1, {"hostname": "shop.alice-shop.test", "service": "http://localhost:80"})
        self.configure()
        self.own_zone_site()
        self.allow_domains(self.bob)
        self.add_domain(self.bob, "bob-unproved.test")
        self.site_on(self.domain("bob-unproved.test")["id"], "bobsite", owner=self.bob)
        self.sync()
        others = {item["hostname"]: item for item in self.report()["others"]}
        self.assertEqual(others["shop.alice-shop.test"]["verdict"], "not_needed")
        unrouted = {item["hostname"]: item for item in self.report()["not_routed"]}
        self.assertIn("isn't verified yet", unrouted["bobsite.bob-unproved.test"]["reason"])

    def test_test_button_reports_token_scope_and_changes_nothing(self):
        self.configure()
        self.own_zone_site()
        self.login_user(self.admin)
        self.client.post("/admin/domains", data={"_csrf_token": self.csrf(), "name": "team.test"})
        self.fake.calls.clear()
        page = self.client.post("/admin/cloudflare/test", data={"_csrf_token": self.csrf()},
                                follow_redirects=True).get_data(as_text=True)
        self.assertEqual(self.writes(), [], "Test only reads")
        self.assertIn("Treated as your Cloudflare account", page)
        self.assertIn("alice-shop.test (zone alice-shop.test)", page)
        self.assertIn("Treated as other people&#39;s (Cloudflare for SaaS custom hostnames): team.test", page)
        self.assertIn("can&#39;t see a zone for team.test", page)
        self.assertIn("Routes report:", page)
        self.assertEqual(self.report()["source"], "test")
        managed = {item["hostname"]: item for item in self.report()["managed"]}
        self.assertEqual(managed["shop.alice-shop.test"]["label"], "Waiting for the next sync")


class SaasTargetTests(CloudflareBase):
    def test_owners_are_told_the_fallback_origin_or_nothing_to_add(self):
        self.configure()
        row = self.verified_domain()
        self.site_on(row["id"])
        self.sync()
        route = self.routes()["shop.alice-shop.test"]
        self.assertIn({"type": "CNAME", "name": "shop.alice-shop.test", "value": "fallback.webmanager.example"},
                      json.loads(route["dns_needed"]))
        self.login_user(self.alice)
        page = self.client.get("/account").get_data(as_text=True)
        self.assertIn('<code data-cname-target>fallback.webmanager.example</code>', page)
        self.assertNotIn("data-same-account", page)
        # The same domain in this Cloudflare account: nothing to add.
        self.fake.zones["alice-shop.test"] = OWN_ZONE
        self.sync()
        page = self.client.get("/account").get_data(as_text=True)
        self.assertIn("data-same-account", page)
        self.assertIn("Nothing to add at your DNS", page)
        self.assertNotIn("data-saas-steps", page)
        self.assertEqual(self.fake.custom, {}, "the custom hostname it no longer needs is removed")

    def test_without_a_fallback_origin_no_wrong_target_is_given(self):
        self.fake.fallback = {"origin": "", "status": "pending"}
        self.configure()
        row = self.verified_domain()
        self.site_on(row["id"])
        self.sync()
        route = self.routes()["shop.alice-shop.test"]
        self.assertNotIn("CNAME", route["dns_needed"])
        self.assertIn("no active fallback origin", route["last_error"])
        self.login_user(self.alice)
        page = self.client.get("/account").get_data(as_text=True)
        self.assertIn("data-no-cname-target", page)
        self.assertNotIn(DASHBOARD + "</code>", page.split('id="domains"')[1].split("</section>")[0])

    def test_sites_on_the_configured_base_domain_without_a_domain_row_are_routed(self):
        self.app.config["SITE_BASE_DOMAIN"] = "legacy.test"
        self.configure()
        site = self.site_on(None, "old")
        with self.app.app_context():
            get_db().execute("UPDATE sites SET domain_id = NULL WHERE id = ?", (site,))
            get_db().commit()
        self.sync()
        self.assertIn("old.legacy.test", self.routes())


class SyncButtonTests(CloudflareBase):
    def test_sync_now_needs_a_super_admin_and_the_form_token_and_is_forwarded_from_replicas(self):
        from webmanager import replication

        self.configure()
        worker = self.app.extensions["cloudflare_worker"]
        self.login_user(self.alice)
        self.assertEqual(self.client.post("/admin/cloudflare/sync", data={"_csrf_token": self.csrf()}).status_code,
                         403)
        self.login_user(self.admin)
        self.assertIn(self.client.post("/admin/cloudflare/sync", data={}).status_code, (400, 403))
        with patch.object(worker, "request") as wake:
            response = self.client.post("/admin/cloudflare/sync", data={"_csrf_token": self.csrf()})
        self.assertIn(response.status_code, (302, 303))
        wake.assert_called()
        self.assertNotIn("admin.cloudflare_sync", replication._LOCAL_ONLY_ENDPOINTS)
        page = self.client.get("/admin/?section=updates").get_data(as_text=True)
        self.assertIn('formaction="/admin/cloudflare/sync"', page)


class MaintainerSetupTests(CloudflareBase):
    """A setup like the one that asked for this: one dashboard-managed tunnel,
    hand-made wildcard and domain-root routes to http://localhost:8081, the
    Service setting still on the old default, WebManager's own earlier rules on
    port 80 below the wildcards, and a test account's verified domain whose
    owner added the CNAME to the dashboard they were told to."""

    def test_nothing_breaks_then_everything_heals_once_the_service_agrees(self):
        self.fake.zones.update({"club.test": "d" * 32, "team.test": "e" * 32, "mine.test": "f" * 32})
        club, team, mine = "d" * 32, "e" * 32, "f" * 32
        self.fake.ingress = [
            {"hostname": "*.club.test", "service": "http://localhost:8081"},
            {"hostname": "club.test", "service": "http://localhost:8081"},
            {"hostname": "*.team.test", "service": "http://localhost:8081"},
            {"hostname": "cards.team.test", "service": "http://localhost:80", "originRequest": {}},
            {"service": "http_status:404"},
        ]
        self.fake.dns[club] = [
            {"id": "c0", "type": "CNAME", "name": "club.test", "content": TARGET, "proxied": True},
            {"id": "c1", "type": "CNAME", "name": "*.club.test", "content": TARGET, "proxied": True},
            {"id": "c2", "type": "CNAME", "name": "pve.club.test", "content": TARGET, "proxied": True},
        ]
        self.fake.dns[team] = [
            {"id": "t1", "type": "CNAME", "name": "*.team.test", "content": TARGET, "proxied": True},
            {"id": "t2", "type": "CNAME", "name": "cards.team.test", "content": TARGET, "proxied": True},
        ]
        self.fake.dns[mine] = [{"id": "m1", "type": "CNAME", "name": "mine.test", "content": DASHBOARD,
                                "proxied": False}]
        self.configure()
        self.login_user(self.admin)
        for name in ("club.test", "team.test"):
            self.client.post("/admin/domains", data={"_csrf_token": self.csrf(), "name": name})
        root = self.site_on(self.domain("club.test")["id"], "clubroot")
        with self.app.app_context():
            get_db().execute("UPDATE sites SET use_domain_root = 1 WHERE id = ?", (root,))
            get_db().commit()
        self.site_on(self.domain("club.test")["id"], "games")
        self.site_on(self.domain("team.test")["id"], "cards")
        with self.app.app_context():
            # WebManager's own earlier rule (made by the version before this one).
            get_db().execute("INSERT INTO cloudflare_routes (hostname, domain_id, kind, zone_id, ingress_added, "
                             "rule_made, status) VALUES ('cards.team.test', ?, 'tunnel_dns', ?, 1, 1, 'live')",
                             (self.domain("team.test")["id"], team))
            get_db().commit()
        tester = self.verified_domain(self.bob, "mine.test")
        mine_site = self.site_on(tester["id"], "home", owner=self.bob)
        with self.app.app_context():
            get_db().execute("UPDATE sites SET use_domain_root = 1 WHERE id = ?", (mine_site,))
            get_db().commit()

        before = [dict(rule) for rule in self.fake.ingress]
        self.fake.calls.clear()
        self.sync()
        # A Service setting that disagrees changes nothing that's routed today:
        # every existing rule is still there, unchanged and in the same order.
        self.assertEqual([rule for rule in self.fake.ingress if rule in before], before)
        self.assertEqual(self.rule("cards.team.test")["service"], "http://localhost:80")
        self.assertEqual(self.record(mine, "mine.test")["content"], DASHBOARD, "nothing replaced")
        added = [rule["hostname"] for rule in self.fake.ingress if rule not in before]
        self.assertEqual(sorted(added), sorted([DASHBOARD, "mine.test"]), "only addresses nothing routed")
        self.assertEqual(self.report()["paused"], "http://localhost:8081")

        self.configure(service="http://localhost:8081")
        self.sync()
        routes = self.routes()
        for name in ("club.test", "games.club.test", "cards.team.test", "mine.test"):
            self.assertEqual(routes[name]["status"], "live", name)
            self.assertEqual(self.rule(name)["service"], "http://localhost:8081", name)
        self.assertEqual((routes["club.test"]["rule_made"], routes["club.test"]["dns_record_id"]), (0, "c0"))
        self.assertEqual(self.record(mine, "mine.test")["content"], TARGET, "the CNAME to the dashboard is replaced")
        order = self.fake.hostnames()
        for name in ("club.test", "games.club.test"):
            self.assertLess(order.index(name), order.index("*.club.test"))
        self.assertLess(order.index("cards.team.test"), order.index("*.team.test"))
        others = {item["hostname"]: item for item in self.report()["others"]}
        self.assertEqual(set(others), {"*.club.test", "*.team.test"})
        self.assertEqual((others["*.club.test"]["verdict"], others["*.club.test"]["names"]),
                         ("keep", ["pve.club.test"]))
        self.assertEqual(others["*.team.test"]["verdict"], "not_needed")
        self.assertEqual(self.report()["manual"], [])


class NoWildcardTests(CloudflareBase):
    """Every address has its own route and record, so no wildcard is needed:
    replica addresses too, and exact routes in any tunnel get a DNS record."""

    OTHER = "0a1b2c3d-1111-2222-3333-444455556666"

    def test_replica_addresses_get_their_own_route_and_go_with_the_replica(self):
        from webmanager import server_aliases

        self.configure()
        with self.app.app_context():
            server_aliases.assign(get_db(), "http://192.168.10.116:8080")
        self.sync()
        route = self.routes(dashboard=True)["replica1.webmanager.example"]
        self.assertEqual((route["status"], route["dashboard"], route["rule_made"], route["dns_made"]),
                         ("live", 1, 1, 1))
        self.assertEqual(self.record(ZONE, "replica1.webmanager.example")["content"], TARGET)
        self.assertIsNotNone(self.rule("replica1.webmanager.example"))
        managed = {item["hostname"]: item for item in self.report()["managed"]}
        self.assertEqual(managed["replica1.webmanager.example"]["role"], "replica")
        self.login_user(self.admin)
        self.assertIn(">Replica</span>", self.client.get("/admin/?section=updates").get_data(as_text=True))
        with self.app.app_context():
            server_aliases.remove(get_db(), "http://192.168.10.116:8080")
        self.sync()
        self.assertNotIn("replica1.webmanager.example", self.routes(dashboard=True))
        self.assertIsNone(self.rule("replica1.webmanager.example"))
        self.assertIsNone(self.record(ZONE, "replica1.webmanager.example"))

    def test_a_route_in_webmanagers_tunnel_with_no_dns_record_gets_one(self):
        self.fake.zones["alice-shop.test"] = OWN_ZONE
        self.fake.ingress.insert(0, {"hostname": "mcstats.alice-shop.test", "service": "http://10.0.0.9:8080"})
        self.configure()
        self.sync()
        record = self.record(OWN_ZONE, "mcstats.alice-shop.test")
        self.assertEqual((record["content"], record["proxied"]), (TARGET, True))
        no_dns = {item["hostname"]: item for item in self.report()["no_dns"]}
        self.assertEqual(no_dns["mcstats.alice-shop.test"]["state"], "added")
        self.assertEqual(self.rule("mcstats.alice-shop.test")["service"], "http://10.0.0.9:8080", "rule untouched")
        # The route goes: so does the record WebManager added for it.
        self.fake.ingress = [rule for rule in self.fake.ingress if rule.get("hostname") != "mcstats.alice-shop.test"]
        self.sync()
        self.assertIsNone(self.record(OWN_ZONE, "mcstats.alice-shop.test"))
        # A record someone else made is never removed.
        self.fake.dns[OWN_ZONE].append({"id": "theirs", "type": "A", "name": "keep.alice-shop.test",
                                        "content": "192.0.2.4"})
        self.fake.ingress.insert(0, {"hostname": "keep.alice-shop.test", "service": "http://10.0.0.9:80"})
        self.sync()
        self.fake.ingress = [rule for rule in self.fake.ingress if rule.get("hostname") != "keep.alice-shop.test"]
        self.sync()
        self.assertIsNotNone(self.record(OWN_ZONE, "keep.alice-shop.test"))

    def test_routes_in_other_tunnels_with_no_record_are_reported_with_a_button(self):
        self.fake.zones["alice-shop.test"] = OWN_ZONE
        self.fake.other_tunnels[self.OTHER] = {"name": "Games", "ingress": [
            {"hostname": "game.alice-shop.test", "service": "tcp://10.0.0.7:25565"},
            {"hostname": "fine.alice-shop.test", "service": "http://10.0.0.7:80"},
            {"hostname": "*.alice-shop.test", "service": "http://10.0.0.7:80"},
            {"service": "http_status:404"}]}
        self.fake.dns[OWN_ZONE] = [{"id": "f", "type": "CNAME", "name": "fine.alice-shop.test",
                                    "content": f"{self.OTHER}.cfargotunnel.com", "proxied": True}]
        self.configure()
        self.sync()
        self.assertIsNone(self.record(OWN_ZONE, "game.alice-shop.test"), "never added for another tunnel by itself")
        manual = {item["hostname"]: item for item in self.report()["manual"]}
        self.assertIn("game.alice-shop.test", manual)
        self.assertNotIn("fine.alice-shop.test", manual)
        self.assertEqual(manual["game.alice-shop.test"]["dns"],
                         f"CNAME game.alice-shop.test → {self.OTHER}.cfargotunnel.com (proxied)")
        self.assertTrue(manual["game.alice-shop.test"]["can_add"])
        self.login_user(self.admin)
        page = self.client.post("/admin/cloudflare/test", data={"_csrf_token": self.csrf()},
                                follow_redirects=True).get_data(as_text=True)
        self.assertIn("game.alice-shop.test has a route in the tunnel Games but no DNS record", page)
        self.assertIn('action="/admin/cloudflare/record"', page)
        # The button: only a real route of that tunnel, only once.
        refused = self.client.post("/admin/cloudflare/record", data={
            "_csrf_token": self.csrf(), "tunnel_id": self.OTHER, "hostname": "evil.alice-shop.test"},
            follow_redirects=True).get_data(as_text=True)
        self.assertIn("isn&#39;t a route in that tunnel", refused)
        page = self.client.post("/admin/cloudflare/record", data={
            "_csrf_token": self.csrf(), "tunnel_id": self.OTHER, "hostname": "game.alice-shop.test"},
            follow_redirects=True).get_data(as_text=True)
        self.assertIn("Added a proxied CNAME for game.alice-shop.test", page)
        record = self.record(OWN_ZONE, "game.alice-shop.test")
        self.assertEqual((record["content"], record["proxied"]), (f"{self.OTHER}.cfargotunnel.com", True))
        again = self.client.post("/admin/cloudflare/record", data={
            "_csrf_token": self.csrf(), "tunnel_id": self.OTHER, "hostname": "game.alice-shop.test"},
            follow_redirects=True).get_data(as_text=True)
        self.assertIn("already has a DNS record", again)
        self.login_user(self.alice)
        self.assertEqual(self.client.post("/admin/cloudflare/record", data={
            "_csrf_token": self.csrf(), "tunnel_id": self.OTHER, "hostname": "game.alice-shop.test"}).status_code,
            403)

    def test_a_wildcard_dns_record_is_needed_while_a_tunnel_route_under_it_has_no_record(self):
        self.fake.zones["alice-shop.test"] = OWN_ZONE
        self.fake.other_tunnels[self.OTHER] = {"name": "Games", "ingress": [
            {"hostname": "game.alice-shop.test", "service": "tcp://10.0.0.7:25565"},
            {"service": "http_status:404"}]}
        self.fake.dns[OWN_ZONE] = [{"id": "w", "type": "CNAME", "name": "*.alice-shop.test", "content": TARGET,
                                    "proxied": True}]
        self.configure()
        self.sync()
        records = {item["hostname"]: item for item in self.report()["wildcard_records"]}
        self.assertEqual(records["*.alice-shop.test"]["verdict"], "keep")
        self.assertEqual(records["*.alice-shop.test"]["names"], ["game.alice-shop.test"])
        self.fake.dns[OWN_ZONE].append({"id": "g", "type": "CNAME", "name": "game.alice-shop.test",
                                        "content": f"{self.OTHER}.cfargotunnel.com", "proxied": True})
        with self.app.app_context():
            get_db().execute("DELETE FROM app_settings WHERE key = ?", (cloudflare.OTHER_TUNNELS_SETTING,))
            get_db().commit()
        self.sync()
        records = {item["hostname"]: item for item in self.report()["wildcard_records"]}
        self.assertEqual(records["*.alice-shop.test"]["verdict"], "not_needed")

    def test_a_name_two_levels_below_its_zone_is_flagged_for_its_certificate(self):
        from webmanager import server_aliases

        with self.app.app_context():
            get_db().execute("UPDATE dashboard_domains SET name = 'hub.webmanager.example' WHERE is_primary = 1")
            get_db().commit()
            server_aliases.assign(get_db(), "http://192.168.10.116:8080")
        self.configure()
        self.sync()
        managed = {item["hostname"]: item for item in self.report()["managed"]}
        self.assertIn("Advanced Certificate", managed["replica1.hub.webmanager.example"]["warning"])
        self.assertIsNone(managed["hub.webmanager.example"]["warning"])

    def test_changes_start_a_sync_straight_away(self):
        from webmanager import mesh, server_aliases

        worker = self.app.extensions["cloudflare_worker"]
        self.configure()
        with patch.object(worker, "request") as wake:
            self.login_user(self.admin)
            self.client.post("/admin/domains", data={"_csrf_token": self.csrf(), "name": "team.test"})
        wake.assert_called()
        hub = mesh.MeshHub(self.app, [], "")
        with patch.object(cloudflare, "request_sync") as wake:
            hub._name_replica("http://192.168.10.117:8080")
        wake.assert_called_once()
        with self.app.app_context():
            self.assertEqual(server_aliases.load(get_db()), {1: "http://192.168.10.117:8080"})


class ReplicaNameRoutingTests(CloudflareBase):
    REPLICA = "http://192.168.10.116:8080"

    def assign(self, url, seen=None):
        from webmanager import server_aliases

        with self.app.app_context():
            server_aliases.assign(get_db(), url)
            if seen is not None:
                values = server_aliases.load_seen(get_db())
                values[url] = seen
                server_aliases._save_seen(get_db(), values)
                get_db().commit()

    def test_a_hand_made_route_straight_to_the_replica_does_not_pause_the_sync(self):
        from webmanager import server_aliases

        # No wildcards left: the only route of the person's own is replica1,
        # sent straight to the replica (a different service from Service).
        self.fake.ingress = [{"hostname": "replica1.webmanager.example", "service": self.REPLICA},
                             {"service": "http_status:404"}]
        self.configure(service="http://localhost:8081")
        with patch.object(server_aliases, "is_this_server", return_value=False):
            self.assign(self.REPLICA)
            self.assign("http://192.168.10.20:8080")  # a second replica name
            self.own_zone_site()
            self.sync()
        self.assertIsNone(self.report()["paused"])
        routes = self.routes(dashboard=True)
        for name in ("replica2.webmanager.example", "shop.alice-shop.test"):
            self.assertEqual((routes[name]["rule_ok"], routes[name]["dns_ok"], routes[name]["status"]), (1, 1, "live"))

    def test_new_addresses_get_routes_even_while_existing_ones_are_held(self):
        from webmanager import server_aliases

        self.fake.ingress = [{"hostname": "*.alice-shop.test", "service": "http://localhost:8081"},
                             {"service": "http_status:404"}]
        self.configure(service="http://localhost:80")
        with patch.object(server_aliases, "is_this_server", return_value=False):
            self.assign(self.REPLICA)
            self.own_zone_site()
            self.sync()
        self.assertEqual(self.report()["paused"], "http://localhost:8081")
        routes = self.routes(dashboard=True)
        self.assertEqual(routes["replica1.webmanager.example"]["status"], "live", "nothing routed it, so it's added")
        self.assertIsNone(self.rule("shop.alice-shop.test"), "the wildcard still carries shop, untouched")
        self.login_user(self.admin)
        from webmanager import health

        with self.app.test_request_context():
            check = health.check_dns({**health.gather_inputs("wm.example")})
        self.assertEqual(check["status"], "warn")
        self.assertIn("isn't changing existing Cloudflare routes", check["detail"])

    def test_a_released_name_loses_only_the_route_webmanager_made(self):
        from webmanager import server_aliases

        with patch.object(server_aliases, "is_this_server", return_value=False):
            self.assign(self.REPLICA)
            self.configure()
            self.sync()
            self.assertIsNotNone(self.rule("replica1.webmanager.example"))
            # The replica stops reporting for over a week: its name is released.
            with self.app.app_context():
                server_aliases._save_seen(get_db(), {self.REPLICA: 1000.0})
                get_db().commit()
                self.app.extensions["watchdog"]._release_replica_names(get_db())
                self.assertEqual(server_aliases.load(get_db()), {})
            self.sync()
        self.assertIsNone(self.rule("replica1.webmanager.example"))
        self.assertIsNone(self.record(ZONE, "replica1.webmanager.example"))
        self.assertNotIn("replica1.webmanager.example", self.routes(dashboard=True))

    def test_a_promoted_servers_own_old_number_is_never_routed(self):
        from webmanager import server_aliases

        self.configure()
        with patch.object(server_aliases, "is_this_server", side_effect=lambda url: url.endswith(".20:8080")):
            self.assign(self.REPLICA)
            self.assign("http://192.168.10.20:8080")  # this server, numbered before it was promoted
            self.sync()
        routes = self.routes(dashboard=True)
        self.assertIn("replica1.webmanager.example", routes)
        self.assertNotIn("replica2.webmanager.example", routes)
        self.assertIsNone(self.rule("replica2.webmanager.example"))


    OTHER_TUNNEL = "99999999-8888-7777-6666-555555555555"

    def dns_check(self):
        from webmanager import health

        with self.app.test_request_context():
            return health.check_dns({**health.gather_inputs("wm.example")})

    def test_a_replicas_own_route_straight_to_it_is_left_as_is(self):
        from webmanager import server_aliases

        self.fake.ingress = [{"hostname": "replica1.webmanager.example", "service": self.REPLICA,
                              "originRequest": {"noTLSVerify": True}},
                             {"service": "http_status:404"}]
        self.configure(service="http://localhost:8081")
        with patch.object(server_aliases, "is_this_server", return_value=False):
            self.assign(self.REPLICA)
            self.sync()
            self.sync()
        rule = self.rule("replica1.webmanager.example")
        self.assertEqual(rule, {"hostname": "replica1.webmanager.example", "service": self.REPLICA,
                                "originRequest": {"noTLSVerify": True}}, "not taken over or re-pointed")
        route = self.routes(dashboard=True)["replica1.webmanager.example"]
        self.assertEqual((route["rule_ok"], route["dns_ok"], route["status"], route["ingress_added"]),
                         (1, 1, "live", 0))
        others = {item["hostname"]: item for item in self.report()["others"]}
        self.assertEqual(others["replica1.webmanager.example"]["verdict"], "keep")
        self.assertIn("straight to that replica", others["replica1.webmanager.example"]["reason"])

    def test_a_name_routed_by_another_tunnel_is_left_alone_and_webmanagers_unused_route_goes(self):
        from webmanager import server_aliases

        self.configure()
        with patch.object(server_aliases, "is_this_server", return_value=False):
            self.assign(self.REPLICA)
            self.sync()  # WebManager routes replica1 in its tunnel, with its own record
            self.assertIsNotNone(self.rule("replica1.webmanager.example"))
            # The person moves it to the replica's own tunnel instead.
            self.fake.other_tunnels[self.OTHER_TUNNEL] = {"name": "Replica", "ingress": [
                {"hostname": "replica1.webmanager.example", "service": self.REPLICA},
                {"service": "http_status:404"}]}
            record = self.record(ZONE, "replica1.webmanager.example")
            record.update(content=f"{self.OTHER_TUNNEL}.cfargotunnel.com")
            with self.app.app_context():  # the list of other tunnels is cached for a while
                get_db().execute("DELETE FROM app_settings WHERE key = ?", (cloudflare.OTHER_TUNNELS_SETTING,))
                get_db().commit()
            self.sync()
            self.sync()
        self.assertIsNone(self.rule("replica1.webmanager.example"), "WebManager's unused route is removed")
        self.assertEqual(self.record(ZONE, "replica1.webmanager.example")["content"],
                         f"{self.OTHER_TUNNEL}.cfargotunnel.com", "the record is left alone")
        route = self.routes(dashboard=True)["replica1.webmanager.example"]
        self.assertEqual((route["rule_ok"], route["dns_ok"], route["status"]), (1, 1, "live"))
        self.assertEqual(route["service"], "tunnel Replica")
        managed = {item["hostname"]: item for item in self.report()["managed"]}
        self.assertIn("tunnel Replica, which routes it", managed["replica1.webmanager.example"]["dns"])
        self.assertNotIn("replica1", self.dns_check()["detail"])

    def test_a_record_pointing_somewhere_else_is_named_as_such(self):
        from webmanager import server_aliases

        self.fake.dns[ZONE] = [{"id": "a1", "type": "A", "name": "replica1.webmanager.example",
                                "content": "203.0.113.7", "proxied": True}]
        self.configure()
        with patch.object(server_aliases, "is_this_server", return_value=False):
            self.assign(self.REPLICA)
            self.sync()
        self.assertEqual(self.record(ZONE, "replica1.webmanager.example")["type"], "A", "never replaced")
        check = self.dns_check()
        self.assertEqual(check["status"], "warn")
        self.assertIn("replica1.webmanager.example (its DNS record doesn't point at the tunnel)", check["detail"])
        self.assertNotIn("replica1.webmanager.example (no DNS record", check["detail"])


class NoWildcardDocsTests(unittest.TestCase):
    def test_nothing_recommends_a_wildcard_any_more(self):
        root = Path(__file__).resolve().parents[1]
        texts = {name: (root / name).read_text(encoding="utf-8") for name in (
            "README.md", "deploy/debian/README.md", "configure-google.sh", "webmanager/templates/docs.html",
            "webmanager/templates/admin/domains.html", "webmanager/templates/site_detail.html",
            "webmanager/templates/account.html", "webmanager/health.py")}
        for name, text in texts.items():
            with self.subTest(name=name):
                for phrase in ("*.webmanager.example.com", "*.$SITE_BASE_DOMAIN", "*.{{ domain.name }}",
                               "Add a wildcard", "wildcard DNS record gives", "The wildcard record is required",
                               "*.example.com            ->"):
                    self.assertNotIn(phrase, text)
        self.assertIn("No wildcards needed.", texts["README.md"])


if __name__ == "__main__":
    unittest.main()
