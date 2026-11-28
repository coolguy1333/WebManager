"""A replica copies everything a primary holds outside the database too
(dashboard settings, the Google sign-in client, the SSH deploy key), checked
again and written the way the primary has it, so a promoted replica can take
over with no manual steps. A fresh replica ends up the same as its primary."""

import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit

from webmanager import apps as app_support, config_sync, create_app, peer_http, replication, settings_editor
from webmanager.db import get_db
from webmanager.mesh import _hash_token
from webmanager.services import RuntimeManager

from tests import test_app as base
from tests.test_replication import _FakeHTTPResponse

TOKEN = "s3cret-s3cret-s3cret-s3cret"
PRIVATE_KEY = (
    "-----BEGIN OPENSSH PRIVATE KEY-----\n"
    "b3BlbnNzaC1rZXktdjEAAAAABG5vbmUAAAAEbm9uZQAAAAAAAAABAAAAMwAAAAtzc2gtZW\n"
    "QyNTUxOQAAACBmZmZmZmZmZmZmZmZmZmZmZmZmZmZmZmZmZmZmZmZmZmZmZgAAAJg=\n"
    "-----END OPENSSH PRIVATE KEY-----\n"
)
PUBLIC_KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIGZmZmZmZmZmZmZmZmZmZmZmZmZmZmZmZmZmZmZmZmZmZmZm webmanager-deploy-key"
KNOWN_HOSTS = "github.com ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl\n"


def make_app(root: Path, **overrides):
    config = {
        "TESTING": True,
        "SECRET_KEY": "test-secret",
        "INSTANCE_PATH": str(root / "data"),
        "DATABASE": str(root / "data" / "webmanager.sqlite3"),
        "REPOSITORY_ROOT": str(root / "data" / "repositories"),
        "NGINX_ROOT": str(root / "nginx"),
        "LOG_ROOT": str(root / "logs"),
        "SITE_PORT_MIN": 43100, "SITE_PORT_MAX": 43120, "SITE_GATEWAY_PORT": 43099,
        "SITE_BASE_DOMAIN": "webmanager.example",
        "NGINX_BINARY": "definitely-not-installed-nginx",
        "NGINX_START_WAIT_SECONDS": 0,
        "PROGRAM_UPDATE_STATUS_FILE": str(root / "update-status.json"),
        "PROGRAM_UPDATE_REQUEST_FILE": str(root / "update-requests" / "install.commit"),
        "PROGRAM_UPDATE_CHECK_REQUEST_FILE": str(root / "update-requests" / "check"),
        "SSH_HOME": str(root / "home"),
        "MESH_TOKEN": TOKEN,
    }
    config.update(overrides)
    return create_app(config)


class TwoServers(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.primary = make_app(
            root / "primary",
            GOOGLE_CLIENT_ID="1234-abc.apps.googleusercontent.com",
            GOOGLE_CLIENT_SECRET="GOCSPX-primary_secret",
            GOOGLE_REDIRECT_URI="https://panel.example.com/auth/google/callback",
            GOOGLE_ALLOWED_EMAILS="owner@example.com,ops@example.com",
            SITE_PUBLIC_SCHEME="https",
            BACKUP_KEEP=21,
            APP_MAX_MEMORY_MB=2048,
            APP_MAX_CPUS=1.5,
            SESSION_COOKIE_SECURE=True,
        )
        self.replica = make_app(root / "replica", REPLICA_OF="https://primary.example")
        hub = self.primary.extensions["mesh_hub"]
        hub.token, hub._token_hash = TOKEN, _hash_token(TOKEN)
        self.primary_client = self.primary.test_client()
        for patcher in (
            patch.object(RuntimeManager, "restore_sites", return_value=None),
            patch.object(RuntimeManager, "restore_gateway", return_value=None),
            patch.object(peer_http, "open_peer", side_effect=self.route),
            patch.object(config_sync, "_host_capacity", return_value={"memory_mb": 4096, "cpus": 4}),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def route(self, request, timeout=None):
        """Send a replica's request to the primary's test client."""
        url = urlsplit(request.full_url)
        response = self.primary_client.get(
            url.path + (f"?{url.query}" if url.query else ""), headers=dict(request.header_items())
        )
        if response.status_code >= 400:
            raise replication.urllib.error.HTTPError(
                request.full_url, response.status_code, "error", response.headers, None
            )
        return _FakeHTTPResponse(response.data, response.status_code, list(response.headers.items()))

    def give_primary_a_deploy_key(self):
        ssh = Path(self.primary.config["SSH_HOME"]) / ".ssh"
        ssh.mkdir(parents=True, mode=0o700)
        (ssh / "id_ed25519").write_text(PRIVATE_KEY, encoding="utf-8")
        os.chmod(ssh / "id_ed25519", 0o600)
        (ssh / "id_ed25519.pub").write_text(PUBLIC_KEY + "\n", encoding="utf-8")
        os.chmod(ssh / "id_ed25519.pub", 0o644)
        (ssh / "known_hosts").write_text(KNOWN_HOSTS, encoding="utf-8")
        os.chmod(ssh / "known_hosts", 0o644)

    def config_manager(self):
        return config_sync.ConfigSyncManager(self.replica, "https://primary.example", TOKEN)

    def settings_request(self):
        path = Path(self.replica.config["PROGRAM_UPDATE_REQUEST_FILE"]).parent / "settings"
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None

    def root_helper_saves(self, env_file: Path):
        """What webmanager-control does: settings_editor checks the request
        again and writes the file; WebManager restarts with it."""
        request_file = Path(self.replica.config["PROGRAM_UPDATE_REQUEST_FILE"]).parent / "settings"
        changes = json.loads(request_file.read_text(encoding="utf-8"))
        self.assertEqual(changes["source"], "replica-sync")
        request_file.unlink()
        settings_editor.apply_to_file(str(env_file), changes)
        values = dict(line.split("=", 1) for line in env_file.read_text(encoding="utf-8").splitlines() if "=" in line)
        # "Restart": the replica's config now has the saved values.
        for setting in settings_editor.SETTINGS + settings_editor.SYNC_ONLY_SETTINGS:
            if setting["key"] not in values:
                continue
            raw = values[setting["key"]]
            if setting["kind"] == "flag":
                value = raw == "1"
            elif setting["key"] == "WEBMANAGER_MAX_REPOSITORY_MB":
                value = int(raw) * 1024 * 1024
            elif setting["kind"] == "int":
                value = int(raw)
            elif setting["kind"] == "float":
                value = float(raw)
            else:
                value = raw
            self.replica.config[setting["config"]] = value
        return values


class EndpointTests(TwoServers):
    def test_needs_the_peer_token(self):
        self.assertEqual(self.primary_client.get("/replication/config-sync").status_code, 401)
        wrong = self.primary_client.get("/replication/config-sync", headers={"Authorization": "Bearer nope"})
        self.assertEqual(wrong.status_code, 401)

    def test_sends_shared_settings_and_the_key_but_not_per_server_ones(self):
        self.give_primary_a_deploy_key()
        response = self.primary_client.get("/replication/config-sync", headers={"Authorization": f"Bearer {TOKEN}"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        payload = response.get_json()
        settings = payload["settings"]
        self.assertEqual(settings["WEBMANAGER_GOOGLE_CLIENT_ID"], "1234-abc.apps.googleusercontent.com")
        self.assertEqual(settings["WEBMANAGER_GOOGLE_CLIENT_SECRET"], "GOCSPX-primary_secret")
        self.assertEqual(settings["WEBMANAGER_GOOGLE_ALLOWED_EMAILS"], "owner@example.com,ops@example.com")
        for per_server in ("WEBMANAGER_SESSION_COOKIE_SECURE", "WEBMANAGER_TRUST_PROXY",
                           "WEBMANAGER_GOOGLE_REDIRECT_URI", "WEBMANAGER_PEER_TOKEN", "WEBMANAGER_REPLICA_OF"):
            self.assertNotIn(per_server, settings)
        key = payload["deploy_key"]
        self.assertEqual((key["name"], key["private"], key["private_mode"]), ("id_ed25519", PRIVATE_KEY, 0o600))
        self.assertEqual(key["known_hosts"], KNOWN_HOSTS)

    def test_a_replica_does_not_serve_it(self):
        hub = self.replica.extensions["mesh_hub"]
        hub.token, hub._token_hash = TOKEN, _hash_token(TOKEN)
        response = self.replica.test_client().get("/replication/config-sync",
                                                  headers={"Authorization": f"Bearer {TOKEN}"})
        self.assertEqual(response.status_code, 409)


class FreshReplicaTests(TwoServers):
    def fill_primary(self):
        with self.primary.app_context():
            database = get_db()
            owner = database.execute(
                "INSERT INTO users (username, email, password_hash, auth_provider) "
                "VALUES ('alice', 'alice@example.com', 'x', 'google')"
            ).lastrowid
            database.execute("UPDATE plans SET max_sites = 9, max_app_memory_mb = 1024, can_add_domains = 1 "
                             "WHERE name = 'Basic'")
            database.execute("UPDATE users SET app_max_cpus = 0.5, max_domains = 2 WHERE id = ?", (owner,))
            database.execute("INSERT INTO domains (name, owner_user_id, verify_token, verified_at) "
                             "VALUES ('alice.dev', ?, 'tok', CURRENT_TIMESTAMP)", (owner,))
            database.execute("INSERT INTO blocked_domains (name) VALUES ('bad.example')")
            repository = database.execute(
                "INSERT INTO repositories (user_id, name, url, local_path, status) "
                "VALUES (?, 'shop', 'https://example.com/shop.git', ?, 'ready')",
                (owner, str(Path(self.primary.config["REPOSITORY_ROOT"]) / "shop")),
            ).lastrowid
            secret_env = app_support.encrypt_env({"API_KEY": "sk-live-123"}, self.primary.config["SECRET_KEY"])
            database.execute(
                "INSERT INTO sites (user_id, repository_id, name, slug, folder, document_root, index_file, port, "
                "spa_fallback, nginx_config, status, kind, app_env) "
                "VALUES (?, ?, 'Shop', 'shop', '.', ?, '', 43101, 0, '', 'stopped', 'app', ?)",
                (owner, repository, str(Path(self.primary.config["REPOSITORY_ROOT"]) / "shop"), secret_env),
            )
            database.execute("INSERT INTO app_settings (key, value) VALUES ('notify_url', 'https://hooks.example/x') "
                             "ON CONFLICT(key) DO UPDATE SET value = excluded.value")
            database.commit()

    def table(self, app, query):
        connection = sqlite3.connect(app.config["DATABASE"])
        try:
            return connection.execute(query).fetchall()
        finally:
            connection.close()

    def test_a_fresh_replica_ends_up_like_its_primary(self):
        self.fill_primary()
        self.give_primary_a_deploy_key()
        env_file = Path(self.temp.name) / "replica.env"
        env_file.write_text("WEBMANAGER_REPLICA_OF=https://primary.example\nWEBMANAGER_SESSION_COOKIE_SECURE=0\n",
                            encoding="utf-8")
        os.chmod(env_file, 0o640)

        # 1. The database (plans, limits, domains, sites and their secrets).
        self.assertTrue(replication.ReplicationManager(self.replica, "https://primary.example", TOKEN).sync_once())
        for query in (
            "SELECT * FROM plans ORDER BY id",
            "SELECT id, email, plan_id, app_max_memory_mb, app_max_cpus, can_add_domains, max_domains FROM users",
            "SELECT id, name, owner_user_id, verify_token, verified_at, is_default FROM domains ORDER BY id",
            "SELECT * FROM blocked_domains",
            "SELECT id, name, kind, app_env FROM sites",
            "SELECT key, value FROM app_settings WHERE key = 'notify_url'",
        ):
            with self.subTest(query=query):
                self.assertEqual(self.table(self.replica, query), self.table(self.primary, query))

        # 2. Settings and the deploy key.
        manager = self.config_manager()
        self.assertTrue(manager.sync_once())
        ssh = Path(self.replica.config["SSH_HOME"]) / ".ssh"
        self.assertEqual((ssh / "id_ed25519").read_text(encoding="utf-8"), PRIVATE_KEY)
        self.assertEqual((ssh / "id_ed25519.pub").read_text(encoding="utf-8").strip(), PUBLIC_KEY)
        self.assertEqual((ssh / "known_hosts").read_text(encoding="utf-8"), KNOWN_HOSTS)
        self.assertEqual(os.stat(ssh).st_mode & 0o777, 0o700)
        self.assertEqual(os.stat(ssh / "id_ed25519").st_mode & 0o777, 0o600)
        self.assertEqual(os.stat(ssh / "id_ed25519.pub").st_mode & 0o777, 0o644)
        self.assertEqual(config_sync.load_status(self.replica)["settings"]["state"], "pending")
        saved = self.root_helper_saves(env_file)

        with self.primary.app_context():
            primary_values = settings_editor.current_values(self.primary.config, include_sync_only=True)
        for key in config_sync.SYNCED_KEYS:
            with self.subTest(key=key):
                self.assertEqual(saved.get(key, settings_editor.current_values(
                    self.replica.config, include_sync_only=True)[key]), primary_values[key])
        # Per-server values were left alone.
        self.assertEqual(saved["WEBMANAGER_SESSION_COOKIE_SECURE"], "0")
        self.assertEqual(saved["WEBMANAGER_REPLICA_OF"], "https://primary.example")
        self.assertEqual(os.stat(env_file).st_mode & 0o777, 0o640)

        # 3. The next round finds nothing to change and says so.
        self.assertTrue(manager.sync_once())
        self.assertIsNone(self.settings_request())
        status = config_sync.load_status(self.replica)
        self.assertEqual(status["settings"]["state"], "ok")
        self.assertEqual(status["deploy_key"]["state"], "ok")
        self.assertIn("Same deploy key", status["deploy_key"]["detail"])

    def test_app_secrets_stay_readable_on_the_replica(self):
        # App secrets are encrypted with SECRET_KEY, which a replica fetches
        # from its primary and keeps in secret.key: its copy decrypts the same.
        self.fill_primary()
        replication.ReplicationManager(self.replica, "https://primary.example", TOKEN).sync_once()
        token = self.table(self.replica, "SELECT app_env FROM sites")[0][0]
        self.assertEqual(app_support.decrypt_env(token, self.replica.config["SECRET_KEY"]), {"API_KEY": "sk-live-123"})


class ReplicaChecksTests(TwoServers):
    def test_settings_sync_respects_dashboard_settings_off(self):
        self.replica.config["DASHBOARD_SETTINGS"] = False
        self.config_manager().sync_once()
        self.assertIsNone(self.settings_request())
        status = config_sync.load_status(self.replica)["settings"]
        self.assertEqual(status["state"], "skipped")
        self.assertIn("WEBMANAGER_DASHBOARD_SETTINGS=0", status["detail"])

    def test_bad_values_from_the_primary_are_refused(self):
        with self.replica.app_context():
            config_sync.apply_payload(self.replica, {"format": 1, "settings": {
                "WEBMANAGER_GOOGLE_ALLOWED_EMAILS": "a@example.com; rm -rf /",
                "WEBMANAGER_GOOGLE_CLIENT_SECRET": "$(reboot)",
            }, "deploy_key": None})
        self.assertIsNone(self.settings_request())
        status = config_sync.load_status(self.replica)["settings"]
        self.assertEqual(status["state"], "error")
        self.assertNotIn("$(reboot)", status["detail"])  # the value itself is never echoed

    def test_app_limits_are_clamped_to_this_machine(self):
        with patch.object(config_sync, "_host_capacity", return_value={"memory_mb": 1024, "cpus": 1}):
            values, problems = config_sync.desired_settings({
                "WEBMANAGER_APP_MAX_MEMORY_MB": "8192", "WEBMANAGER_APP_DEFAULT_MEMORY_MB": "512",
                "WEBMANAGER_APP_MAX_CPUS": "4", "WEBMANAGER_APP_CPUS": "0.5",
            })
        self.assertEqual(problems, [])
        self.assertEqual(values, {"WEBMANAGER_APP_MAX_MEMORY_MB": "1024", "WEBMANAGER_APP_DEFAULT_MEMORY_MB": "512",
                                  "WEBMANAGER_APP_MAX_CPUS": "1", "WEBMANAGER_APP_CPUS": "0.5"})

    def test_a_failed_save_is_not_retried_every_minute(self):
        manager = self.config_manager()
        manager.sync_once()
        first = self.settings_request()
        self.assertIsNotNone(first)
        request_file = Path(self.replica.config["PROGRAM_UPDATE_REQUEST_FILE"]).parent / "settings"
        request_file.unlink()
        Path(self.replica.config["PROGRAM_UPDATE_STATUS_FILE"]).with_name("control-status.json").write_text(
            json.dumps({"state": "error", "action": "settings", "message": "It didn't start.", "at": "now"}),
            encoding="utf-8")
        manager.sync_once()
        self.assertIsNone(self.settings_request())
        status = config_sync.load_status(self.replica)["settings"]
        self.assertEqual(status["state"], "error")
        self.assertIn("It didn't start.", status["detail"])

    def test_a_bad_deploy_key_is_refused(self):
        with self.replica.app_context():
            config_sync.apply_deploy_key(self.replica, {"name": "id_ed25519", "private": "#!/bin/sh\nreboot\n",
                                                        "public": PUBLIC_KEY, "known_hosts": ""})
            config_sync.apply_deploy_key(self.replica, {"name": "../../etc/x", "private": PRIVATE_KEY,
                                                        "public": PUBLIC_KEY})
        self.assertFalse((Path(self.replica.config["SSH_HOME"]) / ".ssh" / "id_ed25519").exists())
        self.assertEqual(config_sync.load_status(self.replica)["deploy_key"]["state"], "error")

    def test_unreachable_primary_is_reported(self):
        with patch.object(peer_http, "open_peer", side_effect=replication.urllib.error.URLError("no route")):
            self.assertFalse(self.config_manager().sync_once())
        self.assertEqual(config_sync.load_status(self.replica)["connection"]["state"], "error")


class SyncStatusPageTests(unittest.TestCase):
    setUp_base = base.WebManagerTestCase.setUp
    tearDown = base.WebManagerTestCase.tearDown
    add_user = base.WebManagerTestCase.add_user
    login_user = base.WebManagerTestCase.login_user

    def setUp(self):
        self.setUp_base()
        self.login_user(self.add_user("root", "root@example.com", is_admin=True))

    def test_primary_lists_what_replicas_copy_and_what_stays(self):
        page = self.client.get("/admin/?section=updates").get_data(as_text=True)
        self.assertIn("Sync status", page)
        self.assertIn("What replicas copy from this server", page)
        self.assertIn("Deploy key", page)
        self.assertIn("Kept separate on each server", page)

    def test_replica_shows_status_time_and_errors(self):
        manager = self.app.extensions["replication_manager"]
        manager.primary_url = "https://primary.example"
        manager.last_sync_at = 1_700_000_000
        self.addCleanup(setattr, manager, "primary_url", "")
        config_sync.record(self.app, "deploy_key", "error", "Refused the primary's deploy key: malformed.")
        config_sync.record(self.app, "settings", "ok", "Same as the primary (13 settings).")
        page = self.client.get("/admin/?section=updates").get_data(as_text=True)
        self.assertIn("What this replica copies", page)
        self.assertIn("Refused the primary&#39;s deploy key: malformed.", page)
        self.assertIn("Same as the primary (13 settings).", page)
        self.assertIn("2023-11-14", page)

    def test_only_super_admins_see_it(self):
        self.login_user(self.add_user("alice", "alice@example.com"))
        self.assertNotIn("Sync status", self.client.get("/admin/?section=updates").get_data(as_text=True))


if __name__ == "__main__":
    unittest.main()


class SyncOnlyKeysTests(unittest.TestCase):
    def test_the_google_client_is_never_a_dashboard_setting(self):
        with self.assertRaises(ValueError):
            settings_editor.validate({"WEBMANAGER_GOOGLE_CLIENT_SECRET": "abc"})
        self.assertNotIn("WEBMANAGER_GOOGLE_CLIENT_SECRET",
                         [setting["key"] for setting in settings_editor.SETTINGS])
        self.assertEqual(settings_editor.validate({"WEBMANAGER_GOOGLE_CLIENT_SECRET": "abc"}, allow_sync_only=True),
                         {"WEBMANAGER_GOOGLE_CLIENT_SECRET": "abc"})

    def test_root_helper_takes_it_only_from_a_replica_sync_request(self):
        with tempfile.TemporaryDirectory() as directory:
            env = Path(directory) / "webmanager.env"
            env.write_text("WEBMANAGER_GOOGLE_CLIENT_SECRET=old\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                settings_editor.apply_to_file(str(env), {"WEBMANAGER_GOOGLE_CLIENT_SECRET": "new"})
            with self.assertRaises(ValueError):
                settings_editor.apply_to_file(str(env), {"source": "replica-sync", "changes": {
                    "WEBMANAGER_GOOGLE_CLIENT_SECRET": "new`reboot`"}})
            settings_editor.apply_to_file(str(env), {"source": "replica-sync", "changes": {
                "WEBMANAGER_GOOGLE_CLIENT_SECRET": "new"}})
            self.assertEqual(env.read_text(encoding="utf-8"), "WEBMANAGER_GOOGLE_CLIENT_SECRET=new\n")
