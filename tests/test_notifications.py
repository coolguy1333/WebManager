"""Notifications that carry the facts: the shape each service expects (and
its limits), the old JSON keys kept, every value scrubbed, each event's
details, one message for many sites down at once, how long a site was down,
and links only when WebManager's address is set."""

import json
import subprocess
import tempfile
import time
import unittest
from email.header import decode_header
from unittest.mock import MagicMock, patch

from tests.test_production import Fixture, WatchdogTests
from webmanager import backups, notifications, watchdog
from webmanager.db import get_db, set_setting

CONTEXT = {"server": "srv1", "role": "primary", "version": "9.9.9"}
MESSAGE = {"event": "site_down", "title": "Shop is down", "text": "shop.example.com is not answering.",
           "level": "error", "details": [("Site", "Shop"), ("Problem", "HTTP 502")],
           "link": "https://wm.example/sites/1"}


def body(url, message=MESSAGE):
    data, headers = notifications.build_request(url, message, CONTEXT)
    return data, headers


class ShapeTests(unittest.TestCase):
    def test_discord_embed(self):
        data, _ = body("https://discord.com/api/webhooks/1/abc")
        embed = json.loads(data)["embeds"][0]
        self.assertEqual(embed["title"], "Shop is down")
        self.assertEqual(embed["color"], notifications.COLOURS["error"])
        self.assertEqual(embed["url"], "https://wm.example/sites/1")
        self.assertEqual(embed["footer"]["text"], "srv1 · primary · WebManager 9.9.9")
        self.assertTrue(embed["timestamp"].endswith("Z"))
        self.assertEqual(embed["fields"][1], {"name": "Problem", "value": "HTTP 502", "inline": True})

    def test_discord_limits(self):
        message = {**MESSAGE, "title": "T" * 400, "text": "d" * 5000,
                   "details": [(f"Field {n}", "v" * 2000) for n in range(40)]}
        embed = json.loads(body("https://discordapp.com/api/webhooks/1/abc", message)[0])["embeds"][0]
        self.assertLessEqual(len(embed["title"]), 256)
        self.assertLessEqual(len(embed["description"]), 4096)
        self.assertLessEqual(len(embed["fields"]), 25)
        self.assertTrue(all(len(field["value"]) <= 1024 for field in embed["fields"]))
        total = len(embed["title"]) + len(embed["description"]) + len(embed["footer"]["text"]) + sum(
            len(field["name"]) + len(field["value"]) for field in embed["fields"])
        self.assertLessEqual(total, 6000)

    def test_slack_blocks_with_fallback(self):
        payload = json.loads(body("https://hooks.slack.com/services/T/B/x")[0])
        kinds = [block["type"] for block in payload["blocks"]]
        self.assertEqual(kinds[0], "header")
        self.assertIn("context", kinds)
        fields = next(block for block in payload["blocks"] if block.get("fields"))["fields"]
        self.assertEqual(fields[0]["text"], "*Site*\nShop")
        self.assertIn("srv1 · primary · WebManager 9.9.9", json.dumps(payload["blocks"], ensure_ascii=False))
        self.assertIn("<https://wm.example/sites/1|Open in WebManager>", json.dumps(payload["blocks"]))
        self.assertIn("Shop is down", payload["text"])
        self.assertIn("Problem: HTTP 502", payload["text"])

    def test_ntfy_plain_text_with_headers(self):
        data, headers = body("https://ntfy.sh/my-topic")
        self.assertEqual(headers["Title"], "Shop is down")
        self.assertEqual(headers["Priority"], "high")
        self.assertEqual(headers["Tags"], "rotating_light")
        self.assertEqual(headers["Click"], "https://wm.example/sites/1")
        text = data.decode()
        self.assertIn("shop.example.com is not answering.", text)
        self.assertIn("Problem: HTTP 502", text)
        _, headers = body("https://ntfy.example.org/topic", {**MESSAGE, "title": "Café ✓ down", "link": None,
                                                              "level": "ok"})
        self.assertEqual(decode_header(headers["Title"])[0][0].decode("utf-8"), "Café ✓ down")
        self.assertNotIn("Click", headers)
        self.assertEqual(headers["Priority"], "default")

    def test_generic_keeps_the_old_keys_and_adds_the_new_ones(self):
        payload = json.loads(body("https://example.com/hook")[0])
        for key in ("title", "text", "level", "server", "content"):
            self.assertIn(key, payload)
        self.assertEqual((payload["title"], payload["level"], payload["server"]), ("Shop is down", "error", "srv1"))
        self.assertEqual(payload["event"], "site_down")
        self.assertEqual(payload["role"], "primary")
        self.assertEqual(payload["version"], "9.9.9")
        self.assertEqual(payload["details"], {"Site": "Shop", "Problem": "HTTP 502"})
        self.assertEqual(payload["link"], "https://wm.example/sites/1")
        self.assertTrue(payload["time"].endswith("Z"))

    def test_the_old_positional_call_still_works(self):
        sent = []
        with patch.object(notifications.peer_http, "open_peer",
                          side_effect=lambda request, timeout: sent.append(request) or MagicMock(
                              __enter__=lambda s: MagicMock(status=204), __exit__=lambda *a: False)):
            notifications.deliver("https://example.com/hook", "Backup failed", "disk full", "error")
        payload = json.loads(sent[0].data)
        self.assertEqual((payload["title"], payload["text"], payload["level"], payload["event"]),
                         ("Backup failed", "disk full", "error", "message"))
        normalized = notifications._normalize(("Backup failed", "disk full"), {"level": "error"})
        self.assertEqual((normalized["title"], normalized["level"]), ("Backup failed", "error"))
        normalized = notifications._normalize(("site_down", "Shop is down", "text"), {})
        self.assertEqual(normalized["event"], "site_down")

    def test_every_value_is_scrubbed(self):
        message = {**MESSAGE, "text": "\x1b[31mfailed\x1b[0m https://bob:hunter2@git.example.com token=abc",
                   "details": [("Error", "x" * 900), ("Remote", "https://u:p@host/x key=k password=p secret=s")]}
        payload = json.loads(body("https://example.com/hook", message)[0])
        text = json.dumps(payload)
        for secret in ("hunter2", "bob:", "abc", "\\u001b", "u:p@", "key=k", "password=p", "secret=s"):
            self.assertNotIn(secret, text)
        self.assertLessEqual(len(payload["details"]["Error"]), notifications.VALUE_LIMIT)


class EventDetailTests(WatchdogTests):
    def details(self, event):
        found = [message for message in self.messages if message["event"] == event]
        self.assertTrue(found, f"no {event} message in {[m['event'] for m in self.messages]}")
        return found[-1]

    def test_site_down_has_the_facts_and_site_back_says_for_how_long(self):
        _, site_id = self.site()
        with self.app.app_context():
            get_db().execute("UPDATE repositories SET current_commit = ?", ("f" * 40,))
            get_db().execute("UPDATE sites SET last_error = 'boom token=zzz' WHERE id = ?", (site_id,))
            get_db().commit()
        self.round(200)
        self.round(502)
        self.round(502)
        message = self.details("site_down")
        self.assertEqual(message["details"]["Problem"], "HTTP 502")
        self.assertEqual(message["details"]["Kind"], "website")
        self.assertEqual(message["details"]["Deployed commit"], "f" * 12)
        self.assertEqual(message["details"]["Last error"], "boom token=***")
        self.assertIn("Down since", message["details"])
        self.assertNotIn("Open its page", message["text"])
        state = self.dog._sites[site_id]
        state["down_since"] = time.time() - 3 * 3600 - 5 * 60
        self.round(200)
        self.assertEqual(self.details("site_back")["details"]["Down for"], "3 hours 5 minutes")

    def test_an_app_down_reports_its_container(self):
        _, site_id = self.site()
        with self.app.app_context():
            get_db().execute("UPDATE sites SET kind = 'app' WHERE id = ?", (site_id,))
            get_db().commit()
        container = MagicMock()
        container.container_name.return_value = "wm-app-1"
        container.inspect.return_value = {"State": {"Status": "exited", "ExitCode": 137, "OOMKilled": True},
                                          "RestartCount": 4, "HostConfig": {"Memory": 256 * 1048576}}
        with patch.object(type(self.runtime), "container_runtime", new=container), \
                patch.object(type(self.runtime), "start_app_async", return_value=True):
            self.round(None)
            self.round(None)
        details = self.details("site_down")["details"]
        self.assertEqual((details["Container"], details["Exit code"], details["Out of memory"], details["Restarts"],
                          details["Memory limit"], details["Restart started"]),
                         ("exited", "137", "yes", "4", "256 MB", "yes"))

    def test_many_sites_down_in_one_round_is_one_message(self):
        _repository_id, first = self.site()
        with self.app.app_context():
            database = get_db()
            row = dict(database.execute("SELECT * FROM sites WHERE id = ?", (first,)).fetchone())
            for number in range(24):
                copy = {**row, "slug": f"copy{number}", "name": f"Copy {number}", "port": 43101 + number}
                copy.pop("id")
                database.execute(f"INSERT INTO sites ({', '.join(copy)}) VALUES ({', '.join('?' for _ in copy)})",
                                 tuple(copy.values()))
            database.commit()
        with patch.object(watchdog, "site_hostnames", side_effect=lambda db, row: [f"s{row['id']}.example.com"]):
            self.round(None)
            self.round(None)
        self.assertEqual([m["event"] for m in self.messages], ["site_down_many"])
        message = self.messages[0]
        self.assertIn("25 sites are down", message["title"])
        self.assertIn("and 5 more", message["text"])

    def test_gateway_down_quotes_nginx(self):
        self.site()
        with patch.object(self.runtime, "restore_sites"), patch.object(self.runtime, "restore_gateway"), \
                patch.object(watchdog.time, "sleep"), \
                patch.object(self.runtime, "_run_nginx", side_effect=RuntimeError("nginx: [emerg] bad line\nmore")):
            self.round(200, gateway=False)
        details = self.details("gateway_down")["details"]
        self.assertEqual(details["Came back"], "no")
        self.assertEqual(details["Nginx check"], "nginx: [emerg] bad line")

    def test_source_failed_and_waiting(self):
        repository_id, _ = self.site()
        self.round(200)
        with self.app.app_context():
            get_db().execute("UPDATE repositories SET update_state = 'failed', branch = 'main', update_error = ? "
                             "WHERE id = ?", ("fatal: could not read https://example.com/demo.git " + "x" * 700,
                                              repository_id))
            get_db().commit()
        self.round(200)
        details = self.details("source_update_failed")["details"]
        self.assertEqual(details["Branch"], "main")
        self.assertIn("Demo", details["Sites using it"])
        self.assertNotIn("https://example.com/demo.git", details["Error"])
        self.assertLessEqual(len(details["Error"]), 500)
        with self.app.app_context():
            get_db().execute("UPDATE repositories SET update_state = 'available', update_error = NULL, "
                             "pending_commit = ? WHERE id = ?", ("c" * 40, repository_id))
            get_db().commit()
        with patch.object(watchdog, "_git", return_value="Fix the header\x1fSam"):
            self.round(200)
        message = self.details("source_update_waiting")
        self.assertEqual((message["details"]["Commit"], message["details"]["Subject"], message["details"]["Author"]),
                         ("c" * 12, "Fix the header", "Sam"))
        self.assertNotIn("Approve it under Sources", message["text"])

    def test_program_update_failed_and_updated(self):
        status = {"state": "current", "installed_commit": "a" * 40}
        with patch.object(watchdog.update_status, "read_update_status", return_value=status):
            self.round(200)
        failed = {"state": "error", "installed_commit": "a" * 40, "available_commit": "b" * 40,
                  "message": "Tests failed", "detail": "stage: tests"}
        with patch.object(watchdog.update_status, "read_update_status", return_value=failed):
            self.round(200)
        details = self.details("program_update_failed")["details"]
        self.assertEqual((details["From"], details["To"], details["State"], details["Detail"]),
                         ("a" * 12, "b" * 12, "error", "stage: tests"))
        with patch.object(watchdog.update_status, "read_update_status",
                          return_value={"state": "current", "installed_commit": "c" * 40}), \
                patch.object(watchdog, "_git", return_value="One\nTwo"):
            self.round(200)
        details = self.details("program_updated")["details"]
        self.assertEqual((details["Old commit"], details["New commit"], details["Changes"]),
                         ("a" * 12, "c" * 12, "One\nTwo"))

    def test_program_updated_lists_changes_without_merge_commits(self):
        with tempfile.TemporaryDirectory() as repo:
            def git(*arguments):
                return subprocess.run(
                    ["git", "-C", repo, "-c", "user.name=Test", "-c", "user.email=test@example.com",
                     "-c", "commit.gpgsign=false", *arguments],
                    check=True, capture_output=True, text=True).stdout.strip()
            git("init", "-q", "-b", "main")
            git("commit", "-q", "--allow-empty", "-m", "Start")
            previous = git("rev-parse", "HEAD")
            git("checkout", "-q", "-b", "feature")
            git("commit", "-q", "--allow-empty", "-m", "fix: the header")
            git("checkout", "-q", "main")
            git("merge", "-q", "--no-ff", "-m", "Merge pull request #7 from someone/feature", "feature")
            installed = git("rev-parse", "HEAD")
            with patch.object(watchdog.update_status, "APP_DIR", repo):
                for commit in (previous, installed):
                    with patch.object(watchdog.update_status, "read_update_status",
                                      return_value={"state": "current", "installed_commit": commit}):
                        self.round(200)
        details = self.details("program_updated")["details"]
        self.assertEqual((details["Old commit"], details["New commit"], details["Changes"]),
                         (previous[:12], installed[:12], "fix: the header"))

    def test_failover_messages_spell_out_the_checklist(self):
        situations = [
            {"kind": "promoted", "key": "1", "from": "https://old.example", "at": "2026-01-01 00:00:00 UTC"},
            {"kind": "primary_down", "key": "2", "primary": "https://primary.example", "since": "x",
             "error": "timed out token=abc"},
            {"kind": "two_primaries", "key": "3", "other": "https://b.example", "other_name": "b",
             "this_is_newer": True},
        ]
        for situation in situations:
            with patch.object(watchdog.failover, "state", return_value=situation):
                self.round(200)
        promoted = self.details("failover_promoted")["details"]
        self.assertEqual(promoted["Took over from"], "https://old.example")
        self.assertIn("1. Keep the old primary off", promoted)
        self.assertIn("4. Recent changes may be missing", promoted)
        self.assertEqual(self.details("primary_down")["details"]["Error"], "timed out token=***")
        self.assertIn("2. Check DNS points here", self.details("two_primaries")["details"])
        for message in self.messages:
            self.assertNotIn("the warning there lists what to check", message["text"])

    def test_disk_low_names_the_biggest_folders(self):
        full = type("U", (), {"total": 1000 * 1048576, "free": 20 * 1048576})()
        with patch.object(watchdog.shutil, "disk_usage", return_value=full), \
                patch.object(watchdog, "_port_open", return_value=True), \
                patch("webmanager.system_metrics.directory_size", side_effect=[300 * 1048576, 5 * 1048576, 90 * 1048576]):
            self.dog.run_once()
        details = self.details("disk_low")["details"]
        self.assertEqual((details["Free"], details["Free %"]), ("20 MB", "2%"))
        self.assertEqual(list(details)[-3:], ["Sources use", "Backups use", "Logs use"])


class BackupAndLinkTests(Fixture):
    def capture(self):
        sent = []
        self.app.extensions["notifier"].send = lambda *args, **kwargs: sent.append((args, kwargs))
        return sent

    def test_backup_failed_has_the_error_free_disk_and_last_good_backup(self):
        sent = self.capture()
        good = [{"name": "x", "created_at": "2026-01-01 00:00:00", "age_seconds": 2 * 86400 + 3600, "size": 1}]
        with patch.object(backups, "create_backup", side_effect=backups.BackupError("no space token=abc")), \
                patch.object(backups, "list_backups", return_value=good):
            scheduler = backups.BackupScheduler(self.app)
            scheduler.INTERVAL_SECONDS = 0
            scheduler.run_once()
        args, kwargs = sent[0]
        self.assertEqual(args[0], "backup_failed")
        details = dict(kwargs["details"])
        self.assertEqual(details["Error"], "no space token=***")
        self.assertTrue(details["Free disk"].endswith("MB"))
        self.assertTrue(details["Last good backup"].startswith("2 days 1 hour ago"))

    def test_links_only_when_the_public_address_is_set(self):
        notifier = self.app.extensions["notifier"]
        self.assertIsNone(notifier.link("/sites/1"))
        self.post("/admin/notifications", webhook_url="https://example.com/hook", public_url="https://wm.example/")
        self.assertEqual(notifier.link("/sites/1"), "https://wm.example/sites/1")
        page = self.post("/admin/notifications", webhook_url="https://example.com/hook",
                         public_url="https://u:p@wm.example")
        with self.app.app_context():
            from webmanager.db import get_setting

            self.assertEqual(get_setting(get_db(), notifications.PUBLIC_URL_SETTING), "https://wm.example")

    def test_send_a_test_is_a_sample_site_down_marked_test(self):
        self.post("/admin/notifications", webhook_url="https://example.com/hook")
        with patch.object(notifications.peer_http, "open_peer") as opened:
            opened.return_value.__enter__.return_value.status = 204
            self.post("/admin/notifications/test")
        payload = json.loads(opened.call_args[0][0].data)
        self.assertEqual(payload["event"], "site_down")
        self.assertTrue(payload["title"].startswith("TEST"))
        self.assertIn("Exit code", payload["details"])


class DurationTests(unittest.TestCase):
    def test_duration(self):
        self.assertEqual(watchdog.duration(45), "45 seconds")
        self.assertEqual(watchdog.duration(60), "1 minute")
        self.assertEqual(watchdog.duration(3 * 3600 + 300), "3 hours 5 minutes")
        self.assertEqual(watchdog.duration(2 * 86400 + 4 * 3600 + 60), "2 days 4 hours")


if __name__ == "__main__":
    unittest.main()
