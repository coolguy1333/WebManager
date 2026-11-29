"""Tell people when something needs them: a site stopped answering, an update
failed, a backup couldn't be made. Each message carries the facts (which site,
what went wrong, since when) so the reader doesn't have to open WebManager.

The server's webhook, set on the System page, gets everything. Each person
can also set their own webhook on Your account and gets the messages about
their own sites, apps and sources there (a site's owner; a source's owner).
A person's webhook must be a public address: the server never posts to its
own network for someone who isn't a super admin.

Each address gets the message in the shape its service expects (chosen by the
address):

- Discord: an embed (title, description, colour by level, the details as
  fields, time, a footer naming the server, its role and WebManager's
  version, and a link).
- Slack: blocks (header, the details as fields, a context line, a link) with
  a plain-text fallback.
- ntfy (host contains "ntfy"): a plain-text body with Title, Priority, Tags
  and Click headers.
- Anything else: JSON with ``title``, ``text``, ``level``, ``server`` and
  ``content`` as before, plus ``event``, ``time``, ``role``, ``version``,
  ``details`` (an object) and ``link``.

Every value is scrubbed (redact.scrub): no credentials, secret values or
terminal codes, and long errors are cut.
"""

import http.client
import ipaddress
import json
import re
import socket
import threading
import time
import urllib.error
import urllib.request
from email.header import Header
from urllib.parse import urlsplit

from . import peer_http
from .db import get_db, get_setting
from .redact import scrub

SETTING = "notify_webhook_url"
PUBLIC_URL_SETTING = "notify_public_url"
TIMEOUT_SECONDS = 8
ICONS = {"error": "🔴", "warning": "🟠", "ok": "🟢", "info": "🔵"}
LEVELS = set(ICONS)
COLOURS = {"error": 0xD93025, "warning": 0xF29900, "ok": 0x1E8E3E, "info": 0x1A73E8}
NTFY_PRIORITY = {"error": "high", "warning": "default", "ok": "default", "info": "low"}
NTFY_TAGS = {"error": "rotating_light", "warning": "warning", "ok": "white_check_mark", "info": "information_source"}
EVENT_RE = re.compile(r"^[a-z][a-z0-9_]{1,40}$")
VALUE_LIMIT = 500
# Discord's limits for an embed.
DISCORD_TITLE, DISCORD_DESCRIPTION, DISCORD_FIELDS = 256, 4096, 25
DISCORD_FIELD_NAME, DISCORD_FIELD_VALUE, DISCORD_FOOTER, DISCORD_TOTAL = 256, 1024, 2048, 6000


def validate_url(value: str) -> str:
    """A cleaned-up webhook (or WebManager) address, or ValueError with what's wrong."""
    url = (value or "").strip()
    if not url:
        return ""
    parts = urlsplit(url)
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        raise ValueError("Enter an address that starts with https:// (or http://).")
    if parts.username or parts.password:
        raise ValueError("Put any token in the address's path, not before an @.")
    if len(url) > 1000:
        raise ValueError("That address is too long.")
    return url


def check_public(url: str) -> str:
    """Refuse a webhook address that points at this server or a private
    network (for people who aren't super admins). Returns one checked public
    IP address to connect to. Raises ValueError."""
    host = (urlsplit(url).hostname or "").strip("[]").lower()
    if not host or host == "localhost" or host.endswith(".localhost"):
        raise ValueError("Use a public webhook address, not this server.")
    try:
        addresses = [info[4][0] for info in socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)]
    except (socket.gaierror, UnicodeError, OSError):
        raise ValueError("That webhook's host name could not be found.") from None
    if not addresses:
        raise ValueError("That webhook's host name could not be found.")
    for address in addresses:
        ip = ipaddress.ip_address(address.split("%", 1)[0])
        if ip.version == 6 and ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        if not ip.is_global:
            raise ValueError("That webhook address is on a private network. Use a public address "
                             "(like a Discord, Slack or ntfy.sh webhook).")
    return addresses[0].split("%", 1)[0]


class _PinnedHTTPConnection(http.client.HTTPConnection):
    """Connects to an address checked beforehand, so a name whose DNS answer
    changes between the check and the connection (DNS rebinding) can't send
    the request into this server's own network."""

    pinned_ip = None

    def connect(self):
        self.sock = socket.create_connection((self.pinned_ip, self.port), self.timeout)


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    pinned_ip = None

    def connect(self):
        sock = socket.create_connection((self.pinned_ip, self.port), self.timeout)
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)


def _pinned_opener(ip: str):
    def connection(cls):
        def make(host, **kwargs):
            conn = cls(host, **kwargs)
            conn.pinned_ip = ip
            return conn
        return make

    class HTTPHandler(urllib.request.HTTPHandler):
        def http_open(self, req):
            return self.do_open(connection(_PinnedHTTPConnection), req)

    class HTTPSHandler(urllib.request.HTTPSHandler):
        def https_open(self, req):
            return self.do_open(connection(_PinnedHTTPSConnection), req, context=self._context)

    return urllib.request.build_opener(
        peer_http._NoRedirect, urllib.request.ProxyHandler({}), HTTPHandler, HTTPSHandler,
    )


def user_url(database, user_id) -> str:
    row = database.execute("SELECT notify_webhook_url, is_active FROM users WHERE id = ?", (user_id,)).fetchone()
    return (row["notify_webhook_url"] or "") if row is not None and row["is_active"] else ""


def save_user_url(database, user, value: str) -> str:
    """Store someone's own webhook (blank turns it off). Raises ValueError."""
    url = validate_url(value)
    if url and not user["is_admin"]:
        check_public(url)
    database.execute("UPDATE users SET notify_webhook_url = ? WHERE id = ?", (url or None, user["id"]))
    return url


def link_to(database, path: str) -> str | None:
    """A full link into WebManager from its public address (System page),
    or None when that isn't set."""
    base = (get_setting(database, PUBLIC_URL_SETTING, "") or "").rstrip("/")
    return f"{base}{path}" if base else None


def clean_details(details) -> list[tuple[str, str]]:
    """Ordered (label, value) pairs with every value scrubbed and cut; empty
    values are left out."""
    cleaned = []
    for label, value in details or ():
        if value is None or value == "":
            continue
        text = scrub(value, VALUE_LIMIT)
        cleaned.append((scrub(label, 100) or "-", text))
    return cleaned


def _normalize(args, kwargs) -> dict:
    """(event, title, text, level, details, link), accepting the old
    (title, text, level) call too."""
    names = ("event", "title", "text", "level", "details", "link")
    new = "event" in kwargs or len(args) >= 4 or (
        len(args) == 3 and EVENT_RE.fullmatch(str(args[0])) and args[2] not in LEVELS
    )
    if not new:
        old = dict(zip(("title", "text", "level"), args))
        old.update(kwargs)
        return {"event": "message", "title": old.get("title", ""), "text": old.get("text", ""),
                "level": old.get("level", "info"), "details": old.get("details"), "link": old.get("link")}
    values = dict(zip(names, args))
    values.update(kwargs)
    values.setdefault("level", "info")
    values.setdefault("text", "")
    return {name: values.get(name) for name in names}


def _context(app=None) -> dict:
    from . import version

    role = "primary"
    if app is not None:
        from .replication import server_role

        try:
            role = server_role(app)["role"]
        except Exception:  # noqa: BLE001 - never stop a message over this
            pass
    return {"server": socket.gethostname(), "role": role, "version": version.VERSION}


def _iso(moment: float | None = None) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(moment if moment is not None else time.time()))


def build_request(url: str, message: dict, context: dict) -> tuple[bytes, dict]:
    """The body and headers for this webhook address."""
    host = (urlsplit(url).hostname or "").lower()
    title = scrub(message["title"], 250) or "WebManager"
    text = scrub(message.get("text") or "", 3500) or ""
    level = message.get("level") if message.get("level") in LEVELS else "info"
    details = clean_details(message.get("details"))
    link = message.get("link") or None
    footer = f"{context['server']} · {context['role']} · WebManager {context['version']}"
    when = message.get("time") or _iso()
    line = f"{ICONS[level]} **{title}** ({context['server']})\n{text}".strip()
    json_headers = {"Content-Type": "application/json", "User-Agent": "WebManager"}

    if host.endswith("discord.com") or host.endswith("discordapp.com"):
        return json.dumps({"embeds": [_discord_embed(title, text, level, details, link, footer, when)]}).encode(), \
            json_headers
    if host.endswith("slack.com"):
        return json.dumps(_slack(title, text, level, details, link, footer, line)).encode(), json_headers
    if "ntfy" in host:
        body = "\n".join(filter(None, [text, "\n".join(f"{label}: {value}" for label, value in details)]))
        headers = {
            "Content-Type": "text/plain; charset=utf-8", "User-Agent": "WebManager",
            "Title": _header_value(title), "Priority": NTFY_PRIORITY[level], "Tags": NTFY_TAGS[level],
        }
        if link:
            headers["Click"] = link
        return (body or title).encode("utf-8"), headers
    payload = {
        "title": title, "text": text, "level": level, "server": context["server"], "content": line[:1900],
        "event": message.get("event") or "message", "time": when, "role": context["role"],
        "version": context["version"], "details": dict(details), "link": link,
    }
    return json.dumps(payload).encode(), json_headers


def _header_value(text: str) -> str:
    """A header value urllib can send: as is when it's Latin-1, else RFC 2047
    (which ntfy reads)."""
    try:
        text.encode("latin-1")
        return text
    except UnicodeEncodeError:
        return Header(text, "utf-8").encode()


def _discord_embed(title, text, level, details, link, footer, when) -> dict:
    embed = {
        "title": title[:DISCORD_TITLE],
        "description": text[:DISCORD_DESCRIPTION],
        "color": COLOURS[level],
        "timestamp": when,
        "footer": {"text": footer[:DISCORD_FOOTER]},
        "fields": [
            {"name": label[:DISCORD_FIELD_NAME], "value": value[:DISCORD_FIELD_VALUE], "inline": True}
            for label, value in details[:DISCORD_FIELDS]
        ],
    }
    if link:
        embed["url"] = link

    def total():
        return (len(embed["title"]) + len(embed["description"]) + len(embed["footer"]["text"])
                + sum(len(field["name"]) + len(field["value"]) for field in embed["fields"]))

    while total() > DISCORD_TOTAL and embed["fields"]:
        embed["fields"].pop()
    if total() > DISCORD_TOTAL:
        embed["description"] = embed["description"][: max(0, len(embed["description"]) - (total() - DISCORD_TOTAL))]
    if not embed["fields"]:
        del embed["fields"]
    return embed


def _slack(title, text, level, details, link, footer, line) -> dict:
    blocks = [{"type": "header", "text": {"type": "plain_text", "text": f"{ICONS[level]} {title}"[:150]}}]
    if text:
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": text[:3000]}})
    for start in range(0, min(len(details), 40), 10):
        blocks.append({"type": "section", "fields": [
            {"type": "mrkdwn", "text": f"*{label}*\n{value}"[:2000]} for label, value in details[start:start + 10]
        ]})
    blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text": footer[:300]}]})
    if link:
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": f"<{link}|Open in WebManager>"}})
    fallback = line.replace("**", "*")
    if details:
        fallback += "\n" + "\n".join(f"{label}: {value}" for label, value in details)
    return {"text": fallback[:3000], "blocks": blocks}


def deliver(url: str, *args, app=None, pinned_ip: str | None = None, **kwargs) -> tuple[bool, str]:
    """Send one message now: deliver(url, event, title, text, level, details,
    link), or the old deliver(url, title, text, level). With ``pinned_ip``
    (from check_public) it connects to exactly that address. Returns
    (delivered, what happened)."""
    message = _normalize(args, kwargs)
    body, headers = build_request(url, message, _context(app))
    request = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        # Redirects are not followed: the address is used exactly as entered.
        opened = (_pinned_opener(pinned_ip).open(request, timeout=TIMEOUT_SECONDS) if pinned_ip
                  else peer_http.open_peer(request, timeout=TIMEOUT_SECONDS))
        with opened as response:
            return True, f"Delivered (HTTP {response.status})."
    except urllib.error.HTTPError as exc:
        return False, f"The webhook answered HTTP {exc.code}. Check that the address is complete and still valid."
    except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError) as exc:
        message_text, _hint = peer_http.explain_failure(exc, TIMEOUT_SECONDS)
        reasons = {
            "Connection refused": "nothing is listening at that address and port",
            "Timed out": f"it didn't answer within {TIMEOUT_SECONDS} seconds",
            "Name not found": "that hostname could not be found",
        }
        reason = reasons.get(message_text, message_text)
        return False, f"Could not reach the webhook: {reason}. Check the address, and that this server can reach it."


def sample_site_down(database) -> dict:
    """The "Send a test" message: a site_down with made-up facts, marked TEST."""
    return {
        "event": "site_down",
        "title": "TEST: example-shop is down",
        "text": "This is a test message from WebManager with made-up details. Real ones look like this.",
        "level": "error",
        "details": [
            ("Site", "example-shop (TEST)"), ("Address", "shop.example.com"), ("Kind", "app"),
            ("Problem", "HTTP 502"), ("Down since", _iso()), ("Failed checks", "3"),
            ("Container", "exited"), ("Exit code", "137"), ("Out of memory", "yes"), ("Restarts", "4"),
            ("Memory limit", "256 MB"), ("Last error", "Killed: out of memory"),
            ("Restart started", "yes"), ("Deployed commit", "0123456789ab"),
        ],
        "link": link_to(database, "/"),
    }


class Notifier:
    def __init__(self, app):
        self.app = app

    def url(self) -> str:
        try:
            with self.app.app_context():
                return get_setting(get_db(), SETTING, "") or ""
        except Exception:  # noqa: BLE001
            return ""

    def link(self, path: str) -> str | None:
        try:
            with self.app.app_context():
                return link_to(get_db(), path)
        except Exception:  # noqa: BLE001
            return None

    def send(self, *args, owners=(), admin: bool = True, **kwargs):
        """Queue a message; returns at once. send(event, title, text, level,
        details=None, link=None), or the old send(title, text, level). It goes
        to the server's webhook (unless ``admin`` is False) and to the own
        webhook of each person in ``owners`` (once per address)."""
        message = _normalize(args, kwargs)
        targets = []
        server_url = self.url() if admin else ""
        if server_url:
            targets.append((server_url, False))
        if owners:
            try:
                with self.app.app_context():
                    database = get_db()
                    for user_id in dict.fromkeys(owner for owner in owners if owner):
                        url = user_url(database, user_id)
                        if url and url not in (target for target, _ in targets):
                            row = database.execute("SELECT is_admin FROM users WHERE id = ?", (user_id,)).fetchone()
                            targets.append((url, not (row and row["is_admin"])))
            except Exception:  # noqa: BLE001 - never stop the server's own message
                self.app.logger.exception("Could not look up people's webhooks")
        if not targets:
            return

        def worker():
            for url, must_be_public in targets:
                pinned = None
                if must_be_public:
                    try:
                        # Again, and connect to exactly the address checked:
                        # its DNS may point somewhere else now.
                        pinned = check_public(url)
                    except ValueError as exc:
                        self.app.logger.warning("Notification %r not sent to a person's webhook: %s",
                                                message["title"], exc)
                        continue
                delivered, outcome = deliver(url, app=self.app, pinned_ip=pinned, **message)
                if not delivered:
                    self.app.logger.warning("Notification %r was not delivered: %s", message["title"], outcome)

        threading.Thread(target=worker, name="webmanager-notify", daemon=True).start()
