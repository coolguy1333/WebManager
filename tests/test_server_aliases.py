"""Replica names: replica1.<dashboard domain> opens that replica from
anywhere, passed through by the primary."""

import json
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from webmanager import peer_http, server_aliases
from webmanager.db import get_db

from tests import test_app as base

REPLICA = "http://192.168.10.116:8080"
OTHER = "http://192.168.10.117:8080"
TOKEN = "s3cret-s3cret-s3cret"


class _Answer:
    def __init__(self, body):
        self.body = json.dumps(body).encode()

    def read(self, *_args):
        return self.body

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False


class ReplicaNameTests(unittest.TestCase):
    setUp_base = base.WebManagerTestCase.setUp
    tearDown = base.WebManagerTestCase.tearDown
    csrf = base.WebManagerTestCase.csrf
    add_user = base.WebManagerTestCase.add_user
    login_user = base.WebManagerTestCase.login_user

    def setUp(self):
        self.setUp_base()
        with self.app.app_context():
            self.domain = server_aliases.base_domain(get_db())
        self.assertEqual(self.domain, "webmanager.example")

    def db(self):
        return get_db()

    def test_numbers_are_handed_out_in_order_and_kept(self):
        with self.app.app_context():
            self.assertEqual(server_aliases.assign(self.db(), REPLICA), (1, True))
            self.assertEqual(server_aliases.assign(self.db(), OTHER), (2, True))
            self.assertEqual(server_aliases.assign(self.db(), REPLICA), (1, False))
            self.assertTrue(server_aliases.remove(self.db(), REPLICA))
            self.assertEqual(server_aliases.assign(self.db(), "http://192.168.10.118:8080"), (1, True))
            with self.assertRaises(ValueError):
                server_aliases.assign(self.db(), "http://evil;}")

    def test_names_live_under_the_dashboard_domain(self):
        with self.app.app_context():
            server_aliases.assign(self.db(), REPLICA)
            self.assertEqual(server_aliases.routes(self.db()), [("replica1.webmanager.example", REPLICA)])
            self.assertEqual(
                server_aliases.public_urls(self.db(), "https"), {REPLICA: "https://replica1.webmanager.example"}
            )
            database = self.db()
            database.execute("UPDATE dashboard_domains SET name = '192.168.10.20' WHERE is_primary = 1")
            database.commit()
            self.assertEqual(server_aliases.routes(database), [], "no names under an IP address")

    def test_a_site_already_called_replica1_keeps_its_name(self):
        with self.app.app_context():
            server_aliases.assign(self.db(), REPLICA)
            with patch.object(server_aliases, "_site_hostnames", return_value={"replica1.webmanager.example"}):
                self.assertEqual(server_aliases.routes(self.db()), [])

    def nginx_conf(self):
        self.app.config["NGINX_BINARY"] = "/bin/true"
        runtime = self.app.extensions["runtime_manager"]
        with self.app.app_context():
            database = get_db()
            database.execute("INSERT INTO domains (name, is_default) VALUES ('webmanager.example', 1) ON CONFLICT DO NOTHING")
            database.commit()
            runtime.sync_nginx_configs()
        return (Path(self.app.config["NGINX_ROOT"]) / "nginx.conf").read_text(encoding="utf-8")

    def test_the_primary_passes_the_name_on_to_the_replica(self):
        with self.app.app_context():
            server_aliases.assign(self.db(), REPLICA)
        with patch.object(server_aliases, "is_this_server", return_value=False):
            conf = self.nginx_conf()
        block = conf[conf.index("server_name replica1.webmanager.example;"):]
        self.assertIn(f"proxy_pass {REPLICA};", block[:600])
        self.assertIn("X-Forwarded-Proto $http_x_forwarded_proto", block[:900])

    def test_a_replica_answers_its_name_as_its_own_dashboard(self):
        with self.app.app_context():
            server_aliases.assign(self.db(), REPLICA)
        manager = self.app.extensions["replication_manager"]
        manager.primary_url = "http://192.168.10.20:8080"
        self.addCleanup(setattr, manager, "primary_url", "")
        conf = self.nginx_conf()
        self.assertIn("server_name webmanager.example replica1.webmanager.example;", conf)
        self.assertNotIn(f"proxy_pass {REPLICA}", conf)

    def test_a_promoted_servers_old_number_is_not_used_and_is_released(self):
        # A promoted replica's old number points at itself: it isn't a
        # replica any more, so the name isn't answered, passed on or routed.
        self.assertTrue(server_aliases.is_this_server("http://127.0.0.1:8080"))
        self.assertFalse(server_aliases.is_this_server("http://203.0.113.9:8080"))
        with self.app.app_context():
            server_aliases.assign(self.db(), "http://127.0.0.1:8080")
            own, passed_on = server_aliases.nginx_plan(self.db(), is_replica=False)
            self.assertEqual((own, passed_on), ([], []))
            self.assertEqual(server_aliases.hostnames(self.db()), [])
            released = server_aliases.prune(self.db(), {})
            self.assertEqual([(number, url) for number, url, _reason in released], [(1, "http://127.0.0.1:8080")])
            self.assertIn("this server", released[0][2])
            self.assertEqual(server_aliases.load(self.db()), {})

    def test_the_primary_names_a_server_when_it_reports_being_a_replica(self):
        hub = self.app.extensions["mesh_hub"]
        hub.set_token(TOKEN)
        runtime = self.app.extensions["runtime_manager"]
        with patch.object(peer_http, "open_peer", return_value=_Answer({"role": "primary", "sites": {}})):
            hub._poll(OTHER)
        with patch.object(peer_http, "open_peer", return_value=_Answer({"role": "replica", "sites": {}})), \
                patch.object(runtime, "apply_nginx_configs") as apply, \
                patch.object(type(runtime), "nginx_binary", "/bin/true"):
            hub._poll(REPLICA)
            hub._poll(REPLICA)
        apply.assert_called_once()
        with self.app.app_context():
            self.assertEqual(server_aliases.load(self.db()), {1: REPLICA}, "only the replica gets a name")

    def test_the_servers_list_opens_it_at_its_name(self):
        hub = self.app.extensions["mesh_hub"]
        hub.set_token(TOKEN)
        hub.urls.append(REPLICA)
        self.addCleanup(hub.urls.remove, REPLICA)
        with hub._lock:
            hub._remote[REPLICA] = {"reachable": True, "checked_at": 1, "last_ok_at": 1,
                                    "data": {"hostname": "replica-box", "role": "replica", "sites": {}}}
        with self.app.app_context():
            server_aliases.assign(self.db(), REPLICA)
        self.login_user(self.add_user("root", is_admin=True))
        page = self.client.get(
            "/admin/?section=updates", headers={"X-Forwarded-Proto": "https"},
            environ_base={"REMOTE_ADDR": "127.0.0.1"},
        ).get_data(as_text=True)
        self.assertIn('href="https://replica1.webmanager.example/admin/?section=updates"', page)
        self.assertIn('href="https://replica1.webmanager.example"', page)

    def test_removing_the_server_frees_its_name(self):
        hub = self.app.extensions["mesh_hub"]
        hub.set_token(TOKEN)
        hub.add_saved_url(REPLICA, persist=False)
        with self.app.app_context():
            server_aliases.assign(self.db(), REPLICA)
        self.login_user(self.add_user("root", is_admin=True))
        self.client.post("/admin/servers/remove", data={"_csrf_token": self.csrf(), "url": REPLICA})
        with self.app.app_context():
            self.assertEqual(server_aliases.load(self.db()), {})


class SignInAtReplicaNameTests(unittest.TestCase):
    setUp_base = base.WebManagerTestCase.setUp
    tearDown = base.WebManagerTestCase.tearDown
    add_user = base.WebManagerTestCase.add_user

    def setUp(self):
        self.setUp_base()
        with self.app.app_context():
            server_aliases.assign(get_db(), REPLICA)

    def test_signing_in_at_the_name_goes_through_the_primarys_public_address(self):
        manager = self.app.extensions["replication_manager"]
        manager.primary_url = "http://192.168.10.20:8080"
        try:
            response = self.client.get(
                "/auth/via-primary", base_url="http://replica1.webmanager.example",
                headers={"X-Forwarded-Proto": "https"}, environ_base={"REMOTE_ADDR": "127.0.0.1"},
            )
        finally:
            manager.primary_url = ""
        location = urlsplit(response.headers["Location"])
        self.assertEqual((location.scheme, location.netloc, location.path),
                         ("https", "webmanager.example", "/auth/handoff"))
        self.assertEqual(parse_qs(location.query)["return"], ["https://replica1.webmanager.example"])

    def test_the_primary_vouches_for_its_replica_names_only(self):
        client = self.app.test_client()
        with client.session_transaction() as session:
            session["user_id"] = self.add_user("alice")
        good = client.get("/auth/handoff", query_string={
            "return": "https://replica1.webmanager.example", "state": "x" * 32})
        self.assertEqual(good.status_code, 302)
        self.assertTrue(good.headers["Location"].startswith("https://replica1.webmanager.example/auth/handoff/complete?token="))
        bad = client.get("/auth/handoff", query_string={
            "return": "https://replica9.webmanager.example", "state": "x" * 32})
        self.assertEqual(bad.status_code, 400)


class StaleReplicaNameTests(ReplicaNameTests):
    """A replica name outlives its server no longer: released once its
    address is this server, reports as a primary, or has been silent for
    STALE_DAYS days."""

    def test_released_for_a_primary_or_a_long_silence_and_kept_otherwise(self):
        now = 1_800_000_000.0
        with self.app.app_context():
            server_aliases.assign(self.db(), REPLICA)
            server_aliases.assign(self.db(), OTHER)
            gone = "http://192.168.10.118:8080"
            server_aliases.assign(self.db(), gone)
            seen = server_aliases.load_seen(self.db())
            seen.update({REPLICA: now - 3600, OTHER: now - 60, gone: now - server_aliases.STALE_SECONDS - 1})
            server_aliases._save_seen(self.db(), seen)
            self.db().commit()
            with patch.object(server_aliases, "is_this_server", return_value=False):
                released = server_aliases.prune(self.db(), {OTHER: "primary", REPLICA: "replica"}, now=now)
            reasons = {url: reason for _number, url, reason in released}
            self.assertEqual(set(reasons), {OTHER, gone})
            self.assertIn("reports as a primary", reasons[OTHER])
            self.assertIn("7 days", reasons[gone])
            self.assertEqual(server_aliases.load(self.db()), {1: REPLICA})
            self.assertEqual(set(server_aliases.load_seen(self.db())), {REPLICA})

    def test_a_name_from_before_this_version_gets_a_grace_period(self):
        with self.app.app_context():
            database = self.db()
            database.execute("INSERT OR REPLACE INTO app_settings (key, value) VALUES ('server_aliases', ?)",
                             (json.dumps({"2": OTHER}),))
            database.commit()
            with patch.object(server_aliases, "is_this_server", return_value=False):
                self.assertEqual(server_aliases.prune(database, {}), [])
                self.assertIn(OTHER, server_aliases.load_seen(database))
                self.assertEqual(server_aliases.hostnames(database), ["replica2.webmanager.example"])

    def test_a_silent_name_is_not_used_even_before_it_is_released(self):
        with self.app.app_context():
            server_aliases.assign(self.db(), REPLICA)
            server_aliases._save_seen(self.db(), {REPLICA: 1000.0})
            self.db().commit()
            with patch.object(server_aliases, "is_this_server", return_value=False):
                self.assertEqual(server_aliases.hostnames(self.db()), [])

    def test_polling_a_replica_records_that_it_still_is_one_at_most_hourly(self):
        hub = self.app.extensions["mesh_hub"]
        hub.set_token(TOKEN)
        with self.app.app_context():
            server_aliases.assign(self.db(), REPLICA)
            server_aliases._save_seen(self.db(), {REPLICA: 1000.0})
            self.db().commit()
        with patch.object(peer_http, "open_peer", return_value=_Answer({"role": "replica", "sites": {}})):
            hub._poll(REPLICA)
        with self.app.app_context():
            first = server_aliases.load_seen(self.db())[REPLICA]
        self.assertGreater(first, 1000.0)
        with self.app.app_context():
            self.assertFalse(server_aliases.mark_seen(self.db(), REPLICA, now=first + 60), "not again within the hour")
            self.assertTrue(server_aliases.mark_seen(self.db(), REPLICA, now=first + 3601))
        self.assertEqual(hub.roles(), {REPLICA: "replica"})

    def test_the_watchdog_releases_them_and_tells_cloudflare_and_the_web_server(self):
        from webmanager import cloudflare

        hub = self.app.extensions["mesh_hub"]
        dog = self.app.extensions["watchdog"]
        runtime = self.app.extensions["runtime_manager"]
        with self.app.app_context():
            server_aliases.assign(self.db(), REPLICA)
            hub._named.add(REPLICA)
            with hub._lock:
                hub._remote[REPLICA] = {"reachable": True, "data": {"role": "primary"}}
            with patch.object(cloudflare, "request_sync") as wake, \
                    patch.object(runtime, "apply_nginx_configs") as apply, \
                    patch.object(type(runtime), "nginx_binary", "/bin/true"), \
                    patch.object(server_aliases, "is_this_server", return_value=False):
                dog._release_replica_names(self.db())
            wake.assert_called_once()
            apply.assert_called_once()
            self.assertEqual(server_aliases.load(self.db()), {})
            self.assertNotIn(REPLICA, hub._named, "it gets a number again if it becomes a replica again")
            logged = self.db().execute("SELECT action, detail FROM activity ORDER BY id DESC").fetchone()
        self.assertEqual(logged["action"], "Released a replica name")
        self.assertIn("replica1.webmanager.example", logged["detail"])
        self.assertIn("reports as a primary", logged["detail"])

    def test_the_servers_list_shows_each_name_with_its_server(self):
        hub = self.app.extensions["mesh_hub"]
        hub.urls.append(REPLICA)
        self.addCleanup(hub.urls.remove, REPLICA)
        with hub._lock:
            hub._remote[REPLICA] = {"reachable": True, "checked_at": 1, "last_ok_at": 1,
                                    "data": {"hostname": "WebManager2", "role": "replica", "sites": {}}}
        with self.app.app_context():
            server_aliases.assign(self.db(), REPLICA)
        self.login_user(self.add_user("root", is_admin=True))
        with patch.object(server_aliases, "is_this_server", return_value=False):
            page = self.client.get("/admin/?section=updates").get_data(as_text=True)
        self.assertIn("data-replica-names", page)
        self.assertRegex(page, r"<code>replica1\.webmanager\.example</code> <span class=\"faint\">→</span> "
                               r"<strong>WebManager2</strong>")
        self.assertIn('data-replica-name title="Its replica name">replica1.webmanager.example</span>', page)


if __name__ == "__main__":
    unittest.main()
