"""Domains people add to their own account.

A domain row with ``owner_user_id`` set belongs to that account: only its
owner and super admins see it or put sites on it, and only once it is proved
with a DNS TXT record (``_webmanager-verify.<domain>`` holding
``webmanager-verify=<token>``). Domains without an owner are shared (added by
a super admin under System → Domains), as every domain was before 2.1.0.

Whether someone may add domains, and how many, comes from their plan
(``can_add_domains``, ``max_domains``), unless their own custom limits
override it. 0 means unlimited, as for every other limit.

When a domain goes (its owner removes it, a super admin removes it, or the
account is deleted) the sites on it move to the default shared domain under
their own name, or are stopped when that isn't possible.
"""

import random
import secrets
import socket
import struct
from pathlib import Path

from flask import current_app

from .domains import (
    blocked_domain_names,
    dashboard_hostname,
    dashboard_hostnames,
    default_domain,
    domain_is_blocked,
    domain_is_dashboard,
    hostname_owner,
    normalize_domain,
    site_hostnames,
)

RECORD_PREFIX = "_webmanager-verify"
UNVERIFIED_DAYS = 7
VALUE_PREFIX = "webmanager-verify="


class DNSLookupError(RuntimeError):
    pass


# ---------------------------------------------------------------------------
# Limits
# ---------------------------------------------------------------------------
def allowance(database, user) -> dict:
    """{"allowed", "limit" (None = unlimited), "used", "full", "custom"} for a
    person. Super admins may always add domains."""
    from .plans import plan_for

    used = database.execute(
        "SELECT COUNT(*) FROM domains WHERE owner_user_id = ?", (user["id"],)
    ).fetchone()[0]
    if user["is_admin"]:
        return {"allowed": True, "limit": None, "used": used, "full": False, "custom": False}
    row = database.execute(
        "SELECT can_add_domains, max_domains FROM users WHERE id = ?", (user["id"],)
    ).fetchone()
    plan = plan_for(database, user)
    custom = row is not None and (row["can_add_domains"] is not None or row["max_domains"] is not None)
    allowed = row["can_add_domains"] if row is not None and row["can_add_domains"] is not None else (
        plan["can_add_domains"] if plan is not None else 0)
    limit = row["max_domains"] if row is not None and row["max_domains"] is not None else (
        plan["max_domains"] if plan is not None else 0)
    limit = limit or None
    return {
        "allowed": bool(allowed),
        "limit": limit,
        "used": used,
        "full": limit is not None and used >= limit,
        "custom": custom,
    }


# ---------------------------------------------------------------------------
# Adding
# ---------------------------------------------------------------------------
def _overlaps(a: str, b: str) -> bool:
    return a == b or a.endswith(f".{b}") or b.endswith(f".{a}")


def prune_unverified(database, days: int = UNVERIFIED_DAYS) -> list[str]:
    """Delete own domains still unverified after ``days`` days, so a claim
    nobody proves doesn't block the name for everyone else. Never one that a
    site or alias uses. Returns the names removed; the caller commits."""
    rows = database.execute(
        """
        SELECT id, name FROM domains
        WHERE owner_user_id IS NOT NULL AND (verified_at IS NULL OR verified_at = '')
          AND created_at <= datetime('now', ?)
          AND NOT EXISTS (SELECT 1 FROM sites WHERE sites.domain_id = domains.id)
          AND NOT EXISTS (SELECT 1 FROM site_domain_aliases AS a WHERE a.domain_id = domains.id)
        """,
        (f"-{int(days)} days",),
    ).fetchall()
    for row in rows:
        database.execute("DELETE FROM domains WHERE id = ?", (row["id"],))
    return [row["name"] for row in rows]


def verify_deadline(domain) -> str | None:
    """When an unverified own domain is removed (UTC, "YYYY-MM-DD HH:MM"), or
    None once it's verified."""
    from datetime import datetime, timedelta

    if domain["verified_at"] or not domain["created_at"]:
        return None
    try:
        created = datetime.strptime(str(domain["created_at"])[:19], "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None
    return (created + timedelta(days=UNVERIFIED_DAYS)).strftime("%Y-%m-%d %H:%M")


def check_new_domain(database, raw: str, user) -> str:
    """The normalised name if this person may add it, else ValueError with
    the reason in plain words."""
    name = normalize_domain(raw)
    prune_unverified(database)
    if database.execute("SELECT 1 FROM domains WHERE name = ?", (name,)).fetchone():
        raise ValueError(f"{name} has already been added.")
    if domain_is_blocked(name, blocked_domain_names(database)):
        raise ValueError(f"{name} is blocked by an administrator.")
    dashboards = set(dashboard_hostnames(database)) | {dashboard_hostname()}
    if any(host and _overlaps(name, host) for host in dashboards):
        raise ValueError(f"{name} is (or contains) the address of this WebManager dashboard.")
    shared = [row["name"] for row in database.execute(
        "SELECT name FROM domains WHERE owner_user_id IS NULL").fetchall()]
    base = (current_app.config.get("SITE_BASE_DOMAIN") or "").lower().rstrip(".")
    if base:
        shared.append(base)
    for other in shared:
        if _overlaps(name, other):
            raise ValueError(f"{name} overlaps {other}, a domain everyone shares here.")
    for row in database.execute(
        "SELECT name FROM domains WHERE owner_user_id IS NOT NULL AND owner_user_id != ?", (user["id"],)
    ).fetchall():
        if _overlaps(name, row["name"]):
            raise ValueError(f"{name} overlaps a domain someone else has already added.")
    return name


def add(database, user, raw: str) -> int:
    """Add a domain to this person's account (not usable until verified).
    Raises ValueError."""
    limits = allowance(database, user)
    if not limits["allowed"]:
        raise ValueError("Your plan doesn't include adding your own domains. Ask an administrator.")
    if limits["full"]:
        raise ValueError(f"You've reached your limit of {limits['limit']} own domain"
                         f"{'' if limits['limit'] == 1 else 's'}. Remove one or ask an administrator.")
    name = check_new_domain(database, raw, user)
    return database.execute(
        "INSERT INTO domains (name, is_default, owner_user_id, verify_token) VALUES (?, 0, ?, ?)",
        (name, user["id"], secrets.token_hex(16)),
    ).lastrowid


def record(domain) -> dict:
    """The TXT record that proves a domain: {"name", "value"}."""
    return {"name": f"{RECORD_PREFIX}.{domain['name']}", "value": f"{VALUE_PREFIX}{domain['verify_token']}"}


def verify(database, domain, lookup=None) -> tuple[bool, str]:
    """Look up the TXT record and mark the domain verified if it's there."""
    if domain["verified_at"]:
        return True, f"{domain['name']} is already verified."
    expected = record(domain)
    lookup = lookup or txt_records
    try:
        found = [_clean(value) for value in lookup(expected["name"])]
    except DNSLookupError as exc:
        return False, f"The DNS lookup didn't work ({exc}). Try again in a minute."
    if expected["value"] in found:
        database.execute("UPDATE domains SET verified_at = CURRENT_TIMESTAMP WHERE id = ?", (domain["id"],))
        return True, f"{domain['name']} is verified. You can put sites on it now."
    if found:
        return False, (f"Found a TXT record at {expected['name']}, but not the right value. "
                       f"It must be exactly {expected['value']}.")
    # A common slip: typing the whole name where the provider adds the domain
    # itself, which makes _webmanager-verify.example.com.example.com.
    doubled = f"{expected['name']}.{domain['name']}"
    try:
        if expected["value"] in [_clean(value) for value in lookup(doubled)]:
            return False, (f"The record is at {doubled}: your DNS provider added the domain to the name "
                           f"again. Change the record's name to just _webmanager-verify.")
    except DNSLookupError:
        pass
    return False, (f"No TXT record at {expected['name']} yet. Add it at your DNS provider; it can take "
                   "a few minutes (sometimes an hour) to show up.")


def _clean(value: str) -> str:
    """A TXT value as the person meant it: quotes pasted along are ignored."""
    return str(value).strip().strip('"').strip()


# ---------------------------------------------------------------------------
# Who may see and use a domain
# ---------------------------------------------------------------------------
def usable_by(domain, user) -> bool:
    """Shared domains: everyone. Own domains: their owner and super admins,
    once verified."""
    if domain["owner_user_id"] is None:
        return True
    if not domain["verified_at"] or user is None:
        return False
    return bool(user["is_admin"]) or domain["owner_user_id"] == user["id"]


# ---------------------------------------------------------------------------
# Removing
# ---------------------------------------------------------------------------
def affected_sites(database, domain_id: int):
    """Sites and apps on this domain (as their address or an extra one)."""
    return database.execute(
        """
        SELECT DISTINCT sites.* FROM sites
        LEFT JOIN site_domain_aliases AS aliases ON aliases.site_id = sites.id
        WHERE sites.domain_id = ? OR aliases.domain_id = ?
        ORDER BY sites.name COLLATE NOCASE
        """,
        (domain_id, domain_id),
    ).fetchall()


def _rebuild_static_config(database, site_id: int):
    from .nginx import build_site_config

    site = database.execute("SELECT * FROM sites WHERE id = ?", (site_id,)).fetchone()
    if site["kind"] == "app":
        return  # app configs are generated fresh on every write
    hostnames = site_hostnames(database, site)
    config = build_site_config(
        site["name"], Path(site["document_root"]), site["index_file"], site["port"],
        bool(site["spa_fallback"]), hostnames,
        current_app.config["SITE_GATEWAY_PORT"] if hostnames else None,
    )
    database.execute("UPDATE sites SET nginx_config = ? WHERE id = ?", (config, site_id))


def release(database, domain_id: int, runtime=None) -> list[dict]:
    """Take every site off this domain and delete it. Sites whose address was
    on it move to the default shared domain (same name), or are stopped when
    there is none or that address is taken. Returns [{"site", "outcome",
    "address"}]. Commits."""
    domain = database.execute("SELECT * FROM domains WHERE id = ?", (domain_id,)).fetchone()
    if domain is None:
        return []
    fallback = default_domain(database)
    if fallback is not None and (fallback["id"] == domain_id or fallback["owner_user_id"] is not None):
        fallback = None
    outcomes, restart, stop = [], [], []
    sites = affected_sites(database, domain_id)
    database.execute("DELETE FROM site_domain_aliases WHERE domain_id = ?", (domain_id,))
    for site in sites:
        if site["domain_id"] != domain_id:
            # Only an extra address was on it: the site keeps its main one.
            outcomes.append({"site": site, "outcome": "kept", "address": None})
            _rebuild_static_config(database, site["id"])
            if site["status"] == "running":
                restart.append(site)
            continue
        address = f"{site['slug']}.{fallback['name']}" if fallback else None
        if address and (domain_is_dashboard(database, address) or hostname_owner(database, address, site["id"])):
            address = None
        if address:
            database.execute("UPDATE sites SET domain_id = ?, use_domain_root = 0 WHERE id = ?",
                             (fallback["id"], site["id"]))
            outcomes.append({"site": site, "outcome": "moved", "address": address})
            if site["status"] == "running":
                restart.append(site)
        else:
            database.execute("UPDATE sites SET domain_id = NULL, use_domain_root = 0 WHERE id = ?", (site["id"],))
            outcomes.append({"site": site, "outcome": "stopped", "address": None})
            if site["status"] in ("running", "starting", "building"):
                stop.append(site)
        _rebuild_static_config(database, site["id"])
    database.execute("DELETE FROM domains WHERE id = ?", (domain_id,))
    database.commit()
    if runtime is not None:
        for site in stop:
            try:
                runtime.stop_site(site["id"])
            except Exception as exc:  # noqa: BLE001 - keep going; the site's page shows it
                current_app.logger.warning("Could not stop %s after its domain went: %s", site["name"], exc)
        for site in restart:
            try:
                if site["kind"] == "app":
                    runtime.start_app_async(site["id"], force=True)
                else:
                    runtime.restart_site(site["id"])
            except Exception as exc:  # noqa: BLE001
                current_app.logger.warning("Could not restart %s on its new address: %s", site["name"], exc)
        if not stop and not restart:
            try:
                if runtime.nginx_binary:
                    runtime.apply_nginx_configs()
                else:
                    runtime.sync_nginx_configs()
            except Exception as exc:  # noqa: BLE001
                current_app.logger.warning("Web server not refreshed after removing a domain: %s", exc)
    return outcomes


def release_account(database, user_id: int, runtime=None) -> list[dict]:
    """Remove every domain an account owns (before the account goes)."""
    outcomes = []
    for row in database.execute("SELECT id FROM domains WHERE owner_user_id = ?", (user_id,)).fetchall():
        outcomes.extend(release(database, row["id"], runtime))
    return outcomes


def removal_warning(database, domain_id: int) -> str:
    """What removing this domain does, for the confirm dialog."""
    sites = affected_sites(database, domain_id)
    if not sites:
        return "Nothing uses it."
    fallback = default_domain(database)
    names = ", ".join(site["name"] for site in sites)
    if fallback is not None and fallback["owner_user_id"] is None:
        return (f"These use it: {names}. They move to {fallback['name']} under their own name "
                "(or are stopped if that address is taken).")
    return f"These use it and will be stopped: {names}."


def summary_outcomes(outcomes) -> str:
    parts = []
    for item in outcomes:
        if item["outcome"] == "moved":
            parts.append(f"{item['site']['name']} moved to {item['address']}")
        elif item["outcome"] == "stopped":
            parts.append(f"{item['site']['name']} was stopped (it has no address now)")
    return "; ".join(parts)


# ---------------------------------------------------------------------------
# DNS: a small TXT lookup through this server's own resolver
# ---------------------------------------------------------------------------
def _nameservers() -> list[str]:
    servers = []
    try:
        for line in Path("/etc/resolv.conf").read_text(encoding="utf-8").splitlines():
            parts = line.split()
            if len(parts) >= 2 and parts[0] == "nameserver":
                servers.append(parts[1])
    except OSError:
        pass
    return servers or ["1.1.1.1", "8.8.8.8"]


def _query(name: str) -> tuple[int, bytes]:
    ident = random.randrange(65536)
    header = struct.pack("!HHHHHH", ident, 0x0100, 1, 0, 0, 0)
    qname = b"".join(bytes([len(label)]) + label.encode("ascii") for label in name.split(".")) + b"\0"
    return ident, header + qname + struct.pack("!HH", 16, 1)


def _read_name(message: bytes, offset: int) -> int:
    """Skip a (possibly compressed) name; return the offset after it."""
    while True:
        length = message[offset]
        if length & 0xC0 == 0xC0:
            return offset + 2
        if length == 0:
            return offset + 1
        offset += 1 + length


def _parse(message: bytes, ident: int) -> tuple[bool, list[str]]:
    """(truncated, TXT strings)."""
    if len(message) < 12:
        raise DNSLookupError("short answer")
    got, flags, qdcount, ancount, _ns, _ar = struct.unpack("!HHHHHH", message[:12])
    if got != ident:
        raise DNSLookupError("mismatched answer")
    if flags & 0x0200:
        return True, []
    rcode = flags & 0x000F
    if rcode == 3:  # no such name
        return False, []
    if rcode != 0:
        raise DNSLookupError(f"resolver answered with error {rcode}")
    offset = 12
    for _ in range(qdcount):
        offset = _read_name(message, offset) + 4
    found = []
    for _ in range(ancount):
        offset = _read_name(message, offset)
        rtype, _rclass, _ttl, length = struct.unpack("!HHIH", message[offset:offset + 10])
        offset += 10
        data = message[offset:offset + length]
        offset += length
        if rtype != 16:
            continue
        parts, position = [], 0
        while position < len(data):
            size = data[position]
            parts.append(data[position + 1:position + 1 + size].decode("utf-8", "replace"))
            position += 1 + size
        found.append("".join(parts))
    return False, found


def txt_records(name: str, timeout: float = 4.0, port: int = 53) -> list[str]:
    """TXT values at a name, from this server's resolvers. Raises
    DNSLookupError when no resolver answers."""
    name = name.rstrip(".")
    try:
        name.encode("ascii")
    except UnicodeEncodeError:
        raise DNSLookupError("not an ASCII name") from None
    last_error = "no resolver answered"
    for server in _nameservers():
        family = socket.AF_INET6 if ":" in server else socket.AF_INET
        ident, query = _query(name)
        try:
            with socket.socket(family, socket.SOCK_DGRAM) as udp:
                udp.settimeout(timeout)
                udp.sendto(query, (server, port))
                answer, _ = udp.recvfrom(4096)
            truncated, found = _parse(answer, ident)
            if not truncated:
                return found
            with socket.create_connection((server, port), timeout=timeout) as tcp:
                tcp.sendall(struct.pack("!H", len(query)) + query)
                size = struct.unpack("!H", _recv_exact(tcp, 2))[0]
                _truncated, found = _parse(_recv_exact(tcp, size), ident)
                return found
        except (OSError, struct.error, IndexError, DNSLookupError) as exc:
            last_error = str(exc) or exc.__class__.__name__
    raise DNSLookupError(last_error)


def _recv_exact(connection, size: int) -> bytes:
    data = b""
    while len(data) < size:
        chunk = connection.recv(size - len(data))
        if not chunk:
            raise DNSLookupError("connection closed")
        data += chunk
    return data

