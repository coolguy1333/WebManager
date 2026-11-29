"""The built-in mail server: messages are DKIM-signed, queued on this
machine and delivered straight to the recipient's mail server (a local fake
one here), with retries for temporary refusals, none for permanent ones, and
the DNS records the sender domain needs (checked, and added in Cloudflare)."""

import base64
import hashlib
import re
import socket
import socketserver
import struct
import threading
import time
import unittest
from unittest.mock import patch

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding

from tests.test_accounts import AccountsBase
from webmanager import mailer, mailserver, own_domains
from webmanager.db import get_db

try:  # the reference DKIM implementation, when it's installed
    import dkim
except ImportError:
    dkim = None


class FakeMailServer:
    """Speaks just enough SMTP. ``rcpt_code`` answers RCPT TO."""

    def __init__(self, rcpt_code=250):
        self.received = []
        self.rcpt_code = rcpt_code
        outer = self

        class Handler(socketserver.StreamRequestHandler):
            def handle(self):
                self.wfile.write(b"220 fake.example ESMTP\r\n")
                sender, recipients = None, []
                while True:
                    line = self.rfile.readline()
                    if not line:
                        return
                    command = line.decode().strip()
                    upper = command.upper()
                    if upper.startswith(("EHLO", "HELO")):
                        self.wfile.write(b"250-fake.example\r\n250 8BITMIME\r\n")
                    elif upper.startswith("MAIL FROM"):
                        sender = command
                        self.wfile.write(b"250 OK\r\n")
                    elif upper.startswith("RCPT TO"):
                        recipients.append(command)
                        text = {250: b"250 OK", 450: b"450 Greylisted, try later", 550: b"550 No such user"}
                        self.wfile.write(text[outer.rcpt_code] + b"\r\n")
                    elif upper == "DATA":
                        self.wfile.write(b"354 Go ahead\r\n")
                        data = b""
                        while True:
                            chunk = self.rfile.readline()
                            if chunk == b".\r\n":
                                break
                            data += chunk[1:] if chunk.startswith(b"..") else chunk
                        outer.received.append((sender, recipients, data))
                        self.wfile.write(b"250 Queued\r\n")
                    elif upper == "QUIT":
                        self.wfile.write(b"221 Bye\r\n")
                        return
                    else:
                        self.wfile.write(b"250 OK\r\n")

        self.server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def stop(self):
        self.server.shutdown()
        self.server.server_close()


def relaxed_verify(message: bytes, public_key) -> bool:
    """An independent DKIM check (rsa-sha256, relaxed/relaxed), written apart
    from the signer so a shared mistake can't hide."""
    head, _, body = message.partition(b"\r\n\r\n")
    unfolded = re.sub(rb"\r\n([ \t])", rb"\1", head).split(b"\r\n")
    fields = [(line.split(b":", 1)[0].strip().lower().decode(), line) for line in unfolded]
    signature_line = next(line for name, line in fields if name == "dkim-signature")
    tags = dict(part.strip().split("=", 1) for part in signature_line.split(b":", 1)[1].decode().split(";")
                if "=" in part)
    lines = [re.sub(rb"[ \t]+", b" ", line).rstrip(b" ") for line in body.split(b"\r\n")]
    while lines and not lines[-1]:
        lines.pop()
    canonical_body = b"".join(line + b"\r\n" for line in lines)
    if base64.b64encode(hashlib.sha256(canonical_body).digest()).decode() != tags["bh"].replace(" ", ""):
        return False

    def relax(line):
        name, value = line.split(b":", 1)
        return name.strip().lower() + b":" + re.sub(rb"[ \t]+", b" ", value).strip()

    signed = b""
    pool = [(name, line) for name, line in fields if name != "dkim-signature"]
    for name in tags["h"].split(":"):
        match = [line for field_name, line in pool if field_name == name.strip()]
        signed += relax(match[-1]) + b"\r\n"
    empty_b = re.sub(rb"(\bb=)[^;]*", rb"\1", signature_line)
    signed += relax(empty_b)
    try:
        public_key.verify(base64.b64decode(tags["b"].replace(" ", "")), signed, padding.PKCS1v15(),
                          hashes.SHA256())
    except Exception:  # noqa: BLE001
        return False
    return True


class MailServerBase(AccountsBase):
    def setUp(self):
        super().setUp()
        self.fake = FakeMailServer()
        self.addCleanup(self.fake.stop)
        for patcher in (patch.object(mailserver, "SMTP_PORT", self.fake.port),
                        patch.object(mailserver, "mx_hosts", return_value=["127.0.0.1"]),
                        patch.object(mailserver, "public_ipv4", return_value="203.0.113.5")):
            patcher.start()
            self.addCleanup(patcher.stop)

    def choose_builtin(self, sender="webmanager@mail.test"):
        self.login_user(self.admin)
        return self.client.post("/admin/email", data={"_csrf_token": self.csrf(), "mail_mode": "builtin",
                                                      "smtp_from": sender}, follow_redirects=True)

    def queue_rows(self):
        with self.app.app_context():
            return mailserver.outbox(100)

    def run_queue(self):
        return mailserver.run_queue(self.app)


class BuiltinTests(MailServerBase):
    def test_choosing_it_makes_a_key_and_shows_the_dns_records(self):
        page = self.choose_builtin().get_data(as_text=True)
        self.assertIn("Email settings saved", page)
        with self.app.app_context():
            database = get_db()
            self.assertEqual(mailer.mode(database), "builtin")
            self.assertTrue(mailer.configured(database))
            self.assertIsNotNone(mailserver.private_key(database))
        page = self.client.get("/admin/?section=updates").get_data(as_text=True)
        self.assertIn("DNS records for mail.test", page)
        self.assertIn("webmanager._domainkey.mail.test", page)
        self.assertIn("v=DKIM1; k=rsa; p=MII", page)
        self.assertIn("_dmarc.mail.test", page)
        self.assertNotIn("BEGIN PRIVATE KEY", page)
        refused = self.client.post("/admin/email", data={"_csrf_token": self.csrf(), "mail_mode": "builtin",
                                                         "smtp_from": "nope"}, follow_redirects=True)
        self.assertIn("Enter the address emails come from", refused.get_data(as_text=True))

    def test_messages_are_signed_queued_and_delivered(self):
        self.choose_builtin()
        with self.app.test_request_context():
            mailserver.enqueue(get_db(), "alice@example.org", "Hello there", "Line one\nLine two  \n\n")
        self.assertEqual(self.queue_rows()[0]["status"], "queued")
        self.assertEqual(self.run_queue(), 1)
        (sender, recipients, data), = self.fake.received
        self.assertIn("webmanager@mail.test", sender)
        self.assertIn("alice@example.org", recipients[0])
        self.assertTrue(data.startswith(b"DKIM-Signature: v=1; a=rsa-sha256; c=relaxed/relaxed; d=mail.test; "
                                        b"s=webmanager;"))
        with self.app.app_context():
            key = mailserver.private_key(get_db())
        self.assertTrue(relaxed_verify(data, key.public_key()))
        tampered = data.replace(b"Line one", b"Line 0ne")
        self.assertFalse(relaxed_verify(tampered, key.public_key()))
        row = self.queue_rows()[0]
        self.assertEqual((row["status"], row["attempts"]), ("sent", 1))
        self.assertIn("accepted by 127.0.0.1", row["last_result"])

    @unittest.skipIf(dkim is None, "dkimpy isn't installed")
    def test_the_reference_dkim_implementation_accepts_the_signature(self):
        self.choose_builtin()
        with self.app.test_request_context():
            database = get_db()
            data = mailserver.build(database, "alice@example.org", "Café ✓", "Ünïcode body\n")
            record = mailserver.public_key_record(mailserver.private_key(database)).encode()
        self.assertTrue(dkim.verify(data, dnsfunc=lambda name, timeout=5: record))

    def test_temporary_refusals_are_retried_and_permanent_ones_are_not(self):
        self.choose_builtin()
        self.fake.rcpt_code = 450
        with self.app.test_request_context():
            mailserver.enqueue(get_db(), "slow@example.org", "One", "x\n")
        self.run_queue()
        row = self.queue_rows()[0]
        self.assertEqual((row["status"], row["attempts"]), ("queued", 1))
        self.assertIn("450", row["last_result"])
        self.assertGreater(row["next_attempt_at"], time.time() + 200)
        self.assertEqual(self.run_queue(), 0, "not before its retry time")
        self.fake.rcpt_code = 250
        with patch.object(mailserver.time, "time", return_value=time.time() + 400):
            self.run_queue()
        self.assertEqual(self.queue_rows()[0]["status"], "sent")

        self.fake.rcpt_code = 550
        with self.app.test_request_context():
            mailserver.enqueue(get_db(), "nobody@example.org", "Two", "x\n")
        self.run_queue()
        row = self.queue_rows()[0]
        self.assertEqual(row["status"], "failed")
        self.assertIn("550", row["last_result"])

    def test_an_unreachable_server_is_retried_then_given_up_after_two_days(self):
        self.choose_builtin()
        with socket.socket() as closed:
            closed.bind(("127.0.0.1", 0))
            port = closed.getsockname()[1]
        with patch.object(mailserver, "SMTP_PORT", port):
            with self.app.test_request_context():
                mailserver.enqueue(get_db(), "alice@example.org", "Three", "x\n")
            self.run_queue()
            row = self.queue_rows()[0]
            self.assertEqual(row["status"], "queued")
            self.assertIn(f"couldn't connect to port {port}", row["last_result"])
            later = time.time() + mailserver.GIVE_UP_AFTER + 10
            with patch.object(mailserver.time, "time", return_value=later):
                self.run_queue()
        row = self.queue_rows()[0]
        self.assertEqual(row["status"], "failed")
        self.assertIn("Gave up after 2 days", row["last_result"])

    def test_the_test_email_reports_a_blocked_port_25(self):
        self.choose_builtin()
        with socket.socket() as closed:
            closed.bind(("127.0.0.1", 0))
            port = closed.getsockname()[1]
        with patch.object(mailserver, "SMTP_PORT", port):
            page = self.client.post("/admin/email/test", data={"_csrf_token": self.csrf()},
                                    follow_redirects=True).get_data(as_text=True)
        self.assertIn("probably blocks outgoing port 25", page)
        page = self.client.post("/admin/email/test", data={"_csrf_token": self.csrf()},
                                follow_redirects=True).get_data(as_text=True)
        self.assertIn("Sent a test email to root@example.com (accepted by 127.0.0.1)", page)
        self.assertIn('data-outbox', page)

    def test_everything_else_uses_it_through_mailer_send(self):
        self.choose_builtin()
        patch.stopall()  # drop the captured-mail patch for this test
        for patcher in (patch.object(mailserver, "SMTP_PORT", self.fake.port),
                        patch.object(mailserver, "mx_hosts", return_value=["127.0.0.1"])):
            patcher.start()
            self.addCleanup(patcher.stop)
        with self.app.test_request_context():
            mailer.send(get_db(), "alice@example.org", "Subject\r\nBcc: evil@example.org", "Body\n")
            with self.assertRaises(mailer.MailError):
                mailer.send(get_db(), "alice@example.org\r\nBcc: x@example.org", "x", "y")
        self.run_queue()
        (_sender, recipients, data), = self.fake.received
        self.assertEqual(len(recipients), 1)
        self.assertNotIn(b"\r\nBcc:", data)
        self.assertIn(b"Subject: Subject Bcc: evil@example.org", data)

    def test_off_and_the_old_settings_still_work(self):
        self.configure(password=False)  # an outside SMTP server, saved the old way
        with self.app.app_context():
            self.assertEqual(mailer.mode(get_db()), "smtp")
        self.login_user(self.admin)
        self.client.post("/admin/email", data={"_csrf_token": self.csrf(), "mail_mode": "off"})
        with self.app.app_context():
            self.assertEqual(mailer.mode(get_db()), "")
            self.assertFalse(mailer.configured(get_db()))


class DnsRecordTests(MailServerBase):
    def test_check_reports_each_record(self):
        self.choose_builtin()
        with self.app.app_context():
            database = get_db()
            dkim_value = mailserver.public_key_record(mailserver.private_key(database))
            answers = {"mail.test": ["v=spf1 ip4:203.0.113.5 ~all"],
                       "webmanager._domainkey.mail.test": [dkim_value[:200] + '" "' + dkim_value[200:]],
                       "_dmarc.mail.test": []}
            outcome = mailserver.check(database, lookup=lambda name: answers[name])
            self.assertEqual(outcome["records"], {"SPF": "ok", "DKIM": "ok", "DMARC": "missing"})
            answers["mail.test"] = ["v=spf1 include:_spf.google.com ~all"]
            self.assertEqual(mailserver.check(database, lookup=lambda name: answers[name])["records"]["SPF"],
                             "different")
            database.commit()
        page = self.client.get("/admin/?section=updates").get_data(as_text=True)
        self.assertIn('data-record="DMARC" data-state="missing"', page)
        self.assertIn("v=spf1 ip4:203.0.113.5 ~all", page)

    def test_records_are_added_in_cloudflare_without_touching_an_existing_spf(self):
        from tests.test_cloudflare import ACCOUNT, TOKEN, TUNNEL, ZONE, FakeCloudflare
        from webmanager import cloudflare

        fake = FakeCloudflare()
        fake.zones["mail.test"] = "d" * 32
        fake.dns["d" * 32] = [{"id": "spf", "type": "TXT", "name": "mail.test",
                               "content": "v=spf1 include:_spf.google.com ~all"}]
        with patch.object(cloudflare.requests, "request", side_effect=fake):
            self.login_user(self.admin)
            self.client.post("/admin/cloudflare", data={
                "_csrf_token": self.csrf(), "api_token": TOKEN, "account_id": ACCOUNT, "tunnel_id": TUNNEL,
                "zone_id": ZONE, "service": "http://localhost:8080", "max_custom_hostnames": "100"})
            with self.app.app_context():
                from webmanager.db import set_setting

                set_setting(get_db(), cloudflare.ZONES_SETTING, '[{"id": "' + "d" * 32 + '", "name": "mail.test"}]')
                get_db().commit()
            self.choose_builtin()
            self.assertIn("Add them in Cloudflare", self.client.get("/admin/?section=updates").get_data(as_text=True))
            with patch.object(own_domains, "txt_records", return_value=[]):
                page = self.client.post("/admin/email/cloudflare", data={"_csrf_token": self.csrf()},
                                        follow_redirects=True).get_data(as_text=True)
        records = {(r["name"], r["content"].split(";")[0].split(" ")[0]): r for r in fake.dns["d" * 32]}
        self.assertIn(("webmanager._domainkey.mail.test", "v=DKIM1"), records)
        self.assertIn(("_dmarc.mail.test", "v=DMARC1"), records)
        self.assertEqual(records[("mail.test", "v=spf1")]["content"], "v=spf1 include:_spf.google.com ~all")
        self.assertIn("add ip4:203.0.113.5 to it", page)
        self.assertIn("DKIM: added in zone mail.test", page)


class MxLookupTests(unittest.TestCase):
    def serve(self, handler):
        server = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        server.bind(("127.0.0.1", 0))
        port = server.getsockname()[1]

        def loop():
            while True:
                try:
                    data, client = server.recvfrom(4096)
                except OSError:
                    return
                server.sendto(handler(data), client)

        threading.Thread(target=loop, daemon=True).start()
        self.addCleanup(server.close)
        for patcher in (patch.object(own_domains, "_nameservers", return_value=["127.0.0.1"]),
                        patch.object(own_domains, "DNS_PORT", port)):
            patcher.start()
            self.addCleanup(patcher.stop)

    @staticmethod
    def answer(query, rcode=0, mx=()):
        ident = query[:2]
        end = query.index(b"\0", 12) + 5
        answers = b""
        for preference, host in mx:
            name = b"".join(bytes([len(label)]) + label.encode() for label in host.split(".")) + b"\0"
            rdata = struct.pack("!H", preference) + name
            answers += b"\xc0\x0c" + struct.pack("!HHIH", 15, 1, 300, len(rdata)) + rdata
        header = ident + struct.pack("!HHHHH", 0x8180 | rcode, 1, len(mx), 0, 0)
        return header + query[12:end] + answers

    def test_mx_records_in_order_or_the_domain_itself(self):
        self.serve(lambda query: self.answer(query, mx=[(20, "backup.mx.test"), (10, "main.mx.test")]))
        self.assertEqual(mailserver.mx_hosts("example.test"), ["main.mx.test", "backup.mx.test"])

    def test_no_mx_means_the_domain_and_nxdomain_is_permanent(self):
        self.serve(lambda query: self.answer(query))
        self.assertEqual(mailserver.mx_hosts("example.test"), ["example.test"])

    def test_a_missing_domain_is_a_permanent_failure(self):
        self.serve(lambda query: self.answer(query, rcode=3))
        with self.assertRaises(mailserver.DeliveryError) as raised:
            mailserver.mx_hosts("nope.test")
        self.assertTrue(raised.exception.permanent)


if __name__ == "__main__":
    unittest.main()
