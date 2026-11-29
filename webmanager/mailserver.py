"""WebManager's own mail server: it sends email itself, straight to each
recipient's mail server, with no outside email provider.

Chosen under System → Settings → Email ("Built in"). Each message is signed
with DKIM (a key WebManager makes and keeps, encrypted, in its database, so
replicas sign with the same key), put in a queue on this machine, and
delivered by a background worker:

- the recipient domain's MX records are looked up (falling back to the
  domain itself) and tried in order on port 25;
- STARTTLS is used whenever offered, with certificate checks, falling back to
  unchecked TLS for servers with a self-signed certificate (as every mail
  server does);
- a temporary refusal (4xx) or a server that can't be reached is retried
  (after 5 and 15 minutes, then less and less often) for up to 2 days; a
  permanent refusal (5xx) stops at once. The Email card lists the latest
  messages and what happened to each.

The queue is a small SQLite file in this machine's data folder
(mail-queue.sqlite3), so it survives restarts, isn't replicated, and works on
replicas too (they never write the shared database).

For mail to arrive (rather than land in spam or be refused) the sender
domain needs DNS records: SPF (which addresses may send for it), DKIM (the
public key) and DMARC. The Email card shows them, checks them, and adds them
in Cloudflare when the domain's zone is in WebManager's Cloudflare account.
Many home and cloud networks block outgoing port 25; **Send me a test email**
says so when it can't get through.

Receiving mail isn't part of it: WebManager only sends.
"""

import base64
import hashlib
import json
import random
import smtplib
import socket
import sqlite3
import ssl
import threading
import time
from email.message import EmailMessage
from email.utils import format_datetime, formataddr, make_msgid
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from flask import current_app

from .db import get_db, get_setting, set_setting
from .redact import scrub

MODE_SETTING = "mail_mode"  # "smtp" (an outside server), "builtin", or unset
KEY_SETTING = "mail_dkim_key"
SELECTOR_SETTING = "mail_dkim_selector"
CHECK_SETTING = "mail_dns_check"
DEFAULT_SELECTOR = "webmanager"
SMTP_PORT = 25
CONNECT_TIMEOUT = 20
RETRY_DELAYS = (300, 900, 1800, 3600, 7200, 14400, 28800)
GIVE_UP_AFTER = 2 * 24 * 3600
KEEP_HISTORY = 200
QUEUE_FILE = "mail-queue.sqlite3"
SIGNED_HEADERS = ("from", "to", "subject", "date", "message-id", "mime-version", "content-type",
                  "content-transfer-encoding")
WORKER_SECONDS = 60


class DeliveryError(RuntimeError):
    def __init__(self, message, permanent=False):
        super().__init__(message)
        self.permanent = permanent


# ---------------------------------------------------------------------------
# Settings and the DKIM key
# ---------------------------------------------------------------------------
def _fernet() -> Fernet:
    digest = hashlib.sha256(b"webmanager-dkim:" + str(current_app.config["SECRET_KEY"]).encode()).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def mode(database) -> str:
    """"builtin", "smtp" or "" (email off). Before 2.14 there was only an
    outside server, set when smtp_host is."""
    chosen = get_setting(database, MODE_SETTING) or ""
    if chosen in ("builtin", "smtp"):
        return chosen
    return "smtp" if get_setting(database, "smtp_host") else ""


def selector(database) -> str:
    return get_setting(database, SELECTOR_SETTING) or DEFAULT_SELECTOR


def private_key(database, create=False):
    stored = get_setting(database, KEY_SETTING)
    if stored:
        try:
            return serialization.load_pem_private_key(_fernet().decrypt(stored.encode()), password=None)
        except (InvalidToken, ValueError):
            stored = None
    if not create:
        return None
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption())
    set_setting(database, KEY_SETTING, _fernet().encrypt(pem).decode())
    return key


def public_key_record(key) -> str:
    der = key.public_key().public_bytes(serialization.Encoding.DER,
                                        serialization.PublicFormat.SubjectPublicKeyInfo)
    return f"v=DKIM1; k=rsa; p={base64.b64encode(der).decode()}"


def sender_domain(database) -> str:
    return (get_setting(database, "smtp_from") or "").rsplit("@", 1)[-1].lower()


def helo_name(database) -> str:
    from .domains import dashboard_hostname

    return dashboard_hostname() or sender_domain(database) or socket.getfqdn()


# ---------------------------------------------------------------------------
# Building and signing a message
# ---------------------------------------------------------------------------
def build(database, to: str, subject: str, body: str) -> bytes:
    """The message as sent: headers, a plain-text UTF-8 body, CRLF line ends,
    signed with DKIM for the sender's domain."""
    sender = get_setting(database, "smtp_from") or ""
    message = EmailMessage()
    message["From"] = formataddr(("WebManager", sender))
    message["To"] = to
    message["Subject"] = subject
    message["Date"] = format_datetime(time_now())
    message["Message-ID"] = make_msgid(domain=sender.rsplit("@", 1)[-1])
    message.set_content(body, cte="quoted-printable")
    from email import policy

    raw = message.as_bytes(policy=policy.SMTP)
    key = private_key(database, create=True)
    return dkim_sign(raw, sender_domain(database), selector(database), key)


def time_now():
    from datetime import datetime, timezone

    return datetime.now(timezone.utc)


def _split(raw: bytes) -> tuple[list[tuple[str, bytes]], bytes]:
    """([(name, the whole field incl. folding)], body) of a CRLF message."""
    head, _, body = raw.partition(b"\r\n\r\n")
    fields = []
    for line in head.split(b"\r\n"):
        if line[:1] in (b" ", b"\t") and fields:
            name, value = fields[-1]
            fields[-1] = (name, value + b"\r\n" + line)
        elif b":" in line:
            fields.append((line.split(b":", 1)[0].decode("ascii", "replace").strip().lower(), line))
    return fields, body


def _relaxed_header(field: bytes) -> bytes:
    name, _, value = field.partition(b":")
    value = value.replace(b"\r\n", b"")
    value = b" ".join(value.replace(b"\t", b" ").split(b" "))
    while b"  " in value:
        value = value.replace(b"  ", b" ")
    return name.strip().lower() + b":" + value.strip(b" ")


def _relaxed_body(body: bytes) -> bytes:
    lines = body.split(b"\r\n")
    cleaned = []
    for line in lines:
        line = line.replace(b"\t", b" ")
        while b"  " in line:
            line = line.replace(b"  ", b" ")
        cleaned.append(line.rstrip(b" "))
    while cleaned and cleaned[-1] == b"":
        cleaned.pop()
    return b"".join(line + b"\r\n" for line in cleaned)


def dkim_sign(raw: bytes, domain: str, select: str, key, timestamp: int | None = None) -> bytes:
    """``raw`` with a DKIM-Signature (rsa-sha256, relaxed/relaxed) on top."""
    fields, body = _split(raw)
    body_hash = base64.b64encode(hashlib.sha256(_relaxed_body(body)).digest()).decode()
    present = [name for name in SIGNED_HEADERS if any(field_name == name for field_name, _ in fields)]
    signature = (f"v=1; a=rsa-sha256; c=relaxed/relaxed; d={domain}; s={select}; "
                 f"t={int(timestamp or time.time())}; h={':'.join(present)}; bh={body_hash}; b=")
    signed = b""
    # The last field of each name is the one signed (RFC 6376 5.4.2).
    remaining = {name: [field for field_name, field in fields if field_name == name] for name in present}
    for name in present:
        signed += _relaxed_header(remaining[name].pop()) + b"\r\n"
    signed += _relaxed_header(f"DKIM-Signature: {signature}".encode())
    value = key.sign(signed, padding.PKCS1v15(), hashes.SHA256())
    header = f"DKIM-Signature: {signature}{base64.b64encode(value).decode()}\r\n".encode()
    return header + raw


# ---------------------------------------------------------------------------
# Finding where to deliver
# ---------------------------------------------------------------------------
def mx_hosts(domain: str) -> list[str]:
    """The domain's mail servers, best first (its MX records; the domain
    itself when it has none). Raises DeliveryError (permanent for a domain
    that doesn't exist or says it takes no mail)."""
    from . import own_domains

    found, nxdomain, problems = None, False, []
    for server in own_domains._nameservers():
        try:
            parsed, message = own_domains._exchange(server, domain, 15, True, 5.0, own_domains.DNS_PORT)
        except own_domains.DNSLookupError as exc:
            problems.append(str(exc))
            continue
        if parsed["rcode"] == 3:
            nxdomain = True
            break
        if parsed["rcode"] != 0:
            problems.append(own_domains.RCODES.get(parsed["rcode"], str(parsed["rcode"])))
            continue
        found = []
        for section, _owner, rtype, offset, data in parsed["records"]:
            if section == "answer" and rtype == 15 and len(data) >= 3:
                preference = int.from_bytes(data[:2], "big")
                found.append((preference, own_domains._decode_name(message, offset + 2)))
        break
    if nxdomain:
        raise DeliveryError(f"The domain {domain} doesn't exist.", permanent=True)
    if found is None:
        raise DeliveryError(f"Couldn't look up the mail servers for {domain} ({'; '.join(problems)}).")
    if not found:
        return [domain]
    hosts = [host.rstrip(".") for _pref, host in sorted(found, key=lambda item: (item[0], random.random()))]
    if hosts == [""]:
        raise DeliveryError(f"{domain} says it accepts no email (a null MX record).", permanent=True)
    return hosts


def deliver(sender: str, to: str, data: bytes, helo: str, port: int | None = None) -> str:
    """Hand one message to the recipient's mail server. Returns what the
    server said; raises DeliveryError."""
    domain = to.rsplit("@", 1)[-1].lower()
    problems, permanent = [], False
    for host in mx_hosts(domain)[:5]:
        try:
            return _deliver_to(host, sender, to, data, helo, port or SMTP_PORT)
        except DeliveryError as exc:
            problems.append(f"{host}: {exc}")
            if exc.permanent:
                permanent = True
                break
    raise DeliveryError("; ".join(problems) or f"No mail server for {domain}.", permanent=permanent)


def _deliver_to(host, sender, to, data, helo, port) -> str:
    for verify in (True, False):
        try:
            client = smtplib.SMTP(host, port, local_hostname=helo, timeout=CONNECT_TIMEOUT)
        except (OSError, smtplib.SMTPException) as exc:
            reason = "timed out" if isinstance(exc, (socket.timeout, TimeoutError)) else (
                str(exc) or exc.__class__.__name__)
            raise DeliveryError(f"couldn't connect to port {port} ({reason})") from None
        try:
            with client:
                client.ehlo()
                if client.has_extn("starttls"):
                    context = ssl.create_default_context()
                    if not verify:
                        context.check_hostname = False
                        context.verify_mode = ssl.CERT_NONE
                    try:
                        client.starttls(context=context)
                    except ssl.SSLCertVerificationError:
                        if verify:
                            continue  # try again with unchecked TLS
                        raise
                    client.ehlo()
                refused = client.sendmail(sender, [to], data)
                if refused:
                    code, text = refused[to]
                    raise DeliveryError(f"refused the recipient ({code} {_text(text)})", permanent=code >= 500)
                return f"accepted by {host}"
        except smtplib.SMTPRecipientsRefused as exc:
            code, text = exc.recipients.get(to, (550, b""))
            raise DeliveryError(f"refused the recipient ({code} {_text(text)})", permanent=code >= 500) from None
        except smtplib.SMTPResponseException as exc:
            raise DeliveryError(f"said {exc.smtp_code} {_text(exc.smtp_error)}",
                                permanent=exc.smtp_code >= 500) from None
        except (smtplib.SMTPException, OSError, ssl.SSLError) as exc:
            raise DeliveryError(f"the connection failed ({exc.__class__.__name__})") from None
    raise DeliveryError("TLS failed")


def _text(value) -> str:
    if isinstance(value, bytes):
        value = value.decode("utf-8", "replace")
    return scrub(" ".join(str(value).split()), 200) or ""


# ---------------------------------------------------------------------------
# The queue (a small SQLite file on this machine)
# ---------------------------------------------------------------------------
QUEUE_SCHEMA = """
CREATE TABLE IF NOT EXISTS outbox (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    recipient TEXT NOT NULL,
    subject TEXT NOT NULL,
    data BLOB,
    status TEXT NOT NULL DEFAULT 'queued',
    attempts INTEGER NOT NULL DEFAULT 0,
    next_attempt_at REAL NOT NULL DEFAULT 0,
    last_result TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS outbox_due ON outbox(status, next_attempt_at);
"""
_queue_lock = threading.Lock()


def _queue(app=None):
    app = app or current_app
    path = Path(app.instance_path) / QUEUE_FILE
    connection = sqlite3.connect(path, timeout=10)
    connection.row_factory = sqlite3.Row
    connection.executescript(QUEUE_SCHEMA)
    return connection


def enqueue(database, to: str, subject: str, body: str) -> int:
    """Build, sign and queue one message; the worker delivers it soon."""
    data = build(database, to, subject, body)
    database.commit()  # the DKIM key, if this made it
    now = time.time()
    with _queue_lock, _queue() as queue:
        message_id = queue.execute(
            "INSERT INTO outbox (recipient, subject, data, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
            (to, subject[:200], data, now, now)).lastrowid
    worker = current_app.extensions.get("mail_worker")
    if worker is not None:
        worker.request()
    return message_id


def send_now(database, to: str, subject: str, body: str) -> str:
    """Build, sign and deliver at once (the test email), recording it in the
    outbox too. Returns what happened; raises DeliveryError."""
    data = build(database, to, subject, body)
    database.commit()
    now = time.time()
    with _queue_lock, _queue() as queue:
        message_id = queue.execute(
            "INSERT INTO outbox (recipient, subject, data, status, attempts, created_at, updated_at) "
            "VALUES (?, ?, ?, 'sending', 1, ?, ?)", (to, subject[:200], data, now, now)).lastrowid
    try:
        result = deliver(get_setting(database, "smtp_from"), to, data, helo_name(database))
    except DeliveryError as exc:
        _finish(message_id, "failed" if exc.permanent else "queued", str(exc),
                retry_at=time.time() + RETRY_DELAYS[0])
        raise
    _finish(message_id, "sent", result)
    return result


def _finish(message_id, status, result, retry_at=0, app=None):
    with _queue_lock, _queue(app) as queue:
        queue.execute(
            "UPDATE outbox SET status = ?, last_result = ?, next_attempt_at = ?, updated_at = ?, "
            "data = CASE WHEN ? IN ('sent', 'failed') THEN NULL ELSE data END WHERE id = ?",
            (status, scrub(result, 500), retry_at, time.time(), status, message_id))


def run_queue(app) -> int:
    """Deliver whatever is due. Returns how many were tried."""
    now = time.time()
    with app.app_context():
        database = get_db()
        if mode(database) != "builtin":
            return 0
        sender = get_setting(database, "smtp_from") or ""
        helo = helo_name(database)
    with _queue_lock, _queue(app) as queue:
        due = queue.execute("SELECT * FROM outbox WHERE status = 'queued' AND next_attempt_at <= ? "
                            "ORDER BY id LIMIT 50", (now,)).fetchall()
    for row in due:
        attempts = row["attempts"] + 1
        try:
            result = deliver(sender, row["recipient"], row["data"], helo)
        except DeliveryError as exc:
            expired = time.time() - row["created_at"] > GIVE_UP_AFTER
            if exc.permanent or expired:
                status, retry_at = "failed", 0
                text = str(exc) + ("" if exc.permanent else " Gave up after 2 days.")
                app.logger.warning("An email couldn't be delivered: %s", text)
            else:
                status = "queued"
                retry_at = time.time() + RETRY_DELAYS[min(attempts - 1, len(RETRY_DELAYS) - 1)]
                text = str(exc)
            with _queue_lock, _queue(app) as queue:
                queue.execute("UPDATE outbox SET attempts = ? WHERE id = ?", (attempts, row["id"]))
            _finish(row["id"], status, text, retry_at, app)
            continue
        with _queue_lock, _queue(app) as queue:
            queue.execute("UPDATE outbox SET attempts = ? WHERE id = ?", (attempts, row["id"]))
        _finish(row["id"], "sent", result, app=app)
    with _queue_lock, _queue(app) as queue:
        queue.execute("DELETE FROM outbox WHERE id NOT IN (SELECT id FROM outbox ORDER BY id DESC LIMIT ?) "
                      "AND status IN ('sent', 'failed')", (KEEP_HISTORY,))
    return len(due)


def outbox(limit: int = 20) -> list[dict]:
    with _queue_lock, _queue() as queue:
        rows = queue.execute("SELECT id, recipient, subject, status, attempts, last_result, created_at, "
                             "updated_at, next_attempt_at FROM outbox ORDER BY id DESC LIMIT ?",
                             (limit,)).fetchall()
    return [dict(row) for row in rows]


class Worker:
    """Delivers the queue every minute, and soon after request()."""

    def __init__(self, app):
        self.app = app
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread = None

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._run, name="webmanager-mail", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        self._wake.set()

    def request(self):
        self._wake.set()

    def _run(self):
        while not self._stop.is_set():
            self._wake.wait(WORKER_SECONDS)
            self._wake.clear()
            if self._stop.is_set():
                break
            try:
                run_queue(self.app)
            except Exception:  # noqa: BLE001 - the worker must keep going
                self.app.logger.exception("The mail queue couldn't be delivered")


# ---------------------------------------------------------------------------
# DNS records the sender's domain needs
# ---------------------------------------------------------------------------
def public_ipv4() -> str | None:
    """This server's public IPv4 address, as the internet sees it (asked of
    OpenDNS's resolver: myip.opendns.com)."""
    from . import own_domains

    try:
        parsed, _ = own_domains._exchange("208.67.222.222", "myip.opendns.com", own_domains.TYPE_A, True, 4.0,
                                          own_domains.DNS_PORT)
    except own_domains.DNSLookupError:
        return None
    for section, _owner, rtype, _offset, data in parsed["records"]:
        if section == "answer" and rtype == own_domains.TYPE_A and len(data) == 4:
            return socket.inet_ntop(socket.AF_INET, data)
    return None


def records(database, ip: str | None = None) -> list[dict]:
    """[{"kind", "type", "name", "value", "match"}] the sender domain needs.
    ``match`` is what to look for in an existing record of that name."""
    domain = sender_domain(database)
    key = private_key(database)  # made when the built-in server is chosen
    dkim_value = public_key_record(key) if key is not None else "v=DKIM1; k=rsa; p=(save the settings first)"
    found = _json(database, CHECK_SETTING) or {}
    ip = ip or found.get("ip")
    spf = f"v=spf1 ip4:{ip} ~all" if ip else "v=spf1 ip4:YOUR-PUBLIC-IP ~all"
    return [
        {"kind": "SPF", "type": "TXT", "name": domain, "value": spf, "match": f"ip4:{ip}" if ip else "v=spf1",
         "prefix": "v=spf1", "why": "Says this server may send email for the domain."},
        {"kind": "DKIM", "type": "TXT", "name": f"{selector(database)}._domainkey.{domain}",
         "value": dkim_value, "match": dkim_value.split("p=", 1)[1], "prefix": "v=DKIM1",
         "why": "The public half of the key every message is signed with."},
        {"kind": "DMARC", "type": "TXT", "name": f"_dmarc.{domain}", "value": "v=DMARC1; p=none",
         "match": "v=DMARC1", "prefix": "v=DMARC1",
         "why": "Tells mail servers the domain uses SPF and DKIM (Gmail and Yahoo require one)."},
    ]


def _json(database, key):
    raw = get_setting(database, key)
    try:
        return json.loads(raw) if raw else None
    except ValueError:
        return None


def check(database, lookup=None) -> dict:
    """Look the records up (the domain's own nameservers first) and save
    what was found: {"ip", "at", "records": {kind: "ok"|"missing"|"different"}}."""
    from . import own_domains

    lookup = lookup or own_domains.txt_records
    ip = public_ipv4()
    results = {}
    for record in records(database, ip):
        try:
            values = [value.replace('" "', "").strip('"') for value in lookup(record["name"])]
        except own_domains.DNSLookupError:
            results[record["kind"]] = "unknown"
            continue
        relevant = [value for value in values if value.startswith(record["prefix"])]
        if any(record["match"] in value.replace(" ", "") or record["match"] in value for value in relevant):
            results[record["kind"]] = "ok"
        elif relevant:
            results[record["kind"]] = "different"
        else:
            results[record["kind"]] = "missing"
    outcome = {"ip": ip, "at": time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime()), "records": results,
               "ptr": _reverse(ip) if ip else None}
    set_setting(database, CHECK_SETTING, json.dumps(outcome))
    return outcome


def _reverse(ip: str) -> str | None:
    try:
        return socket.gethostbyaddr(ip)[0]
    except (OSError, UnicodeError):
        return None


def add_in_cloudflare(database) -> list[tuple[str, str]]:
    """Add the missing records in Cloudflare when the sender domain's zone
    is in WebManager's Cloudflare account. Never changes a record it didn't
    add, except an SPF it is told about. Returns [(level, message)]."""
    from . import cloudflare

    if not cloudflare.enabled(database):
        return [("error", "Cloudflare isn't set up (System → Settings → Cloudflare).")]
    api = cloudflare.client(database)
    domain = sender_domain(database)
    try:
        found = api.pages("/zones", {"account.id": cloudflare.settings(database)["account_id"]}, per_page=50)
        zones = {cloudflare._name(zone.get("name")): str(zone.get("id")) for zone in found if zone.get("name")}
        zone_id, zone_name = cloudflare.zone_of(zones, domain)
        if not zone_id:
            return [("error", f"The Cloudflare API token can't see a zone for {domain}. Add the records at its "
                              "DNS provider instead.")]
        existing = api.pages(f"/zones/{zone_id}/dns_records", {"type": "TXT"}, per_page=1000, max_pages=20)
    except cloudflare.CloudflareError as exc:
        return [("error", str(exc))]
    ip = (_json(database, CHECK_SETTING) or {}).get("ip") or public_ipv4()
    results = []
    for record in records(database, ip):
        same_name = [item for item in existing if cloudflare._name(item.get("name")) == record["name"].lower()
                     and str(item.get("content", "")).strip('"').startswith(record["prefix"])]
        if any(record["match"] in str(item.get("content", "")) for item in same_name):
            results.append(("ok", f"{record['kind']}: already there."))
            continue
        if record["kind"] == "SPF" and not ip:
            results.append(("warning", "SPF: this server's public address couldn't be found; add it by hand."))
            continue
        if same_name:
            results.append(("warning", f"{record['kind']}: {record['name']} already has a different record. "
                                       f"Change it to {record['value']} (for SPF, add ip4:{ip} to it)."))
            continue
        try:
            api.call("POST", f"/zones/{zone_id}/dns_records", json={
                "type": "TXT", "name": record["name"], "content": record["value"], "ttl": 1,
                "comment": "Managed by WebManager (email)"})
        except cloudflare.CloudflareError as exc:
            results.append(("error", f"{record['kind']}: {exc}"))
            continue
        results.append(("ok", f"{record['kind']}: added in zone {zone_name}."))
    return results
