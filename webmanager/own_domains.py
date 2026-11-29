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
    """Look up the TXT record and mark the domain verified if it's there.
    The outcome of a failed check is saved on the domain (verify_error) so its
    page can show exactly what the DNS said."""
    if domain["verified_at"]:
        return True, f"{domain['name']} is already verified."
    ok, message = _check(domain, lookup or txt_records)
    if ok:
        database.execute("UPDATE domains SET verified_at = CURRENT_TIMESTAMP, verify_error = NULL, "
                         "verify_checked_at = CURRENT_TIMESTAMP WHERE id = ?", (domain["id"],))
    else:
        database.execute("UPDATE domains SET verify_error = ?, verify_checked_at = CURRENT_TIMESTAMP WHERE id = ?",
                         (message, domain["id"]))
    return ok, message


def _check(domain, lookup) -> tuple[bool, str]:
    expected = record(domain)
    try:
        answer = lookup(expected["name"])
        found = [_clean(value) for value in answer]
    except DNSLookupError as exc:
        return False, f"The DNS lookup didn't work ({exc}). Try again in a minute."
    detail = getattr(answer, "detail", "")
    if expected["value"] in found:
        return True, f"{domain['name']} is verified. You can put sites on it now."
    if found:
        shown = ", ".join(value[:80] for value in found[:3])
        return False, (f"Found a TXT record at {expected['name']}, but not the right value (it says {shown}). "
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
    return False, (f"No TXT record at {expected['name']} yet{f' ({detail})' if detail else ''}. Add it at your DNS "
                   "provider; it can take a few minutes (sometimes an hour) to show up.")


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
# DNS: a small TXT lookup, asking the domain's own nameservers first
# ---------------------------------------------------------------------------
# A resolver that cached "no such name" (a Pi-hole, a router) keeps saying so
# for a while after the record is added, so the domain's authoritative
# nameservers are found (an NS lookup, walking up to the zone) and asked
# directly; this server's resolvers are only the fallback.
DNS_PORT = 53
TYPE_A, TYPE_NS, TYPE_TXT, TYPE_AAAA = 1, 2, 16, 28
RCODES = {1: "FORMERR (the server couldn't read the question)", 2: "SERVFAIL (the server couldn't answer)",
          3: "NXDOMAIN (no such name)", 4: "NOTIMP (the server doesn't do that)",
          5: "REFUSED (the server refused to answer)"}


class TxtAnswer(list):
    """TXT values, plus where they came from or why there are none."""

    detail = ""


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


def _query(name: str, qtype: int = TYPE_TXT, recursive: bool = True) -> tuple[int, bytes]:
    ident = random.randrange(65536)
    header = struct.pack("!HHHHHH", ident, 0x0100 if recursive else 0, 1, 0, 0, 0)
    qname = b"".join(bytes([len(label)]) + label.encode("ascii") for label in name.split(".") if label) + b"\0"
    return ident, header + qname + struct.pack("!HH", qtype, 1)


def _read_name(message: bytes, offset: int) -> int:
    """Skip a (possibly compressed) name; return the offset after it."""
    while True:
        length = message[offset]
        if length & 0xC0 == 0xC0:
            return offset + 2
        if length == 0:
            return offset + 1
        offset += 1 + length


def _decode_name(message: bytes, offset: int) -> str:
    labels, jumps = [], 0
    while True:
        length = message[offset]
        if length & 0xC0 == 0xC0:
            jumps += 1
            if jumps > 20:
                raise DNSLookupError("bad name in answer")
            offset = ((length & 0x3F) << 8) | message[offset + 1]
            continue
        if length == 0:
            return ".".join(labels).lower()
        labels.append(message[offset + 1:offset + 1 + length].decode("ascii", "replace"))
        offset += 1 + length


def _sections(message: bytes, ident: int) -> dict:
    """{"truncated", "rcode", "records": [(section, name, type, rdata offset, rdata)]}."""
    if len(message) < 12:
        raise DNSLookupError("short answer")
    got, flags, qdcount, ancount, nscount, arcount = struct.unpack("!HHHHHH", message[:12])
    if got != ident:
        raise DNSLookupError("mismatched answer")
    offset = 12
    for _ in range(qdcount):
        offset = _read_name(message, offset) + 4
    records = []
    for section, count in (("answer", ancount), ("authority", nscount), ("additional", arcount)):
        for _ in range(count):
            name = _decode_name(message, offset)
            offset = _read_name(message, offset)
            rtype, _rclass, _ttl, length = struct.unpack("!HHIH", message[offset:offset + 10])
            offset += 10
            records.append((section, name, rtype, offset, message[offset:offset + length]))
            offset += length
    return {"truncated": bool(flags & 0x0200), "rcode": flags & 0x000F, "records": records}


def _txt_strings(data: bytes) -> str:
    parts, position = [], 0
    while position < len(data):
        size = data[position]
        parts.append(data[position + 1:position + 1 + size].decode("utf-8", "replace"))
        position += 1 + size
    return "".join(parts)


def _parse(message: bytes, ident: int) -> tuple[bool, list[str]]:
    """(truncated, TXT strings); no such name is an empty list."""
    parsed = _sections(message, ident)
    if parsed["truncated"]:
        return True, []
    if parsed["rcode"] == 3:
        return False, []
    if parsed["rcode"] != 0:
        raise DNSLookupError(RCODES.get(parsed["rcode"], f"error {parsed['rcode']}"))
    return False, [_txt_strings(data) for section, _name, rtype, _offset, data in parsed["records"]
                   if section == "answer" and rtype == TYPE_TXT]


def _exchange(server: str, name: str, qtype: int, recursive: bool, timeout: float, port: int) -> tuple[dict, bytes]:
    """Ask one server; returns (parsed sections, the raw message). UDP, then
    TCP when the answer was cut short."""
    family = socket.AF_INET6 if ":" in server else socket.AF_INET
    ident, query = _query(name, qtype, recursive)
    try:
        with socket.socket(family, socket.SOCK_DGRAM) as udp:
            udp.settimeout(timeout)
            udp.sendto(query, (server, port))
            answer, _ = udp.recvfrom(4096)
        parsed = _sections(answer, ident)
        if parsed["truncated"]:
            with socket.create_connection((server, port), timeout=timeout) as tcp:
                tcp.sendall(struct.pack("!H", len(query)) + query)
                size = struct.unpack("!H", _recv_exact(tcp, 2))[0]
                answer = _recv_exact(tcp, size)
            parsed = _sections(answer, ident)
        return parsed, answer
    except socket.timeout:
        raise DNSLookupError(f"{server} timed out") from None
    except (OSError, struct.error, IndexError) as exc:
        raise DNSLookupError(f"{server}: {exc or exc.__class__.__name__}") from None


def _ask_txt(servers: list[str], name: str, recursive: bool, timeout: float, port: int) -> TxtAnswer:
    """TXT values from the first server that answers; a definite "no such
    name" or "no TXT here" is an empty answer saying so. Raises DNSLookupError
    (naming each server's problem) when none answers."""
    problems = []
    for server in servers:
        try:
            parsed, _ = _exchange(server, name, TYPE_TXT, recursive, timeout, port)
        except DNSLookupError as exc:
            problems.append(str(exc))
            continue
        rcode = parsed["rcode"]
        if rcode not in (0, 3):
            problems.append(f"{server} answered {RCODES.get(rcode, f'error {rcode}')}")
            continue
        found = TxtAnswer(_txt_strings(data) for section, _n, rtype, _o, data in parsed["records"]
                          if section == "answer" and rtype == TYPE_TXT)
        found.detail = (f"{server} answered {RCODES[3]}" if rcode == 3
                        else "" if found else f"{server} has no TXT record there")
        return found
    raise DNSLookupError("; ".join(problems) or "no DNS server to ask")


def authoritative_servers(name: str, timeout: float = 4.0, port: int | None = None) -> list[tuple[str, str]]:
    """[(nameserver name, address)] of the zone holding ``name``: NS lookups
    through this server's resolvers, from the name itself up to the zone."""
    port = port or DNS_PORT
    labels = name.rstrip(".").split(".")
    resolvers = list(_nameservers())
    for start in range(len(labels) - 1):
        candidate = ".".join(labels[start:])
        answered = False
        for resolver in list(resolvers):
            try:
                parsed, message = _exchange(resolver, candidate, TYPE_NS, True, timeout, port)
            except DNSLookupError:
                resolvers.remove(resolver)  # don't wait for it again on the parent names
                continue
            answered = True
            hosts = [_decode_name(message, offset) for section, owner, rtype, offset, _data in parsed["records"]
                     if section == "answer" and rtype == TYPE_NS and owner == candidate.lower()]
            if not hosts:
                break  # this resolver answered: no zone here, try the parent
            glue = {}
            for section, owner, rtype, _offset, data in parsed["records"]:
                if section == "additional" and rtype == TYPE_A and len(data) == 4:
                    glue.setdefault(owner, socket.inet_ntop(socket.AF_INET, data))
            servers = []
            for host in hosts[:4]:
                address = glue.get(host)
                if address is None:
                    try:
                        address = socket.getaddrinfo(host, None, socket.AF_INET)[0][4][0]
                    except (OSError, IndexError):
                        continue
                servers.append((host, address))
            return servers
        if not answered:
            return []  # no resolver answers: the fallback will say why
    return []


def txt_records(name: str, timeout: float = 4.0, port: int | None = None) -> TxtAnswer:
    """TXT values at a name: asked of the domain's own nameservers first,
    then this server's resolvers. Raises DNSLookupError when nothing
    answers. The answer's ``detail`` says what the DNS said when it's empty."""
    port = port or DNS_PORT
    name = name.rstrip(".")
    try:
        name.encode("ascii")
    except UnicodeEncodeError:
        raise DNSLookupError("not an ASCII name") from None
    problems = []
    try:
        servers = authoritative_servers(name, timeout, port)
    except DNSLookupError as exc:
        servers = []
        problems.append(f"finding its nameservers: {exc}")
    if servers:
        try:
            found = _ask_txt([address for _host, address in servers], name, False, timeout, port)
            labels = {address: host for host, address in servers}
            if found.detail:
                for address, host in labels.items():
                    found.detail = found.detail.replace(address, f"{host} (the domain's nameserver)")
            return found
        except DNSLookupError as exc:
            problems.append(f"the domain's nameservers: {exc}")
    try:
        return _ask_txt(_nameservers(), name, True, timeout, port)
    except DNSLookupError as exc:
        problems.append(f"this server's resolvers: {exc}")
    raise DNSLookupError("; ".join(problems))


def _recv_exact(connection, size: int) -> bytes:
    data = b""
    while len(data) < size:
        chunk = connection.recv(size - len(data))
        if not chunk:
            raise DNSLookupError("connection closed")
        data += chunk
    return data
