"""Bugs found in the December 2026 review: a replica running out of open files
while its primary is down, a sync that outlives a promotion, a relayed answer
with two Content-Types, the connector moving an internal-only site onto a
public domain, a stuck app lock, and the sharing limit refusing a role change."""

import os
import sqlite3
import subprocess
import tempfile
import threading
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import MagicMock, patch

from webmanager import (
    accounts, cloudflare, config_sync, data_replication, git_service, mcp, nginx, peer_http, replication, sharing,
)
from webmanager.db import get_db, set_setting
from webmanager.services import RuntimeManager

from tests.test_email_signin_and_alerts import SignInLinkBase

from tests.test_mcp import McpBase
from tests.test_replication import WriteForwardingTests, _FakeHTTPResponse, _valid_sqlite_bytes
from tests.test_sharing import SharingBase

TOKEN = "s3cret-s3cret-s3cret"


def _open_files() -> int:
    return len(os.listdir("/proc/self/fd"))


class ReplicaSyncTests(unittest.TestCase):
    def setUp(self):
        self.temp_directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_directory.cleanup)
        self.database_path = Path(self.temp_directory.name) / "webmanager.sqlite3"
        self.database_path.write_bytes(_valid_sqlite_bytes())
        self.app = MagicMock()
        self.app.config = {"DATABASE": str(self.database_path)}
        self.app.instance_path = self.temp_directory.name

    def manager(self):
        return replication.ReplicationManager(self.app, "https://primary.example", TOKEN)

    @unittest.skipUnless(os.path.isdir("/proc/self/fd"), "needs /proc")
    def test_a_primary_that_is_down_does_not_use_up_open_files(self):
        manager = self.manager()
        with patch.object(peer_http, "open_peer", side_effect=urllib.error.URLError("down")):
            manager.sync_once()
            before = _open_files()
            for _ in range(20):
                self.assertFalse(manager.sync_once())
        self.assertLessEqual(_open_files(), before)
        self.assertEqual(list(Path(self.temp_directory.name).glob(".db-sync-*")), [])

    def test_a_copy_that_arrives_after_promotion_is_dropped(self):
        manager = self.manager()
        original = self.database_path.read_bytes()
        arriving, go_on = threading.Event(), threading.Event()

        def slow_primary(*_args, **_kwargs):
            arriving.set()
            go_on.wait(10)
            return _FakeHTTPResponse(_valid_sqlite_bytes(extra_users=3))

        results = []
        with patch.object(peer_http, "open_peer", side_effect=slow_primary):
            syncing = threading.Thread(target=lambda: results.append(manager.sync_once()))
            syncing.start()
            self.assertTrue(arriving.wait(10))
            manager.promote()
            go_on.set()
            syncing.join(10)
        self.assertEqual(results, [False])
        self.assertEqual(self.database_path.read_bytes(), original)
        self.assertEqual(list(Path(self.temp_directory.name).glob(".db-sync-*")), [])
        self.app.extensions["runtime_manager"].restore_sites.assert_not_called()

    def test_a_promoted_server_never_asks_for_another_copy(self):
        for manager in (
            self.manager(),
            data_replication.DataReplicationManager(self.app, "https://primary.example", TOKEN),
            config_sync.ConfigSyncManager(self.app, "https://primary.example", TOKEN),
        ):
            manager.promote()
            with patch.object(peer_http, "open_peer") as opened:
                self.assertFalse(manager.sync_once())
            opened.assert_not_called()

    def test_the_sync_thread_ends_at_promotion_even_when_it_was_mid_sync(self):
        for kind in (replication.ReplicationManager, data_replication.DataReplicationManager):
            started, go_on, calls = threading.Event(), threading.Event(), []

            class Slow(kind):
                stop_leftover_apps = lambda self: None  # noqa: E731

                def sync_once(self):
                    calls.append(1)
                    started.set()
                    go_on.wait(10)
                    return False

                def stop(self):  # promote() gives up waiting for the thread
                    self._stop_event.set()

            manager = Slow(self.app, "https://primary.example", TOKEN)
            manager.start()
            self.assertTrue(started.wait(10))
            thread = manager._thread
            manager.promote()
            go_on.set()
            thread.join(10)
            self.assertFalse(thread.is_alive(), kind.__name__)
            self.assertEqual(len(calls), 1)

    def test_data_that_arrives_after_promotion_is_not_applied(self):
        manager = data_replication.DataReplicationManager(self.app, "https://primary.example", TOKEN)
        arriving, go_on = threading.Event(), threading.Event()

        def slow_primary(*_args, **_kwargs):
            arriving.set()
            go_on.wait(10)
            return _FakeHTTPResponse(b"")

        results = []
        with patch.object(peer_http, "open_peer", side_effect=slow_primary), patch.object(
            manager, "_apply_snapshot"
        ) as applied:
            syncing = threading.Thread(target=lambda: results.append(manager.sync_once()))
            syncing.start()
            self.assertTrue(arriving.wait(10))
            manager.promote()
            go_on.set()
            syncing.join(10)
        self.assertEqual(results, [False])
        applied.assert_not_called()
        self.app.extensions["runtime_manager"].restore_sites.assert_not_called()


class RelayedAnswerTests(WriteForwardingTests):
    def _as_replica(self):
        manager = self.app.extensions["replication_manager"]
        manager.primary_url, manager.token = "https://primary.example", TOKEN

        def back():
            manager.primary_url, manager.token = "", ""

        self.addCleanup(back)

    def test_a_relayed_answer_has_only_the_primarys_content_type(self):
        self._as_replica()
        self.login_user(self.add_user("alice", is_admin=True))
        answers = [
            _FakeHTTPResponse(b'{"ok": true}', headers=[("Content-Type", "application/json")]),
            _FakeHTTPResponse(_valid_sqlite_bytes()),
        ]
        with patch.object(peer_http, "open_peer", side_effect=answers):
            response = self.client.post("/admin/sources/check-all", data={"_csrf_token": self.csrf()})
        self.assertEqual(response.headers.getlist("Content-Type"), ["application/json"])

    def test_a_relayed_connector_read_does_not_fetch_the_database_again(self):
        self._as_replica()
        for message, fetches in (
            ({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, 0),
            ({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "list_sites"}}, 0),
            ({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
              "params": {"name": "control_site", "arguments": {}}}, 1),
        ):
            answers = [
                _FakeHTTPResponse(b"{}", headers=[("Content-Type", "application/json")]),
                _FakeHTTPResponse(_valid_sqlite_bytes()),
            ]
            with patch.object(peer_http, "open_peer", side_effect=answers) as opened:
                self.client.post("/mcp", json=message)
            self.assertEqual(opened.call_count, 1 + fetches, message)

    def test_which_connector_messages_change_something(self):
        self.assertFalse(mcp.message_changes_something(None))
        self.assertFalse(mcp.message_changes_something({"method": "tools/call", "params": "x"}))
        self.assertFalse(mcp.message_changes_something({"method": "tools/call", "params": {"name": "get_site"}}))
        self.assertTrue(mcp.message_changes_something({"method": "tools/call", "params": {"name": "deploy"}}))


class ConnectorKeepsInternalSitesInternalTests(McpBase):
    def test_renaming_a_site_with_no_public_domain_leaves_it_without_one(self):
        with self.app.app_context():
            database = get_db()
            database.execute("UPDATE sites SET domain_id = NULL, status = 'stopped' WHERE id = ?", (self.site,))
            database.commit()
        token = self.connect(self.owner, changes=True)[1]["access_token"]
        _answer, failed = self.tool(token, "update_site", {"site_id": self.site, "name": "Renamed"})
        self.assertFalse(failed)
        with self.app.app_context():
            row = get_db().execute("SELECT name, domain_id FROM sites WHERE id = ?", (self.site,)).fetchone()
        self.assertEqual(row["name"], "Renamed")
        self.assertIsNone(row["domain_id"])


class BackgroundWorkTests(McpBase):
    def test_the_cloudflare_worker_survives_a_round_that_fails(self):
        worker = cloudflare.Worker(self.app)
        rounds = []

        def run_once():
            rounds.append(1)
            if len(rounds) == 1:
                raise sqlite3.OperationalError("database is locked")
            worker._stop.set()

        with patch.object(worker, "run_once", side_effect=run_once), patch.object(
            cloudflare.time, "sleep"
        ), patch.object(cloudflare, "SYNC_SECONDS", 0.01):
            worker._wake.set()
            thread = threading.Thread(target=worker._run, daemon=True)
            thread.start()
            worker._wake.set()
            thread.join(10)
        self.assertFalse(thread.is_alive())
        self.assertEqual(len(rounds), 2)

    def test_an_app_is_not_left_busy_when_marking_it_starting_fails(self):
        runtime = self.app.extensions["runtime_manager"]
        with patch("webmanager.services.get_db", side_effect=sqlite3.OperationalError("database is locked")):
            with self.assertRaises(sqlite3.OperationalError):
                runtime.start_app_async(self.site)
        self.assertFalse(runtime._app_lock(self.site).locked())


class SharingLimitTests(SharingBase):
    def test_a_full_site_can_still_change_what_a_share_may_do(self):
        with patch.object(sharing, "MAX_SHARES", 1):
            self.share(self.alice, email="bob@example.com", role="viewer")
            page = self.share(self.alice, email="bob@example.com", role="operator").get_data(as_text=True)
            self.assertNotIn("can be shared up to", page)
            with self.app.app_context():
                roles = [row["role"] for row in get_db().execute("SELECT role FROM site_shares")]
            self.assertEqual(roles, ["operator"])
            page = self.share(self.alice, email="carol@example.com", role="viewer").get_data(as_text=True)
            self.assertIn("can be shared up to 1 times", page)
            with self.app.app_context():
                self.assertEqual(get_db().execute("SELECT COUNT(*) FROM site_shares").fetchone()[0], 1)


# -- security -----------------------------------------------------------------
ROOT = Path(__file__).resolve().parents[1]


class NginxConfigCheckTests(unittest.TestCase):
    """The check must read a config exactly as Nginx will, or refuse it."""

    def setUp(self):
        self.root = "/srv/wm/sites/1-a/public"
        self.config = nginx.build_site_config(
            "a", Path(self.root), "index.html", 20001, False, ["a.example.com"], 8080
        )

    def check(self, config):
        nginx.validate_site_config(config, self.root, 20001, ["a.example.com"], 8080)

    def test_the_generated_config_still_passes(self):
        self.check(self.config)
        self.check(self.config.replace("server {", "# a comment\nserver { # and another", 1))

    def test_a_directive_cannot_hide_behind_a_hash_inside_a_word(self):
        self.assertIn("    index index.html;\n", self.config)
        hidden = self.config.replace(
            "    index index.html;\n",
            "    index index.html#; location /loot/ { alias /var/lib/webmanager/; autoindex on; } "
            "add_header X-A\n    b;\n",
        )
        with self.assertRaises(nginx.NginxConfigError):
            self.check(hidden)

    def test_words_nginx_reads_differently_are_refused(self):
        for odd in (
            "index index.html foo#bar;",
            "index index.html a};",
            "index index.html\xa0b;",
            "index index.html\x0cb;",
            "index index.html\x00;",
            'index index.html "a"b;',
            "index index.html ${host};",
            'index index.html "{";',
            'index index.html ";";',
            "index index.html caf\u00e9;",
        ):
            with self.subTest(odd=odd), self.assertRaises(nginx.NginxConfigError):
                self.check(self.config.replace("    index index.html;\n", f"    {odd}\n"))


class UnprovenPasswordTests(SignInLinkBase):
    def test_a_strangers_sign_up_password_dies_when_the_owner_proves_the_address(self):
        self.configure(password=True, open_signup=True)
        with self.app.app_context():
            set_setting(get_db(), "signin_email_link", "1")
            get_db().commit()
        # A stranger signs up with someone else's address and never confirms it.
        self.signup(email="victim@example.com", password="Strangers-pass-123")
        self.sent.clear()
        with self.client.session_transaction() as browser:
            browser.clear()
        # Later the address's owner signs in with an emailed link.
        self.ask("victim@example.com")
        self.use(self.link("/auth/email-link?token="))
        owner = self.signed_in()
        self.assertIsNotNone(owner)
        with self.client.session_transaction() as browser:
            browser.clear()
        accounts._attempts.clear()
        self.password_login(email="victim@example.com", password="Strangers-pass-123")
        self.assertIsNone(self.signed_in())
        with self.app.app_context():
            row = get_db().execute("SELECT * FROM users WHERE id = ?", (owner,)).fetchone()
            self.assertFalse(accounts.has_password(row))
            self.assertIsNotNone(row["email_verified_at"])

    def test_a_confirmed_password_is_kept(self):
        self.configure(password=True, open_signup=True)
        self.signup(email="dana@example.com")
        with self.app.app_context():
            database = get_db()
            database.execute("UPDATE users SET email_verified_at = CURRENT_TIMESTAMP")
            database.commit()
            row = database.execute("SELECT * FROM users WHERE email = 'dana@example.com'").fetchone()
            accounts.forget_unproven_password(database, row)
            database.commit()
            row = database.execute("SELECT * FROM users WHERE email = 'dana@example.com'").fetchone()
            self.assertTrue(accounts.has_password(row))


class RepositoryHostPinTests(unittest.TestCase):
    def test_names_git_would_look_up_under_another_spelling_are_refused(self):
        public = [(2, 1, 6, "", ("93.184.216.34", 443))]
        with patch.object(git_service.socket, "getaddrinfo", return_value=public):
            options = git_service.check_repository_host("https://git.example.com/me/site.git")
            self.assertIn("http.curloptResolve=git.example.com:443:93.184.216.34", options)
            for url in ("https://git.example.com./me/site.git", "https://g\u00edt.example.com/me/site.git"):
                with self.subTest(url=url), self.assertRaises(git_service.GitError):
                    git_service.check_repository_host(url)


class LinkedAppFolderTests(unittest.TestCase):
    def test_an_app_folder_that_links_out_of_its_checkout_is_not_built(self):
        with tempfile.TemporaryDirectory() as tmp:
            mine, theirs = Path(tmp) / "1" / "repo", Path(tmp) / "2" / "repo"
            (mine / "app").mkdir(parents=True)
            (theirs / "app").mkdir(parents=True)
            (mine / "link").symlink_to(theirs / "app")
            database = MagicMock()
            database.execute.return_value.fetchone.return_value = {"local_path": str(mine)}
            own = RuntimeManager._app_folder_is_its_own
            self.assertTrue(own(database, {"repository_id": 1, "document_root": str(mine / "app")}))
            self.assertTrue(own(database, {"repository_id": 1, "document_root": str(mine)}))
            self.assertFalse(own(database, {"repository_id": 1, "document_root": str(mine / "link")}))


class RootScriptTests(unittest.TestCase):
    def read(self, name):
        return (ROOT / "deploy" / "debian" / name).read_text(encoding="utf-8")

    def test_no_setting_is_pasted_into_python_code(self):
        for name in ("control.sh", "update.sh", "install.sh"):
            for line in self.read(name).splitlines():
                if "urlopen(" in line:
                    self.assertNotIn("$", line, f"{name}: {line.strip()}")

    def test_promote_never_writes_through_a_link_in_the_data_folder(self):
        script = self.read("promote.sh")
        self.assertNotIn('>"$DATA_DIR/promoted"', script)
        self.assertIn('install -o webmanager -g webmanager -m 0640 "$MARKER" "$DATA_DIR/promoted"', script)

    def test_restore_refuses_a_link(self):
        script = self.read("restore.sh")
        self.assertIn("-L $BACKUP", script)
        self.assertLess(script.index("-L $BACKUP"), script.index('cp --no-dereference -- "$BACKUP"'))

    def test_settings_cannot_change_where_root_scripts_find_programs(self):
        loader = self.read("doctor.sh").split("# --- load_env_file: begin", 1)[1].split(
            "# --- load_env_file: end ---", 1)[0]
        with tempfile.TemporaryDirectory() as tmp:
            env = Path(tmp) / "webmanager.env"
            env.write_text(
                "PATH=/tmp/evil\nLD_PRELOAD=/tmp/evil.so\nPYTHONPATH=/tmp/evil\nBASH_ENV=/tmp/evil\n"
                "WEBMANAGER_PORT=5000\n", encoding="utf-8")
            script = Path(tmp) / "run.sh"
            script.write_text(
                "set -Eeuo pipefail\nBEFORE=$PATH\n# --- load_env_file: begin" + loader
                + f'\nload_env_file "{env}"\n'
                'printf "%s|%s|%s|%s|%s" "$([[ $PATH == "$BEFORE" ]] && echo same)" "${LD_PRELOAD-}" '
                '"${PYTHONPATH-}" "${BASH_ENV-}" "$WEBMANAGER_PORT"\n', encoding="utf-8")
            result = subprocess.run(["bash", str(script)], capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "same||||5000")

    def test_the_uninstaller_only_stops_the_service_users_nginx(self):
        script = self.read("uninstall.sh")
        self.assertIn('stat -c %U "/proc/$MANAGED_NGINX_PID"', script)


if __name__ == "__main__":
    unittest.main()
