"""The read-only status feed for monitors (/status/v1): off until a long
token is set, only that token opens it, it changes nothing and leaks no
owner details, app variables, repository addresses or tokens."""

import json
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from tests import test_app as base
from webmanager import status_api
from webmanager.db import get_db

TOKEN = "s" * 20 + "tatus-token-0123456789"
PEER_TOKEN = "peer-token-peer-token-peer-token-1234"
OWNER_EMAIL = "owner-secret@example.com"


class StatusBase(unittest.TestCase):
    setUp_base = base.WebManagerTestCase.setUp
    tearDown = base.WebManagerTestCase.tearDown
    add_user = base.WebManagerTestCase.add_user
    login_user = base.WebManagerTestCase.login_user
    add_repository = base.WebManagerTestCase.add_repository
    add_site = base.WebManagerTestCase.add_site

    def setUp(self):
        self.setUp_base()
        self.owner = self.add_user("owner", OWNER_EMAIL)
        root = Path(self.temp_directory.name) / "repo" / "public"
        root.mkdir(parents=True)
        (root / "index.html").write_text("hi", encoding="utf-8")
        self.repository = self.add_repository(self.owner, root)
        self.site = self.add_site(self.owner, self.repository, root, status="running")
        with self.app.app_context():
            database = get_db()
            database.execute(
                "UPDATE repositories SET url = 'https://bob:hunter2@git.example.com/private/shop.git', "
                "branch = 'main', current_commit = ?, update_state = 'failed', "
                "update_error = 'fatal: https://bob:hunter2@git.example.com/x token=abc123 failed' WHERE id = ?",
                ("a" * 40, self.repository))
            database.execute("UPDATE sites SET app_env = ?, last_error = ? WHERE id = ?",
                             (json.dumps({"API_KEY": "app-env-secret-value"}), "boom password=letmein", self.site))
            database.commit()

    def enable(self, token=TOKEN, allow=""):
        self.app.config["STATUS_TOKEN"] = token
        self.app.config["STATUS_ALLOW"] = allow
        self.app.extensions["status_feed"] = status_api.StatusFeed(self.app)
        return self.app.extensions["status_feed"]

    def get(self, token=TOKEN, ip="203.0.113.9", method="get"):
        headers = {"Authorization": f"Bearer {token}"} if token is not None else {}
        return getattr(self.client, method)("/status/v1", headers=headers, environ_base={"REMOTE_ADDR": ip})

    def dump(self):
        with self.app.app_context():
            return "\n".join(get_db().iterdump())


class OffAndAccessTests(StatusBase):
    def test_off_by_default_answers_like_an_unknown_address(self):
        unknown = self.client.get("/no-such-page-here")
        for method in ("get", "post", "head"):
            answer = self.get(method=method)
            self.assertEqual(answer.status_code, 404, method)
        # The same page an unknown address gets (it names the path it was asked for).
        self.assertEqual(self.get().get_data().replace(b"/status/v1", b"/no-such-page-here"), unknown.get_data())

    def test_a_short_token_keeps_it_off_with_a_clear_log_line(self):
        with self.assertLogs("webmanager", "ERROR") as logs:
            feed = self.enable(token="short-token")
        self.assertFalse(feed.enabled)
        self.assertIn("shorter than 32 characters", "\n".join(logs.output))
        self.assertNotIn("short-token", "\n".join(logs.output))
        self.assertEqual(self.get(token="short-token").status_code, 404)

    def test_wrong_or_missing_token_is_401_and_not_logged(self):
        self.enable()
        with self.assertLogs("webmanager", "WARNING") as logs:
            self.assertEqual(self.get(token="x" * 40).status_code, 401)
            self.assertEqual(self.get(token=None).status_code, 401)
        self.assertNotIn("x" * 40, "\n".join(logs.output))

    def test_the_peer_token_and_a_sign_in_session_are_refused(self):
        self.app.config["MESH_TOKEN"] = PEER_TOKEN
        hub = self.app.extensions["mesh_hub"]
        from webmanager.mesh import _hash_token

        hub.token, hub._token_hash = PEER_TOKEN, _hash_token(PEER_TOKEN)
        self.enable()
        self.assertEqual(self.get(token=PEER_TOKEN).status_code, 401)
        self.login_user(self.add_user("root", "root@example.com", is_admin=True))
        self.assertEqual(self.get(token=None).status_code, 401)

    def test_outside_the_allowlist_is_403_even_with_the_token(self):
        self.enable(allow="198.51.100.7, 198.51.100.8")
        self.assertEqual(self.get(ip="203.0.113.9").status_code, 403)
        self.assertEqual(self.get(ip="198.51.100.8").status_code, 200)

    def test_failed_attempts_are_rate_limited_per_address(self):
        self.enable()
        for _ in range(status_api.MAX_FAILED_ATTEMPTS):
            self.assertEqual(self.get(token="wrong" * 8).status_code, 401)
        self.assertEqual(self.get().status_code, 429, "even the right token waits a minute")
        self.assertEqual(self.get(ip="203.0.113.10").status_code, 200, "other addresses are not affected")

    def test_writes_are_refused(self):
        self.enable()
        for method in ("post", "put", "delete", "patch"):
            self.assertEqual(self.get(method=method).status_code, 405, method)


class ContentTests(StatusBase):
    def test_answer_shape(self):
        self.enable()
        answer = self.get()
        self.assertEqual(answer.status_code, 200)
        self.assertEqual(answer.headers["Cache-Control"], "no-store")
        body = answer.get_json()
        self.assertEqual(body["schema"], 1)
        self.assertTrue(body["generated_at"].endswith("Z"))
        for key in ("server", "replication", "failover", "group", "health", "hosting", "sites", "backups"):
            self.assertIn(key, body)
        for key in ("hostname", "role", "promoted_at", "version", "commit", "update", "replica_number",
                    "cpu_percent", "memory_percent", "disk_percent", "disk_free_mb", "watchdog_last_run_at"):
            self.assertIn(key, body["server"])
        self.assertEqual(body["server"]["role"], "primary")
        self.assertIsNone(body["replication"])
        site = body["sites"][0]
        for key in ("id", "name", "kind", "status", "hostnames", "answering", "down_since", "uptime_30d",
                    "last_error", "source"):
            self.assertIn(key, site)
        self.assertEqual(site["source"]["repository"], "demo")
        self.assertEqual(site["source"]["current_commit"], "a" * 12)
        self.assertEqual(set(body["backups"]), {"newest_created_at", "age_seconds", "count", "last_failure"})

    def test_nothing_private_is_in_the_answer(self):
        self.enable()
        text = self.get().get_data(as_text=True)
        for secret in (OWNER_EMAIL, "owner", "app-env-secret-value", "API_KEY", "git.example.com/private",
                       "hunter2", "abc123", "letmein", TOKEN, self.temp_directory.name, "server {",
                       "local_path", "nginx_config"):
            self.assertNotIn(secret, text, secret)

    def test_a_request_changes_nothing(self):
        self.enable()
        before = self.dump()
        self.get()
        self.get(token="wrong" * 8)
        self.assertEqual(self.dump(), before)

    def test_answers_are_reused_for_15_seconds(self):
        feed = self.enable()
        with patch.object(feed, "build", wraps=feed.build) as build:
            self.get()
            self.get()
            self.assertEqual(build.call_count, 1)
            later = time.monotonic() + status_api.CACHE_SECONDS + 1
            with patch.object(status_api.time, "monotonic", return_value=later):
                self.get()
            self.assertEqual(build.call_count, 2)

    def test_no_container_or_site_probes_on_the_request_path(self):
        self.enable()
        runtime = self.app.extensions["runtime_manager"]
        with patch("webmanager.health.probe_site") as probe, \
                patch.object(type(runtime), "apps_status") as apps_status:
            self.assertEqual(self.get().status_code, 200)
        probe.assert_not_called()
        apps_status.assert_not_called()

    def test_watchdog_states_and_health_show_once_known(self):
        feed = self.enable()
        watchdog = self.app.extensions["watchdog"]
        watchdog._sites[self.site] = {"fails": 3, "down": True, "down_since": 1_700_000_000, "name": "Demo"}
        copy = watchdog.site_states()
        copy[self.site]["down"] = False
        self.assertTrue(watchdog._sites[self.site]["down"], "site_states() is a copy")
        with patch("webmanager.health.run_checks", return_value={
                "checks": [{"id": "disk", "title": "Disk", "status": "ok", "detail": "token=zzz fine", "fix": None}],
                "counts": {"ok": 1}, "checked_at": 1_700_000_000}):
            feed.refresh_health()
        body = self.get().get_json()
        site = body["sites"][0]
        self.assertFalse(site["answering"])
        self.assertEqual(site["down_since"], "2023-11-14T22:13:20Z")
        self.assertEqual(body["health"]["checks"][0]["detail"], "token=*** fine")

    def test_a_failed_backup_is_reported(self):
        self.enable()
        scheduler = self.app.extensions["backup_scheduler"]
        with patch("webmanager.backups.create_backup", side_effect=__import__("webmanager.backups").backups.BackupError(
                "disk full at https://u:p@x.example key=k")), patch("webmanager.backups.list_backups", return_value=[]):
            scheduler.run_once()
        failure = self.get().get_json()["backups"]["last_failure"]
        self.assertEqual(failure["message"], "disk full at https://x.example key=***")


class WatchdogDownSinceTests(StatusBase):
    def test_down_since_is_recorded_and_cleared(self):
        watchdog = self.app.extensions["watchdog"]
        runtime = self.app.extensions["runtime_manager"]
        with patch.object(type(runtime), "nginx_binary", new="nginx"), \
                patch("webmanager.watchdog._port_open", return_value=True), \
                patch("webmanager.health.probe_site", return_value=None), \
                patch.object(watchdog, "_notify"):
            with self.app.app_context():
                for _ in range(5):
                    watchdog._watch_sites(get_db(), runtime)
            self.assertIsNotNone(watchdog.site_states()[self.site]["down_since"])
            with patch("webmanager.health.probe_site", return_value=200), self.app.app_context():
                watchdog._watch_sites(get_db(), runtime)
        self.assertIsNone(watchdog.site_states()[self.site]["down_since"])


class ScrubTests(unittest.TestCase):
    def test_scrub(self):
        scrub = status_api.scrub
        self.assertEqual(scrub("https://user:pass@host.example/x"), "https://host.example/x")
        self.assertEqual(scrub("ssh://git@host/x"), "ssh://host/x")
        self.assertEqual(scrub("a token=abc&key=def password=ghi secret=jkl"),
                         "a token=***&key=*** password=*** secret=***")
        self.assertEqual(scrub("TOKEN=Upper"), "TOKEN=***")
        self.assertEqual(scrub(None), None)
        self.assertEqual(len(scrub("x" * 1000, 300)), 300)


if __name__ == "__main__":
    unittest.main()
