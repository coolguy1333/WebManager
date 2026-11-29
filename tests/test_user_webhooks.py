"""Each person's own webhook: set on Your account, public addresses only for
people who aren't super admins, and it gets the messages about their own
sites, apps and sources, never anyone else's."""

import json
import socket
import unittest
from unittest.mock import MagicMock, patch

from tests.test_production import Fixture, WatchdogTests
from webmanager import notifications
from webmanager.db import get_db, set_setting

PUBLIC = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))]


def resolving(address):
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 0))]


class SaveTests(Fixture):
    def setUp(self):
        super().setUp()
        self.alice = self.add_user("alice", "alice@example.com")
        self.login_user(self.alice)

    def saved(self, user_id):
        with self.app.app_context():
            return notifications.user_url(get_db(), user_id)

    def test_save_test_and_turn_off(self):
        with patch.object(notifications.socket, "getaddrinfo", return_value=PUBLIC):
            self.post("/account/notifications", webhook_url="https://discord.com/api/webhooks/1/abc")
        self.assertEqual(self.saved(self.alice), "https://discord.com/api/webhooks/1/abc")
        page = self.client.get("/account").get_data(as_text=True)
        self.assertIn('id="notifications"', page)
        self.assertIn("https://discord.com/api/webhooks/1/abc", page)
        with patch.object(notifications.socket, "getaddrinfo", return_value=PUBLIC), \
                patch.object(notifications.peer_http, "open_peer") as opened:
            opened.return_value.__enter__.return_value.status = 204
            self.post("/account/notifications/test")
        embed = json.loads(opened.call_args[0][0].data)["embeds"][0]
        self.assertTrue(embed["title"].startswith("TEST"))
        self.post("/account/notifications", webhook_url="")
        self.assertEqual(self.saved(self.alice), "")

    def test_private_and_local_addresses_are_refused_for_non_admins(self):
        for address in ("127.0.0.1", "10.0.0.5", "192.168.1.20", "169.254.169.254", "::1", "fd00::1"):
            with self.subTest(address=address), \
                    patch.object(notifications.socket, "getaddrinfo", return_value=resolving(address)):
                page = self.client.post("/account/notifications", data={
                    "_csrf_token": self.csrf(), "webhook_url": "https://hook.example/x"},
                    follow_redirects=True).get_data(as_text=True)
                self.assertIn("private network", page)
                self.assertEqual(self.saved(self.alice), "")
        self.post("/account/notifications", webhook_url="http://localhost:8080/x")
        self.assertEqual(self.saved(self.alice), "")

    def test_a_super_admin_may_use_a_lan_address(self):
        self.login_user(self.admin_id)
        with patch.object(notifications.socket, "getaddrinfo", return_value=resolving("192.168.1.20")):
            self.post("/account/notifications", webhook_url="http://ntfy.lan/topic")
        self.assertEqual(self.saved(self.admin_id), "http://ntfy.lan/topic")

    def test_needs_csrf(self):
        response = self.client.post("/account/notifications", data={"webhook_url": "https://x.example/h"})
        self.assertIn(response.status_code, (400, 403))


class FanOutTests(Fixture):
    def setUp(self):
        super().setUp()
        self.alice = self.add_user("alice", "alice@example.com")
        self.bob = self.add_user("bob", "bob@example.com")
        with self.app.app_context():
            database = get_db()
            database.execute("UPDATE users SET notify_webhook_url = 'https://alice.example/hook' WHERE id = ?",
                             (self.alice,))
            database.execute("UPDATE users SET notify_webhook_url = 'https://bob.example/hook' WHERE id = ?",
                             (self.bob,))
            database.commit()
        self.delivered = []
        patcher = patch.object(notifications, "deliver",
                               side_effect=lambda url, **message: self.delivered.append((url, message)) or (True, ""))
        patcher.start()
        self.addCleanup(patcher.stop)
        thread = patch.object(notifications.threading, "Thread",
                              side_effect=lambda target, **kwargs: MagicMock(start=target))
        thread.start()
        self.addCleanup(thread.stop)
        resolve = patch.object(notifications.socket, "getaddrinfo", return_value=PUBLIC)
        resolve.start()
        self.addCleanup(resolve.stop)

    def urls(self):
        return [url for url, _message in self.delivered]

    def test_owners_get_it_besides_the_server_webhook(self):
        with self.app.app_context():
            set_setting(get_db(), notifications.SETTING, "https://server.example/hook")
            get_db().commit()
        notifier = self.app.extensions["notifier"]
        notifier.send("site_down", "Shop is down", "x", "error", owners=[self.alice, self.alice])
        self.assertEqual(self.urls(), ["https://server.example/hook", "https://alice.example/hook"])
        self.delivered.clear()
        notifier.send("site_down", "Shop is down", "x", "error", owners=[self.alice], admin=False)
        self.assertEqual(self.urls(), ["https://alice.example/hook"])

    def test_without_a_server_webhook_owners_still_get_it(self):
        self.app.extensions["notifier"].send("site_down", "Shop is down", "x", "error", owners=[self.bob])
        self.assertEqual(self.urls(), ["https://bob.example/hook"])

    def test_disabled_accounts_and_addresses_that_turned_private_get_nothing(self):
        with self.app.app_context():
            get_db().execute("UPDATE users SET is_active = 0 WHERE id = ?", (self.bob,))
            get_db().commit()
        notifier = self.app.extensions["notifier"]
        notifier.send("site_down", "Shop is down", "x", "error", owners=[self.bob])
        self.assertEqual(self.urls(), [])
        with patch.object(notifications.socket, "getaddrinfo", return_value=resolving("10.1.2.3")):
            notifier.send("site_down", "Shop is down", "x", "error", owners=[self.alice])
        self.assertEqual(self.urls(), [], "its DNS now points at a private address")


class WatchdogOwnerTests(WatchdogTests):
    def owned_site(self, owner, slug):
        _repository_id, site_id = self.site()
        with self.app.app_context():
            database = get_db()
            database.execute("UPDATE sites SET user_id = ?, slug = ?, name = ? WHERE id = ?",
                             (owner, slug, slug.title(), site_id))
            database.execute("UPDATE repositories SET user_id = ?", (owner,))
            database.commit()
        return site_id

    def test_a_site_down_goes_to_its_owner(self):
        alice = self.add_user("alice", "alice@example.com")
        self.owned_site(alice, "shop")
        self.round(None)
        self.round(None)
        self.assertEqual(self.messages[-1]["owners"], [alice])
        self.round(200)
        self.assertEqual(self.messages[-1]["event"], "site_back")
        self.assertEqual(self.messages[-1]["owners"], [alice])

    def test_many_down_each_owner_hears_only_about_theirs(self):
        alice = self.add_user("alice", "alice@example.com")
        bob = self.add_user("bob", "bob@example.com")
        first = self.owned_site(alice, "shop")
        with self.app.app_context():
            database = get_db()
            row = dict(database.execute("SELECT * FROM sites WHERE id = ?", (first,)).fetchone())
            for number, owner in enumerate((alice, bob)):
                copy = {**row, "slug": f"copy{number}", "name": f"Copy {number}", "port": 43201 + number,
                        "user_id": owner}
                copy.pop("id")
                database.execute(f"INSERT INTO sites ({', '.join(copy)}) VALUES ({', '.join('?' for _ in copy)})",
                                 tuple(copy.values()))
            database.commit()
        with patch("webmanager.watchdog.site_hostnames", side_effect=lambda db, row: [f"s{row['id']}.example"]):
            self.round(None)
            self.round(None)
        self.assertEqual([m["event"] for m in self.messages], ["site_down_many"], "the server gets one message")
        self.assertEqual(self.messages[0]["owners"], [])
        by_owner = {tuple(m["owners"]): m for m in self.owner_messages}
        self.assertEqual(by_owner[(alice,)]["event"], "site_down_many")
        self.assertIn("2 sites are down", by_owner[(alice,)]["title"])
        self.assertNotIn("Copy 1", by_owner[(alice,)]["text"])
        self.assertEqual(by_owner[(bob,)]["event"], "site_down")
        self.assertEqual(by_owner[(bob,)]["title"], "Copy 1 is down")

    def test_a_failed_source_goes_to_its_owner(self):
        alice = self.add_user("alice", "alice@example.com")
        self.owned_site(alice, "shop")
        self.round(200)
        with self.app.app_context():
            get_db().execute("UPDATE repositories SET update_state = 'failed', update_error = 'boom'")
            get_db().commit()
        self.round(200)
        self.assertEqual(self.messages[-1]["event"], "source_update_failed")
        self.assertEqual(self.messages[-1]["owners"], [alice])


if __name__ == "__main__":
    unittest.main()
